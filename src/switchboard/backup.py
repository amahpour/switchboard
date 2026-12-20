"""Live data archives and offline restore (DESIGN.md §57).

An uncompressed tar streams bytes from disk. Only named regular data files are read or
restored; tar paths, owners and modes are never applied. Configuration stays with the deployment.
``inspect`` reads what an archive is without applying it, through the same verification a restore
runs; a strict restore refuses an archive with no instance id; and the restore applied at start is
two pieces a host can call apart: ``interrupted_restore`` and ``apply_pending`` (§57.4, #1043).

Only a SQLite store is backed up or restored: on a Postgres store (§4.4, #1030) each of them is refused
by name (``refuse_postgres``), so a home that once ran on SQLite never has its old file archived, or a
restore written over it, while its data lives in Postgres.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Self

from switchboard import db
from switchboard.paths import Paths, ensure_private_dir
from switchboard.store import Store

MANIFEST_MAX = 16 * 1024 * 1024
MEMBERS_MAX = 100_000
FILE_NAME = re.compile(r"files/[0-9a-f]{32}\Z")
# An archive opens each file with O_NOFOLLOW, which native Windows lacks (#1174): there a backup is
# refused by name (``refuse_unsupported``) and the web UI offers none, as on a Postgres store.
SUPPORTED = hasattr(os, "O_NOFOLLOW")


class BackupError(RuntimeError):
    """A backup or restore was refused; no archive content is quoted in the error."""


EXISTS = (
    "backup failed: a file with that name already exists (a backup never overwrites one); choose a new name"
)
INTERRUPTED = "an interrupted restore needs recovery; see DEPLOY.md Backups before starting"
NO_ID = (
    "this archive has no instance id (it was made before ids were recorded), so nothing says which "
    "switchboard it came from, and this restore requires one"
)


def refuse_unsupported(what: str) -> None:
    """``what`` (a backup) refused where this platform can't archive safely (``SUPPORTED``)."""
    if not SUPPORTED:
        raise BackupError(f"{what} isn't available on native Windows yet")


def refuse_postgres(store_url: str, paths: Paths, what: str) -> None:
    """``what`` (a backup, a restore) refused on a Postgres store (§4.4): switchboard archives only its
    SQLite file. ``store_url`` is the home's setting (``Config.store_url``); its message never repeats it."""
    from switchboard import store_engine

    try:
        store = store_engine.resolve(store_url, paths.db)
    except store_engine.StoreURLError as e:
        raise BackupError(str(e)) from None
    if store.backend != store_engine.SQLITE:
        raise BackupError(
            f"{what} isn't supported on a Postgres store yet: switchboard backs up and restores only its"
            " SQLite file. Back up the database with its own tools (pg_dump, your provider's snapshots or"
            " point-in-time recovery), and the home's files/ folder beside it"
        )


@dataclass(frozen=True)
class Restored:
    previous: Path
    warning: str


@dataclass(frozen=True)
class ArchiveInfo:
    """What a verified archive is (§57.4): the home it came from (None: made before ids were
    recorded), its database's schema version, when it was made (seconds since the epoch; None: made
    before archives recorded it), how many stored files it holds, and its passkey hostname."""

    instance_id: str | None
    schema: int
    created_at: int | None
    files: int
    rp_id: str | None


# Why a restore from another server needs the flag, and both ways to give it (§57.3).
ANOTHER_SERVER_ENV = "SWITCHBOARD_RESTORE_FROM_ANOTHER_SERVER"
ANOTHER_SERVER_FLAG = "--from-another-server"


class _DataInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive: tarfile.TarFile) -> Self:
        # Our names fit ordinary tar headers. Refuse extension headers *before* tarfile
        # buffers their data or expands a sparse map; the later member check is too late.
        info = cls.frombuf(archive.fileobj.read(tarfile.BLOCKSIZE), archive.encoding, archive.errors)
        if info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or info.size < 0:
            raise BackupError("archive contains an unsafe or extended header")
        info.offset_data = archive.fileobj.tell()
        info.offset = info.offset_data - tarfile.BLOCKSIZE
        blocks = (info.size + tarfile.BLOCKSIZE - 1) // tarfile.BLOCKSIZE
        archive.offset = info.offset_data + blocks * tarfile.BLOCKSIZE
        return info


def _regular(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise BackupError("archive data must be regular files, never links or devices")
    return os.fdopen(fd, "rb")


def _digest(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def _add(tar: tarfile.TarFile, name: str, stream: BinaryIO) -> str:
    digest = _digest(stream)
    stream.seek(0)
    info = tarfile.TarInfo(name)
    info.mode = 0o600
    info.size = os.fstat(stream.fileno()).st_size
    tar.addfile(info, stream)
    return digest


def create(paths: Paths, archive: str | os.PathLike, *, store_url: str = "") -> Path:
    """A verified live DB snapshot and its stored attachments, never overwriting an archive.

    A deletion racing the attachment copy fails this attempt, rather than publishing a
    backup with missing bytes. Uploads after the SQLite snapshot belong to the next backup.
    ``store_url`` is the home's setting: a Postgres store is refused (``refuse_postgres``).
    """
    refuse_postgres(store_url, paths, "a backup")
    dest = Path(archive)
    made = False
    complete = False
    try:
        if not paths.db.is_file() or paths.db.is_symlink():
            raise BackupError("no regular switchboard.db to back up")
        ensure_private_dir(paths.home)
        ensure_private_dir(paths.files_dir)
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            raise BackupError(EXISTS) from None
        made = True
        with (
            os.fdopen(fd, "wb") as output,
            tempfile.TemporaryDirectory(prefix=".backup-", dir=paths.home) as td,
        ):
            os.fchmod(output.fileno(), 0o600)
            con = db.connect(paths.db, readonly=True)
            try:
                # Counts and SQLite's backup see exactly the same WAL read snapshot. A deferred
                # read never reserves the writer lock, so rooms and hooks can keep committing.
                with db.read_snapshot(con):
                    version = db.schema_version(con)
                    if version is None or not 1 <= version <= db.SCHEMA_VERSION:
                        raise BackupError("unsupported database schema")
                    store = Store(con)
                    rp_id = store.meta_get("passkey_rp_id")
                    instance_id = store.instance_id()
                    files = store.backup_files(limit=MEMBERS_MAX) if version >= 40 else []
                    if len(files) + 2 > MEMBERS_MAX:
                        raise BackupError("too many files for one backup archive")
                    copy, counts = db.backup_verified(
                        con, Path(td) / "switchboard.db", tables=db.tables_of(version), what="data backup"
                    )
            finally:
                con.close()
            hashes: dict[str, str] = {}
            with tarfile.open(fileobj=output, mode="w|", format=tarfile.GNU_FORMAT) as tar:
                with _regular(copy) as stream:
                    hashes["switchboard.db"] = _add(tar, "switchboard.db", stream)
                for file_id, size, digest in files:
                    if not re.fullmatch(r"[0-9a-f]{32}", file_id):
                        raise BackupError("invalid stored attachment id")
                    name = f"files/{file_id}"
                    with _regular(paths.files_dir / file_id) as stream:
                        if os.fstat(stream.fileno()).st_size != size:
                            raise BackupError("stored attachment size changed")
                        hashes[name] = _add(tar, name, stream)
                        if hashes[name] != digest:
                            raise BackupError("stored attachment hash changed")
                manifest = json.dumps(
                    {
                        "format": 1,
                        "schema": version,
                        "rp_id": rp_id,
                        "instance_id": instance_id,
                        "created_at": int(time.time()),
                        "counts": counts,
                        "sha256": hashes,
                    }
                ).encode()
                if len(manifest) > MANIFEST_MAX:
                    raise BackupError("backup manifest is too large")
                info = tarfile.TarInfo("manifest.json")
                info.mode, info.size = 0o600, len(manifest)
                tar.addfile(info, io.BytesIO(manifest))
            output.flush()
            os.fsync(output.fileno())
        _sync_dir(dest.parent)
        complete = True
        return dest
    except (OSError, sqlite3.Error, db.SchemaError, ValueError) as e:
        raise BackupError("backup failed; check free space, permissions and stored attachments") from e
    finally:
        # Exceptions of any kind must not leave a partial archive that looks complete.
        if made and not complete:
            dest.unlink(missing_ok=True)


def _unpack(archive: Path, stage: Path) -> ArchiveInfo:
    """Verify an archive into ``stage`` and say what it is: ``inspect`` and a restore read this one thing."""
    hashes: dict[str, str] = {}
    manifest = None
    with _regular(archive) as source, tarfile.open(fileobj=source, mode="r|", tarinfo=_DataInfo) as tar:
        total = os.fstat(source.fileno()).st_size
        used = 0
        seen: set[str] = set()
        for member in tar:
            name = member.name
            if (
                name in seen
                or len(seen) >= MEMBERS_MAX
                or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                or not (name in ("switchboard.db", "manifest.json") or FILE_NAME.fullmatch(name))
            ):
                raise BackupError("archive contains an unexpected, duplicate or unsafe member")
            seen.add(name)
            used += member.size
            if member.size < 0 or used > total:
                raise BackupError("archive member sizes exceed the archive size")
            stream = tar.extractfile(member)
            if stream is None:
                raise BackupError("missing archive data")
            if name == "manifest.json":
                if member.size > MANIFEST_MAX:
                    raise BackupError("backup manifest is too large")
                manifest = json.load(stream)
            else:
                path = stage / name
                with path.open("xb") as output:
                    os.fchmod(output.fileno(), 0o600)
                    shutil.copyfileobj(stream, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                with path.open("rb") as saved:
                    hashes[name] = _digest(saved)
        if not isinstance(manifest, dict) or manifest.get("format") != 1:
            raise BackupError("unknown or missing archive manifest")
        if "switchboard.db" not in hashes or hashes != manifest.get("sha256"):
            raise BackupError("archive hash verification failed")
    con = db.connect(stage / "switchboard.db", readonly=True)
    try:
        version = db.schema_version(con)
        if type(version) is not int or not 1 <= version <= db.SCHEMA_VERSION:
            raise BackupError("archive database schema is not supported by this release")
        if (
            version != manifest.get("schema")
            or db.integrity_ok(con) is not None
            or db.row_counts(con, db.tables_of(version)) != manifest.get("counts")
        ):
            raise BackupError("archive database verification failed")
        instance = Store(con).instance_id()
        recorded = manifest.get("instance_id")
        if recorded is not None and recorded != instance:
            raise BackupError("archive database verification failed")
        files = Store(con).backup_files(limit=MEMBERS_MAX) if version >= 40 else []
        expected = {"switchboard.db"}
        for file_id, size, digest in files:
            name = f"files/{file_id}"
            if name not in hashes or hashes[name] != digest or (stage / name).stat().st_size != size:
                raise BackupError("archive attachments do not match the database")
            expected.add(name)
        if expected != set(hashes):
            raise BackupError("archive has unreferenced attachment data")
    finally:
        con.close()
    made = manifest.get("created_at")
    rp_id = manifest.get("rp_id")
    return ArchiveInfo(
        instance_id=instance,
        schema=version,
        created_at=made if type(made) is int and made >= 0 else None,
        files=len(files),
        rp_id=rp_id if isinstance(rp_id, str) else None,
    )


def inspect(archive: str | os.PathLike, *, scratch: str | os.PathLike | None = None) -> ArchiveInfo:
    """Open and verify an archive, as a restore would, and say what it is, changing nothing: no home
    is read, locked or touched, and the archive keeps its name. It is unpacked into a private temporary
    folder (under ``scratch`` when given, for the space it needs) that is removed before this returns."""
    path = Path(archive)
    if path.is_symlink():
        raise BackupError("archive must be a regular file, never a symlink")
    try:
        with tempfile.TemporaryDirectory(prefix=".inspect-", dir=scratch) as td:
            stage = Path(td)
            (stage / "files").mkdir(mode=0o700)
            return _unpack(path, stage)
    except (OSError, sqlite3.Error, db.SchemaError, tarfile.TarError, ValueError) as e:
        raise BackupError(
            "archive failed verification or I/O; check the archive, permissions and free space"
        ) from e


def current_instance_id(paths: Paths) -> str | None:
    """The id of the home's own database, read without changing it; None for a fresh home or an old one."""
    if not paths.db.is_file() or paths.db.is_symlink():
        return None
    con = db.connect(paths.db, readonly=True)
    try:
        return Store(con).instance_id()
    except sqlite3.Error:
        return None
    finally:
        con.close()


def mint_instance_id(paths: Paths) -> None:
    """A home whose database predates ids gets one before an archive is compared with it, so it is not
    mistaken for a fresh machine (a CLI restore never goes through the broker's start)."""
    if not paths.db.is_file() or paths.db.is_symlink():
        return
    con = db.connect(paths.db)
    try:
        db.ensure_instance_id(con)
    except sqlite3.Error:
        pass  # unreadable or not a switchboard database: the comparison then sees no id, as before
    finally:
        con.close()


def instance_warning(have: str | None, archive: str | None, *, move: bool) -> str:
    """Refuse an archive from another server unless the operator says this is a move (§57.3)."""
    if archive is None:
        return (
            "This archive has no instance id (it was made before ids were recorded), so it cannot be "
            "checked to come from this server. Make sure it is the right one."
        )
    if have is None or have == archive or move:
        return ""
    raise BackupError(
        "this archive is from another switchboard, not this one: restoring it would bring that "
        "server's sessions, agent tokens and keys here. If you are moving that server to this "
        f"machine, restore it again with {ANOTHER_SERVER_FLAG} (or {ANOTHER_SERVER_ENV}=1 for a "
        "restore at start)"
    )


def _carry_instance_id(stage_db: Path, instance: str) -> None:
    """An archive without an id keeps this home's id, so the id still never changes."""
    con = db.connect(stage_db)
    try:
        Store(con).meta_set(Store.INSTANCE_KEY, instance)
        db.checkpoint(con, "TRUNCATE")
    finally:
        con.close()


def hostname_warning(old: object, hostname: str | None) -> str:
    if hostname is None or old == hostname:
        return ""
    return (
        "Passkeys from the previous hostname will not work here. "
        + ("The backup did not record its passkey hostname. " if old is None else "The hostname changed. ")
        + "Sign in with a password and enrol a new passkey in Settings > Sign-in & security. "
        "If no password works, use SWITCHBOARD_RESET_OWNER once to claim the owner again; "
        "this removes all people and credentials, so invite your team again."
    )


def _restore_locked(
    paths: Paths,
    archive: Path,
    hostname: str | None,
    *,
    from_another_server: bool = False,
    require_instance_id: bool = False,
) -> Restored:
    if paths.restore_marker.exists():
        raise BackupError(INTERRUPTED)
    if archive.is_symlink():
        raise BackupError("restore archive must be a regular file, never a symlink")
    archive = archive.parent.resolve() / archive.name
    if archive.is_relative_to(paths.files_dir):
        raise BackupError("restore archive must be outside the current files directory")
    if archive.name.endswith(".used") or archive.with_name(archive.name + ".used").exists():
        raise BackupError("archive was already used, or its .used name is taken")
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=paths.home) as td:
        stage = Path(td)
        (stage / "files").mkdir(mode=0o700)
        info = _unpack(archive, stage)
        archive_id = info.instance_id
        if archive_id is None and require_instance_id:
            raise BackupError(NO_ID)  # before the home is touched, even to give an old one its id
        mint_instance_id(paths)
        have = current_instance_id(paths)
        notice = instance_warning(have, archive_id, move=from_another_server)
        if archive_id is None and have is not None:
            _carry_instance_id(stage / "switchboard.db", have)
        _sync_dir(stage / "files")
        previous = Path(tempfile.mkdtemp(prefix="before-restore-", dir=paths.home))
        # A crash anywhere after this durable marker fails closed on the next start. The
        # recovery folder holds the displaced data, including any uncheckpointed WAL.
        with paths.restore_marker.open("x") as marker:
            os.fchmod(marker.fileno(), 0o600)
            marker.write(previous.name + "\n")
            marker.flush()
            os.fsync(marker.fileno())
        _sync_dir(paths.home)
        for name in ("switchboard.db", "switchboard.db-wal", "switchboard.db-shm", "files"):
            path = paths.home / name
            if path.is_symlink():
                raise BackupError("restore refuses symlinked current data")
            if path.exists():
                path.rename(previous / name)
        (stage / "switchboard.db").rename(paths.db)
        (stage / "files").rename(paths.files_dir)
        _sync_dir(previous)
        _sync_dir(paths.home)
        archive.rename(archive.with_name(archive.name + ".used"))
        _sync_dir(archive.parent)
        paths.restore_marker.unlink()
        _sync_dir(paths.home)
        warning = " ".join(w for w in (hostname_warning(info.rp_id, hostname), notice) if w)
        return Restored(previous, warning)


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _home_lock(paths: Paths) -> Iterator[None]:
    from switchboard.homelock import HomeBusy, HomeLock

    paths.ensure()
    try:
        lock = HomeLock.acquire(paths)
    except HomeBusy:
        raise BackupError("stop the broker before restoring; its home lock is held") from None
    try:
        yield
    finally:
        lock.release()


def restore(
    paths: Paths,
    archive: str | os.PathLike,
    *,
    hostname: str | None = None,
    from_another_server: bool = False,
    require_instance_id: bool = False,
    store_url: str = "",
) -> Restored:
    """Manual offline restore, under the same exclusive home lock as the broker. ``require_instance_id``
    (a host's strict restore) refuses an archive with no instance id instead of warning (§57.4).
    ``store_url`` is the home's setting: a Postgres store is refused (``refuse_postgres``)."""
    refuse_postgres(store_url, paths, "a restore")
    try:
        with _home_lock(paths):
            return _restore_locked(
                paths,
                Path(archive),
                hostname,
                from_another_server=from_another_server,
                require_instance_id=require_instance_id,
            )
    except (OSError, sqlite3.Error, db.SchemaError, tarfile.TarError, ValueError) as e:
        raise BackupError(
            "restore failed verification or I/O; check the archive, permissions and free space"
        ) from e


def interrupted_restore(paths: Paths) -> bool:
    """Whether a restore was interrupted in this home (its durable marker is there): the home's data is
    then not to be trusted until an operator recovers it (DEPLOY.md, Backups). Reads one name only."""
    return paths.restore_marker.exists()


def pending_archive(paths: Paths) -> Path | None:
    """The archive queued in ``restore/`` for the next start, or None; changes nothing. More than one
    (besides ``.used`` ones) is refused: an operator chooses a single archive."""
    if not paths.restore_dir.exists() and not paths.restore_dir.is_symlink():
        return None
    ensure_private_dir(paths.restore_dir)
    candidates = []
    for path in paths.restore_dir.iterdir():
        if not path.name.endswith(".used"):
            candidates.append(path)
            if len(candidates) > 1:
                raise BackupError("restore/ must contain exactly one archive (besides .used archives)")
    return candidates[0] if candidates else None


def apply_pending(
    paths: Paths,
    hostname: str,
    *,
    from_another_server: bool = False,
    require_instance_id: bool = False,
    store_url: str = "",
) -> Restored | None:
    """Apply the archive queued in ``restore/``, if there is one; under the home's lock, before the
    database is opened or anything listens. On a Postgres store a pending archive is refused and the
    broker does not start (``refuse_postgres``)."""
    archive = pending_archive(paths)
    if archive is None:
        return None
    refuse_postgres(store_url, paths, "the restore waiting in restore/")
    try:
        return _restore_locked(
            paths,
            archive,
            hostname,
            from_another_server=from_another_server,
            require_instance_id=require_instance_id,
        )
    except (OSError, sqlite3.Error, db.SchemaError, tarfile.TarError, ValueError) as e:
        raise BackupError("pending restore failed verification or I/O; the broker has not started") from e


def restore_pending(
    paths: Paths,
    hostname: str,
    *,
    from_another_server: bool = False,
    require_instance_id: bool = False,
    store_url: str = "",
) -> Restored | None:
    """Called only by startup under its home lock, before opening the database or listening: an
    interrupted restore is refused, then a queued archive is applied (refused on a Postgres store)."""
    if interrupted_restore(paths):
        raise BackupError(INTERRUPTED)
    return apply_pending(
        paths,
        hostname,
        from_another_server=from_another_server,
        require_instance_id=require_instance_id,
        store_url=store_url,
    )
