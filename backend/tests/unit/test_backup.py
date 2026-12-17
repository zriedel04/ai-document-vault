"""The backup (``vault.storage.backup``) and its command line (``python -m vault.backup``).

Every vault and target is a temporary folder with synthetic documents.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from vault import backup as cli
from vault.core import security
from vault.core.security import load_or_create_token
from vault.db import ids
from vault.db.engine import create_vault_engine
from vault.db.migrate import upgrade_to_latest
from vault.ingest.importer import Importer, ImportRequest
from vault.storage import acl
from vault.storage import backup as backup_module
from vault.storage import restore as restore_module
from vault.storage.backup import (
    BackupError,
    BackupResult,
    check_target,
    run_backup,
)
from vault.storage.blobs import (
    BlobMismatchError,
    BlobStore,
)
from vault.storage.blobs import _lstat as blobs_lstat
from vault.storage.blobs import publish_new as publish_new_blob

DOCUMENTS = {
    "syllabus.txt": b"Course syllabus\nWeek 1: introduction\nWeek 2: sources\n",
    "notes.md": b"# Lab notes\n\nThe sample was weighed twice.\n",
    "plan.txt": b"Study plan\nMonday: reading\nTuesday: problem set\n",
}
PRIVATE_NAME = "Patient-Diagnosis-Confidential"
START = datetime(2026, 10, 17, 14, 30, 5, tzinfo=UTC)
CONFIG_TEXT = "# synthetic settings for a test\n[server]\nport = 8765\n"
TOKEN_TEXT = "SyntheticTokenForTests_0123456789abcdefghij"  # noqa: S105 - synthetic, 43 characters


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def clock(start: datetime = START) -> Callable[[], datetime]:
    """A clock that moves on a second at each reading, so each run gets its own snapshot."""
    state = {"now": start - timedelta(seconds=1)}

    def now() -> datetime:
        state["now"] += timedelta(seconds=1)
        return state["now"]

    return now


def is_read_only(path: Path) -> bool:
    return stat.S_IMODE(os.lstat(path).st_mode) & 0o222 == 0


def link(target: Path, name: Path) -> Path:
    name.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, name, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot make symbolic links here")
    return name


def files_below(folder: Path) -> set[str]:
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() or path.is_symlink()
    }


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault folder with a migrated database and three imported synthetic documents, plus the
    rebuildable and secret files a backup must leave out."""
    root = tmp_path / "vault"
    root.mkdir()
    upgrade_to_latest(root / "vault.db")
    engine = create_vault_engine(root / "vault.db")
    try:
        store = BlobStore(root / "blobs")
        incoming = tmp_path / "incoming"
        incoming.mkdir()
        for name, data in DOCUMENTS.items():
            (incoming / name).write_bytes(data)
            outcome = Importer(engine, store).import_file(
                ImportRequest(
                    path=incoming / name,
                    original_filename=name,
                    method="upload",
                    batch_id=ids.new_ulid(),
                )
            )
            assert outcome.reason is None
    finally:
        engine.dispose()
    (root / "index.db").write_bytes(b"rebuildable embeddings")
    (root / "derived" / "01ABC").mkdir(parents=True)
    (root / "derived" / "01ABC" / "page-1.json").write_text("{}")
    (root / "logs").mkdir()
    (root / "logs" / "vault.log").write_text("log line\n")
    (root / "local-token").write_text(TOKEN_TEXT)
    (root / "local-token").chmod(0o600)
    return root


@pytest.fixture
def target(tmp_path: Path) -> Path:
    return tmp_path / "backups" / PRIVATE_NAME


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEXT)
    return path


def backup(vault: Path, target: Path, **kwargs: object) -> BackupResult:
    kwargs.setdefault("now", clock())
    return run_backup(vault, target, **kwargs)  # type: ignore[arg-type]


class TestABackup:
    def test_it_writes_a_dated_snapshot_and_every_original(
        self, vault: Path, target: Path, config_file: Path
    ) -> None:
        result = backup(vault, target, config_file=config_file)
        assert result.snapshot == "2026-10-17T143005Z"
        assert (result.copied, result.present, result.problems) == (3, 0, 0)
        snapshot = target / "snapshots" / result.snapshot
        assert sorted(p.name for p in snapshot.iterdir()) == [
            "config.toml",
            "local-token",
            "vault.db",
        ]
        assert (snapshot / "config.toml").read_text() == CONFIG_TEXT
        store = BlobStore(target / "blobs")
        for data in DOCUMENTS.values():
            found = store.find(sha(data))
            assert found is not None
            assert found.read_bytes() == data
            assert is_read_only(found)
        assert is_read_only(snapshot / "vault.db")
        assert is_read_only(snapshot / "config.toml")

    def test_the_snapshot_is_a_complete_database(self, vault: Path, target: Path) -> None:
        result = backup(vault, target)
        copy = sqlite3.connect(target / "snapshots" / result.snapshot / "vault.db")
        try:
            assert copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            hashes = {row[0] for row in copy.execute("SELECT sha256 FROM blobs")}
            assert copy.execute("SELECT count(*) FROM documents").fetchone() == (3,)
        finally:
            copy.close()
        assert hashes == {sha(data) for data in DOCUMENTS.values()}

    def test_rebuildable_data_and_logs_are_left_out_and_the_token_is_kept(
        self, vault: Path, target: Path
    ) -> None:
        result = backup(vault, target)
        written = files_below(target)
        blobs = {
            f"blobs/sha256/{h[:2]}/{h[2:4]}/{h}.{name.rsplit('.', 1)[1]}"
            for name, data in DOCUMENTS.items()
            for h in [sha(data)]
        }
        snapshot = f"snapshots/{result.snapshot}"
        assert written == {"backup.lock", f"{snapshot}/vault.db", f"{snapshot}/local-token", *blobs}
        assert not result.token_missing

    def test_the_token_is_copied_owner_only_as_adr_0016_says(
        self, vault: Path, target: Path
    ) -> None:
        result = backup(vault, target)
        copy = target / "snapshots" / result.snapshot / "local-token"
        assert copy.read_text() == TOKEN_TEXT
        assert is_read_only(copy)
        if os.name != "nt":  # Windows has only the read-only attribute; its list is checked below
            assert stat.S_IMODE(os.lstat(copy).st_mode) == 0o400
        assert list((target / "snapshots" / result.snapshot).glob("*.partial")) == []

    def test_a_vault_without_a_token_is_backed_up_without_one(
        self, vault: Path, target: Path
    ) -> None:
        (vault / "local-token").unlink()
        result = backup(vault, target)
        assert result.token_missing
        assert result.problems == 0  # the server makes one at its first start
        assert not (target / "snapshots" / result.snapshot / "local-token").exists()
        assert (target / "snapshots" / result.snapshot / "vault.db").is_file()
        assert "no local-token yet" in "\n".join(cli.report(result))

    def test_a_link_in_place_of_the_token_is_refused(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside-token"
        outside.write_text("not the vault's token")
        (vault / "local-token").unlink()
        link(outside, vault / "local-token")
        with pytest.raises(BackupError, match="token file"):
            backup(vault, target)
        assert list((target / "snapshots").iterdir()) == []

    def test_a_folder_in_place_of_the_token_is_refused(self, vault: Path, target: Path) -> None:
        (vault / "local-token").unlink()
        (vault / "local-token").mkdir()
        with pytest.raises(BackupError, match="token file"):
            backup(vault, target)
        assert list((target / "snapshots").iterdir()) == []

    @pytest.mark.parametrize(
        ("content", "valid"),
        [
            pytest.param(b"", False, id="empty"),
            pytest.param(TOKEN_TEXT[:20].encode(), False, id="truncated"),
            pytest.param(("é" * 40).encode(), False, id="not-ascii"),
            pytest.param(TOKEN_TEXT.encode() + b"\xff", False, id="a-stray-byte"),
            pytest.param(TOKEN_TEXT.encode() + b"\n", True, id="trailing-newline"),
            pytest.param(TOKEN_TEXT.encode() + b"\r\n", True, id="windows-line-end"),
            pytest.param(TOKEN_TEXT.encode(), True, id="valid"),
        ],
    )
    def test_the_backup_judges_the_token_as_start_up_does(
        self, vault: Path, target: Path, content: bytes, valid: bool
    ) -> None:
        """Only a token that start-up would accept is kept: a snapshot with any other would give
        a restored vault that cannot start (Codex P2 on PR #59)."""
        (vault / "local-token").write_bytes(content)
        try:
            load_or_create_token(vault / "local-token")
        except ValueError:
            starts = False
        else:
            starts = True
        assert starts is valid  # what start-up decides, independently of the backup
        if valid:
            result = backup(vault, target)
            copy = target / "snapshots" / result.snapshot / "local-token"
            assert copy.read_bytes() == content  # copied as it is, line end included
        else:
            with pytest.raises(BackupError, match="does not hold a valid token"):
                backup(vault, target)
            assert list((target / "snapshots").iterdir()) == []

    def test_the_backup_and_start_up_share_one_token_rule(
        self, vault: Path, target: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[bytes] = []

        def refuse_all(data: bytes) -> str | None:
            seen.append(data)
            return None

        monkeypatch.setattr(security, "parse_token", refuse_all)
        with pytest.raises(ValueError, match="not a valid token"):
            load_or_create_token(vault / "local-token")
        with pytest.raises(BackupError, match="does not hold a valid token"):
            backup(vault, target)
        assert seen == [TOKEN_TEXT.encode(), TOKEN_TEXT.encode()]  # start-up, then the backup

    def test_a_token_file_far_larger_than_a_token_is_refused(
        self, vault: Path, target: Path
    ) -> None:
        (vault / "local-token").write_bytes(b"x" * 5000)
        with pytest.raises(BackupError, match="larger than a token"):
            backup(vault, target)
        assert list((target / "snapshots").iterdir()) == []

    def test_a_token_file_that_cannot_be_opened_stops_the_run(
        self, vault: Path, target: Path
    ) -> None:
        real_open = os.open

        def refuse(path: object, flags: int, *args: object, **kwargs: object) -> int:
            if str(path).endswith("local-token") and str(vault) in str(path):
                raise PermissionError(13, "held by another program")
            return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(os, "open", refuse), pytest.raises(BackupError, match="token"):
            backup(vault, target)
        assert list((target / "snapshots").iterdir()) == []

    def test_a_token_file_swapped_after_the_check_is_refused(
        self, vault: Path, target: Path
    ) -> None:
        real_lstat = blobs_lstat

        def stale(path: Path) -> os.stat_result | None:
            status = real_lstat(path)
            if path.name == "local-token" and status is not None:
                values = list(status)
                values[stat.ST_INO] += 1  # as if another file had taken the name since
                # The sequence holds only the first ten fields. The named ones (st_file_attributes
                # on Windows, the float times) come from the mapping or would come back as None.
                named = {n: getattr(status, n) for n in dir(status) if n.startswith("st_")}
                return os.stat_result(values, named)
            return status

        with (
            mock.patch("vault.storage.backup._lstat", stale),
            pytest.raises(BackupError, match="changed while"),
        ):
            backup(vault, target)

    def test_a_second_run_copies_nothing_new(self, vault: Path, target: Path) -> None:
        now = clock()
        first = run_backup(vault, target, now=now)
        before = {p: os.lstat(p).st_mtime_ns for p in (target / "blobs").rglob("*") if p.is_file()}
        # The next day, so retention keeps both (one a day).
        second = run_backup(vault, target, now=clock(START + timedelta(days=1)))
        assert (second.copied, second.present, second.problems) == (0, 3, 0)
        assert second.snapshot != first.snapshot
        after = {p: os.lstat(p).st_mtime_ns for p in (target / "blobs").rglob("*") if p.is_file()}
        assert after == before
        assert (target / "snapshots" / first.snapshot / "vault.db").is_file()
        assert (target / "snapshots" / second.snapshot / "vault.db").is_file()

    def test_a_new_document_is_the_only_copy_in_the_next_run(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        now = clock()
        run_backup(vault, target, now=now)
        engine = create_vault_engine(vault / "vault.db")
        try:
            source = tmp_path / "incoming" / "late.txt"
            source.write_bytes(b"A document added after the first backup\n")
            Importer(engine, BlobStore(vault / "blobs")).import_file(
                ImportRequest(
                    path=source, original_filename="late.txt", method="upload",
                    batch_id=ids.new_ulid(),
                )
            )  # fmt: skip
        finally:
            engine.dispose()
        result = run_backup(vault, target, now=now)
        assert (result.copied, result.present) == (1, 3)

    def test_an_existing_snapshot_is_never_overwritten(self, vault: Path, target: Path) -> None:
        fixed = lambda: START  # noqa: E731
        first = run_backup(vault, target, now=fixed)
        database = target / "snapshots" / first.snapshot / "vault.db"
        before = database.read_bytes()
        with pytest.raises(BackupError, match="already in the target"):
            run_backup(vault, target, now=fixed)
        assert database.read_bytes() == before

    def test_a_blob_is_published_only_once_it_matches_its_hash(
        self, vault: Path, target: Path
    ) -> None:
        data = DOCUMENTS["notes.md"]
        stored = BlobStore(vault / "blobs").find(sha(data))
        assert stored is not None
        stored.chmod(0o644)
        stored.write_bytes(data.upper())  # same size, other bytes: damage in the vault
        result = backup(vault, target)
        assert (result.copied, result.damaged) == (2, 1)
        target_store = BlobStore(target / "blobs")
        assert target_store.find(sha(data)) is None
        assert target_store.find(sha(data.upper())) is None
        assert list((target / "blobs" / ".tmp").iterdir()) == []

    def test_a_blob_larger_than_its_record_is_not_copied(self, vault: Path, target: Path) -> None:
        data = DOCUMENTS["plan.txt"]
        stored = BlobStore(vault / "blobs").find(sha(data))
        assert stored is not None
        stored.chmod(0o644)
        stored.write_bytes(data + b"more\n")
        result = backup(vault, target)
        assert result.damaged == 1
        assert BlobStore(target / "blobs").find(sha(data)) is None

    def test_a_blob_shorter_than_its_record_is_not_copied(self, vault: Path, target: Path) -> None:
        """The bytes match the hash, but the record says more bytes: ``max_bytes`` alone is only a
        ceiling, so the size has to be exact (Codex P2 on PR #59)."""
        data = DOCUMENTS["plan.txt"]
        real = backup_module._snapshot

        def snapshot(db: Path, out: Path) -> list[tuple[object, object, object]]:
            rows = real(db, out)
            return [
                (h, ext, size + 5 if h == sha(data) else size)  # type: ignore[operator]
                for h, ext, size in rows
            ]

        with mock.patch.object(backup_module, "_snapshot", snapshot):
            result = backup(vault, target)
        assert (result.copied, result.damaged) == (2, 1)
        assert BlobStore(target / "blobs").find(sha(data)) is None
        assert list((target / "blobs" / ".tmp").iterdir()) == []

    def test_a_blob_missing_from_the_vault_is_counted(self, vault: Path, target: Path) -> None:
        assert BlobStore(vault / "blobs").delete(sha(DOCUMENTS["syllabus.txt"]))
        result = backup(vault, target)
        assert (result.copied, result.missing) == (2, 1)
        # The snapshot is still published: it is consistent, and the count says what is missing.
        assert (target / "snapshots" / result.snapshot / "vault.db").is_file()

    def test_a_blob_that_cannot_be_read_is_counted_and_the_rest_go_on(
        self, vault: Path, target: Path
    ) -> None:
        real_open = Path.open
        unreadable = sha(DOCUMENTS["notes.md"])

        def failing_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
            if self.name.startswith(unreadable) and mode == "rb" and str(vault) in str(self):
                raise PermissionError(13, "held by another program")
            return real_open(self, mode, *args, **kwargs)  # type: ignore[call-overload]

        with mock.patch.object(Path, "open", failing_open):
            result = backup(vault, target)
        assert (result.copied, result.unreadable) == (2, 1)

    def test_a_read_that_fails_half_way_is_counted_as_unreadable(
        self, vault: Path, target: Path
    ) -> None:
        class Broken(io.BytesIO):
            def read(self, size: int | None = -1) -> bytes:
                raise OSError(5, "input/output error")

        real_open = Path.open

        def opener(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
            if mode == "rb" and str(vault) in str(self) and "blobs" in self.parts:
                return Broken()
            return real_open(self, mode, *args, **kwargs)  # type: ignore[call-overload]

        with mock.patch.object(Path, "open", opener):
            result = backup(vault, target)
        assert (result.copied, result.unreadable) == (0, 3)
        assert BlobStore(target / "blobs").scan().blobs == ()

    def test_a_copy_in_the_backup_with_the_wrong_size_is_kept_and_counted(
        self, vault: Path, target: Path
    ) -> None:
        data = DOCUMENTS["syllabus.txt"]
        target_store = BlobStore(target / "blobs")
        wrong = target_store.path_for(sha(data), "txt")
        wrong.parent.mkdir(parents=True)
        wrong.write_bytes(b"short")
        result = backup(vault, target)
        assert (result.copied, result.mismatched) == (2, 1)
        assert wrong.read_bytes() == b"short"

    def test_two_names_for_one_hash_in_the_backup_are_counted(
        self, vault: Path, target: Path
    ) -> None:
        data = DOCUMENTS["syllabus.txt"]
        target_store = BlobStore(target / "blobs")
        for extension in ("txt", "md"):
            path = target_store.path_for(sha(data), extension)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        assert backup(vault, target).mismatched == 1

    def test_a_bad_row_in_the_snapshot_is_counted_not_trusted(
        self, vault: Path, target: Path
    ) -> None:
        rows: list[tuple[object, object, object]] = [
            ("../../outside", "txt", 3),
            (sha(b"x"), "TXT!", 1),
            (sha(b"x"), "txt", True),
        ]
        real = backup_module._snapshot

        def snapshot(db: Path, out: Path) -> list[tuple[object, object, object]]:
            real(db, out)
            return rows

        with mock.patch.object(backup_module, "_snapshot", snapshot):
            result = backup(vault, target)
        assert (result.damaged, result.copied) == (3, 0)

    def test_two_names_for_one_hash_in_the_vault_are_not_copied(
        self, vault: Path, target: Path
    ) -> None:
        data = DOCUMENTS["notes.md"]
        store = BlobStore(vault / "blobs")
        second = store.path_for(sha(data), "txt")
        second.write_bytes(data)
        result = backup(vault, target)
        assert (result.copied, result.damaged) == (2, 1)
        assert BlobStore(target / "blobs").find(sha(data)) is None

    def test_a_settings_file_that_cannot_be_read_stops_the_run(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        folder = tmp_path / "a-folder-not-a-file"
        folder.mkdir()
        with pytest.raises(BackupError, match="settings file"):
            backup(vault, target, config_file=folder)
        assert list((target / "snapshots").iterdir()) == []

    def test_a_damaged_vault_database_is_refused(self, vault: Path, target: Path) -> None:
        (vault / "vault.db").write_bytes(b"not a database at all" * 100)
        with pytest.raises(BackupError, match="SQLite could not"):
            backup(vault, target)
        assert list((target / "snapshots").iterdir()) == []

    def test_a_snapshot_that_fails_the_check_is_not_published(
        self, vault: Path, target: Path
    ) -> None:
        real_connect = sqlite3.connect

        class FailingCheck:
            def __init__(self, connection: sqlite3.Connection) -> None:
                self._connection = connection

            def execute(self, sql: str, *args: Any) -> object:
                if sql.startswith("PRAGMA quick_check"):
                    return mock.Mock(fetchall=lambda: [("row 3 missing from index",)])
                return self._connection.execute(sql, *args)

            def close(self) -> None:
                self._connection.close()

        def connect(database: str, *args: object, **kwargs: object) -> object:
            connection = real_connect(database, *args, **kwargs)  # type: ignore[call-overload]
            return FailingCheck(connection) if database.endswith(".partial") else connection

        with (
            mock.patch.object(sqlite3, "connect", connect),
            pytest.raises(BackupError, match="did not pass"),
        ):
            backup(vault, target)
        assert list((target / "snapshots").iterdir()) == []


class TestASnapshotWhileTheAppWrites:
    def test_an_uncommitted_write_is_not_in_the_snapshot(self, vault: Path, target: Path) -> None:
        writer = sqlite3.connect(vault / "vault.db", isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO app_meta (key, value) VALUES ('pending', 'yes')")
            result = backup(vault, target)
            writer.execute("COMMIT")
        finally:
            writer.close()
        copy = sqlite3.connect(target / "snapshots" / result.snapshot / "vault.db")
        try:
            assert copy.execute("SELECT * FROM app_meta WHERE key = 'pending'").fetchall() == []
        finally:
            copy.close()

    def test_a_snapshot_taken_during_steady_writes_is_consistent(
        self, vault: Path, target: Path
    ) -> None:
        """Each commit adds two rows that belong together; a consistent copy holds both of
        every pair, and the copy passes SQLite's integrity check."""
        stop = threading.Event()
        written = threading.Event()
        errors: list[BaseException] = []

        def write() -> None:
            connection = sqlite3.connect(vault / "vault.db", isolation_level=None, timeout=30)
            try:
                number = 0
                while not stop.is_set():
                    connection.execute("BEGIN IMMEDIATE")
                    for half in ("a", "b"):
                        connection.execute(
                            "INSERT INTO app_meta (key, value) VALUES (?, ?)",
                            (f"pair-{number}-{half}", "x" * 500),
                        )
                    connection.execute("COMMIT")
                    number += 1
                    if number == 20:
                        written.set()
            except BaseException as error:  # pragma: no cover - reported below
                errors.append(error)
                written.set()
            finally:
                connection.close()

        thread = threading.Thread(target=write)
        thread.start()
        try:
            assert written.wait(30)
            result = backup(vault, target)
        finally:
            stop.set()
            thread.join(30)
        assert errors == []
        copy = sqlite3.connect(target / "snapshots" / result.snapshot / "vault.db")
        try:
            assert copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            keys = [row[0] for row in copy.execute("SELECT key FROM app_meta")]
        finally:
            copy.close()
        pairs = [key for key in keys if key.startswith("pair-")]
        assert len(pairs) >= 40
        assert len(pairs) % 2 == 0
        assert {k[:-2] for k in pairs if k.endswith("-a")} == {
            k[:-2] for k in pairs if k.endswith("-b")
        }


class TestAnInterruptedBackup:
    def test_a_full_disk_during_a_copy_leaves_no_partial_blob_and_no_snapshot(
        self, vault: Path, target: Path
    ) -> None:
        real_fsync = os.fsync
        calls = {"n": 0}

        def fsync(fd: int) -> None:
            calls["n"] += 1
            if calls["n"] == 2:  # the first is the snapshot; the second is the first blob
                raise OSError(28, "No space left on device")
            real_fsync(fd)

        with mock.patch.object(os, "fsync", fsync), pytest.raises(OSError, match="No space"):
            backup(vault, target)
        assert BlobStore(target / "blobs").scan().blobs == ()
        assert list((target / "blobs" / ".tmp").iterdir()) == []
        assert list((target / "snapshots").iterdir()) == []  # its own folder was removed
        result = backup(vault, target)
        assert (result.copied, result.problems, result.incomplete) == (3, 0, 0)

    def test_a_failure_after_the_blobs_removes_the_snapshot_folder(
        self, vault: Path, target: Path, config_file: Path
    ) -> None:
        with (
            mock.patch.object(backup_module, "publish_new", side_effect=OSError(5, "I/O error")),
            pytest.raises(OSError, match="I/O error"),
        ):
            backup(vault, target, config_file=config_file)
        assert list((target / "snapshots").iterdir()) == []
        assert len(BlobStore(target / "blobs").scan().blobs) == 3  # complete blobs stay

    def test_a_published_file_in_the_way_is_never_replaced(
        self, vault: Path, target: Path, config_file: Path
    ) -> None:
        with (
            mock.patch.object(backup_module, "publish_new", return_value=False),
            pytest.raises(BackupError, match="nothing was replaced"),
        ):
            backup(vault, target, config_file=config_file)

    def test_what_a_killed_run_left_is_tidied_or_counted_by_the_next(
        self, vault: Path, target: Path
    ) -> None:
        first = backup(vault, target)
        store = BlobStore(target / "blobs")
        (target / "blobs" / ".tmp" / "0123abcd").write_bytes(b"half a copy")
        blob = store.find(sha(DOCUMENTS["notes.md"]))
        assert blob is not None
        blob.chmod(0o644)  # killed between publishing and sealing
        killed = target / "snapshots" / "2026-10-17T120000Z"
        killed.mkdir()
        (killed / "vault.db.partial").write_bytes(b"part of a database")
        result = backup(vault, target, now=clock(START + timedelta(days=1)))
        assert result.cleaned == 2
        assert result.incomplete == 1
        assert result.snapshot != first.snapshot
        assert list((target / "blobs" / ".tmp").iterdir()) == []
        assert is_read_only(blob)
        assert (killed / "vault.db.partial").exists()  # left for the owner

    def test_two_backups_to_one_target_take_turns(self, vault: Path, target: Path) -> None:
        backup(vault, target)
        with backup_module.target_lock(target), pytest.raises(BackupError, match="still running"):
            backup(vault, target, now=clock(START + timedelta(days=1)))


class _Killed(BaseException):
    """Stands for the process being killed: raised at a crash window, with ``_undo`` patched out so
    nothing tidies up after it, as nothing would after a real kill."""


SNAPSHOT_MODES = {
    "vault.db": backup_module._sealed(0o444),
    "config.toml": backup_module._sealed(0o444),
    "local-token": backup_module._sealed(0o400),
}


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


class TestAKillAfterPublishing:
    """Each file of a snapshot is linked to its final name, its temporary name is removed and only
    then is it made read-only. A kill in either window leaves a published file that is writable;
    the next run must give it its mode and remove a second name it left."""

    def kill(self, vault: Path, target: Path, config_file: Path, name: str, window: str) -> Path:
        real_publish = publish_new_blob
        real_chmod = Path.chmod

        def publish_new(temp: Path, final: Path) -> bool:
            published = real_publish(temp, final)
            if window == "linked" and final.name == name:
                raise _Killed  # the temporary name is still a second name of the file
            return published

        def chmod(self: Path, mode: int, *, follow_symlinks: bool = True) -> None:
            if (
                window == "published"
                and self.name == name
                and self.parent.parent.name == "snapshots"
            ):
                raise _Killed  # published, temporary name removed, not yet read-only
            real_chmod(self, mode, follow_symlinks=follow_symlinks)

        with (
            mock.patch.object(backup_module, "publish_new", publish_new),
            mock.patch.object(Path, "chmod", chmod),
            mock.patch.object(backup_module, "_undo", return_value=None),
            pytest.raises(_Killed),
        ):
            backup(vault, target, config_file=config_file)
        (killed,) = (target / "snapshots").iterdir()
        return killed

    @pytest.mark.parametrize("window", ["linked", "published"])
    @pytest.mark.parametrize("name", sorted(SNAPSHOT_MODES))
    def test_the_next_run_seals_what_a_kill_left_writable(
        self, vault: Path, target: Path, config_file: Path, name: str, window: str
    ) -> None:
        killed = self.kill(vault, target, config_file, name, window)
        assert not is_read_only(killed / name)  # the state the finding describes
        if window == "linked":
            assert os.lstat(killed / name).st_nlink == 2  # the temporary name is kept
        result = backup(
            vault, target, config_file=config_file, now=clock(START + timedelta(days=1))
        )
        assert result.cleaned == 1
        assert result.problems == 0
        assert mode_of(killed / name) == SNAPSHOT_MODES[name]
        assert os.lstat(killed / name).st_nlink == 1
        assert not (killed / (name + ".partial")).exists()
        # vault.db is published last: a kill before it leaves a snapshot counted as incomplete.
        assert result.incomplete == (0 if name == "vault.db" else 1)
        for file in (killed / "vault.db", killed / "config.toml", killed / "local-token"):
            if file.exists():
                assert mode_of(file) == SNAPSHOT_MODES[file.name]

    def test_every_mode_but_the_exact_one_is_repaired(
        self, vault: Path, target: Path, config_file: Path
    ) -> None:
        first = backup(vault, target, config_file=config_file)
        folder = target / "snapshots" / first.snapshot
        (folder / "vault.db").chmod(0o446)  # writable by anyone, not by the owner
        (folder / "config.toml").chmod(0o555)  # an execute bit
        (folder / "local-token").chmod(0o440)  # readable by the group
        result = backup(
            vault, target, config_file=config_file, now=clock(START + timedelta(days=1))
        )
        # Windows keeps only the read-only attribute, which each of these modes sets.
        expected = 0 if os.name == "nt" else 3  # not acl.IS_WINDOWS, which conftest patches
        assert result.cleaned == expected
        for name, mode in SNAPSHOT_MODES.items():
            assert mode_of(folder / name) == mode
        again = backup(vault, target, config_file=config_file, now=clock(START + timedelta(days=2)))
        assert again.cleaned == 0

    def test_a_snapshot_file_with_another_name_is_refused_and_left_alone(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        first = backup(vault, target)
        database = target / "snapshots" / first.snapshot / "vault.db"
        database.chmod(0o644)
        outside = tmp_path / "outside-copy"
        os.link(database, outside)
        before = mode_of(outside)
        with pytest.raises(BackupError, match="hard link"):
            backup(vault, target, now=clock(START + timedelta(days=1)))
        assert mode_of(outside) == before

    def test_a_link_where_a_snapshot_file_belongs_is_refused(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        first = backup(vault, target)
        outside = tmp_path / "outside-file"
        outside.write_text("not a backup")
        outside.chmod(0o644)
        token = target / "snapshots" / first.snapshot / "local-token"
        token.chmod(0o600)
        token.unlink()
        link(outside, token)
        before = mode_of(outside)
        with pytest.raises(BackupError, match="snapshot's file"):
            backup(vault, target, now=clock(START + timedelta(days=1)))
        assert mode_of(outside) == before

    def test_a_linked_snapshot_folder_is_not_entered(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        backup(vault, target)
        outside = tmp_path / "outside-folder"
        outside.mkdir()
        (outside / "vault.db").write_text("not a backup")
        (outside / "vault.db").chmod(0o644)
        link(outside, target / "snapshots" / "2026-01-01T000000Z")
        before = mode_of(outside / "vault.db")
        result = backup(vault, target, now=clock(START + timedelta(days=1)))
        assert result.cleaned == 0
        assert mode_of(outside / "vault.db") == before


class TestTheTargetIsChecked:
    def test_a_relative_target_is_refused(self, vault: Path) -> None:
        with pytest.raises(BackupError, match="absolute"):
            check_target(Path("backups"), vault)

    @pytest.mark.parametrize("inside", ["", "backups", "blobs/sha256", "a/../b"])
    def test_a_target_inside_the_vault_is_refused(self, vault: Path, inside: str) -> None:
        target = vault / inside if inside else vault
        with pytest.raises(BackupError, match="inside the vault"):
            run_backup(vault, target)
        assert not (vault / "backups" / "snapshots").exists()

    def test_a_target_that_climbs_back_into_the_vault_is_refused(self, vault: Path) -> None:
        with pytest.raises(BackupError, match="inside the vault"):
            check_target(vault.parent / "elsewhere" / ".." / vault.name / "copy", vault)

    def test_a_target_inside_a_linked_vault_is_refused(self, vault: Path, tmp_path: Path) -> None:
        alias = link(vault, tmp_path / "vault-alias")
        with pytest.raises(BackupError, match="inside the vault"):
            check_target(vault / "copy", alias)

    @pytest.mark.parametrize("levels", [1, 2])
    def test_a_target_that_holds_the_vault_is_refused(self, vault: Path, levels: int) -> None:
        with pytest.raises(BackupError, match="vault folder is inside the backup target"):
            check_target(vault.parents[levels - 1], vault)

    def test_a_target_that_holds_a_linked_vault_is_refused(
        self, vault: Path, tmp_path: Path
    ) -> None:
        holder = tmp_path / "holder"
        holder.mkdir()
        (holder / "real-vault").mkdir()
        alias = link(holder / "real-vault", tmp_path / "vault-alias")
        with pytest.raises(BackupError, match="vault folder is inside the backup target"):
            check_target(holder, alias)

    def test_a_target_beside_the_vault_is_accepted(self, vault: Path) -> None:
        assert check_target(vault.parent / "vault-backup", vault) == vault.parent / "vault-backup"

    def test_a_target_inside_a_git_repository_is_refused(self, vault: Path, tmp_path: Path) -> None:
        repository = tmp_path / "repo"
        (repository / ".git").mkdir(parents=True)
        with pytest.raises(BackupError, match="Git repository"):
            check_target(repository / "backups", vault)

    @staticmethod
    def _resolving(given: Path, system: Path) -> Any:
        """Make ``Path.resolve`` give ``system`` for ``given``, as Windows does for a subst drive.

        A real link cannot stand in here: the target path check refuses a link before the Git
        check runs, while a subst drive or an 8.3 name is no link and still resolves elsewhere.
        """
        real_resolve = Path.resolve

        def resolve(self: Path, strict: bool = False) -> Path:
            if self == given:
                return system
            return real_resolve(self, strict=strict)

        return mock.patch.object(Path, "resolve", resolve)

    def test_a_target_that_resolves_into_a_git_repository_is_refused(
        self, vault: Path, tmp_path: Path
    ) -> None:
        repository = tmp_path / "repo"
        (repository / ".git").mkdir(parents=True)
        drive = tmp_path / "drive"  # the subst drive: outside every repository by its spelling
        drive.mkdir()
        with (
            self._resolving(drive / "backups", repository / "backups"),
            pytest.raises(BackupError, match="Git repository"),
        ):
            check_target(drive / "backups", vault)

    def test_a_target_inside_a_git_repository_only_by_its_spelling_is_refused(
        self, vault: Path, tmp_path: Path
    ) -> None:
        repository = tmp_path / "repo"
        (repository / ".git").mkdir(parents=True)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        with (
            self._resolving(repository / "backups", elsewhere / "backups"),
            pytest.raises(BackupError, match="Git repository"),
        ):
            check_target(repository / "backups", vault)

    def test_a_target_outside_every_repository_by_both_spellings_is_accepted(
        self, vault: Path, tmp_path: Path
    ) -> None:
        (tmp_path / "repo" / ".git").mkdir(parents=True)
        drive = tmp_path / "drive"
        drive.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        with self._resolving(drive / "backups", elsewhere / "backups"):
            assert check_target(drive / "backups", vault) == drive / "backups"

    def test_a_file_in_the_target_path_is_refused(self, vault: Path, tmp_path: Path) -> None:
        (tmp_path / "a-file").write_text("x")
        with pytest.raises(BackupError, match="not a folder"):
            check_target(tmp_path / "a-file" / "backups", vault)

    @pytest.mark.parametrize("level", [0, 1, 2])
    def test_a_link_at_any_level_of_the_target_path_is_refused(
        self, vault: Path, tmp_path: Path, level: int
    ) -> None:
        outside = tmp_path / "outside"
        (outside / "b" / "c").mkdir(parents=True)
        (outside / "c").mkdir()
        parts = ["a", "b", "c"]
        parent = (tmp_path / "chain").joinpath(*parts[:level])
        parent.mkdir(parents=True)
        link(outside, parent / parts[level])
        with pytest.raises(BackupError, match="link"):
            run_backup(vault, (tmp_path / "chain").joinpath(*parts, "backups"))
        assert files_below(outside) == set()
        assert sorted(p.name for p in outside.rglob("*")) == ["b", "c", "c"]

    def test_the_target_itself_as_a_link_is_refused(self, vault: Path, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        target = link(outside, tmp_path / "target")
        with pytest.raises(BackupError, match="link"):
            run_backup(vault, target)
        assert list(outside.iterdir()) == []

    def test_a_dangling_link_as_the_target_is_refused(self, vault: Path, tmp_path: Path) -> None:
        target = link(tmp_path / "nowhere", tmp_path / "target")
        with pytest.raises(BackupError, match="link"):
            run_backup(vault, target)
        assert not (tmp_path / "nowhere").exists()

    @pytest.mark.parametrize("name", ["blobs", "snapshots"])
    def test_a_link_where_a_backup_folder_belongs_is_refused(
        self, vault: Path, target: Path, tmp_path: Path, name: str
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        target.mkdir(parents=True)
        link(outside, target / name)
        with pytest.raises(BackupError, match="link"):
            run_backup(vault, target)
        assert list(outside.iterdir()) == []

    def test_a_link_inside_the_backup_blob_store_is_refused(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        link(outside, target / "blobs" / "sha256")
        with pytest.raises(BackupError, match="link"):
            backup(vault, target)
        assert list(outside.iterdir()) == []
        assert list((target / "snapshots").iterdir()) == []

    def test_a_link_as_the_backup_temporary_folder_is_refused(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("not the backup's")
        link(outside, target / "blobs" / ".tmp")
        with pytest.raises(BackupError, match="link"):
            backup(vault, target)
        assert (outside / "keep.txt").read_text() == "not the backup's"

    def test_a_link_as_the_lock_file_is_refused(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside.txt"
        outside.write_text("not the backup's")
        link(outside, target / "backup.lock")
        with pytest.raises(BackupError, match="lock file"):
            backup(vault, target)
        assert outside.read_text() == "not the backup's"

    @pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")
    def test_a_junction_in_the_target_path_is_refused(  # pragma: no cover - Windows only
        self, vault: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        winapi = importlib.import_module("_winapi")  # typed only on Windows
        winapi.CreateJunction(str(outside), str(tmp_path / "junction"))
        with pytest.raises(BackupError, match="link"):
            run_backup(vault, tmp_path / "junction" / "backups")
        assert list(outside.iterdir()) == []

    def test_a_vault_without_a_database_is_refused(self, tmp_path: Path, target: Path) -> None:
        empty = tmp_path / "empty-vault"
        empty.mkdir()
        with pytest.raises(BackupError, match="no database"):
            backup(empty, target)
        assert not (empty / "vault.db").exists()  # never created by the backup
        assert list((target / "snapshots").iterdir()) == []


class TestTheTargetPermissions:
    def test_off_windows_nothing_is_checked(self, vault: Path, target: Path) -> None:
        assert backup(vault, target).private is None

    def test_on_windows_a_target_that_stays_open_is_reported(
        self, vault: Path, target: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[bool] = []

        def refuse(folder: Path, *, created: bool) -> None:
            calls.append(created)
            raise acl.VaultAccessError("open to others: " + str(folder))

        monkeypatch.setattr(acl, "IS_WINDOWS", True)
        monkeypatch.setattr(acl, "secure_vault_folder", refuse)
        result = backup(vault, target)
        assert result.private is False
        assert calls == [True]  # a new target is made private, as the vault is
        assert result.problems == 0  # a warning, not a refusal (see docs/launcher.md)

    def test_on_windows_a_private_target_is_reported_as_private(
        self, vault: Path, target: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        walked: list[Path] = []
        monkeypatch.setattr(acl, "IS_WINDOWS", True)
        monkeypatch.setattr(acl, "secure_vault_folder", lambda folder, *, created: None)
        monkeypatch.setattr(acl, "verify_tree", walked.append)
        target.mkdir(parents=True)
        assert backup(vault, target).private is True
        assert walked == [target]  # the whole tree below the folder, with the same walk

    def test_on_windows_an_open_entry_below_a_private_target_is_reported(
        self, vault: Path, target: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A private target folder is not a private backup: ``blobs/``, ``snapshots/`` or a file
        moved in keeps its own list, and new files inherit their folder's."""

        def open_below(root: Path) -> None:
            raise acl.VaultAccessError("1 files or folders below " + str(root))

        monkeypatch.setattr(acl, "IS_WINDOWS", True)
        monkeypatch.setattr(acl, "secure_vault_folder", lambda folder, *, created: None)
        monkeypatch.setattr(acl, "verify_tree", open_below)
        result = backup(vault, target)
        assert result.private is False
        assert result.problems == 0  # a warning, as for an open target folder
        assert "Warning: other accounts" in "\n".join(cli.report(result))

    def test_the_tree_is_walked_after_this_run_has_written(
        self, vault: Path, target: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[set[str]] = []
        monkeypatch.setattr(acl, "IS_WINDOWS", True)
        monkeypatch.setattr(acl, "secure_vault_folder", lambda folder, *, created: None)
        monkeypatch.setattr(acl, "verify_tree", lambda root: seen.append(files_below(root)))
        result = backup(vault, target)
        assert len(seen) == 1
        assert f"snapshots/{result.snapshot}/vault.db" in seen[0]
        assert f"snapshots/{result.snapshot}/local-token" in seen[0]
        assert len([name for name in seen[0] if name.startswith("blobs/sha256/")]) == 3

    def test_an_open_target_folder_is_not_walked_again(
        self, vault: Path, target: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(folder: Path, *, created: bool) -> None:
            raise acl.VaultAccessError("open")

        def never(root: Path) -> None:
            raise AssertionError("the answer is already no")

        monkeypatch.setattr(acl, "IS_WINDOWS", True)
        monkeypatch.setattr(acl, "secure_vault_folder", refuse)
        monkeypatch.setattr(acl, "verify_tree", never)
        assert backup(vault, target).private is False


@pytest.mark.skipif(os.name != "nt", reason="uses PowerShell and Windows access lists")
class TestRealWindowsTargetLists:  # pragma: no cover - runs on the Windows CI job only
    """The real access lists. conftest turns the Windows steps off for this module, so each test
    turns them on again."""

    @pytest.fixture(autouse=True)
    def _windows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(acl, "IS_WINDOWS", True)

    @staticmethod
    def grant(path: Path, sid: str, *, flags: str = "(OI)(CI)") -> None:
        # A leading * means "this SID", whatever language Windows is in. Files take no flags.
        subprocess.run(  # noqa: S603
            ["icacls", str(path), "/grant", f"*{sid}:{flags}R"],  # noqa: S607
            check=True,
            capture_output=True,
        )

    def test_a_new_target_and_everything_in_it_is_private(self, vault: Path, target: Path) -> None:
        assert backup(vault, target).private is True

    def test_an_open_snapshots_folder_in_a_private_target_is_reported(
        self, vault: Path, target: Path
    ) -> None:
        now = clock()
        assert run_backup(vault, target, now=now).private is True
        self.grant(target / "snapshots", "S-1-5-32-545")  # Users, inherited by new snapshots
        assert acl.is_private(acl.read_access(target))  # the folder itself is still private
        assert run_backup(vault, target, now=now).private is False

    def test_one_open_blob_deep_in_a_private_target_is_reported(
        self, vault: Path, target: Path
    ) -> None:
        now = clock()
        assert run_backup(vault, target, now=now).private is True
        blob = BlobStore(target / "blobs").find(sha(DOCUMENTS["notes.md"]))
        assert blob is not None
        self.grant(blob, "S-1-5-19", flags="")  # one named second account
        assert run_backup(vault, target, now=now).private is False


class TestTheCommandLine:
    @pytest.fixture
    def settings(self, vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "settings.toml"
        path.write_text(f"[vault]\npath = {json.dumps(str(vault))}\n")  # a TOML basic string
        monkeypatch.setenv("AIVAULT_CONFIG", str(path))
        monkeypatch.delenv(cli.TARGET_ENV_VAR, raising=False)
        return path

    @staticmethod
    def private_words(vault: Path, target: Path) -> list[str]:
        return [
            PRIVATE_NAME,
            str(target),
            str(vault),
            *DOCUMENTS,
            sha(DOCUMENTS["notes.md"]),
            TOKEN_TEXT,
        ]

    def test_it_prints_counts_and_never_a_name(
        self, settings: Path, vault: Path, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main(["--to", str(target)]) == 0
        out, err = capsys.readouterr()
        assert "Original files copied: 3" in out
        assert "Original files already in the backup: 0" in out
        assert err == ""
        for word in self.private_words(vault, target):
            assert word not in out + err
        snapshot = next((target / "snapshots").iterdir())
        assert (snapshot / "config.toml").read_bytes() == settings.read_bytes()

    def test_the_folder_can_come_from_the_environment(
        self,
        settings: Path,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv(cli.TARGET_ENV_VAR, str(target))
        assert cli.main([]) == 0
        assert "Original files copied: 3" in capsys.readouterr().out

    def test_without_a_folder_it_says_how_to_give_one(
        self, settings: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main([]) == 1
        assert "pass --to" in capsys.readouterr().err

    def test_problems_are_counted_and_fail_the_run(
        self, settings: Path, vault: Path, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        BlobStore(vault / "blobs").delete(sha(DOCUMENTS["notes.md"]))
        assert cli.main(["--to", str(target)]) == 1
        out, err = capsys.readouterr()
        assert "not in the vault: 1" in out
        assert "some files were not copied" in err
        for word in self.private_words(vault, target):
            assert word not in out + err

    def test_a_refusal_is_fixed_text(
        self, settings: Path, vault: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = vault / PRIVATE_NAME
        assert cli.main(["--to", str(target)]) == 1
        err = capsys.readouterr().err
        assert "inside the vault folder" in err
        for word in self.private_words(vault, target):
            assert word not in err

    def test_an_error_this_package_does_not_own_shows_only_its_class(
        self, settings: Path, vault: Path, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        error = FileNotFoundError(2, "No such file", str(target / "secret.txt"))
        with mock.patch.object(cli, "run_backup", side_effect=error):
            assert cli.main(["--to", str(target)]) == 1
        err = capsys.readouterr().err
        assert "FileNotFoundError" in err
        for word in self.private_words(vault, target):
            assert word not in err

    def test_an_interruption_is_reported_without_a_traceback(
        self, settings: Path, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with mock.patch.object(cli, "run_backup", side_effect=KeyboardInterrupt):
            assert cli.main(["--to", str(target)]) == cli.EXIT_INTERRUPTED
        assert "interrupted" in capsys.readouterr().err

    def test_settings_that_cannot_be_read_are_named_by_class_only(
        self,
        tmp_path: Path,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        missing = tmp_path / PRIVATE_NAME / "config.toml"
        monkeypatch.setenv("AIVAULT_CONFIG", str(missing))
        assert cli.main(["--to", str(target)]) == 1
        err = capsys.readouterr().err
        assert "FileNotFoundError" in err
        assert PRIVATE_NAME not in err

    def test_settings_without_a_vault_are_refused(
        self,
        tmp_path: Path,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        path = tmp_path / "settings.toml"
        path.write_text("[server]\nport = 8765\n")
        monkeypatch.setenv("AIVAULT_CONFIG", str(path))
        assert cli.main(["--to", str(target)]) == 1
        assert "no vault folder is set" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [
            ["--to", "D:\\Clients\\" + PRIVATE_NAME, PRIVATE_NAME],  # an extra word
            ["--" + PRIVATE_NAME],  # an unknown option
            ["--to"],  # a missing value
            ["--t", PRIVATE_NAME],  # an abbreviation
            [PRIVATE_NAME],  # a positional word
        ],
    )
    def test_a_malformed_command_line_never_repeats_what_was_typed(
        self, argv: list[str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exit_info:
            cli.main(argv)
        assert exit_info.value.code == 2
        out, err = capsys.readouterr()
        assert "command line is not valid" in err
        assert PRIVATE_NAME not in out + err

    def test_the_report_names_every_problem(self) -> None:
        result = BackupResult(
            snapshot="2026-10-17T143005Z", copied=1, present=2, missing=3, damaged=4,
            unreadable=5, mismatched=6, incomplete=7, cleaned=8, private=False,
            token_missing=True, removed=9, not_removed=10, foreign=11, pruned=False,
        )  # fmt: skip
        text = "\n".join(cli.report(result))
        for figure in (
            "missing", "damaged", "unreadable", "mismatched", "incomplete", "removed",
            "not_removed", "foreign",
        ):  # fmt: skip
            assert str(getattr(result, figure)) in text
        assert "tidied up: 8" in text
        assert "Warning: other accounts" in text
        assert "no local-token yet" in text
        assert "No older snapshot was removed" in text
        assert result.problems == 3 + 4 + 5 + 6


class TestPutWithAnExpectedHash:
    def test_bytes_with_another_hash_are_not_stored(self, tmp_path: Path) -> None:
        store = BlobStore(tmp_path / "blobs")
        with pytest.raises(BlobMismatchError):
            store.put(io.BytesIO(b"other bytes"), "txt", expected_sha256=sha(b"expected"))
        assert store.scan().blobs == ()
        assert list((store.root / ".tmp").iterdir()) == []

    def test_the_expected_hash_must_be_a_hash(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="SHA-256"):
            BlobStore(tmp_path / "blobs").put(io.BytesIO(b"x"), "txt", expected_sha256="x\n")

    @pytest.mark.parametrize("size", [len(b"expected") - 1, len(b"expected") + 1])
    def test_bytes_of_another_size_are_not_stored(self, tmp_path: Path, size: int) -> None:
        store = BlobStore(tmp_path / "blobs")
        with pytest.raises(BlobMismatchError, match="size"):
            store.put(
                io.BytesIO(b"expected"),
                "txt",
                max_bytes=size + 1,
                expected_sha256=sha(b"expected"),
                expected_size=size,
            )
        assert store.scan().blobs == ()

    @pytest.mark.parametrize("size", [-1, True, 1.0])
    def test_the_expected_size_must_be_a_count(self, tmp_path: Path, size: object) -> None:
        with pytest.raises(ValueError, match="whole number"):
            BlobStore(tmp_path / "blobs").put(io.BytesIO(b"x"), "txt", expected_size=size)  # type: ignore[arg-type]

    def test_bytes_with_the_expected_hash_are_stored(self, tmp_path: Path) -> None:
        store = BlobStore(tmp_path / "blobs")
        blob = store.put(io.BytesIO(b"expected"), "txt", expected_sha256=sha(b"expected"))
        assert blob.created


def test_an_engine_is_not_needed_to_read_the_snapshot(vault: Path, target: Path) -> None:
    """The snapshot is a plain SQLite file in rollback-journal mode: opening it read-only creates
    no side files next to it (a restore can read it from a read-only folder)."""
    result = backup(vault, target)
    folder = target / "snapshots" / result.snapshot
    copy = sqlite3.connect(f"{(folder / 'vault.db').as_uri()}?mode=ro", uri=True)
    try:
        assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    finally:
        copy.close()
    assert sorted(p.name for p in folder.iterdir()) == ["local-token", "vault.db"]


def stamp(moment: datetime) -> str:
    return moment.strftime(backup_module.STAMP_FORMAT)


def fake_snapshot(target: Path, name: str, *, complete: bool = True) -> Path:
    """A snapshot folder as a backup leaves it, with synthetic files in their exact modes."""
    folder = target / "snapshots" / name
    folder.mkdir(parents=True)
    files = {"config.toml": 0o444, "local-token": 0o400}
    if complete:
        files["vault.db"] = 0o444
    for file, mode in files.items():
        (folder / file).write_text("synthetic snapshot file\n")
        (folder / file).chmod(mode)
    return folder


def snapshot_names(target: Path) -> set[str]:
    return {entry.name for entry in (target / "snapshots").iterdir()}


class TestWhichSnapshotsAreKept:
    """``kept_snapshots``: the newest of each of the 14 most recent days with one, and of each of
    the 12 most recent months with one (section 17)."""

    def test_the_newest_of_each_of_the_last_fourteen_days(self) -> None:
        names = [
            stamp(datetime(2026, 10, day, hour, tzinfo=UTC))
            for day in range(1, 21)
            for hour in (6, 18)
        ]
        kept = backup_module.kept_snapshots(names)
        # Days 7 to 20, the 18:00 run of each; day 20's is also October's newest.
        assert kept == {stamp(datetime(2026, 10, day, 18, tzinfo=UTC)) for day in range(7, 21)}

    def test_only_days_that_have_a_snapshot_count(self) -> None:
        # Every third day from 1 January to 29 March: the 14 most recent are 19 January onwards,
        # which also holds the newest of each month, so the six before it go.
        days = [datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=3 * n) for n in range(20)]
        kept = backup_module.kept_snapshots(stamp(day) for day in days)
        assert kept == {stamp(day) for day in days[-14:]}
        assert min(days[-14:]) == datetime(2026, 1, 19, tzinfo=UTC)

    def test_the_newest_of_each_of_the_last_twelve_months(self) -> None:
        names: list[str] = []
        newest_of_month: list[str] = []
        for n in range(24):
            year, month = 2025 + n // 12, n % 12 + 1
            first = datetime(year, month, 1, tzinfo=UTC)
            last = (first + timedelta(days=32)).replace(day=1) - timedelta(seconds=1)
            names += [stamp(first), stamp(last)]
            newest_of_month.append(stamp(last))
        kept = backup_module.kept_snapshots(names)
        # 14 days: the two days of each of the last seven months. 12 months: their last runs.
        daily = set(sorted(names)[-14:])
        assert kept == daily | set(newest_of_month[-12:])
        assert newest_of_month[-13] not in kept

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            ("2026-10-17T235959Z", "2026-10-18T000000Z"),  # one second apart, two UTC days
            ("2026-10-31T235959Z", "2026-11-01T000000Z"),  # two months
            ("2026-12-31T235959Z", "2027-01-01T000000Z"),  # two years
        ],
    )
    def test_a_day_ends_at_midnight_utc(self, before: str, after: str) -> None:
        later = [stamp(datetime(2027, 2, 1, tzinfo=UTC) + timedelta(days=n)) for n in range(13)]
        kept = backup_module.kept_snapshots([before, after, *later])
        assert after in kept  # the fourteenth most recent day
        # The fifteenth day goes unless it is the newest of its month.
        assert (before in kept) == (before[:7] != after[:7])

    def test_fewer_snapshots_than_the_limits_are_all_kept(self) -> None:
        names = {"2026-10-17T143005Z", "2026-09-01T000000Z", "2025-01-01T000000Z"}
        assert backup_module.kept_snapshots(names) == names

    @pytest.mark.parametrize(
        "name",
        [
            "2026-02-30T000000Z",  # no such day
            "2026-10-17T246000Z",  # no such hour
            "2026-13-01T000000Z",
            "2026-10-17T143005Z\n",  # lesson 4: a trailing newline
            "2026-10-17T143005z",
            "2026-10-17T143005Z.removing",
            "notes",
        ],
    )
    def test_a_name_the_backup_never_writes_is_not_a_snapshot(self, name: str) -> None:
        assert backup_module.snapshot_time(name) is None
        assert backup_module.kept_snapshots([name]) == set()

    def test_a_snapshot_name_gives_its_utc_time(self) -> None:
        assert backup_module.snapshot_time("2026-10-17T143005Z") == START


class TestRetention:
    """``run_backup`` removes, after a run that copied everything, the complete snapshots that
    ``kept_snapshots`` does not keep, and only those."""

    def old_snapshots(self, target: Path, count: int = 20) -> list[str]:
        """``count`` complete snapshots, one a day, the newest a day before ``START``."""
        names = [stamp(START - timedelta(days=n + 1)) for n in range(count)]
        for name in names:
            fake_snapshot(target, name)
        return names

    def test_older_snapshots_are_removed_and_the_rest_kept_whole(
        self, vault: Path, target: Path
    ) -> None:
        old = self.old_snapshots(target, 40)
        result = backup(vault, target)
        assert result.pruned
        expected = backup_module.kept_snapshots([*old, result.snapshot])
        assert result.snapshot in expected
        assert snapshot_names(target) == expected
        assert result.removed == len(old) + 1 - len(expected)
        assert (result.not_removed, result.foreign, result.problems) == (0, 0, 0)
        for name in expected:
            assert (target / "snapshots" / name / "vault.db").is_file()
        assert len(BlobStore(target / "blobs").scan().blobs) == len(DOCUMENTS)  # never pruned
        assert "Older snapshots removed: " in "\n".join(cli.report(result))

    def test_a_second_run_on_the_same_day_replaces_the_first(
        self, vault: Path, target: Path
    ) -> None:
        now = clock()
        first = backup(vault, target, now=now)
        second = backup(vault, target, now=now)
        assert snapshot_names(target) == {second.snapshot}
        assert (first.removed, second.removed) == (0, 1)

    def test_the_snapshot_just_written_is_kept_even_if_others_are_newer(
        self, vault: Path, target: Path
    ) -> None:
        # Twenty newer days (a clock that was ahead), so the new snapshot is not among the 14.
        newer = [stamp(START + timedelta(days=n + 1)) for n in range(20)]
        for name in newer:
            fake_snapshot(target, name)
        result = backup(vault, target)
        assert result.snapshot not in backup_module.kept_snapshots([*newer, result.snapshot])
        assert (target / "snapshots" / result.snapshot / "vault.db").is_file()
        assert snapshot_names(target) == backup_module.kept_snapshots(newer) | {result.snapshot}

    def test_entries_that_are_not_snapshots_are_left_alone(self, vault: Path, target: Path) -> None:
        self.old_snapshots(target)
        foreign = ["2026-02-30T000000Z", "2026-01-01T000000Z.bak", "notes", "2026-01-01t000000z"]
        for name in foreign:
            fake_snapshot(target, name)
        (target / "snapshots" / "2026-01-02T000000Z").write_text("a file named like a snapshot")
        incomplete = fake_snapshot(target, "2026-01-03T000000Z", complete=False)
        foreign_files = {
            name: files_below(target / "snapshots" / name) for name in [*foreign, incomplete.name]
        }
        result = backup(vault, target)
        assert result.removed > 0
        assert result.foreign == len(foreign) + 1
        assert result.incomplete == 1
        names = snapshot_names(target)
        assert {*foreign, "2026-01-02T000000Z", incomplete.name} <= names
        for name, files in foreign_files.items():
            assert files_below(target / "snapshots" / name) == files
        assert "not snapshots: 5" in "\n".join(cli.report(result))

    def test_a_link_in_place_of_a_snapshot_is_never_followed(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        self.old_snapshots(target)
        outside = tmp_path / "outside-folder"
        outside.mkdir()
        for file in ("vault.db", "config.toml"):
            (outside / file).write_text("not a backup")
            (outside / file).chmod(0o444)
        old_name = "2025-01-01T000000Z"  # old enough to be removed if it were a snapshot
        link(outside, target / "snapshots" / old_name)
        removing = link(outside, target / "snapshots" / "2025-01-02T000000Z.removing")
        result = backup(vault, target)
        assert result.foreign == 2
        assert (target / "snapshots" / old_name).is_symlink()
        assert removing.is_symlink()
        assert sorted(p.name for p in outside.iterdir()) == ["config.toml", "vault.db"]
        assert mode_of(outside / "vault.db") == 0o444

    def test_a_snapshot_holding_something_else_is_kept_whole(
        self, vault: Path, target: Path
    ) -> None:
        (oldest, *_) = reversed(self.old_snapshots(target))
        (target / "snapshots" / oldest / "my-notes.txt").write_text("the owner's own file")
        result = backup(vault, target)
        assert result.not_removed == 1
        assert {"vault.db", "my-notes.txt"} <= {
            p.name for p in (target / "snapshots" / oldest).iterdir()
        }
        assert "could not be removed: 1" in "\n".join(cli.report(result))

    @pytest.mark.parametrize("folder_name", ["2025-01-01T000000Z", "2025-01-01T000000Z.removing"])
    def test_a_file_with_another_name_is_never_made_writable_or_removed(
        self, target: Path, tmp_path: Path, folder_name: str
    ) -> None:
        # The seal already refuses a whole run over a hard link in a snapshot; removal checks
        # again on its own, since that is the step that would make the file writable.
        folder = fake_snapshot(target, folder_name)
        outside = tmp_path / "outside-copy"
        os.link(folder / "vault.db", outside)
        if folder_name.endswith(".removing"):
            assert not backup_module._clear(folder)
        else:
            assert not backup_module._remove_snapshot(folder)
        assert (folder / "vault.db").is_file()
        assert mode_of(outside) == 0o444
        assert os.lstat(outside).st_nlink == 2

    def test_a_failed_run_removes_nothing(self, vault: Path, target: Path) -> None:
        old = self.old_snapshots(target)
        with (
            mock.patch.object(backup_module, "publish_new", side_effect=OSError(5, "I/O error")),
            pytest.raises(OSError, match="I/O error"),
        ):
            backup(vault, target)
        assert snapshot_names(target) == set(old)

    def test_a_run_with_a_problem_removes_nothing(self, vault: Path, target: Path) -> None:
        old = self.old_snapshots(target)
        store = BlobStore(vault / "blobs")
        assert store.delete(sha(DOCUMENTS["notes.md"]))  # the snapshot lists it; it is lost
        result = backup(vault, target)
        assert (result.missing, result.pruned, result.removed) == (1, False, 0)
        assert snapshot_names(target) == {*old, result.snapshot}
        assert "No older snapshot was removed" in "\n".join(cli.report(result))

    def test_a_rename_that_fails_leaves_the_snapshot_whole(self, vault: Path, target: Path) -> None:
        old = self.old_snapshots(target)
        with mock.patch.object(Path, "rename", side_effect=PermissionError(13, "in use")):
            result = backup(vault, target)
        assert result.removed == 0
        assert result.not_removed == len(old) + 1 - len(
            backup_module.kept_snapshots([*old, result.snapshot])
        )
        assert snapshot_names(target) == {*old, result.snapshot}

    def test_a_delete_that_fails_leaves_no_snapshot_and_the_next_run_finishes(
        self, vault: Path, target: Path
    ) -> None:
        (oldest, *_) = reversed(self.old_snapshots(target))
        real_unlink = Path.unlink

        def unlink(self: Path, missing_ok: bool = False) -> None:
            if self.parent.name == oldest + ".removing" and self.name == "vault.db":
                raise PermissionError(13, "in use")
            real_unlink(self, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", unlink):
            result = backup(vault, target)
        assert result.not_removed == 1
        removing = target / "snapshots" / (oldest + ".removing")
        assert removing.is_dir()
        assert not (target / "snapshots" / oldest).exists()
        assert is_read_only(removing / "vault.db")  # made read-only again after the failure
        # Never a snapshot: not restored, sealed or counted as incomplete.
        assert restore_module.find_snapshot(target).name == result.snapshot
        with pytest.raises(restore_module.RestoreError):
            restore_module.find_snapshot(removing)
        assert result.incomplete == 0
        again = backup(vault, target, now=clock(START + timedelta(days=1)))
        assert again.cleaned == 1
        assert again.not_removed == 0
        assert not removing.exists()

    def test_a_kill_after_the_rename_is_finished_by_the_next_run(
        self, vault: Path, target: Path
    ) -> None:
        (oldest, *_) = reversed(self.old_snapshots(target))
        with (
            mock.patch.object(backup_module, "_clear", side_effect=_Killed),
            pytest.raises(_Killed),
        ):
            backup(vault, target)
        removing = target / "snapshots" / (oldest + ".removing")
        assert (removing / "vault.db").is_file()
        assert not (target / "snapshots" / oldest).exists()
        again = backup(vault, target, now=clock(START + timedelta(days=1)))
        assert again.cleaned == 1
        assert not removing.exists()

    def test_a_removing_folder_holding_something_else_is_left(
        self, vault: Path, target: Path
    ) -> None:
        removing = fake_snapshot(target, "2025-01-01T000000Z.removing")
        (removing / "my-notes.txt").write_text("the owner's own file")
        result = backup(vault, target)
        assert result.not_removed == 1
        assert (removing / "my-notes.txt").is_file()
        assert result.foreign == 0

    def test_a_name_taken_by_an_unfinished_removal_keeps_the_snapshot_whole(
        self, vault: Path, target: Path
    ) -> None:
        (oldest, *_) = reversed(self.old_snapshots(target))
        stuck = fake_snapshot(target, oldest + ".removing")
        (stuck / "my-notes.txt").write_text("the owner's own file")
        result = backup(vault, target)
        assert result.not_removed == 2  # the stuck removal, and the snapshot it blocks
        assert (target / "snapshots" / oldest / "vault.db").is_file()
        assert (stuck / "my-notes.txt").is_file()

    def test_a_folder_that_cannot_be_removed_at_the_end_is_left_for_the_next_run(
        self, vault: Path, target: Path
    ) -> None:
        (oldest, *_) = reversed(self.old_snapshots(target))
        real_rmdir = Path.rmdir

        def rmdir(self: Path) -> None:
            if self.name == oldest + ".removing":
                raise PermissionError(13, "in use")
            real_rmdir(self)

        with mock.patch.object(Path, "rmdir", rmdir):
            result = backup(vault, target)
        assert result.not_removed == 1
        removing = target / "snapshots" / (oldest + ".removing")
        assert list(removing.iterdir()) == []
        again = backup(vault, target, now=clock(START + timedelta(days=1)))
        assert (again.cleaned, again.not_removed) == (1, 0)
        assert not removing.exists()

    def test_a_folder_that_cannot_be_listed_or_is_gone_is_not_removed(self, target: Path) -> None:
        folder = fake_snapshot(target, "2025-01-01T000000Z")
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError(13, "denied")):
            assert not backup_module._remove_snapshot(folder)
            assert not backup_module._clear(folder)
        assert (folder / "vault.db").is_file()
        assert not backup_module._clear(target / "snapshots" / "2025-01-02T000000Z.removing")


# Names that look like a snapshot's or a removal's but that the backup never writes. A name with a
# line break cannot exist on Windows, so those run elsewhere only.
NOT_WRITTEN = [
    "2026-02-30T000000Z",  # no such day
    "2026-10-17T246000Z",  # no such hour
    "2026-13-01T000000Z",  # no such month
    pytest.param(
        "2025-01-01T000000Z\n",
        marks=pytest.mark.skipif(os.name == "nt", reason="Windows names have no line break"),
    ),
]


class TestOnlyNamesTheBackupWritesAreActedOn:
    """Every step that acts on an entry of ``snapshots/`` by its name uses the strict parser
    (``snapshot_time``, ``removal_time``), not the shape of the name: a folder the backup never
    created is the owner's, counted and never changed or deleted."""

    @pytest.mark.parametrize("name", NOT_WRITTEN)
    def test_a_removal_the_backup_never_started_is_left_alone(
        self, vault: Path, target: Path, name: str
    ) -> None:
        folder = fake_snapshot(target, name + ".removing")
        files = files_below(folder)
        result = backup(vault, target)
        assert files_below(folder) == files
        assert mode_of(folder / "vault.db") == 0o444
        assert (result.cleaned, result.not_removed, result.foreign) == (0, 0, 1)

    @pytest.mark.parametrize(
        "name",
        [
            "2025-01-01T000000Z.removing\n",
            "2025-01-01T000000Z.removing.removing",
            "2025-01-01T000000Z.Removing",
            "2025-01-01T000000Z .removing",
        ],
    )
    def test_other_spellings_of_a_removal_are_left_alone(
        self, vault: Path, target: Path, name: str
    ) -> None:
        if "\n" in name and os.name == "nt":  # pragma: no cover - Windows only
            pytest.skip("Windows names have no line break")
        folder = fake_snapshot(target, name)
        result = backup(vault, target)
        assert (folder / "vault.db").is_file()
        assert (result.cleaned, result.foreign) == (0, 1)

    def test_a_failing_run_never_deletes_a_folder_it_did_not_start_removing(
        self, vault: Path, target: Path
    ) -> None:
        folder = fake_snapshot(target, "2026-02-30T000000Z.removing")
        with (
            mock.patch.object(backup_module, "_snapshot", side_effect=BackupError("synthetic")),
            pytest.raises(BackupError),
        ):
            backup(vault, target)
        assert (folder / "vault.db").is_file()

    def test_a_removal_the_backup_started_is_still_finished(
        self, vault: Path, target: Path
    ) -> None:
        folder = fake_snapshot(target, "2025-01-01T000000Z.removing")
        result = backup(vault, target)
        assert not folder.exists()
        assert (result.cleaned, result.foreign) == (1, 0)

    @pytest.mark.parametrize("name", NOT_WRITTEN)
    def test_a_folder_named_like_a_snapshot_is_never_sealed(
        self, vault: Path, target: Path, name: str
    ) -> None:
        folder = fake_snapshot(target, name)
        (folder / "config.toml").chmod(0o644)
        before = mode_of(folder / "config.toml")  # 0o666 on Windows, which has no group bits
        assert before & stat.S_IWUSR
        result = backup(vault, target)
        assert mode_of(folder / "config.toml") == before
        assert (result.cleaned, result.foreign) == (0, 1)

    def test_a_hard_link_in_a_folder_named_like_a_snapshot_does_not_stop_the_run(
        self, vault: Path, target: Path, tmp_path: Path
    ) -> None:
        folder = fake_snapshot(target, "2026-02-30T000000Z")
        os.link(folder / "vault.db", tmp_path / "outside-copy")
        result = backup(vault, target)
        assert result.problems == 0
        assert os.lstat(tmp_path / "outside-copy").st_nlink == 2

    @pytest.mark.parametrize("name", NOT_WRITTEN)
    def test_a_folder_named_like_a_snapshot_is_not_counted_twice(
        self, vault: Path, target: Path, name: str
    ) -> None:
        fake_snapshot(target, name, complete=False)
        result = backup(vault, target)
        assert (result.incomplete, result.foreign) == (0, 1)

    def test_a_removal_name_gives_its_snapshots_time(self) -> None:
        assert backup_module.removal_time("2026-10-17T143005Z.removing") == START
        for name in [
            "2026-10-17T143005Z",
            "2026-02-30T000000Z.removing",
            "2026-10-17T246000Z.removing",
            "2026-10-17T143005Z.removing\n",
            "2026-10-17T143005Z\n.removing",
            "2026-10-17T143005Z .removing",
            ".removing",
        ]:
            assert backup_module.removal_time(name) is None, repr(name)
