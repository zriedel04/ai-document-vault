"""The export (``vault.storage.export``) and its command line (``python -m vault.export``).

Every vault and target is a temporary folder with synthetic documents and synthetic names.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args
from unittest import mock

import pytest
from sqlalchemy import insert, text

from vault import export as cli
from vault.api.documents import FieldSource
from vault.db import ids
from vault.db.documents import get_document, move_to_trash
from vault.db.engine import create_vault_engine, write_transaction
from vault.db.fields import FILE_PROPERTIES, NAMES, FileProperties, replace_file_properties
from vault.db.labels import (
    COLLECTION,
    MAX_PATH_LEVELS,
    TAG,
    LabelNode,
    add_folder_labels,
    assign_owner_label,
    create_owner_label,
)
from vault.db.migrate import upgrade_to_latest
from vault.db.schema import document_versions
from vault.ingest.importer import Importer, ImportRequest
from vault.ingest.path_metadata import FILENAME, PENDING_KEY, label_pending_sources, resolved_title
from vault.storage import export as export_module
from vault.storage.blobs import BlobStore
from vault.storage.export import (
    COLLECTION_LAYOUT,
    CSV_COLUMNS,
    LAYOUTS,
    MAX_FILE_PATH,
    MAX_FOLDER_PATH,
    PROPERTY_COLUMNS,
    ExportError,
    ExportResult,
    csv_bytes,
    is_device_name,
    neutralise,
    run_export,
    safe_name,
    units,
)

PRIVATE_NAME = "Patient-Diagnosis-Confidential"
NOW = datetime(2026, 11, 3, 9, 30, tzinfo=UTC)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Vault:
    """A migrated vault folder that synthetic documents are imported into."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "vault"
        self.root.mkdir()
        upgrade_to_latest(self.root / "vault.db")
        engine = create_vault_engine(self.root / "vault.db")
        try:  # as the app's start-up does after migrating
            label_pending_sources(engine, NOW)
        finally:
            engine.dispose()
        self.incoming = tmp_path / "incoming"
        self.incoming.mkdir()
        self.store = BlobStore(self.root / "blobs")
        self.count = 0

    def add(
        self,
        name: str,
        folders: Sequence[str] = (),
        data: bytes | None = None,
        *,
        path: str | None = None,
    ) -> str:
        self.count += 1
        data = data if data is not None else f"synthetic document {self.count}\n".encode()
        source = self.incoming / f"{self.count}.txt"
        source.write_bytes(data)
        engine = create_vault_engine(self.root / "vault.db")
        try:
            outcome = Importer(engine, self.store).import_file(
                ImportRequest(
                    path=source,
                    original_filename=name,
                    method="folder" if folders else "upload",
                    batch_id=ids.new_ulid(),
                    original_path=path,
                    folder_segments=folders,
                )
            )
        finally:
            engine.dispose()
        assert outcome.reason is None
        assert outcome.document_id is not None
        return outcome.document_id

    def trash(self, document_id: str) -> None:
        engine = create_vault_engine(self.root / "vault.db")
        try:
            assert move_to_trash(engine, document_id, datetime(2026, 11, 1, 8, 0))
        finally:
            engine.dispose()


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault(tmp_path)


@pytest.fixture
def target(tmp_path: Path) -> Path:
    return tmp_path / "exports" / PRIVATE_NAME


def export(vault: Vault, target: Path, **kwargs: Any) -> ExportResult:
    return run_export(vault.root, target, now=lambda: NOW, **kwargs)


def manifest(target: Path) -> dict[str, Any]:
    result: dict[str, Any] = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    return result


def files_of(target: Path) -> dict[str, str]:
    """The exported file of each document, by its id."""
    return {d["id"]: d["file"] for d in manifest(target)["documents"]}


class TestNames:
    @pytest.mark.parametrize("char", [*'<>:"/\\|?*', "\x00", "\x01", "\x1f", "\n", "\t"])
    def test_a_character_windows_refuses_is_replaced(self, char: str) -> None:
        assert safe_name(export_module._clean(f"a{char}b"), ".txt") == "a_b.txt"

    @pytest.mark.parametrize(("given", "made"), [("note. . ", "note"), ("...", "_"), (" ", "_")])
    def test_trailing_dots_and_spaces_are_dropped(self, given: str, made: str) -> None:
        assert safe_name(export_module._clean(given)) == made

    @pytest.mark.parametrize(
        "name",
        ["CON", "con", "Nul.txt", "aux.tar.gz", "PRN ", "Com1 .txt", "lpt9", "COM0", "LPT\u00b9"],
    )
    def test_a_device_name_gets_a_prefix(self, name: str) -> None:
        assert is_device_name(name)
        made = safe_name(*export_module._split(export_module._clean(name)))
        assert made.startswith("_")
        assert not is_device_name(made)

    @pytest.mark.parametrize("name", ["CONSOLE.txt", "COM10", "nullable", "my CON.txt", "CON_"])
    def test_a_name_that_only_looks_like_a_device_is_kept(self, name: str) -> None:
        assert not is_device_name(name)
        assert safe_name(name) == name

    def test_a_cut_that_leaves_a_device_name_gets_the_prefix(self) -> None:
        assert safe_name("CONSOLE", ".txt", limit=8) == "_CON.txt"

    def test_a_long_name_is_cut_and_keeps_its_extension(self) -> None:
        name = safe_name("x" * 500, ".pdf", " (2)")
        assert units(name) <= export_module.COMPONENT_UNITS
        assert name.endswith("x (2).pdf")

    def test_a_cut_never_splits_a_character(self) -> None:
        emoji = "\U0001f600"
        assert units(emoji) == 2
        name = safe_name(emoji * 100, "", "", limit=11)
        assert name == emoji * 5  # ten units, plus the one kept for a device prefix


class TestTheCsv:
    @pytest.mark.parametrize(
        "cell", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", "\uff1dSUM(A1)", "\uff20x"]
    )
    def test_a_cell_that_would_be_a_formula_is_text(self, cell: str) -> None:
        assert neutralise(cell) == "'" + cell

    @pytest.mark.parametrize("cell", ["notes.txt", "1 = 1", "", None, 42])
    def test_other_cells_are_kept(self, cell: object) -> None:
        assert neutralise(cell) == ("" if cell is None else str(cell))

    def test_the_file_has_a_byte_order_mark(self) -> None:
        assert csv_bytes([]).startswith(b"\xef\xbb\xbf")


class TestAnExport:
    def test_originals_go_into_their_folders_with_a_manifest(
        self, vault: Vault, target: Path
    ) -> None:
        data = b"Course syllabus\nWeek 1\n"
        nested = vault.add("syllabus.txt", ["School", "CSE485"], data, path="C:\\S\\syllabus.txt")
        flat = vault.add("upload.txt")
        result = export(vault, target)
        assert (result.exported, result.problems, result.renamed) == (2, 0, 0)
        assert (target / "files" / "School" / "CSE485" / "syllabus.txt").read_bytes() == data
        assert (target / "files" / "upload.txt").is_file()
        document = next(d for d in manifest(target)["documents"] if d["id"] == nested)
        assert document["file"] == "files/School/CSE485/syllabus.txt"
        assert document["state"] == "processing"
        assert document["versions"][0]["sha256"] == sha(data)
        assert document["versions"][0]["size"] == len(data)
        source = document["sources"][0]
        assert source["folder_segments"] == ["School", "CSE485"]
        assert source["original_path"] == "C:\\S\\syllabus.txt"
        assert source["imported_at"].endswith("Z")
        assert files_of(target)[flat] == "files/upload.txt"
        assert manifest(target)["exported_at"] == "2026-11-03T09:30:00Z"
        assert sorted(p.name for p in target.parent.iterdir()) == [PRIVATE_NAME]

    def test_every_import_source_is_in_the_manifest_and_the_csv(
        self, vault: Vault, target: Path
    ) -> None:
        data = b"the same bytes twice\n"
        first = vault.add("draft.txt", ["Work"], data)
        assert vault.add("copy.txt", ["Elsewhere"], data) == first
        export(vault, target)
        sources = manifest(target)["documents"][0]["sources"]
        assert [s["original_filename"] for s in sources] == ["draft.txt", "copy.txt"]
        assert files_of(target)[first] == "files/Work/draft.txt"  # the first import decides
        text = (target / "manifest.csv").read_bytes().decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text)))
        assert [r["original_filename"] for r in rows] == ["draft.txt", "copy.txt"]
        assert {r["sha256"] for r in rows} == {sha(data)}
        assert rows[1]["folder_segments"] == '["Elsewhere"]'

    def test_a_formula_in_a_name_is_text_in_the_csv_and_exact_in_the_json(
        self, vault: Vault, target: Path
    ) -> None:
        name = '=HYPERLINK("http://example.invalid","x").txt'
        vault.add(name)
        export(vault, target)
        assert manifest(target)["documents"][0]["sources"][0]["original_filename"] == name
        text = (target / "manifest.csv").read_bytes().decode("utf-8-sig")
        row = next(csv.DictReader(io.StringIO(text)))
        assert row["original_filename"] == "'" + name

    def test_the_trash_is_left_out_unless_asked_for(self, vault: Vault, target: Path) -> None:
        kept = vault.add("kept.txt")
        trashed = vault.add("trashed.txt")
        vault.trash(trashed)
        result = export(vault, target)
        assert (result.exported, result.trash_left_out) == (1, 1)
        assert set(files_of(target)) == {kept}
        other = target.parent / "with-trash"
        result = export(vault, other, include_trash=True)
        assert (result.exported, result.trash_left_out) == (2, 0)
        document = next(d for d in manifest(other)["documents"] if d["id"] == trashed)
        assert document["state"] == "trashed"
        assert document["state_before_trash"] == "processing"

    def test_an_empty_vault_exports_an_empty_tree(self, vault: Vault, target: Path) -> None:
        assert export(vault, target).exported == 0
        assert manifest(target)["documents"] == []
        assert list((target / "files").iterdir()) == []


class TestCollisions:
    def test_two_documents_with_one_name_both_survive(self, vault: Vault, target: Path) -> None:
        first = vault.add("notes.txt", ["Lab"])
        second = vault.add("notes.txt", ["Lab"])
        result = export(vault, target)
        assert result.renamed == 1
        assert files_of(target) == {first: "files/Lab/notes.txt", second: "files/Lab/notes (2).txt"}

    def test_names_that_differ_only_in_case_collide(self, vault: Vault, target: Path) -> None:
        vault.add("Notes.txt", ["lab"])
        second = vault.add("NOTES.TXT", ["LAB"])
        third = vault.add("notes.txt", ["Lab. "])  # Windows drops the trailing dot and space
        export(vault, target)
        # One folder and three names, as Windows sees them.
        assert files_of(target)[second] == "files/lab/NOTES (2).TXT"
        assert files_of(target)[third] == "files/lab/notes (3).txt"

    def test_names_that_clean_to_the_same_collide(self, vault: Vault, target: Path) -> None:
        vault.add("a:b.txt")
        second = vault.add("a?b.txt")
        third = vault.add("a_b (2).txt")
        export(vault, target)
        assert files_of(target)[second] == "files/a_b (2).txt"
        assert files_of(target)[third] == "files/a_b (2) (2).txt"

    def test_a_file_and_a_folder_with_one_name_both_survive(
        self, vault: Vault, target: Path
    ) -> None:
        vault.add("Reports")
        inside = vault.add("q1.txt", ["reports"])
        also = vault.add("q2.txt", ["Reports"])
        export(vault, target)
        assert files_of(target)[inside] == "files/reports (2)/q1.txt"
        assert files_of(target)[also] == "files/reports (2)/q2.txt"

    def test_device_names_are_exported_safely(self, vault: Vault, target: Path) -> None:
        name = vault.add("nul.txt", ["CON", "aux "])
        export(vault, target)
        assert files_of(target)[name] == "files/_CON/_aux/_nul.txt"

    def test_the_same_vault_always_gives_the_same_paths(self, vault: Vault, target: Path) -> None:
        for _ in range(3):
            vault.add("same.txt", ["Same"])
        export(vault, target)
        export(vault, target.parent / "again")
        assert files_of(target) == files_of(target.parent / "again")


class TestPathLength:
    def test_every_path_fits_in_max_path(self, vault: Vault, target: Path) -> None:
        deep = [f"folder {n} " + "y" * 60 for n in range(10)]
        for n in range(3):
            vault.add("z" * 300 + f"{n}.txt", deep)
        result = export(vault, target)
        assert result.exported == 3
        assert result.placed_higher == 3
        for path in target.rglob("*"):
            limit = MAX_FOLDER_PATH if path.is_dir() else MAX_FILE_PATH
            assert units(str(path)) <= limit
        assert all(f.endswith(".txt") for f in files_of(target).values())
        segments = manifest(target)["documents"][0]["sources"][0]["folder_segments"]
        assert segments == deep  # the manifest keeps the folders the tree could not

    def test_a_target_too_long_for_file_names_is_refused(
        self, vault: Vault, tmp_path: Path
    ) -> None:
        target = tmp_path / ("t" * max(1, 230 - units(str(tmp_path))))
        with pytest.raises(ExportError, match="too long"):
            export(vault, target)
        assert not target.exists()


class TestTheTarget:
    def test_an_empty_folder_is_used(self, vault: Vault, target: Path) -> None:
        vault.add("a.txt")
        target.mkdir(parents=True)
        assert export(vault, target).exported == 1

    def test_a_folder_with_anything_in_it_is_refused_and_left_alone(
        self, vault: Vault, target: Path
    ) -> None:
        target.mkdir(parents=True)
        (target / "keep.txt").write_text("the owner's")
        with pytest.raises(ExportError, match="not empty"):
            export(vault, target)
        assert [p.name for p in target.iterdir()] == ["keep.txt"]
        assert [p.name for p in target.parent.iterdir()] == [PRIVATE_NAME]

    def test_a_file_in_its_place_is_refused(self, vault: Vault, target: Path) -> None:
        target.parent.mkdir(parents=True)
        target.write_text("x")
        with pytest.raises(ExportError, match="not a folder"):
            export(vault, target)

    @pytest.mark.parametrize("where", ["inside", "git", "relative", "link"])
    def test_the_backup_checks_refuse_it_in_the_export_s_words(
        self, vault: Vault, tmp_path: Path, where: str
    ) -> None:
        if where == "inside":
            target = vault.root / PRIVATE_NAME
        elif where == "git":
            (tmp_path / "repo" / ".git").mkdir(parents=True)
            target = tmp_path / "repo" / PRIVATE_NAME
        elif where == "relative":
            target = Path(PRIVATE_NAME)
        else:
            (tmp_path / "real").mkdir()
            try:
                os.symlink(tmp_path / "real", tmp_path / "linked", target_is_directory=True)
            except (OSError, NotImplementedError):
                pytest.skip("this system cannot make symbolic links here")
            target = tmp_path / "linked" / PRIVATE_NAME
        with pytest.raises(ExportError) as raised:
            export(vault, target)
        assert "export folder" in str(raised.value)
        assert "backup" not in str(raised.value)
        assert PRIVATE_NAME not in str(raised.value)

    def test_a_failure_leaves_nothing_under_the_target_or_beside_it(
        self, vault: Vault, target: Path
    ) -> None:
        vault.add("a.txt")
        with (
            mock.patch.object(export_module, "csv_bytes", side_effect=OSError("disk full")),
            pytest.raises(OSError, match="disk full"),
        ):
            export(vault, target)
        assert list(target.parent.iterdir()) == []

    def test_a_folder_that_appears_during_the_export_is_not_replaced(
        self, vault: Vault, target: Path
    ) -> None:
        def appear(entries: list[dict[str, Any]]) -> bytes:
            target.mkdir()
            (target / "theirs.txt").write_text("another program's")
            return b""

        with (
            mock.patch.object(export_module, "csv_bytes", side_effect=appear),
            pytest.raises(ExportError, match="not empty"),
        ):
            export(vault, target)
        assert [p.name for p in target.iterdir()] == ["theirs.txt"]
        assert [p.name for p in target.parent.iterdir()] == [PRIVATE_NAME]

    def test_leftovers_of_a_killed_export_are_counted(self, vault: Vault, target: Path) -> None:
        (target.parent / ".vault-export-abcd1234").mkdir(parents=True)
        assert export(vault, target).leftovers == 1

    def test_a_vault_without_a_database_is_refused(self, tmp_path: Path, target: Path) -> None:
        (tmp_path / "empty-vault").mkdir()
        with pytest.raises(ExportError, match="no database"):
            run_export(tmp_path / "empty-vault", target)

    def test_on_windows_an_open_export_is_reported(self, vault: Vault, target: Path) -> None:
        walked: list[Path] = []

        def walk(path: Path) -> bool:
            walked.append(path)
            return True

        result = export(vault, target, secure=lambda _p, _c: False, tree=walk)
        assert result.private is False
        assert walked == []
        result = export(
            vault, target.parent / "two", secure=lambda _p, _c: True, tree=lambda _: False
        )
        assert result.private is False


class TestOriginalsAreChecked:
    def test_a_missing_original_is_counted_and_the_rest_go_on(
        self, vault: Vault, target: Path
    ) -> None:
        gone = vault.add("gone.txt", data=b"gone\n")
        kept = vault.add("kept.txt")
        vault.store.delete(sha(b"gone\n"))
        result = export(vault, target)
        assert (result.exported, result.missing) == (1, 1)
        documents = {d["id"]: d for d in manifest(target)["documents"]}
        assert (documents[gone]["file"], documents[gone]["problem"]) == (None, "missing")
        assert documents[kept]["file"] == "files/kept.txt"

    @pytest.mark.parametrize("damage", [b"tampered\n", b"same size?\n", b"short", b""])
    def test_an_original_that_does_not_match_its_hash_or_size_is_not_written(
        self, vault: Vault, target: Path, damage: bytes
    ) -> None:
        data = b"same size!\n"
        vault.add("damaged.txt", data=data)
        blob = vault.store.find(sha(data))
        assert blob is not None
        blob.chmod(0o644)
        blob.write_bytes(damage)
        result = export(vault, target)
        assert (result.exported, result.damaged) == (0, 1)
        assert list((target / "files").iterdir()) == []
        assert manifest(target)["documents"][0]["problem"] == "damaged"

    @pytest.mark.parametrize("change", [-1, 1])
    def test_an_original_whose_record_gives_another_size_is_not_written(
        self, vault: Vault, target: Path, change: int
    ) -> None:
        data = b"right bytes, wrong record\n"
        vault.add("record.txt", data=data)
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("UPDATE blobs SET size = size + ?", (change,))
        connection.close()
        result = export(vault, target)
        assert (result.exported, result.damaged) == (0, 1)
        assert list((target / "files").iterdir()) == []

    def test_an_original_that_cannot_be_read_is_counted(self, vault: Vault, target: Path) -> None:
        vault.add("held.txt")
        with mock.patch.object(Path, "open", side_effect=PermissionError("held")):
            result = export(vault, target)
        assert (result.exported, result.unreadable) == (0, 1)
        assert list((target / "files").iterdir()) == []

    def test_a_name_freed_by_a_damaged_original_is_used_by_the_next(
        self, vault: Vault, target: Path
    ) -> None:
        vault.add("x.txt", data=b"first\n")
        second = vault.add("x.txt", data=b"second\n")
        blob = vault.store.find(sha(b"first\n"))
        assert blob is not None
        blob.chmod(0o644)
        blob.write_bytes(b"FIRST\n")
        export(vault, target)
        assert files_of(target)[second] == "files/x.txt"


class TestHandEditedRecords:
    """A value read back from the database is checked again, and kept in the manifest as it is."""

    def edit(self, vault: Vault, statement: str) -> None:
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute(statement)
        connection.close()

    def test_a_folder_list_that_is_not_names_puts_the_file_at_the_top(
        self, vault: Vault, target: Path
    ) -> None:
        document = vault.add("odd.txt", ["Kept"])
        self.edit(vault, "UPDATE import_sources SET folder_segments = '[1, 2]'")
        export(vault, target)
        assert files_of(target)[document] == "files/odd.txt"
        assert manifest(target)["documents"][0]["sources"][0]["folder_segments"] == "[1, 2]"

    def test_a_time_that_is_not_a_time_is_kept_as_it_is(self, vault: Vault, target: Path) -> None:
        vault.add("t.txt")
        self.edit(vault, "UPDATE import_sources SET original_mtime = 'yesterday'")
        export(vault, target)
        assert manifest(target)["documents"][0]["sources"][0]["original_mtime"] == "yesterday"

    def test_a_document_without_an_import_is_named_by_its_id(
        self, vault: Vault, target: Path
    ) -> None:
        document = vault.add("gone.txt")
        self.edit(vault, "DELETE FROM import_sources")
        export(vault, target)
        assert files_of(target)[document] == f"files/{document}.txt"

    def test_a_record_of_the_wrong_shape_is_damaged(self, vault: Vault, target: Path) -> None:
        vault.add("x.txt")
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute("UPDATE blobs SET ext = 'T X'")
        connection.close()
        assert export(vault, target).damaged == 1

    def test_two_names_for_one_hash_are_damaged(self, vault: Vault, target: Path) -> None:
        data = b"one hash\n"
        vault.add("x.txt", data=data)
        blob = vault.store.find(sha(data))
        assert blob is not None
        (blob.parent / (blob.stem + ".md")).write_bytes(data)
        assert export(vault, target).damaged == 1

    def test_a_database_sqlite_cannot_read_is_refused(self, vault: Vault, target: Path) -> None:
        (vault.root / "vault.db").write_bytes(b"not a database" * 100)
        with pytest.raises(ExportError, match="SQLite could not read"):
            export(vault, target)
        assert not target.parent.exists() or list(target.parent.iterdir()) == []


def csv_rows(target: Path) -> list[dict[str, str]]:
    text = (target / "manifest.csv").read_bytes().decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text, newline="")))


def give_file_properties(vault: Vault, document_id: str, values: FileProperties) -> None:
    """File properties for the document's current version, stored as the metadata stage stores
    them."""
    engine = create_vault_engine(vault.root / "vault.db")
    try:
        with write_transaction(engine) as connection:
            version_id: str = connection.execute(
                text("SELECT current_version_id FROM documents WHERE id = :id"), {"id": document_id}
            ).scalar_one()
            replace_file_properties(connection, document_id, version_id, values)
    finally:
        engine.dispose()


def give_file_title(vault: Vault, document_id: str, title: str) -> None:
    """A DOCX title for the document's current version, stored as the metadata stage stores it."""
    give_file_properties(vault, document_id, FileProperties(title=title))


def give_labels(vault: Vault, document_id: str, names: Sequence[str]) -> None:
    """Folder labels written as the importer writes them, with names no import path could give
    (a line break), as a later label kind or a hand edit may."""
    engine = create_vault_engine(vault.root / "vault.db")
    try:
        with write_transaction(engine) as connection:
            add_folder_labels(connection, document_id, names, datetime(2026, 11, 2, 8, 0))
    finally:
        engine.dispose()


# Label and title text a spreadsheet or a CSV reader could misread: separators, quotes, line
# breaks, formula starts and letters outside ASCII (built from code points).
HOSTILE = [
    "Fees, 2026",
    'The "final" draft',
    "line\nbreak",
    "cr\rlf\r\nend",
    "=SUM(A1:A9)",
    "+cmd",
    "-2+3",
    "@risk",
    "\uff1dfull width",
    "Z\u00fcrich \u6771\u4eac \U0001f642",
]


class TestTitlesAndLabels:
    def test_each_document_has_its_title_and_folder_labels(
        self, vault: Vault, target: Path
    ) -> None:
        nested = vault.add("Lab_report_3.txt", ["School", "CSE485"])
        flat = vault.add("upload.txt")
        export(vault, target)
        documents = {d["id"]: d for d in manifest(target)["documents"]}
        assert manifest(target)["format_version"] == 4
        assert manifest(target)["labels_complete"] is True
        assert documents[nested]["title"] == {"value": "Lab report 3", "source": "filename"}
        labels = documents[nested]["labels"]
        assert [(label["kind"], label["path"]) for label in labels] == [
            ("folder", ["School"]),
            ("folder", ["School", "CSE485"]),
        ]
        assert [label["name"] for label in labels] == ["School", "CSE485"]
        assert {(label["source"], label["status"]) for label in labels} == {
            ("import_path", "accepted")
        }
        assert documents[flat]["labels"] == []
        rows = {row["document_id"]: row for row in csv_rows(target)}
        assert (rows[nested]["title"], rows[nested]["title_source"]) == ("Lab report 3", "filename")
        assert json.loads(rows[nested]["labels"]) == labels
        assert json.loads(rows[flat]["labels"]) == []

    def test_the_title_and_labels_are_the_ones_the_library_shows(
        self, vault: Vault, target: Path
    ) -> None:
        data = b"one document, two imports\n"
        document = vault.add("b_notes.txt", ["beta", "Inner"], data)
        assert vault.add("other_name.txt", ["Alpha"], data) == document
        give_labels(vault, document, ["alpha", "zeta"])  # under the same Alpha: one label
        export(vault, target)
        exported = manifest(target)["documents"][0]
        engine = create_vault_engine(vault.root / "vault.db")
        try:
            detail = get_document(engine, document)
        finally:
            engine.dispose()
        assert detail is not None
        shown = [(label.id, label.kind, list(label.path)) for label in detail.labels]
        assert [(e["id"], e["kind"], e["path"]) for e in exported["labels"]] == shown
        assert [e["path"] for e in exported["labels"]] == [
            ["Alpha"], ["Alpha", "zeta"], ["beta"], ["beta", "Inner"],
        ]  # fmt: skip
        assert exported["title"]["value"] == "b notes"  # the first import names it
        # Every source the library can show a title from is one the export writes.
        assert set(get_args(FieldSource)) == {FILENAME, FILE_PROPERTIES}

    def test_a_docx_title_comes_before_the_file_name_as_in_the_library(
        self, vault: Vault, target: Path
    ) -> None:
        document = vault.add("b_notes.txt", ["beta"])
        plain = vault.add("plain.txt", ["beta"], b"another document\n")
        give_file_title(vault, document, HOSTILE[4])
        export(vault, target)
        by_id = {d["id"]: d for d in manifest(target)["documents"]}
        assert by_id[document]["title"] == {"value": HOSTILE[4], "source": FILE_PROPERTIES}
        assert by_id[plain]["title"] == {"value": "plain", "source": FILENAME}
        engine = create_vault_engine(vault.root / "vault.db")
        try:
            for document_id in (document, plain):
                detail = get_document(engine, document_id)
                assert detail is not None
                resolved = resolved_title(detail.summary.name, detail.file_properties.title)
                assert resolved is not None
                assert by_id[document_id]["title"] == {"value": resolved[0], "source": resolved[1]}
        finally:
            engine.dispose()
        rows = {row["document_id"]: row for row in csv_rows(target)}
        assert rows[document]["title_source"] == FILE_PROPERTIES
        assert rows[document]["title"] == "'" + HOSTILE[4]  # neutralised like any title

    def test_a_title_of_another_version_or_a_database_without_fields_falls_back(
        self, vault: Vault, target: Path, tmp_path: Path
    ) -> None:
        document = vault.add("b_notes.txt")
        give_file_title(vault, document, "Stated title")
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("UPDATE document_fields SET version_id = 'not-the-current-one'")
        connection.close()
        export(vault, target)
        assert manifest(target)["documents"][0]["title"] == {"value": "b notes", "source": FILENAME}
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("DROP TABLE document_fields")
        connection.close()
        again = tmp_path / "again"
        assert export(vault, again).exported == 1
        assert manifest(again)["documents"][0]["title"]["source"] == FILENAME

    def test_the_order_does_not_depend_on_how_the_rows_were_written(
        self, vault: Vault, tmp_path: Path
    ) -> None:
        document = vault.add("x.txt")
        give_labels(vault, document, ["b"])
        give_labels(vault, document, ["A"])
        give_labels(vault, document, ["c"])
        first, second = tmp_path / "first", tmp_path / "second"
        export(vault, first)
        with sqlite3.connect(vault.root / "vault.db") as connection:
            rows = connection.execute("SELECT * FROM document_labels").fetchall()
            connection.execute("DELETE FROM document_labels")
            connection.executemany(
                "INSERT INTO document_labels VALUES (?, ?, ?, ?, ?, ?, ?)", reversed(rows)
            )
        connection.close()
        export(vault, second)
        assert manifest(first)["documents"] == manifest(second)["documents"]
        assert [e["name"] for e in manifest(first)["documents"][0]["labels"]] == ["A", "b", "c"]
        assert (first / "manifest.csv").read_bytes() == (second / "manifest.csv").read_bytes()

    def test_labels_a_spreadsheet_could_misread_survive_both_manifests(
        self, vault: Vault, target: Path
    ) -> None:
        document = vault.add("x.txt")
        for name in HOSTILE:
            give_labels(vault, document, [name])
        export(vault, target)
        labels = manifest(target)["documents"][0]["labels"]
        assert sorted(label["name"] for label in labels) == sorted(HOSTILE)
        raw = (target / "manifest.csv").read_bytes().decode("utf-8-sig")
        assert raw.count("\r\n") == 2  # the header and one row: no break leaks out of the cell
        assert "\n" not in raw.replace("\r\n", "")
        assert "\r" not in raw.replace("\r\n", "")
        (row,) = csv_rows(target)
        assert json.loads(row["labels"]) == labels
        assert not row["labels"].startswith(export_module.FORMULA_STARTS)

    @pytest.mark.parametrize("folder", [name for name in HOSTILE if "\n" not in name])
    def test_a_folder_label_from_an_import_survives_both_manifests(
        self, vault: Vault, target: Path, folder: str
    ) -> None:
        vault.add("x.txt", [folder])
        export(vault, target)
        (label,) = manifest(target)["documents"][0]["labels"]
        assert label["path"] == [folder]
        (row,) = csv_rows(target)
        assert json.loads(row["labels"]) == [label]

    @pytest.mark.parametrize("stem", [name for name in HOSTILE if not set(name) & set("\r\n")])
    def test_a_title_a_spreadsheet_could_misread_is_text_in_the_csv(
        self, vault: Vault, target: Path, stem: str
    ) -> None:
        vault.add(stem + ".txt")
        export(vault, target)
        assert manifest(target)["documents"][0]["title"] == {"value": stem, "source": "filename"}
        (row,) = csv_rows(target)
        assert row["title"] == neutralise(stem)
        assert row["title_source"] == "filename"
        assert not row["title"].startswith(export_module.FORMULA_STARTS)

    def test_a_document_without_an_import_has_no_title(self, vault: Vault, target: Path) -> None:
        vault.add("gone.txt", ["Kept"])
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("DELETE FROM import_sources")
        connection.close()
        export(vault, target)
        document = manifest(target)["documents"][0]
        assert document["title"] is None
        assert [label["path"] for label in document["labels"]] == [["Kept"]]
        (row,) = csv_rows(target)
        assert (row["title"], row["title_source"]) == ("", "")

    def test_a_vault_the_app_has_not_labelled_yet_says_so(self, vault: Vault, target: Path) -> None:
        vault.add("x.txt", ["Kept"])
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("INSERT INTO app_meta (key, value) VALUES (?, '1')", (PENDING_KEY,))
        connection.close()
        result = export(vault, target)
        assert result.labels_complete is False
        assert manifest(target)["labels_complete"] is False
        assert [e["path"] for e in manifest(target)["documents"][0]["labels"]] == [["Kept"]]

    def test_a_database_from_before_labels_still_exports(self, vault: Vault, target: Path) -> None:
        document = vault.add("x.txt", ["Kept"])
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("DROP TABLE document_labels")
            connection.execute("DROP TABLE labels")
        connection.close()
        result = export(vault, target)
        assert (result.exported, result.labels_complete) == (1, False)
        assert manifest(target)["documents"][0]["labels"] == []
        assert files_of(target)[document] == "files/Kept/x.txt"

    def test_an_assignment_whose_label_is_gone_keeps_its_id(
        self, vault: Vault, target: Path
    ) -> None:
        vault.add("x.txt", ["Gone"])
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            (label_id,) = connection.execute("SELECT id FROM labels").fetchone()
            connection.execute("DELETE FROM labels")
        connection.close()
        export(vault, target)
        (label,) = manifest(target)["documents"][0]["labels"]
        assert label == {
            "id": label_id, "kind": None, "name": None, "path": [],
            "source": "import_path", "status": "accepted",
        }  # fmt: skip

    def test_a_parent_loop_ends_the_path(self, vault: Vault, target: Path) -> None:
        vault.add("x.txt", ["Outer", "Inner"])
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute(
                "UPDATE labels SET parent_id = (SELECT id FROM labels WHERE name = 'Inner') "
                "WHERE name = 'Outer'"
            )
        connection.close()
        export(vault, target)
        paths = [label["path"] for label in manifest(target)["documents"][0]["labels"]]
        assert all(len(path) == MAX_PATH_LEVELS for path in paths)


def new_current_version(vault: Vault, document_id: str) -> str:
    """Give the document a second version, made current, holding another blob's bytes (as a later
    phase's new version would); returns its id."""
    other = vault.add("other-bytes.txt", data=b"the bytes of a later version\n")
    engine = create_vault_engine(vault.root / "vault.db")
    try:
        with write_transaction(engine) as connection:
            blob: str = connection.execute(
                text("SELECT blob_sha256 FROM document_versions WHERE document_id = :id"),
                {"id": other},
            ).scalar_one()
            version_id = ids.new_ulid()
            connection.execute(
                insert(document_versions).values(
                    id=version_id,
                    document_id=document_id,
                    blob_sha256=blob,
                    version_no=2,
                    origin="user",
                    created_at=NOW.replace(tzinfo=None),
                )
            )
            connection.execute(
                text("UPDATE documents SET current_version_id = :version WHERE id = :id"),
                {"version": version_id, "id": document_id},
            )
    finally:
        engine.dispose()
    return version_id


EMPTY_PROPERTIES = dict.fromkeys(NAMES)


class TestFileProperties:
    def test_the_columns_and_keys_come_from_the_one_list_of_names(self) -> None:
        assert tuple(f"file_{name}" for name in NAMES) == PROPERTY_COLUMNS
        assert set(PROPERTY_COLUMNS) <= set(CSV_COLUMNS)
        assert len(set(CSV_COLUMNS)) == len(CSV_COLUMNS)
        start = CSV_COLUMNS.index("labels") + 1
        assert CSV_COLUMNS[start : start + len(NAMES)] == PROPERTY_COLUMNS

    def test_stated_values_are_exact_and_absent_ones_null(self, vault: Vault, target: Path) -> None:
        stated = vault.add("stated.txt")
        plain = vault.add("plain.txt")
        give_file_properties(
            vault,
            stated,
            FileProperties(author="A. Author", created="2026-03-04T05:06:07Z", modified="2026"),
        )
        export(vault, target)
        assert manifest(target)["format_version"] == 4
        by_id = {d["id"]: d for d in manifest(target)["documents"]}
        assert by_id[stated]["file_properties"] == {
            "title": None, "author": "A. Author", "created": "2026-03-04T05:06:07Z",
            "modified": "2026",
        }  # fmt: skip
        assert list(by_id[stated]["file_properties"]) == list(NAMES)
        assert by_id[plain]["file_properties"] == EMPTY_PROPERTIES
        assert by_id[stated]["title"] == {"value": "stated", "source": FILENAME}
        rows = {row["document_id"]: row for row in csv_rows(target)}
        assert [rows[stated][c] for c in PROPERTY_COLUMNS] == [
            "", "A. Author", "2026-03-04T05:06:07Z", "2026",
        ]  # fmt: skip
        assert [rows[plain][c] for c in PROPERTY_COLUMNS] == ["", "", "", ""]

    def test_every_import_source_row_carries_the_document_s_properties(
        self, vault: Vault, target: Path
    ) -> None:
        data = b"one document, two imports\n"
        document = vault.add("first.txt", data=data)
        assert vault.add("second.txt", data=data) == document
        give_file_properties(vault, document, FileProperties(title="Stated", author="Writer"))
        export(vault, target)
        rows = csv_rows(target)
        assert len(rows) == 2
        for row in rows:
            assert [row[c] for c in PROPERTY_COLUMNS] == ["Stated", "Writer", "", ""]

    def test_the_values_of_another_version_are_left_out(self, vault: Vault, target: Path) -> None:
        document = vault.add("notes.txt")
        give_file_properties(
            vault, document, FileProperties(title="Old title", author="Old author")
        )
        current = new_current_version(vault, document)
        with sqlite3.connect(vault.root / "vault.db") as connection:
            # A hand edit: one field moved to the current version, the others left on the first.
            connection.execute(
                "UPDATE document_fields SET version_id = ? WHERE field = 'author'", (current,)
            )
        connection.close()
        export(vault, target)
        exported = next(d for d in manifest(target)["documents"] if d["id"] == document)
        assert exported["current_version_id"] == current
        assert exported["file_properties"] == {**EMPTY_PROPERTIES, "author": "Old author"}
        assert exported["title"] == {"value": "notes", "source": FILENAME}  # not the old title
        row = next(r for r in csv_rows(target) if r["document_id"] == document)
        assert [row[c] for c in PROPERTY_COLUMNS] == ["", "Old author", "", ""]

    def test_no_values_once_the_current_version_has_none(self, vault: Vault, target: Path) -> None:
        document = vault.add("notes.txt")
        give_file_properties(vault, document, FileProperties(author="Old author"))
        new_current_version(vault, document)
        export(vault, target)
        exported = next(d for d in manifest(target)["documents"] if d["id"] == document)
        assert exported["file_properties"] == EMPTY_PROPERTIES

    @pytest.mark.parametrize("value", HOSTILE)
    def test_a_value_a_spreadsheet_could_misread_is_text_in_the_csv(
        self, vault: Vault, target: Path, value: str
    ) -> None:
        document = vault.add("x.txt")
        give_file_properties(vault, document, FileProperties(title=value, author=value))
        export(vault, target)
        (exported,) = manifest(target)["documents"]
        assert exported["file_properties"] == {**EMPTY_PROPERTIES, "title": value, "author": value}
        (row,) = csv_rows(target)  # a separator, quote or line break stays inside its cell
        assert row["file_title"] == row["file_author"] == neutralise(value)
        assert not row["file_author"].startswith(export_module.FORMULA_STARTS)
        assert row["file_author"].removeprefix("'") == value
        assert list(row) == list(CSV_COLUMNS)

    def test_a_value_that_is_not_text_makes_the_document_damaged(
        self, vault: Vault, target: Path
    ) -> None:
        document = vault.add("x.txt")
        give_file_properties(vault, document, FileProperties(title="T", author="A"))
        with sqlite3.connect(vault.root / "vault.db") as connection:
            # Only a hand edit writes one; length() counts a blob's bytes, so the check lets it in.
            # (A number is stored as text, the column's affinity, and is text when read back.)
            connection.execute("UPDATE document_fields SET value = x'414243' WHERE field = 'title'")
        connection.close()
        result = export(vault, target)
        assert (result.exported, result.damaged) == (0, 1)
        (exported,) = manifest(target)["documents"]
        assert (exported["problem"], exported["files"]) == ("damaged", [])
        # The damaged row is left out; the rest are listed, and the title falls back to the name.
        assert exported["file_properties"] == {**EMPTY_PROPERTIES, "author": "A"}
        assert exported["title"]["source"] == FILENAME

    def test_a_database_from_before_file_properties_still_exports(
        self, vault: Vault, target: Path
    ) -> None:
        document = vault.add("x.txt")
        give_file_properties(vault, document, FileProperties(author="A"))
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("DROP TABLE document_fields")
        connection.close()
        assert export(vault, target).exported == 1
        assert manifest(target)["documents"][0]["file_properties"] == EMPTY_PROPERTIES
        (row,) = csv_rows(target)
        assert [row[c] for c in PROPERTY_COLUMNS] == ["", "", "", ""]


class TestTheCommandLine:
    @pytest.fixture
    def settings(self, vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "settings.toml"
        path.write_text(f"[vault]\npath = {json.dumps(str(vault.root))}\n")
        monkeypatch.setenv("AIVAULT_CONFIG", str(path))
        monkeypatch.delenv(cli.TARGET_ENV_VAR, raising=False)
        return path

    def private_words(self, vault: Vault, target: Path) -> list[str]:
        return [PRIVATE_NAME, str(target), str(vault.root), "Clinic", "intake"]

    def test_it_prints_counts_and_never_a_name(
        self, settings: Path, vault: Vault, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        document = vault.add("intake.txt", ["Clinic"])
        give_file_properties(
            vault, document, FileProperties(title="Clinic intake", author="intake author")
        )
        assert cli.main(["--to", str(target)]) == 0
        out, err = capsys.readouterr()
        assert "Documents exported: 1" in out
        assert err == ""
        for word in self.private_words(vault, target):
            assert word not in out + err

    def test_labels_not_complete_are_a_warning_that_names_none(
        self, settings: Path, vault: Vault, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vault.add("intake.txt", ["Clinic"])
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("INSERT INTO app_meta (key, value) VALUES (?, '1')", (PENDING_KEY,))
        connection.close()
        assert cli.main(["--to", str(target)]) == 0
        out, err = capsys.readouterr()
        assert "folder labels are not complete" in out
        for word in self.private_words(vault, target):
            assert word not in out + err

    def test_the_folder_can_come_from_the_environment_and_the_trash_be_added(
        self,
        settings: Path,
        vault: Vault,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vault.trash(vault.add("old.txt"))
        monkeypatch.setenv(cli.TARGET_ENV_VAR, str(target))
        assert cli.main(["--include-trash"]) == 0
        assert "Documents exported: 1" in capsys.readouterr().out

    def test_the_collection_layout_is_chosen_and_prints_counts_only(
        self, settings: Path, vault: Vault, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        document = vault.add("intake.txt", ["Clinic"])
        collect(vault, document, collection(vault, "Clinic intake"), collection(vault, "Other"))
        vault.add("loose.txt")
        assert cli.main(["--to", str(target), "--layout", "collection"]) == 0
        out, err = capsys.readouterr()
        assert "laid out by collection" in out
        assert "Documents exported: 2" in out
        assert "under Unfiled: 1" in out
        assert "more than one collection: 1" in out
        assert err == ""
        for word in self.private_words(vault, target):
            assert word not in out + err
        assert manifest(target)["layout"] == "collection"

    def test_the_folder_layout_is_the_default_and_can_be_named(
        self, settings: Path, vault: Vault, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vault.add("intake.txt", ["Clinic"])
        assert cli.main(["--to", str(target)]) == 0
        assert manifest(target)["layout"] == "folder"
        assert cli.main(["--to", str(target.parent / "named"), "--layout", "folder"]) == 0
        assert manifest(target.parent / "named")["layout"] == "folder"
        assert "laid out by original folder" in capsys.readouterr().out

    def test_without_a_folder_it_says_how_to_give_one(
        self, settings: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main([]) == 1
        assert "pass --to" in capsys.readouterr().err

    def test_problems_fail_the_run_without_a_name(
        self, settings: Path, vault: Vault, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vault.add("intake.txt", ["Clinic"], b"gone\n")
        vault.store.delete(sha(b"gone\n"))
        assert cli.main(["--to", str(target)]) == 1
        out, err = capsys.readouterr()
        assert "not in the vault: 1" in out
        assert "manifest.json says which" in err
        for word in self.private_words(vault, target):
            assert word not in out + err

    def test_a_refusal_is_fixed_text(
        self, settings: Path, vault: Vault, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = vault.root / PRIVATE_NAME
        assert cli.main(["--to", str(target)]) == 1
        err = capsys.readouterr().err
        assert "inside the vault folder" in err
        for word in self.private_words(vault, target):
            assert word not in err

    @pytest.mark.parametrize(
        "error", [FileNotFoundError(2, "No such file", PRIVATE_NAME), KeyError]
    )
    def test_an_error_this_package_does_not_own_shows_only_its_class(
        self, settings: Path, target: Path, capsys: pytest.CaptureFixture[str], error: Exception
    ) -> None:
        with mock.patch.object(cli, "run_export", side_effect=error):
            assert cli.main(["--to", str(target)]) == 1
        err = capsys.readouterr().err
        assert "stopped (" in err
        assert PRIVATE_NAME not in err

    def test_an_interruption_is_reported_without_a_traceback(
        self, settings: Path, target: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with mock.patch.object(cli, "run_export", side_effect=KeyboardInterrupt):
            assert cli.main(["--to", str(target)]) == cli.EXIT_INTERRUPTED
        assert "interrupted" in capsys.readouterr().err

    def test_settings_that_cannot_be_read_are_named_by_class_only(
        self,
        tmp_path: Path,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AIVAULT_CONFIG", str(tmp_path / PRIVATE_NAME / "config.toml"))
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
            ["--to", "D:\\Clients\\" + PRIVATE_NAME, PRIVATE_NAME],
            ["--" + PRIVATE_NAME],
            ["--to"],
            ["--t", PRIVATE_NAME],
            ["--include-trash=" + PRIVATE_NAME],
            [PRIVATE_NAME],
            ["--layout", PRIVATE_NAME],
            ["--layout"],
            ["--layout=Collection"],
            ["--layout", "collection", PRIVATE_NAME],
            ["--lay", "collection"],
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

    def test_the_report_names_every_count(self) -> None:
        result = ExportResult(
            exported=1, missing=2, damaged=3, unreadable=4, trash_left_out=5, renamed=6,
            placed_higher=7, leftovers=8, labels_complete=False, private=False,
            layout=COLLECTION_LAYOUT, extra_copies=9, unfiled=10,
        )  # fmt: skip
        text = "\n".join(cli.report(result))
        assert "laid out by collection" in text
        for figure in range(1, 11):
            assert f": {figure}" in text
        assert "Warning: other accounts" in text
        assert "folder labels are not complete" in text
        assert result.problems == 2 + 3 + 4


def collection(vault: Vault, name: str, parent: LabelNode | None = None) -> LabelNode:
    """A collection made as the API makes one (the name as the owner typed it)."""
    engine = create_vault_engine(vault.root / "vault.db")
    try:
        made = create_owner_label(engine, COLLECTION, name, None if parent is None else parent.id)
    finally:
        engine.dispose()
    assert isinstance(made, LabelNode)
    return made


def collect(vault: Vault, document_id: str, *labels: LabelNode) -> None:
    engine = create_vault_engine(vault.root / "vault.db")
    try:
        for label in labels:
            assert assign_owner_label(engine, document_id, label.id, NOW) is True
    finally:
        engine.dispose()


def by_collection(vault: Vault, target: Path, **kwargs: Any) -> ExportResult:
    return export(vault, target, layout=COLLECTION_LAYOUT, **kwargs)


def paths_of(target: Path) -> dict[str, list[str]]:
    """Every path each document was written to, by its id."""
    return {d["id"]: [f["path"] for f in d["files"]] for d in manifest(target)["documents"]}


class TestTheCollectionLayout:
    def test_a_document_in_several_collections_is_written_once_in_each(
        self, vault: Vault, target: Path
    ) -> None:
        data = b"one document, two collections\n"
        document = vault.add("plan.txt", ["Imported", "From"], data)
        work, school = collection(vault, "Work"), collection(vault, "School")
        collect(vault, document, work, school)
        result = by_collection(vault, target)
        assert (result.exported, result.extra_copies, result.unfiled) == (1, 1, 0)
        assert result.layout == COLLECTION_LAYOUT
        (entry,) = manifest(target)["documents"]
        assert manifest(target)["layout"] == "collection"
        # The library's order: by path as Windows compares names, so School before Work.
        assert entry["files"] == [
            {"path": "files/Collections/School/plan.txt", "collection_id": school.id},
            {"path": "files/Collections/Work/plan.txt", "collection_id": work.id},
        ]
        assert entry["file"] == entry["files"][0]["path"]
        for path in paths_of(target)[document]:
            assert (target / path).read_bytes() == data
        assert not (target / "files" / "Imported").exists()
        (row,) = csv_rows(target)
        assert json.loads(row["files"]) == entry["files"]

    def test_a_document_in_no_collection_keeps_its_folders_under_unfiled(
        self, vault: Vault, target: Path
    ) -> None:
        nested = vault.add("syllabus.txt", ["School", "CSE485"])
        upload = vault.add("upload.txt")
        result = by_collection(vault, target)
        assert (result.exported, result.unfiled, result.extra_copies) == (2, 2, 0)
        assert paths_of(target) == {
            nested: ["files/Unfiled/School/CSE485/syllabus.txt"],
            upload: ["files/Unfiled/upload.txt"],
        }
        entry = manifest(target)["documents"][0]
        assert entry["files"][0]["collection_id"] is None
        assert sorted(p.name for p in (target / "files").iterdir()) == ["Collections", "Unfiled"]

    def test_an_empty_vault_has_both_top_folders_and_nothing_else(
        self, vault: Vault, target: Path
    ) -> None:
        assert by_collection(vault, target).exported == 0
        assert sorted(p.name for p in (target / "files").rglob("*")) == ["Collections", "Unfiled"]

    def test_a_nested_collection_is_a_nested_folder(self, vault: Vault, target: Path) -> None:
        school = collection(vault, "School")
        course = collection(vault, "CSE485", school)
        week = collection(vault, "Week 1", course)
        both = vault.add("both.txt")
        deep = vault.add("deep.txt")
        collect(vault, both, school, course)
        collect(vault, deep, week)
        result = by_collection(vault, target)
        assert result.extra_copies == 1
        assert paths_of(target) == {
            both: ["files/Collections/School/both.txt", "files/Collections/School/CSE485/both.txt"],
            deep: ["files/Collections/School/CSE485/Week 1/deep.txt"],
        }

    def test_a_collection_named_like_a_top_folder_stays_inside_collections(
        self, vault: Vault, target: Path
    ) -> None:
        unfiled_collection = collection(vault, "unfiled")
        named = collection(vault, "Collections")
        inside = vault.add("inside.txt")
        loose = vault.add("loose.txt")
        collect(vault, inside, unfiled_collection, named)
        by_collection(vault, target)
        assert paths_of(target) == {
            inside: [
                "files/Collections/Collections/inside.txt",
                "files/Collections/unfiled/inside.txt",
            ],
            loose: ["files/Unfiled/loose.txt"],
        }
        assert sorted(p.name for p in (target / "files").iterdir()) == ["Collections", "Unfiled"]

    def test_collection_names_are_made_safe_and_never_merged(
        self, vault: Vault, target: Path
    ) -> None:
        device, colon, question = (collection(vault, n) for n in ("CON", "a:b", "a?b"))
        long = collection(vault, "L" * 200)
        document = vault.add("nul.txt")
        collect(vault, document, device, colon, question, long)
        result = by_collection(vault, target)
        assert result.extra_copies == 3
        paths = paths_of(target)[document]
        assert paths[:3] == [
            "files/Collections/a_b/_nul.txt",
            "files/Collections/a_b (2)/_nul.txt",
            "files/Collections/_CON/_nul.txt",
        ]
        folder = paths[3].split("/")[2]
        assert folder == "L" * units(folder)
        assert units(folder) <= export_module.COMPONENT_UNITS
        ids = [f["collection_id"] for f in manifest(target)["documents"][0]["files"]]
        assert set(ids) == {device.id, colon.id, question.id, long.id}

    def test_names_that_differ_only_in_case_collide_in_a_collection(
        self, vault: Vault, target: Path
    ) -> None:
        reports = collection(vault, "Reports")
        inner = collection(vault, "q1", reports)
        first = vault.add("Notes.txt", ["one"])
        second = vault.add("NOTES.TXT", ["two"])
        file_named_like_folder = vault.add("Q1")
        in_inner = vault.add("x.txt")
        collect(vault, first, reports)
        collect(vault, second, reports)
        collect(vault, file_named_like_folder, reports)
        collect(vault, in_inner, inner)
        result = by_collection(vault, target)
        assert result.renamed == 1  # a document's numbered name; the folder's is not counted
        assert paths_of(target) == {
            first: ["files/Collections/Reports/Notes.txt"],
            second: ["files/Collections/Reports/NOTES (2).TXT"],
            file_named_like_folder: ["files/Collections/Reports/Q1"],
            in_inner: ["files/Collections/Reports/q1 (2)/x.txt"],
        }

    def test_the_trash_is_left_out_unless_asked_for(self, vault: Vault, target: Path) -> None:
        work = collection(vault, "Work")
        kept, trashed = vault.add("kept.txt"), vault.add("trashed.txt")
        collect(vault, kept, work)
        collect(vault, trashed, work)
        vault.trash(trashed)
        result = by_collection(vault, target)
        assert (result.exported, result.trash_left_out) == (1, 1)
        assert paths_of(target) == {kept: ["files/Collections/Work/kept.txt"]}
        other = target.parent / "with-trash"
        result = by_collection(vault, other, include_trash=True)
        assert (result.exported, result.trash_left_out) == (2, 0)
        assert paths_of(other)[trashed] == ["files/Collections/Work/trashed.txt"]

    def test_only_accepted_collections_place_a_document(self, vault: Vault, target: Path) -> None:
        rejected, tag = collection(vault, "Rejected"), None
        engine = create_vault_engine(vault.root / "vault.db")
        try:
            tag = create_owner_label(engine, TAG, "A tag", None)
        finally:
            engine.dispose()
        assert isinstance(tag, LabelNode)
        document = vault.add("x.txt", ["Folder"])
        collect(vault, document, rejected, tag)
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute(
                "UPDATE document_labels SET status = 'rejected' WHERE label_id = ?", (rejected.id,)
            )
        connection.close()
        result = by_collection(vault, target)
        assert result.unfiled == 1
        assert paths_of(target)[document] == ["files/Unfiled/Folder/x.txt"]
        # The manifest's labels still list both, as the library holds them.
        kinds = {label["kind"] for label in manifest(target)["documents"][0]["labels"]}
        assert kinds == {"folder", COLLECTION, TAG}

    def test_a_damaged_original_leaves_none_of_its_copies(self, vault: Vault, target: Path) -> None:
        work, school = collection(vault, "Work"), collection(vault, "School")
        damaged = vault.add("x.txt", data=b"first\n")
        after = vault.add("x.txt", data=b"second\n")
        collect(vault, damaged, work, school)
        collect(vault, after, work)
        blob = vault.store.find(sha(b"first\n"))
        assert blob is not None
        blob.chmod(0o644)
        blob.write_bytes(b"FIRST\n")
        result = by_collection(vault, target)
        assert (result.exported, result.damaged, result.extra_copies) == (1, 1, 0)
        documents = {d["id"]: d for d in manifest(target)["documents"]}
        assert (documents[damaged]["file"], documents[damaged]["files"]) == (None, [])
        assert paths_of(target)[after] == ["files/Collections/Work/x.txt"]  # the freed name
        assert sorted(str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()) == [
            str(Path("files/Collections/Work/x.txt")), "manifest.csv", "manifest.json",
        ]  # fmt: skip

    def test_an_unreadable_original_leaves_none_of_its_copies(
        self, vault: Vault, target: Path
    ) -> None:
        document = vault.add("held.txt")
        collect(vault, document, collection(vault, "A"), collection(vault, "B"))
        real_open = Path.open
        calls = []

        def second_fails(path: Path, *args: Any, **kwargs: Any) -> Any:
            if path.parent.parent.name == "blobs" or "blobs" in path.parts:
                calls.append(path)
                if len(calls) == 2:
                    raise PermissionError("held")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", second_fails):
            result = by_collection(vault, target)
        assert (result.exported, result.unreadable) == (0, 1)
        assert not [p for p in target.rglob("*") if p.is_file() and p.parent.name != target.name]

    def test_every_path_fits_in_max_path(self, vault: Vault, target: Path) -> None:
        parent = None
        for level in range(12):
            parent = collection(vault, f"level {level} " + "y" * 60, parent)
        assert parent is not None
        for n in range(3):
            document = vault.add("z" * 300 + f"{n}.txt")
            collect(vault, document, parent)
        result = by_collection(vault, target)
        assert (result.exported, result.placed_higher) == (3, 3)
        for path in target.rglob("*"):
            limit = MAX_FOLDER_PATH if path.is_dir() else MAX_FILE_PATH
            assert units(str(path)) <= limit
        for paths in paths_of(target).values():
            assert paths[0].startswith("files/Collections/level 0 ")  # never above Collections

    def test_a_target_too_long_for_the_top_folders_is_refused(
        self, vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(export_module, "COLLECTIONS_FOLDER", "C" * 40)
        target = tmp_path / ("t" * max(1, 190 - units(str(tmp_path))))
        assert export(vault, target).exported == 0  # the folder layout still fits
        with pytest.raises(ExportError, match="too long"):
            by_collection(vault, tmp_path / ("u" * max(1, 190 - units(str(tmp_path)))))

    def test_the_layout_refuses_top_folders_without_room(self, tmp_path: Path) -> None:
        with pytest.raises(ExportError, match="too long"):
            export_module._Layout(tmp_path / "files", 200, ("C" * 40,))

    def test_a_layout_this_program_does_not_write_is_refused(
        self, vault: Vault, target: Path
    ) -> None:
        with pytest.raises(ExportError, match="folder or collection") as raised:
            export(vault, target, layout=PRIVATE_NAME)
        assert PRIVATE_NAME not in str(raised.value)
        assert not target.parent.exists()

    def test_the_same_vault_always_gives_the_same_paths(self, vault: Vault, target: Path) -> None:
        work = collection(vault, "Work")
        for _ in range(3):
            collect(vault, vault.add("same.txt", ["Same"]), work)
        vault.add("same.txt", ["Same"])
        by_collection(vault, target)
        by_collection(vault, target.parent / "again")
        assert paths_of(target) == paths_of(target.parent / "again")

    def test_the_folder_layout_lists_its_one_file_too(self, vault: Vault, target: Path) -> None:
        document = vault.add("x.txt", ["Kept"])
        collect(vault, document, collection(vault, "Ignored here"))
        result = export(vault, target)
        assert (result.layout, result.extra_copies, result.unfiled) == ("folder", 0, 0)
        assert manifest(target)["layout"] == "folder"
        (entry,) = manifest(target)["documents"]
        assert entry["files"] == [{"path": "files/Kept/x.txt", "collection_id": None}]
        (row,) = csv_rows(target)
        assert json.loads(row["files"]) == entry["files"]


def test_the_launcher_offers_exactly_the_layouts_the_backend_writes() -> None:
    """``vault.ps1 export -Layout`` checks its value against its own list, so the list must be
    ``LAYOUTS``: a layout missing there could not be chosen, one extra would fail in the backend."""
    launcher = Path(__file__).resolve().parents[3] / "vault.ps1"
    found = re.search(
        r"^\$script:ExportLayouts = @\(([^)]*)\)\r?$", launcher.read_text("utf-8"), re.M
    )
    assert found is not None
    assert tuple(re.findall(r"'([a-z]+)'", found.group(1))) == LAYOUTS


# A value of the wrong kind, as a hand edit of vault.db can leave one: one statement per column the
# export reads, each about the first document (:d, its version :v, its collection :c and the
# collection above it :p). :marker is synthetic text stored as a BLOB (or a number where text
# belongs), which must never reach the manifest, a file name or the console.
MARKER = "Bytes-Marker-Not-Shown"
WRONG_KIND = {
    "label name": "UPDATE labels SET name = :marker WHERE id = :c",
    "name of the label above": "UPDATE labels SET name = :marker WHERE id = :p",
    "label kind": "UPDATE labels SET kind = :marker WHERE id = :c",
    "label parent": "UPDATE labels SET parent_id = :marker WHERE id = :c",
    "assignment source": "UPDATE document_labels SET source = :marker WHERE document_id = :d",
    "assignment status": "UPDATE document_labels SET status = :marker WHERE document_id = :d",
    "assignment label": "UPDATE document_labels SET label_id = :marker WHERE document_id = :d",
    "title (file name)": "UPDATE import_sources SET original_filename = :marker "
    "WHERE document_id = :d",
    "original path": "UPDATE import_sources SET original_path = :marker WHERE document_id = :d",
    "folders": "UPDATE import_sources SET folder_segments = :marker WHERE document_id = :d",
    "import time": "UPDATE import_sources SET imported_at = :marker WHERE document_id = :d",
    "file time as a number": "UPDATE import_sources SET original_mtime = 5 WHERE document_id = :d",
    "import method": "UPDATE import_sources SET method = :marker WHERE document_id = :d",
    "import batch": "UPDATE import_sources SET import_batch_id = :marker WHERE document_id = :d",
    "import id": "UPDATE import_sources SET id = :marker WHERE document_id = :d",
    "document id": "UPDATE documents SET id = :marker WHERE id = :d",
    "version id": "UPDATE document_versions SET id = :marker WHERE id = :v",
    "document state": "UPDATE documents SET state = :marker WHERE id = :d",
    "document flag": "UPDATE documents SET local_only = :marker WHERE id = :d",
    "document time": "UPDATE documents SET created_at = :marker WHERE id = :d",
    "current version": "UPDATE documents SET current_version_id = :marker WHERE id = :d",
    "version origin": "UPDATE document_versions SET origin = :marker WHERE id = :v",
    "version number": "UPDATE document_versions SET version_no = 'one' WHERE id = :v",
    "version time": "UPDATE document_versions SET created_at = :marker WHERE id = :v",
    "media type": "UPDATE blobs SET mime = :marker WHERE sha256 = "
    "(SELECT blob_sha256 FROM document_versions WHERE id = :v)",
    "file property": "UPDATE document_fields SET value = :marker WHERE document_id = :d",
    "file property name": "UPDATE document_fields SET field = :marker "
    "WHERE document_id = :d AND field = 'title'",
}


class TestValuesOfTheWrongKind:
    """A value the export reads that is not of its column's kind (a BLOB where text belongs, as a
    hand edit of vault.db can store) makes the document it describes damaged in either layout: it
    is listed with ``null`` there, counted and not written, and the value is never shown."""

    def damage(self, vault: Vault, statement: str) -> str:
        first = vault.add("first.txt", ["Kept"])
        give_file_properties(vault, first, FileProperties(title="T", author="A"))
        parent = collection(vault, "Above")
        collect(vault, first, collection(vault, "Inside", parent))
        second = vault.add("second.txt", ["Kept"])
        collect(vault, second, collection(vault, "Other"))
        with sqlite3.connect(vault.root / "vault.db") as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("PRAGMA ignore_check_constraints = ON")
            version = connection.execute(
                "SELECT current_version_id FROM documents WHERE id = ?", (first,)
            ).fetchone()[0]
            inside = connection.execute(
                "SELECT label_id FROM document_labels l JOIN labels ON labels.id = l.label_id "
                "WHERE document_id = ? AND kind = 'collection'",
                (first,),
            ).fetchone()[0]
            connection.execute(
                "DELETE FROM document_labels WHERE document_id = ? AND label_id != ?",
                (first, inside),
            )
            values = {
                "d": first,
                "v": version,
                "c": inside,
                "p": parent.id,
                "marker": MARKER.encode(),
            }
            connection.execute(statement, {k: v for k, v in values.items() if f":{k}" in statement})
        connection.close()
        return second

    @pytest.mark.parametrize("layout", LAYOUTS)
    @pytest.mark.parametrize("statement", WRONG_KIND.values(), ids=WRONG_KIND.keys())
    def test_the_document_is_damaged_and_the_rest_are_written(
        self, vault: Vault, target: Path, layout: str, statement: str
    ) -> None:
        second = self.damage(vault, statement)
        result = export(vault, target, layout=layout)
        assert (result.exported, result.damaged, result.problems) == (1, 1, 1)
        documents = manifest(target)["documents"]
        damaged = [d for d in documents if d["problem"] is not None]
        assert [(d["problem"], d["files"], d["file"]) for d in damaged] == [("damaged", [], None)]
        assert [d["id"] for d in documents if d["problem"] is None] == [second]
        written = [p.relative_to(target).as_posix() for p in (target / "files").rglob("*")]
        assert sum(p.endswith(".txt") for p in written) == 1
        assert all("second" in p or not p.endswith(".txt") for p in written)
        for name in ("manifest.json", "manifest.csv"):
            assert MARKER not in (target / name).read_bytes().decode("utf-8-sig")
        assert not any(MARKER in p for p in written)
        assert len(csv_rows(target)) == 2

    def test_the_value_is_null_in_the_manifest(self, vault: Vault, target: Path) -> None:
        self.damage(vault, WRONG_KIND["label name"])
        export(vault, target, layout=COLLECTION_LAYOUT)
        (damaged,) = [d for d in manifest(target)["documents"] if d["problem"]]
        (label,) = damaged["labels"]
        assert (label["name"], label["path"]) == (None, ["Above", None])

    def test_text_that_is_not_a_time_is_still_kept(self, vault: Vault, target: Path) -> None:
        # Text of the right kind with the wrong content is shown as it is, as before.
        self.damage(
            vault, "UPDATE import_sources SET original_mtime = 'soon' WHERE document_id = :d"
        )
        assert export(vault, target).damaged == 0

    def test_every_column_read_is_covered(self) -> None:
        columns = {
            re.search(r"SET (\w+) =", statement).group(1)  # type: ignore[union-attr]
            for statement in WRONG_KIND.values()
        }
        read = {
            "name", "kind", "parent_id", "source", "status", "label_id", "original_filename",
            "original_path", "folder_segments", "imported_at", "original_mtime", "method",
            "import_batch_id", "id", "state", "local_only", "created_at", "current_version_id",
            "origin", "version_no", "mime", "value", "field",
        }  # fmt: skip
        # The rest (hashes, sizes, extensions, state_before_trash, trashed_at, document keys) are
        # covered by TestHandEditedRecords, the trash tests and _records itself.
        assert columns == read

    def test_the_command_line_counts_it_and_names_nothing(
        self,
        vault: Vault,
        target: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        settings = tmp_path / "settings.toml"
        settings.write_text(f"[vault]\npath = {json.dumps(str(vault.root))}\n")
        monkeypatch.setenv("AIVAULT_CONFIG", str(settings))
        monkeypatch.delenv(cli.TARGET_ENV_VAR, raising=False)
        self.damage(vault, WRONG_KIND["label name"])
        for layout in LAYOUTS:
            out_folder = target / layout
            assert cli.main(["--to", str(out_folder), "--layout", layout]) == cli.EXIT_PROBLEMS
            out, err = capsys.readouterr()
            assert "Documents exported: 1" in out
            assert "Documents whose original or record is damaged, not written: 1" in out
            assert "stopped" not in err
            assert MARKER not in out + err
            assert PRIVATE_NAME not in out + err
