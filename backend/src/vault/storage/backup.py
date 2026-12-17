"""Back up a vault into another folder (``docs/architecture.md``, section 17).

A backup target holds one shared blob store and one dated folder per snapshot::

    <target>/
      backup.lock                      held while a backup or a restore runs; never deleted
      blobs/sha256/aa/bb/<hash>.<ext>  every original file, copied once, read-only
      snapshots/2026-10-17T143005Z/
        vault.db                       consistent copy of the database, read-only
        config.toml                    the settings file, if there is one, read-only
        local-token                    the vault's API token (ADR 0016), owner-only, read-only

The database is copied with SQLite's ``VACUUM INTO``, which reads one consistent snapshot even
while the app writes, into ``vault.db.partial``; the copy is checked (``PRAGMA quick_check``) and
lists the blobs it refers to. Each of those blobs not yet in the target is copied with the blob
store's own ``put``: to a temporary name in the target, hashed as it is written, flushed, and
published under its final name only if the hash and the exact size are the ones its record gives,
then marked read-only. Only then is the snapshot renamed to ``vault.db``, so a snapshot folder with
a ``vault.db`` is complete and every blob it names is in the target (except the ones the result
counts as problems). The local token is copied as ADR 0016 says ("backed up with the vault"), so a
restored vault keeps the token the browser holds; a vault without one (the server has not started
yet) is backed up without it and the result says so. ``index.db``, ``derived/``, ``logs/`` and
``backups/`` are never copied: the app rebuilds them.

Nothing is ever overwritten: a snapshot folder is created only if its name is free, a published
file never replaces an entry, and a blob already in the target is kept (its size is compared with
the database's record; the full re-hash belongs to the integrity check and the restore). A run that
fails removes what it wrote into its own snapshot folder. A run that was killed leaves at most a
temporary file, which the next run removes, a blob that is not yet read-only, which the next run
seals, and a snapshot folder without ``vault.db``, which the next run counts and leaves for the
owner. Two runs on one target take turns through an operating-system lock on ``backup.lock``, which
is released when a process ends however it ends. A restore from the target holds the same lock from
choosing its snapshot until it has read the last of it (:mod:`vault.storage.restore`), so retention
never removes a snapshot a restore is reading: whichever comes second is refused, not made to wait.

Retention (section 17: "the last 14 daily and 12 monthly database snapshots"). After a run that
published its snapshot and copied every blob it lists (no problem counted), the complete snapshots
are thinned out under the same lock: the newest snapshot of each of the 14 most recent UTC days that
have one and the newest of each of the 12 most recent UTC months that have one are kept, and so is
the snapshot just written; every other complete snapshot is removed. A run that failed, or that
counted a problem, removes nothing. Only a real folder whose name is exactly a time this module
writes (:func:`snapshot_time`: ``STAMP_FORMAT``, a real date and time) and that holds a ``vault.db``
is ever removed, and only if it holds nothing but the files a snapshot publishes, each a real file
with no other name; anything else in ``snapshots/`` (another name, a link or junction, an incomplete
snapshot) is left alone and counted. A snapshot is removed by first renaming its folder to
``<time>.removing``, which is one atomic step that either happens or not and which no restore, seal
or count takes for a snapshot, and only then deleting its files and the folder: a run killed or
failing in between leaves a ``.removing`` folder, never a half-deleted snapshot under a snapshot's
name, and the next run finishes it. A ``.removing`` folder is finished only if the part before
``.removing`` is itself a name this module writes (:func:`removal_time`); any other name ending in
``.removing`` is the owner's, counted with the other entries that are not snapshots and left alone.
Every step that acts on an entry of ``snapshots/`` by its name (the seal, the count of incomplete
snapshots, retention, finishing removals, the restore's choice) asks these two functions, so no step
accepts a name another refuses. Blobs are never removed: they are shared by every snapshot, and
deciding that no kept snapshot needs one would mean reading each kept database.

A symbolic link, a Windows junction or any other reparse point in the target path, or where a
folder of the backup belongs, is refused, as the blob store refuses one in the vault. Like the
store's, the check is made just before each level is used: it guards against a damaged or
mistyped target, not against another process racing it. A target inside the vault folder, one
that holds the vault folder, and one inside a Git working tree are refused too. Messages are fixed
text: no file name, hash or path appears in them.
"""

from __future__ import annotations

import errno
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import BinaryIO, Final, cast

from vault.core import security
from vault.storage import acl
from vault.storage.blobs import (
    EXTENSION,
    IS_WINDOWS,
    READ_ONLY,
    SHA256,
    WRITABLE,
    BlobIntegrityError,
    BlobMismatchError,
    BlobStore,
    BlobTooLargeError,
    _is_link,
    _is_real_dir,
    _is_real_file,
    _lstat,
    publish_new,
)
from vault.storage.layout import VaultPaths, git_root_containing

LOCK_FILE: Final = "backup.lock"
BLOBS: Final = "blobs"
SNAPSHOTS: Final = "snapshots"
DATABASE: Final = "vault.db"
CONFIG: Final = "config.toml"
TOKEN: Final = "local-token"  # noqa: S105 - the file name (VaultPaths.token_file), not a secret
TOKEN_MAX_BYTES: Final = 1024  # a token is 32 to 128 characters (vault.core.security.TOKEN)
OWNER_ONLY: Final = stat.S_IRUSR  # the copied token: read-only, and for its owner alone
OWNER_ONLY_WRITABLE: Final = stat.S_IRUSR | stat.S_IWUSR  # a file while it is written
PARTIAL: Final = ".partial"
STAMP_FORMAT: Final = "%Y-%m-%dT%H%M%SZ"  # no colon: Windows does not allow one in a name
STAMP: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{6}Z")  # always ``fullmatch``
SQLITE_TIMEOUT_SECONDS: Final = 30.0
KEEP_DAILY: Final = 14  # section 17: the newest snapshot of each of the last 14 days with one
KEEP_MONTHLY: Final = 12  # and of each of the last 12 months with one
REMOVING: Final = ".removing"  # a snapshot folder being removed: never a snapshot again


def _sealed(mode: int) -> int:
    """The permission bits a file given ``mode`` reports: Windows keeps only a read-only
    attribute, which ``stat`` shows as ``0o444`` whichever read-only mode was set."""
    return READ_ONLY if IS_WINDOWS else mode


# Every file a snapshot publishes, and the exact mode it ends with.
SNAPSHOT_FILES: Final = {DATABASE: READ_ONLY, CONFIG: READ_ONLY, TOKEN: OWNER_ONLY}
# The only names retention deletes inside a snapshot folder: its files and their temporary names.
REMOVABLE_FILES: Final = frozenset({*SNAPSHOT_FILES, *(name + PARTIAL for name in SNAPSHOT_FILES)})


class BackupError(Exception):
    """The backup cannot go on. The message is fixed text and names no file or folder."""


@dataclass(frozen=True)
class BackupResult:
    snapshot: str  # the snapshot folder's name, which this module built from the time
    copied: int  # blobs copied in this run
    present: int  # blobs that were already in the target
    missing: int  # blobs the snapshot lists that the vault's store does not hold
    damaged: int  # blobs whose bytes or record do not match their hash, not copied
    unreadable: int  # blobs that could not be read (another program may hold them), not copied
    mismatched: int  # blobs already in the target whose size differs from the record, kept
    incomplete: int  # earlier snapshot folders without a vault.db
    cleaned: int  # leftovers of an interrupted run removed, or blobs and snapshot files re-sealed
    private: bool | None  # Windows: is the target, all of it, owner-only? None elsewhere
    token_missing: bool  # the vault had no local-token yet, so the snapshot has none
    removed: int  # older snapshots removed by retention in this run
    not_removed: int  # snapshots retention would remove but could not (left whole or .removing)
    foreign: int  # entries in snapshots/ that are not a snapshot this module writes, left alone
    pruned: bool  # did retention run (False when the run counted a problem)

    @property
    def problems(self) -> int:
        return self.missing + self.damaged + self.unreadable + self.mismatched


class _SourceReadError(Exception):
    """Reading a blob from the vault failed (as opposed to writing it into the target)."""


class _SourceReader:
    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream

    def read(self, size: int = -1) -> bytes:
        try:
            return self._stream.read(size)
        except OSError as error:
            raise _SourceReadError from error


def _within(path: Path, folder: Path) -> bool:
    return Path(os.path.normcase(path)).is_relative_to(Path(os.path.normcase(folder)))


def check_place(
    path: Path, *, noun: str, apart: Sequence[tuple[Path, str]] = (), git: bool = True
) -> Path:
    """The path as an absolute path, or ``BackupError``. Creates nothing. Shared by the backup's
    target and the restore's source and target; ``noun`` names the path in the messages, which
    stay fixed text (it is always a phrase this package wrote).

    Every level of the path that exists, from the drive down, must be a real folder: a link or a
    junction could send the copy somewhere else than the folder the owner named. A path inside one
    of the ``apart`` folders or holding it (by the path given or the one it resolves to, as the
    vault folder may be a link the owner set up) is refused, and with ``git`` one inside a Git
    working tree too.
    """
    if not path.is_absolute():
        msg = f"the {noun} must be an absolute path"
        raise BackupError(msg)
    path = Path(os.path.abspath(path))
    for level in (*reversed(path.parents), path):
        status = _lstat(level)
        if status is None:
            break  # this level and the ones below it are created later
        if _is_link(status):
            msg = f"the {noun} path goes through a link or a junction; name the real folder"
            raise BackupError(msg)
        if not stat.S_ISDIR(status.st_mode):
            msg = f"the {noun} path goes through something that is not a folder"
            raise BackupError(msg)
    # Both spellings of each: the path as given, and the one the system gives back for it (a
    # short 8.3 name or a subst drive can name the same folder another way).
    spellings = {path, path.resolve()}
    for folder, label in apart:
        roots = {Path(os.path.abspath(folder)), folder.resolve()}
        for spelling in spellings:
            for root in roots:
                if _within(spelling, root):
                    msg = f"the {noun} is inside the {label}; choose a folder outside it"
                    raise BackupError(msg)
                if _within(root, spelling):
                    # The copy's files would sit among the other folder's own files.
                    msg = f"the {label} is inside the {noun}; choose a folder beside it"
                    raise BackupError(msg)
    # Every spelling, as for the vault: a subst drive mapped into a working tree names a folder
    # inside the repository by a path that is outside it.
    if git and any(git_root_containing(spelling) is not None for spelling in spellings):
        msg = f"the {noun} is inside a Git repository; choose a folder outside every one"
        raise BackupError(msg)
    return path


def check_target(target: Path, vault_root: Path) -> Path:
    """The backup target as an absolute path, or ``BackupError`` (:func:`check_place`): no link
    or junction on the way, not inside the vault or holding it, not inside a Git working tree."""
    return check_place(target, noun="backup target", apart=[(vault_root, "vault folder")])


def _ensure_folder(folder: Path, *, parents: bool = False) -> bool:
    """Make the folder if it is missing (True if it was made); refuse anything but a real one."""
    created = False
    if _lstat(folder) is None:
        folder.mkdir(parents=parents, exist_ok=True)
        created = True
    if not _is_real_dir(_lstat(folder)):
        msg = "something that is not a folder (or a link) is where a folder of the backup belongs"
        raise BackupError(msg)
    return created


def _lock(fd: int, *, take: bool) -> None:
    """Take an exclusive lock on the open file without waiting (OSError if another process or
    handle holds it), or give it back. The end of a process gives it back too. Windows frees the
    lock of a closed handle only after a while, so it is given back before the file is closed."""
    if sys.platform == "win32":  # pragma: no cover - Windows only
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)  # the lock covers the first byte, from the position
        msvcrt.locking(fd, msvcrt.LK_NBLCK if take else msvcrt.LK_UNLCK, 1)
    else:  # pragma: no cover - not Windows
        import fcntl

        fcntl.flock(fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if take else fcntl.LOCK_UN)


BACKUP_BUSY: Final = (
    "another backup to this target, or a restore from it, is still running; wait for it and "
    "try again"
)


def _open_lock(path: Path, *, existed: bool) -> int:
    """The lock file opened for the lock, made if it is missing. A backup folder the owner can
    only read (a read-only share or medium, from which a restore is still fair) is opened
    read-only, which is enough for the lock on both systems; such a folder without a lock file
    cannot hold one and is refused, since no lock would mean no turn-taking."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
    except OSError as error:
        # A folder that cannot be written: refused access (EACCES, EPERM: a share, Windows) or a
        # read-only file system (EROFS, which is not a PermissionError).
        if not isinstance(error, PermissionError) and error.errno != errno.EROFS:
            raise
        if not existed:
            msg = (
                "the backup folder's lock file could not be made (a folder that cannot be "
                "written to); copy the backup folder somewhere writable and try again"
            )
            raise BackupError(msg) from None
    return os.open(path, os.O_RDONLY | nofollow)


@contextmanager
def target_lock(target: Path, *, busy: str = BACKUP_BUSY) -> Iterator[None]:
    """Hold the backup target's lock (``backup.lock``) for the block, or ``BackupError`` with the
    fixed text ``busy`` at once if another process (or another handle in this one) holds it: a
    backup and a restore take turns by refusing, never by waiting. The backup holds it for its
    whole run, the restore from listing the snapshots until past its last read of one."""
    path = target / LOCK_FILE
    status = _lstat(path)
    if status is not None and not _is_real_file(status):
        msg = "something that is not a file (or a link) is where the backup's lock file belongs"
        raise BackupError(msg)
    fd = _open_lock(path, existed=status is not None)
    try:
        try:
            _lock(fd, take=True)
        except OSError:
            raise BackupError(busy) from None
        try:
            yield
        finally:
            _lock(fd, take=False)
    finally:
        os.close(fd)


def _fsync(path: Path) -> None:
    with path.open("r+b") as handle:
        os.fsync(handle.fileno())


def _snapshot(db: Path, out: Path) -> list[tuple[object, object, object]]:
    """Copy the database into ``out`` and return the ``blobs`` rows of the copy."""
    if not _is_real_file(_lstat(db)):
        msg = "the vault folder has no database yet; start the app once before backing it up"
        raise BackupError(msg)
    try:
        # mode=rw: never create an empty database where the vault's should be.
        source = sqlite3.connect(f"{db.as_uri()}?mode=rw", uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
        try:
            source.execute("VACUUM INTO ?", (str(out),))
        finally:
            source.close()
        _fsync(out)
        rows = checked_blob_rows(out, full=False)
    except sqlite3.Error:
        msg = "SQLite could not take or read the database snapshot; nothing was published"
        raise BackupError(msg) from None
    if rows is None:
        msg = "the database snapshot did not pass SQLite's check; nothing was published"
        raise BackupError(msg)
    return rows


def checked_blob_rows(db: Path, *, full: bool) -> list[tuple[object, object, object]] | None:
    """The ``blobs`` rows of a database copy, or None if SQLite's check finds it damaged:
    ``integrity_check`` with ``full``, else the faster ``quick_check``. ``sqlite3.Error`` is the
    caller's to turn into a message."""
    # A plain path, not a URI: SQLite refuses a URI that names a network share
    # (file://nas/backups/...), and a backup folder on one is a fair choice. A snapshot is in
    # rollback-journal mode, so reading it creates no side file.
    copy = sqlite3.connect(str(db))
    try:
        pragma = "PRAGMA integrity_check" if full else "PRAGMA quick_check"
        if copy.execute(pragma).fetchall() != [("ok",)]:
            return None
        rows = copy.execute("SELECT sha256, ext, size FROM blobs ORDER BY sha256").fetchall()
    finally:
        copy.close()
    return [(row[0], row[1], row[2]) for row in rows]


def _write_new(data: bytes, final: Path, created: list[Path], *, mode: int = READ_ONLY) -> None:
    """Write bytes to a temporary name, flush them and publish them under ``final`` only if that
    name is free, then give the file ``mode``. The temporary file is created owner-only, so a
    secret is never readable by others while it is being written."""
    temp = final.with_name(final.name + PARTIAL)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(temp, flags, OWNER_ONLY_WRITABLE), "wb") as out:
        created.append(temp)
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    _publish(temp, final, created, mode=mode)


def _publish(temp: Path, final: Path, created: list[Path], *, mode: int = READ_ONLY) -> None:
    if not publish_new(temp, final):
        msg = "a file is already where the snapshot's file belongs; nothing was replaced"
        raise BackupError(msg)
    created.append(final)
    temp.unlink(missing_ok=True)  # first: Windows cannot remove a name of a read-only file
    final.chmod(mode)


def open_real_file(path: Path, noun: str) -> BinaryIO | None:
    """The file opened for reading, or None if nothing is there. Anything but a real file in its
    place (a link, a junction, a folder) is refused, as the blob store refuses one where a blob
    belongs: a link could hand the copy another file. The file is opened without following a link
    and must still be the entry that was checked. ``noun`` names it in the fixed messages."""
    status = _lstat(path)
    if status is None:
        return None
    if not _is_real_file(status):
        msg = f"something that is not a file (or a link) is where {noun} belongs"
        raise BackupError(msg)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        msg = f"{noun} could not be read"
        raise BackupError(msg) from None
    handle = os.fdopen(fd, "rb")
    opened = os.fstat(handle.fileno())
    if (opened.st_dev, opened.st_ino) != (status.st_dev, status.st_ino):
        handle.close()
        msg = f"{noun} changed while it was being read"
        raise BackupError(msg)
    return handle


def _read_token(path: Path) -> bytes | None:
    """The vault's token file, or None if the vault has none yet (the server makes it at its first
    start). Read through :func:`open_real_file`."""
    handle = open_real_file(path, "the vault's token file")
    if handle is None:
        return None
    with handle:
        data = handle.read(TOKEN_MAX_BYTES + 1)
    if len(data) > TOKEN_MAX_BYTES:
        msg = "the vault's token file is far larger than a token; it was not copied"
        raise BackupError(msg)
    # Start-up's own rule (security.parse_token): a snapshot must never keep a token that a
    # restored vault would refuse to start with. The bytes are copied as they are.
    if security.parse_token(data) is None:
        msg = (
            "the vault's token file does not hold a valid token, so no snapshot was made; "
            "delete it and start the server once to create a new one"
        )
        raise BackupError(msg)
    return data


def _undo(folder: Path, created: list[Path]) -> None:
    """Remove what this run wrote into its own snapshot folder, after a failure."""
    for path in reversed(created):
        with suppress(OSError):
            if _is_real_file(_lstat(path)):
                path.chmod(stat.S_IMODE(os.lstat(path).st_mode) | WRITABLE)
                path.unlink()
    with suppress(OSError):
        folder.rmdir()


def _seal_snapshots(snapshots: Path) -> int:
    """Finish what a killed run left half done in the files it had published, and return how
    many files needed it. A file is published (linked to its final name), its temporary name is
    removed and only then is it made read-only, so a run killed in between leaves a published
    ``vault.db`` (and so a snapshot that looks complete), ``config.toml`` or ``local-token`` that
    is still writable, and perhaps still linked to its temporary name. Every run, under the target
    lock and before it writes, removes such a second name and gives every published file of every
    snapshot exactly its mode (``SNAPSHOT_FILES``), as the blob store's ``seal`` does for blobs.

    Only real snapshot folders are entered. A link, a junction or anything but a real file where a
    snapshot's file belongs, or a file that has another name elsewhere (a hard link: changing its
    mode would change the other file), is refused and nothing is changed through it."""
    repaired = 0
    for entry in sorted(snapshots.iterdir()):
        if snapshot_time(entry.name) is None or not _is_real_dir(_lstat(entry)):
            continue  # not a snapshot this module wrote: the owner's, never changed
        for name, mode in SNAPSHOT_FILES.items():
            final = entry / name
            status = _lstat(final)
            if status is None:
                continue  # never published: the folder is an incomplete snapshot, counted
            if not _is_real_file(status):
                msg = "something that is not a file (or a link) is where a snapshot's file belongs"
                raise BackupError(msg)
            fixed = False
            temp = entry / (name + PARTIAL)
            temp_status = _lstat(temp)
            if (
                temp_status is not None
                and _is_real_file(temp_status)
                and (temp_status.st_dev, temp_status.st_ino) == (status.st_dev, status.st_ino)
            ):
                # Killed between linking and removing the temporary name. Windows cannot remove a
                # name of a read-only file, so it is made writable first; the mode is set below.
                temp.chmod(stat.S_IMODE(temp_status.st_mode) | WRITABLE)
                temp.unlink()
                status = os.lstat(final)
                fixed = True
            if status.st_nlink != 1:
                msg = (
                    "a file of an earlier snapshot has another name outside it (a hard link); "
                    "nothing was changed"
                )
                raise BackupError(msg)
            if stat.S_IMODE(status.st_mode) != _sealed(mode):
                final.chmod(mode)
                fixed = True
            repaired += int(fixed)
    return repaired


def _count_incomplete(snapshots: Path, mine: Path) -> int:
    return sum(
        1
        for entry in snapshots.iterdir()
        if entry != mine
        and snapshot_time(entry.name) is not None
        and _is_real_dir(_lstat(entry))
        and not _is_real_file(_lstat(entry / DATABASE))
    )


def _secure_target(target: Path, created: bool) -> bool | None:
    """On Windows, make a new or empty target folder private to its owner as the vault is, and
    say whether the folder itself is private (what is below it is :func:`_tree_is_private`'s).
    Anything that fails (a drive that keeps no permissions, a folder with files that others may
    read) is reported, not fixed: the owner decides about their folder."""
    if not acl.IS_WINDOWS:
        return None
    try:
        acl.secure_vault_folder(target, created=created)
    except acl.VaultAccessError:
        return False
    return True


def _tree_is_private(target: Path) -> bool:
    """Is every file and folder below the target private to its owner? The vault's own start-up
    walk (``acl.verify_tree``): a folder or file moved in from elsewhere keeps its own access list,
    and new snapshots and blobs inherit the list of the folder they are written into, so a private
    target folder says nothing about ``blobs/``, ``snapshots/`` or what is in them. Run after the
    backup has written, so the answer covers this run's files too. Windows only."""
    try:
        acl.verify_tree(target)
    except acl.VaultAccessError:
        return False
    return True


def snapshot_time(name: str) -> datetime | None:
    """The UTC time a snapshot folder's name gives, or None unless the name is exactly one this
    module writes: ``STAMP`` in full, a real date and time, and the same text when written again
    (so ``2026-02-30T000000Z`` or ``2026-10-17T246000Z`` is not a snapshot's name)."""
    if not STAMP.fullmatch(name):
        return None
    try:
        moment = datetime.strptime(name, STAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None
    return moment if moment.strftime(STAMP_FORMAT) == name else None


def removal_time(name: str) -> datetime | None:
    """The time of the snapshot a ``<time>.removing`` folder was, or None unless the name is
    exactly one :func:`_remove_snapshot` gives: a snapshot's name (:func:`snapshot_time`, strict)
    followed by ``.removing``. ``2026-02-30T000000Z.removing`` is no such name and is never
    deleted."""
    if not name.endswith(REMOVING):
        return None
    return snapshot_time(name[: -len(REMOVING)])


def kept_snapshots(
    names: Iterable[str], *, daily: int = KEEP_DAILY, monthly: int = KEEP_MONTHLY
) -> set[str]:
    """The names retention keeps among the given snapshot names: the newest of each of the
    ``daily`` most recent UTC days that have one, and the newest of each of the ``monthly`` most
    recent UTC months that have one. A name that is not a snapshot's (:func:`snapshot_time`) is
    neither kept nor counted; the caller never removes one."""
    dated = sorted(
        ((moment, name) for name in names if (moment := snapshot_time(name)) is not None),
        reverse=True,
    )
    days: set[date] = set()
    months: set[tuple[int, int]] = set()
    kept: set[str] = set()
    for moment, name in dated:  # newest first, so the first of a day or month is its newest
        day = moment.date()
        if day not in days and len(days) < daily:
            days.add(day)
            kept.add(name)
        month = (moment.year, moment.month)
        if month not in months and len(months) < monthly:
            months.add(month)
            kept.add(name)
    return kept


def _removable(folder: Path) -> bool:
    """Does the folder hold only files a snapshot publishes (or their temporary names), each a
    real file with no other name? Anything else (a file the owner put there, a subfolder, a link,
    a hard link whose mode Windows would have to change to delete it) keeps the snapshot whole."""
    try:
        entries = list(folder.iterdir())
    except OSError:
        return False
    for entry in entries:
        status = _lstat(entry)
        if entry.name not in REMOVABLE_FILES or not _is_real_file(status):
            return False
        assert status is not None  # noqa: S101 - narrowed by the check above, for the type checker
        if status.st_nlink != 1:
            return False
    return True


def _clear(folder: Path) -> bool:
    """Delete a ``.removing`` folder's files and then the folder; True if it is gone. Only the
    entries :func:`_removable` accepts are deleted, each checked again just before (a link is
    never followed or removed, a file with another name is never made writable); anything else,
    or a deletion that fails, leaves the folder for the next run, which tries again."""
    status = _lstat(folder)
    if not _is_real_dir(status):
        return False
    gone = True
    try:
        entries = list(folder.iterdir())
    except OSError:
        return False
    for entry in entries:
        entry_status = _lstat(entry)
        if entry_status is None:  # pragma: no cover - removed meanwhile
            continue
        if (
            entry.name not in REMOVABLE_FILES
            or not _is_real_file(entry_status)
            or entry_status.st_nlink != 1
        ):
            gone = False
            continue
        try:
            # Windows cannot delete a read-only file, so it is made writable first; a file that
            # then cannot be deleted is made read-only again, as it was.
            entry.chmod(stat.S_IMODE(entry_status.st_mode) | WRITABLE)
            try:
                entry.unlink()
            except BaseException:
                with suppress(OSError):
                    entry.chmod(stat.S_IMODE(entry_status.st_mode))
                raise
        except OSError:
            gone = False
    if not gone:
        return False
    try:
        folder.rmdir()
    except OSError:
        return False
    return True


@dataclass
class _Pruned:
    removed: int = 0
    not_removed: int = 0
    foreign: int = 0


def _finish_removals(snapshots: Path) -> tuple[int, int]:
    """Finish the removals a killed or failed run left as ``<time>.removing`` folders: (finished,
    left). Run under the target lock before anything is written."""
    finished = left = 0
    for entry in sorted(snapshots.iterdir()):
        if removal_time(entry.name) is not None and _is_real_dir(_lstat(entry)):
            if _clear(entry):
                finished += 1
            else:
                left += 1
    return finished, left


def _prune(snapshots: Path, mine: Path, *, remove: bool) -> _Pruned:
    """Count the entries of ``snapshots/`` that are not snapshots and, with ``remove``, remove
    the complete snapshots retention does not keep (module docstring). ``mine``, the snapshot
    this run wrote, is always kept. Under the target lock, after the run published its snapshot."""
    pruned = _Pruned()
    complete: dict[str, Path] = {}
    for entry in sorted(snapshots.iterdir()):
        status = _lstat(entry)
        if removal_time(entry.name) is not None and _is_real_dir(status):
            continue  # counted by _finish_removals
        if snapshot_time(entry.name) is None or not _is_real_dir(status):
            pruned.foreign += 1  # another name, or a link, a junction or a file under a time
            continue
        if _is_real_file(_lstat(entry / DATABASE)):
            complete[entry.name] = entry
        # Without vault.db it is an incomplete snapshot, counted as such and left to the owner.
    if not remove:
        return pruned
    keep = kept_snapshots(complete) | {mine.name}
    for name, folder in complete.items():
        if name in keep:
            continue
        if _remove_snapshot(folder):
            pruned.removed += 1
        else:
            pruned.not_removed += 1
    return pruned


def _remove_snapshot(folder: Path) -> bool:
    """Remove one complete snapshot: check it again, rename it to ``<time>.removing`` (one step:
    the snapshot is whole under its name or gone from it), check that the renamed entry is the
    folder that was checked, and delete it (:func:`_clear`). False if it is still whole (nothing
    was changed) or the deletion stopped part way (a ``.removing`` folder is left)."""
    status = _lstat(folder)
    if not _is_real_dir(status) or not _removable(folder):
        return False
    assert status is not None  # noqa: S101 - narrowed by the check above, for the type checker
    doomed = folder.with_name(folder.name + REMOVING)
    if _lstat(doomed) is not None:
        return False  # never rename onto an entry, even an empty folder
    try:
        folder.rename(doomed)
    except OSError:
        return False  # Windows: another program holds a file in it open; the snapshot is whole
    moved = _lstat(doomed)
    if not _is_real_dir(moved):
        return False  # pragma: no cover - replaced between the rename and this look
    assert moved is not None  # noqa: S101 - narrowed by the check above, for the type checker
    if (moved.st_dev, moved.st_ino) != (status.st_dev, status.st_ino):
        return False  # pragma: no cover - another folder took the name; it is not deleted
    return _clear(doomed)


@dataclass
class _Counts:
    copied: int = 0
    present: int = 0
    missing: int = 0
    damaged: int = 0
    unreadable: int = 0
    mismatched: int = 0


def _copy_blobs(
    rows: list[tuple[object, object, object]], source: BlobStore, target: BlobStore
) -> _Counts:
    counts = _Counts()
    for sha256, ext, size in rows:
        # The database has CHECK constraints on each, but a value read back is checked again.
        if not (
            isinstance(sha256, str)
            and SHA256.fullmatch(sha256)
            and isinstance(ext, str)
            and EXTENSION.fullmatch(ext)
            and type(size) is int
            and size >= 0
        ):
            counts.damaged += 1
            continue
        try:
            existing = target.find(sha256)
        except BlobIntegrityError:
            counts.mismatched += 1  # two names for one hash in the target
            continue
        if existing is not None:
            if os.lstat(existing).st_size == size:
                counts.present += 1
            else:
                counts.mismatched += 1
            continue
        try:
            found = source.find(sha256)
        except BlobIntegrityError:
            counts.damaged += 1
            continue
        if found is None:
            counts.missing += 1
            continue
        try:
            stream = found.open("rb")
        except OSError:
            counts.unreadable += 1
            continue
        try:
            with stream:
                stored = target.put(
                    cast("BinaryIO", _SourceReader(stream)),
                    ext,
                    max_bytes=size,
                    expected_sha256=sha256,
                    expected_size=size,
                )
        except _SourceReadError:
            counts.unreadable += 1
        except (BlobTooLargeError, BlobMismatchError):
            counts.damaged += 1
        else:
            # Not created only if another writer stored it first, which the target lock prevents.
            counts.copied += int(stored.created)
            counts.present += int(not stored.created)
    return counts


def run_backup(
    vault_root: Path,
    target: Path,
    *,
    config_file: Path | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    secure: Callable[[Path, bool], bool | None] = _secure_target,
    tree: Callable[[Path], bool] = _tree_is_private,
) -> BackupResult:
    """Back up the vault at ``vault_root`` into ``target`` (see the module docstring).

    ``private`` in the result is True only if the target folder and everything below it, this
    run's files included, are private to the owner (Windows); one open entry anywhere makes it
    False. Elsewhere it is None."""
    target = check_target(target, vault_root)
    paths = VaultPaths(vault_root)
    created_target = _ensure_folder(target, parents=True)
    private = secure(target, created_target)
    with target_lock(target):
        _ensure_folder(target / BLOBS)
        snapshots = target / SNAPSHOTS
        _ensure_folder(snapshots)
        store = BlobStore(target / BLOBS)
        try:
            cleaned = store.clean_temp() + store.seal()
        except BlobIntegrityError:
            msg = "the backup's blob folder holds a link or something else out of place"
            raise BackupError(msg) from None
        cleaned += _seal_snapshots(snapshots)
        finished, left = _finish_removals(snapshots)
        cleaned += finished
        name = now().astimezone(UTC).strftime(STAMP_FORMAT)
        folder = snapshots / name
        try:
            folder.mkdir()
        except FileExistsError:
            msg = "a snapshot with this time is already in the target; it was not changed"
            raise BackupError(msg) from None
        created: list[Path] = []
        try:
            partial = folder / (DATABASE + PARTIAL)
            created.append(partial)
            rows = _snapshot(paths.db, partial)
            try:
                counts = _copy_blobs(rows, BlobStore(paths.blobs), store)
            except BlobIntegrityError:
                msg = "a folder of the backup's blob store is a link or not a folder"
                raise BackupError(msg) from None
            if config_file is not None:
                try:
                    settings = config_file.read_bytes()
                except OSError:
                    msg = "the settings file could not be read"
                    raise BackupError(msg) from None
                _write_new(settings, folder / CONFIG, created)
            token = _read_token(paths.token_file)
            if token is not None:
                _write_new(token, folder / TOKEN, created, mode=OWNER_ONLY)
            _publish(partial, folder / DATABASE, created)
        except BaseException:
            _undo(folder, created)
            raise
        incomplete = _count_incomplete(snapshots, folder)
        # Only after a run that copied everything: a snapshot with problems is not one to keep
        # in place of older ones, and the owner should look first.
        problems = counts.missing + counts.damaged + counts.unreadable + counts.mismatched
        pruned = _prune(snapshots, folder, remove=problems == 0)
        if private:
            # The folder alone is not the backup: every folder and file below it, old and new.
            private = tree(target)
    return BackupResult(
        snapshot=name,
        copied=counts.copied,
        present=counts.present,
        missing=counts.missing,
        damaged=counts.damaged,
        unreadable=counts.unreadable,
        mismatched=counts.mismatched,
        incomplete=incomplete,
        cleaned=cleaned,
        private=private,
        token_missing=token is None,
        removed=pruned.removed,
        not_removed=left + pruned.not_removed,
        foreign=pruned.foreign,
        pruned=problems == 0,
    )
