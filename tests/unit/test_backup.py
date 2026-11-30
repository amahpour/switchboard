"""Data archives verify before restore and preserve the replaced home (DESIGN.md §57)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tarfile
import time
from pathlib import Path

import pytest

from switchboard import backup, cli, db
from switchboard.paths import Paths
from switchboard.store import Store

# backups archive SQLite's file; a Postgres store refuses them (tests/integration/test_postgres_store.py)
pytestmark = pytest.mark.sqlite_only("a backup and a restore of SQLite's file (§57)")


def seed(home: Path, value: str = "before") -> Paths:
    paths = Paths.from_home(home)
    paths.ensure()
    con = db.open_db(paths.db)
    db.ensure_instance_id(con)
    Store(con).meta_set("test_value", value)
    Store(con).meta_set("passkey_rp_id", "old.example.com")
    con.close()
    return paths


def test_archive_is_private_data_only_and_restore_keeps_old_data(tmp_home: Path, tmp_path: Path) -> None:
    """Config belongs to the deployment; a restore must retain both the old DB and its files."""
    source = seed(tmp_home)
    source.config.write_text("deployment secret")
    archive = backup.create(source, tmp_path / "saved.tar")
    assert archive.stat().st_mode & 0o777 == 0o600
    with tarfile.open(archive) as tar:
        assert set(tar.getnames()) == {"switchboard.db", "manifest.json"}
        assert tar.extractfile("manifest.json") is not None
    dest = seed(tmp_path / "dest", "current")
    (dest.files_dir / ("a" * 32)).write_bytes(b"old file")
    dest.config.write_text("keep this")
    result = backup.restore(dest, archive, hostname="new.example.com", from_another_server=True)
    assert "passkeys" in result.warning.lower() and "enrol" in result.warning.lower()
    assert result.previous is not None
    assert (result.previous / "files" / ("a" * 32)).read_bytes() == b"old file"
    with db.connect(result.previous / "switchboard.db", readonly=True) as con:
        assert Store(con).meta_get("test_value") == "current"
    with db.connect(dest.db, readonly=True) as con:
        assert Store(con).meta_get("test_value") == "before"
    assert dest.config.read_text() == "keep this"
    assert dest.db.stat().st_uid == os.getuid()
    assert dest.db.stat().st_mode & 0o777 == 0o600
    assert not archive.exists() and archive.with_name(archive.name + ".used").exists()


def test_pending_archive_is_consumed_once_and_multiple_candidates_are_refused(tmp_home: Path) -> None:
    """An operator must choose a single archive; a used one cannot restore a second time."""
    paths = seed(tmp_home)
    paths.restore_dir.mkdir(mode=0o700)
    archive = backup.create(paths, paths.restore_dir / "saved.tar")
    backup.create(paths, paths.restore_dir / "other.tar")
    with pytest.raises(backup.BackupError, match="one archive"):
        backup.restore_pending(paths, "old.example.com")
    (paths.restore_dir / "other.tar").unlink()
    assert backup.restore_pending(paths, "old.example.com") is not None
    assert not archive.exists()
    assert backup.restore_pending(paths, "old.example.com") is None


def test_archive_never_overwrites_an_existing_file_or_symlink(tmp_home: Path, tmp_path: Path) -> None:
    """An output name is exclusive, even when it points back at the live database."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    original = archive.read_bytes()
    with pytest.raises(backup.BackupError):
        backup.create(paths, archive)
    assert archive.read_bytes() == original
    link = tmp_path / "link.tar"
    link.symlink_to(paths.db)
    with pytest.raises(backup.BackupError):
        backup.create(paths, link)
    assert paths.db.read_bytes().startswith(b"SQLite format 3")


def rewrite(archive: Path, name: str, data: bytes, *, kind: bytes = tarfile.REGTYPE) -> None:
    with tarfile.open(archive) as tar:
        entries = [(m.name, tar.extractfile(m).read()) for m in tar if m.isfile()]
    with tarfile.open(archive, "w") as tar:
        for old_name, old_data in entries:
            info = tarfile.TarInfo(old_name)
            info.size = len(old_data)
            tar.addfile(info, io.BytesIO(old_data))
        info = tarfile.TarInfo(name)
        info.type = kind
        info.size = len(data)
        info.linkname = "switchboard.db"
        tar.addfile(info, io.BytesIO(data))


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../escape", tarfile.REGTYPE),
        ("config.toml", tarfile.REGTYPE),
        ("files/" + "a" * 32, tarfile.SYMTYPE),
        ("switchboard.db", tarfile.REGTYPE),
    ],
)
def test_unsafe_members_are_refused_before_the_home_changes(
    tmp_home: Path, tmp_path: Path, name: str, kind: bytes
) -> None:
    """No extraction API may honor paths, links, duplicates or deployment configuration from a tar."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    rewrite(archive, name, b"bad", kind=kind)
    before = paths.db.read_bytes()
    with pytest.raises(backup.BackupError):
        backup.restore(paths, archive)
    assert paths.db.read_bytes() == before
    assert archive.exists()
    assert not paths.restore_marker.exists()


def test_corrupt_copy_and_forged_manifest_are_refused(tmp_home: Path, tmp_path: Path) -> None:
    """A tar checksum alone does not detect damaged payload bytes."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    raw = archive.read_bytes()
    archive.write_bytes(raw.replace(b"before", b"broken", 1))
    with pytest.raises(backup.BackupError, match="hash"):
        backup.restore(paths, archive)
    archive.unlink()
    backup.create(paths, archive)
    with tarfile.open(archive) as tar:
        member = tar.getmember("manifest.json")
        manifest = json.load(tar.extractfile(member))
    manifest["schema"] += 1
    raw = archive.read_bytes()
    data = json.dumps(manifest).encode()
    assert len(data) == member.size
    archive.write_bytes(raw[: member.offset_data] + data + raw[member.offset_data + member.size :])
    with pytest.raises(backup.BackupError):
        backup.restore(paths, archive)


def test_newer_schema_is_refused_without_displacing_current_db(tmp_home: Path, tmp_path: Path) -> None:
    """A downgrade cannot install a newer DB, even if the archive is otherwise valid."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(db, "SCHEMA_VERSION", db.SCHEMA_VERSION - 1)
        with pytest.raises(backup.BackupError, match="schema"):
            backup.restore(paths, archive)
    assert not paths.restore_marker.exists()


def test_older_schema_restores_then_migrates_with_the_normal_start_path(
    tmp_home: Path, tmp_path: Path
) -> None:
    """A real released DB is restored unchanged; open_db migrates it only at start."""
    paths = Paths.from_home(tmp_home)
    paths.ensure()
    fixture = Path(__file__).resolve().parents[1] / "fixtures/db/v0_37_2.sql"
    with sqlite3.connect(paths.db) as con:
        con.executescript(fixture.read_text())
        version = db.schema_version(con)
    archive = backup.create(paths, tmp_path / "old.tar")
    backup.restore(paths, archive)
    with db.connect(paths.db, readonly=True) as con:
        assert db.schema_version(con) == version
    con = db.open_db(paths.db)
    assert db.schema_version(con) == db.SCHEMA_VERSION
    con.close()


def test_cli_reports_backup_restore_and_errors(
    tmp_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """Both home flag positions work and errors are short terminal messages."""
    seed(tmp_home)
    archive = tmp_path / "saved.tar"
    assert cli.main(["backup", str(archive), "--home", str(tmp_home)]) == 0
    assert "Backup written" in capsys.readouterr().out
    assert cli.main(["--home", str(tmp_home), "restore", str(archive)]) == 0
    assert "Restored" in capsys.readouterr().out
    assert cli.main(["backup", str(archive), "--home", str(tmp_path / "missing")]) == 1
    assert "switchboard:" in capsys.readouterr().err


def attachment(paths: Paths) -> tuple[str, bytes]:
    import hashlib

    file_id, data = "b" * 32, b"room attachment\x00\xff"
    con = db.connect(paths.db)
    store = Store(con)
    room = store.create_room("#files", "alice", 60, 6)
    store.file_insert(
        file_id=file_id,
        room_id=room.id,
        name="notes.bin",
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        content_type="application/octet-stream",
        uploader_name="alice",
        uploader_kind="human",
        state="stored",
        created_at=0,
        stored_at=0,
    )
    con.close()
    (paths.files_dir / file_id).write_bytes(data)
    (paths.files_dir / ("." + file_id + ".part")).write_bytes(b"unfinished upload")
    return file_id, data


def test_stored_attachment_round_trips_but_partial_uploads_do_not(tmp_home: Path, tmp_path: Path) -> None:
    """Only immutable files named by the database snapshot travel with it."""
    paths = seed(tmp_home)
    file_id, data = attachment(paths)
    archive = backup.create(paths, tmp_path / "files.tar")
    with tarfile.open(archive) as tar:
        assert set(tar.getnames()) == {"switchboard.db", "manifest.json", f"files/{file_id}"}
    dest = Paths.from_home(tmp_path / "dest")
    backup.restore(dest, archive)
    assert (dest.files_dir / file_id).read_bytes() == data
    assert (dest.files_dir / file_id).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("damage", ["missing", "size", "hash", "symlink"])
def test_attachment_race_or_damage_removes_the_partial_archive(
    tmp_home: Path, tmp_path: Path, damage: str
) -> None:
    """Retention may delete a snapshotted file; do not publish an incomplete backup."""
    paths = seed(tmp_home)
    file_id, data = attachment(paths)
    path = paths.files_dir / file_id
    if damage == "missing":
        path.unlink()
    elif damage == "size":
        path.write_bytes(b"short")
    elif damage == "hash":
        path.write_bytes(b"x" * len(data))
    else:
        path.unlink()
        path.symlink_to(paths.db)
    archive = tmp_path / "bad.tar"
    with pytest.raises(backup.BackupError):
        backup.create(paths, archive)
    assert not archive.exists()
    assert not list(tmp_home.glob(".backup-*"))


def test_interrupted_restore_leaves_a_recovery_marker_on_io_failure(
    tmp_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only this process owns restored files; an interrupted replacement cannot serve mixed data."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    real = Path.rename

    def refuse(self: Path, dest: Path) -> Path:
        if self.name == "files":
            raise OSError("simulated disk failure")
        return real(self, dest)

    monkeypatch.setattr(Path, "rename", refuse)
    with pytest.raises(backup.BackupError):
        backup.restore(paths, archive)
    assert paths.restore_marker.exists()
    previous = tmp_home / paths.restore_marker.read_text().strip()
    assert (previous / "switchboard.db").exists()
    with pytest.raises(backup.BackupError, match="interrupted"):
        backup.restore_pending(paths, "old.example.com")
    with pytest.raises(backup.BackupError, match="interrupted"):
        backup.restore(paths, archive)


def test_hostname_warning_covers_unknown_same_and_changed_hostname() -> None:
    """Old archives may predate recorded RP ids; do not silently imply their passkeys will work."""
    assert backup.hostname_warning("example.com", "example.com") == ""
    assert backup.hostname_warning("example.com", None) == ""
    assert "did not record" in backup.hostname_warning(None, "example.com")
    assert "hostname changed" in backup.hostname_warning("old.example.com", "new.example.com")
    assert "old.example.com" not in backup.hostname_warning("old.example.com", "new.example.com")


def test_restored_modes_and_ownership_ignore_the_tar_metadata(tmp_home: Path, tmp_path: Path) -> None:
    """A tar created elsewhere may carry permissive modes and root ownership."""
    paths = seed(tmp_home)
    file_id, data = attachment(paths)
    archive = backup.create(paths, tmp_path / "saved.tar")
    with tarfile.open(archive) as tar:
        entries = [(m, tar.extractfile(m).read()) for m in tar]
    with tarfile.open(archive, "w") as tar:
        for member, content in entries:
            member.uid = member.gid = 0
            member.mode = 0o7777
            tar.addfile(member, io.BytesIO(content))
    dest = Paths.from_home(tmp_path / "dest")
    backup.restore(dest, archive)
    assert (dest.files_dir / file_id).read_bytes() == data
    for path in (dest.db, dest.files_dir / file_id):
        assert path.stat().st_uid == os.getuid()
        assert path.stat().st_mode & 0o7777 == 0o600
    assert dest.files_dir.stat().st_mode & 0o777 == 0o700


def test_used_archive_is_never_replayed_or_overwritten(tmp_home: Path, tmp_path: Path) -> None:
    """A prior consumed archive remains intact when an operator picks the same name again."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    used = archive.with_name(archive.name + ".used")
    used.write_bytes(b"keep the previous archive")
    with pytest.raises(backup.BackupError, match="already used"):
        backup.restore(paths, archive)
    with pytest.raises(backup.BackupError, match="already used"):
        backup.restore(paths, used)
    assert used.read_bytes() == b"keep the previous archive"
    assert not paths.restore_marker.exists()


def test_restore_rejects_invalid_deployment_config_before_touching_data(
    tmp_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Hostname checks need a valid deployment origin; configuration errors must be usable CLI errors."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    paths.config.write_text("not valid toml")
    assert cli.main(["restore", str(archive), "--home", str(tmp_home)]) == 1
    assert "invalid deployment configuration" in capsys.readouterr().err
    assert archive.exists() and not paths.restore_marker.exists()


@pytest.mark.parametrize("kind", [tarfile.XHDTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_SPARSE])
def test_extension_headers_are_refused_before_reading_their_payload(
    tmp_home: Path, tmp_path: Path, kind: bytes
) -> None:
    """PAX, GNU longname and sparse metadata cannot allocate memory before member validation."""
    paths = seed(tmp_home)
    archive = tmp_path / "extended.tar"
    info = tarfile.TarInfo("extended")
    info.type, info.size = kind, 1024 * 1024 * 1024
    archive.write_bytes(info.tobuf(format=tarfile.GNU_FORMAT))
    with pytest.raises(backup.BackupError, match="extended header"):
        backup.restore(paths, archive)
    assert not paths.restore_marker.exists()


def instance_of(paths: Paths) -> str | None:
    with db.connect(paths.db, readonly=True) as con:
        return Store(con).instance_id()


def test_instance_id_is_made_once_and_survives_restart_and_migration(tmp_home: Path) -> None:
    """The id is made at first open and kept: reopening, and a migration of an old database, keep it."""
    paths = seed(tmp_home)
    first = instance_of(paths)
    assert first and len(first) == 32
    con = db.open_db(paths.db)
    assert db.ensure_instance_id(con) == first
    con.close()
    assert instance_of(paths) == first
    fixture = Path(__file__).resolve().parents[1] / "fixtures/db/v0_37_2.sql"
    old = Paths.from_home(tmp_home / "old")
    old.ensure()
    with sqlite3.connect(old.db) as con:
        con.executescript(fixture.read_text())
    assert instance_of(old) is None
    con = db.open_db(old.db)
    db.ensure_instance_id(con)
    con.close()
    made = instance_of(old)
    assert made and made != first
    con = db.open_db(old.db)
    assert db.ensure_instance_id(con) == made
    con.close()
    assert instance_of(old) == made


def test_same_instance_restores_and_the_archive_records_it(tmp_home: Path, tmp_path: Path) -> None:
    """An archive of this home restores into it with no instance warning, and its manifest has the id."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    with tarfile.open(archive) as tar:
        manifest = json.load(tar.extractfile("manifest.json"))
    assert manifest["instance_id"] == instance_of(paths)
    before = instance_of(paths)
    result = backup.restore(paths, archive)
    assert result.warning == "" and instance_of(paths) == before


def test_another_instances_archive_is_refused_and_the_flag_allows_it(tmp_home: Path, tmp_path: Path) -> None:
    """A wrong archive would bring another server's sessions and tokens: refuse it, naming the flag; with
    the flag it restores and the home takes the archive's id (it is that server now)."""
    other = seed(tmp_path / "other", "theirs")
    archive = backup.create(other, tmp_path / "theirs.tar")
    paths = seed(tmp_home, "mine")
    mine = instance_of(paths)
    assert mine != instance_of(other)
    with pytest.raises(backup.BackupError, match="another switchboard") as e:
        backup.restore(paths, archive)
    assert "--from-another-server" in str(e.value)
    assert instance_of(paths) == mine and archive.exists() and not paths.restore_marker.exists()
    backup.restore(paths, archive, from_another_server=True)
    assert instance_of(paths) == instance_of(other)
    with db.connect(paths.db, readonly=True) as con:
        assert Store(con).meta_get("test_value") == "theirs"


def test_restore_at_start_refuses_another_instance_unless_the_env_says_move(
    tmp_home: Path, tmp_path: Path
) -> None:
    """The restore applied at start checks too; its flag is the pending restore's keyword."""
    other = seed(tmp_path / "other")
    paths = seed(tmp_home)
    paths.restore_dir.mkdir(mode=0o700)
    backup.create(other, paths.restore_dir / "theirs.tar")
    with pytest.raises(backup.BackupError, match="another switchboard"):
        backup.restore_pending(paths, "localhost")
    assert backup.restore_pending(paths, "localhost", from_another_server=True) is not None
    assert instance_of(paths) == instance_of(other)


@pytest.mark.parametrize("value,allowed", [("1", True), ("yes", False), ("", False)])
def test_start_passes_the_move_env_only_when_it_is_exactly_one(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, value: str, allowed: bool
) -> None:
    """The daemon reads SWITCHBOARD_RESTORE_FROM_ANOTHER_SERVER and means move only for "1"; a loose
    "yes" must not lift the refusal. Stopped at restore_pending, which records the keyword it got."""
    from switchboard.broker import daemon
    from switchboard.config import load

    paths = Paths.from_home(tmp_home)
    paths.ensure()
    seen: list[bool] = []

    def fake(_paths: Paths, _host: str, *, from_another_server: bool = False, **_kw: object) -> None:
        seen.append(from_another_server)
        raise backup.BackupError("stop here")

    monkeypatch.setattr(backup, "restore_pending", fake)
    monkeypatch.setattr(daemon, "setup_logging", lambda *a, **k: None)
    monkeypatch.setenv(backup.ANOTHER_SERVER_ENV, value)
    assert daemon.run_foreground(paths, load(paths), port=0, announce=False) == 1
    assert seen == [allowed]


def test_a_home_from_before_ids_is_not_a_fresh_machine(tmp_home: Path, tmp_path: Path) -> None:
    """A database with no instance_id row (made before this release, never started since) still refuses
    another server's archive without the flag: it is given an id before the comparison, not skipped."""
    other = seed(tmp_path / "other", "theirs")
    archive = backup.create(other, tmp_path / "theirs.tar")
    paths = seed(tmp_home, "mine")
    with db.connect(paths.db) as con:
        con.execute("DELETE FROM meta WHERE key='instance_id'")
    assert instance_of(paths) is None
    with pytest.raises(backup.BackupError, match="another switchboard"):
        backup.restore(paths, archive)
    assert archive.exists() and not paths.restore_marker.exists()
    backup.restore(paths, archive, from_another_server=True)
    assert instance_of(paths) == instance_of(other)
    with db.connect(paths.db, readonly=True) as con:
        assert Store(con).meta_get("test_value") == "theirs"


def test_a_manifest_naming_another_id_than_its_database_is_refused(tmp_home: Path, tmp_path: Path) -> None:
    """The manifest's instance_id must match the archived database's own: a tampered manifest (its hashes
    still right) is a verification failure, so the flag's check can't be steered by the manifest."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    with tarfile.open(archive) as tar:
        entries = [(m.name, tar.extractfile(m).read()) for m in tar if m.isfile()]
    with tarfile.open(archive, "w") as tar:
        for name, data in entries:
            if name == "manifest.json":
                manifest = json.loads(data)
                manifest["instance_id"] = "0" * 32
                data = json.dumps(manifest).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(backup.BackupError, match="verification"):
        backup.restore(paths, archive)


def test_cli_restore_flag(tmp_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """`switchboard restore` refuses another server's archive and `--from-another-server` allows it."""
    other = seed(tmp_path / "other")
    archive = backup.create(other, tmp_path / "theirs.tar")
    seed(tmp_home)
    assert cli.main(["restore", str(archive), "--home", str(tmp_home)]) == 1
    assert "--from-another-server" in capsys.readouterr().err
    assert cli.main(["restore", str(archive), "--home", str(tmp_home), "--from-another-server"]) == 0


def test_archive_without_an_id_restores_with_a_warning_and_keeps_the_homes_id(
    tmp_home: Path, tmp_path: Path
) -> None:
    """An archive from before ids can't be checked: accept it, warn, and keep this home's own id."""
    old = Paths.from_home(tmp_path / "old")
    old.ensure()
    fixture = Path(__file__).resolve().parents[1] / "fixtures/db/v0_37_2.sql"
    with sqlite3.connect(old.db) as con:
        con.executescript(fixture.read_text())
    archive = backup.create(old, tmp_path / "old.tar")
    with tarfile.open(archive) as tar:
        assert json.load(tar.extractfile("manifest.json"))["instance_id"] is None
    paths = seed(tmp_home)
    mine = instance_of(paths)
    result = backup.restore(paths, archive)
    assert "no instance id" in result.warning
    assert instance_of(paths) == mine
    db.open_db(paths.db).close()
    assert instance_of(paths) == mine


# ------------------------------------------------------------ for a host (§57.4, #1043)
def test_inspect_says_what_an_archive_is_and_changes_nothing(tmp_home: Path, tmp_path: Path) -> None:
    """``inspect`` reports the id, schema, time and file count of the home that made the archive, through
    the restore's own verification, and leaves the archive where it was: a host refuses a restore into
    the wrong home before anything is staged. Without it there was no way to read an archive's id short
    of applying it."""
    paths = seed(tmp_home)
    name, _ = attachment(paths)
    before = int(time.time())
    archive = backup.create(paths, tmp_path / "saved.tar")
    after = int(time.time())
    data = archive.read_bytes()
    info = backup.inspect(archive)
    assert info.instance_id == instance_of(paths)
    assert info.schema == db.SCHEMA_VERSION
    assert info.created_at is not None and before <= info.created_at <= after
    assert info.files == 1 and name
    assert info.rp_id == "old.example.com"
    assert archive.read_bytes() == data and not archive.with_name(archive.name + ".used").exists()
    assert list(tmp_path.glob(".inspect-*")) == []


def test_inspect_refuses_a_damaged_archive_and_a_symlink(tmp_home: Path, tmp_path: Path) -> None:
    """It is the restore's verification, not a peek at the manifest: a forged manifest is refused."""
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    link = tmp_path / "link.tar"
    link.symlink_to(archive)
    with pytest.raises(backup.BackupError, match="symlink"):
        backup.inspect(link)
    rewrite(archive, "manifest.json", b'{"format": 1}')
    with pytest.raises(backup.BackupError):
        backup.inspect(archive)


def test_an_old_archive_inspects_with_no_id_and_no_time(tmp_home: Path, tmp_path: Path) -> None:
    """An archive made before ids and times were recorded reads as None for both, never a guess."""
    old = Paths.from_home(tmp_path / "old")
    old.ensure()
    fixture = Path(__file__).resolve().parents[1] / "fixtures/db/v0_37_2.sql"
    with sqlite3.connect(old.db) as con:
        con.executescript(fixture.read_text())
    archive = backup.create(old, tmp_path / "old.tar")
    with tarfile.open(archive) as tar:
        entries = [(m.name, tar.extractfile(m).read()) for m in tar if m.isfile()]
    with tarfile.open(archive, "w") as tar:
        for name, data in entries:
            if name == "manifest.json":
                manifest = json.loads(data)
                del manifest["created_at"]
                data = json.dumps(manifest).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    info = backup.inspect(archive)
    assert (info.instance_id, info.created_at, info.files) == (None, None, 0)


def test_a_strict_restore_refuses_an_archive_with_no_id(tmp_home: Path, tmp_path: Path) -> None:
    """``require_instance_id`` refuses an archive from before ids, before the home is touched; the default
    still accepts it with a warning (#1021). A host needs the refusal: nothing else says which home the
    archive came from."""
    old = Paths.from_home(tmp_path / "old")
    old.ensure()
    fixture = Path(__file__).resolve().parents[1] / "fixtures/db/v0_37_2.sql"
    with sqlite3.connect(old.db) as con:
        con.executescript(fixture.read_text())
    archive = backup.create(old, tmp_path / "old.tar")
    paths = seed(tmp_home, "mine")
    with pytest.raises(backup.BackupError, match="no instance id"):
        backup.restore(paths, archive, require_instance_id=True)
    assert archive.exists() and not paths.restore_marker.exists()
    with db.connect(paths.db, readonly=True) as con:
        assert Store(con).meta_get("test_value") == "mine"
    paths.restore_dir.mkdir(mode=0o700)
    queued = archive.rename(paths.restore_dir / "old.tar")
    with pytest.raises(backup.BackupError, match="no instance id"):
        backup.restore_pending(paths, "localhost", require_instance_id=True)
    assert queued.exists()
    assert "no instance id" in backup.restore_pending(paths, "localhost").warning  # the default is as before


def test_a_strict_restore_takes_an_archive_with_this_homes_id(tmp_home: Path, tmp_path: Path) -> None:
    paths = seed(tmp_home)
    archive = backup.create(paths, tmp_path / "saved.tar")
    assert backup.restore(paths, archive, require_instance_id=True).warning == ""


def test_the_pieces_of_restore_pending(tmp_home: Path) -> None:
    """``interrupted_restore`` only reads the marker and ``pending_archive`` only names the queued archive;
    ``apply_pending`` applies it; ``restore_pending`` is the two, refusing an interrupted restore first.
    Before #1043 a host had to read the marker itself to ask the first question."""
    paths = seed(tmp_home)
    assert backup.interrupted_restore(paths) is False and backup.pending_archive(paths) is None
    assert backup.apply_pending(paths, "old.example.com") is None
    paths.restore_dir.mkdir(mode=0o700)
    archive = backup.create(paths, paths.restore_dir / "saved.tar")
    assert backup.pending_archive(paths) == archive and archive.exists()
    paths.restore_marker.write_text("before-restore-x\n")
    assert backup.interrupted_restore(paths) is True
    with pytest.raises(backup.BackupError, match="interrupted restore"):
        backup.restore_pending(paths, "old.example.com")
    with pytest.raises(backup.BackupError, match="interrupted restore"):
        backup.apply_pending(paths, "old.example.com")  # the restore itself refuses one too
    assert archive.exists()
    paths.restore_marker.unlink()
    assert backup.apply_pending(paths, "old.example.com") is not None
    assert backup.pending_archive(paths) is None and not archive.exists()
    backup.create(paths, paths.restore_dir / "a.tar")
    backup.create(paths, paths.restore_dir / "b.tar")
    with pytest.raises(backup.BackupError, match="one archive"):
        backup.pending_archive(paths)


def test_a_backup_into_an_existing_file_says_so(
    tmp_home: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """The refusal names the reason, in the CLI too; before #1043 it was "backup failed" and a guess."""
    paths = seed(tmp_home)
    taken = tmp_path / "taken.tar"
    taken.write_bytes(b"mine")
    with pytest.raises(backup.BackupError, match="already exists"):
        backup.create(paths, taken)
    assert taken.read_bytes() == b"mine"
    assert cli.main(["backup", str(taken), "--home", str(tmp_home)]) == 1
    assert "already exists" in capsys.readouterr().err
