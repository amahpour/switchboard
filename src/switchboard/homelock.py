"""The home's lock and its preparation (DESIGN.md §3.3, #1038).

One broker runs from a home at a time, and a restore needs the home to itself: both take the same
exclusive ``flock`` on ``run/broker.lock`` (``HomeLock``). ``prepare`` is what a broker does to a
home before it builds its app: the lock, the directories, a pending restore, and the database
opened and migrated. ``switchboard start`` and a host that embeds apps call the same function; the
host releases the result after the app's ``close()``, so the lock is held through the drain. A host
that checks an archive before it is applied (§57.4, #1043) prepares with ``apply_restore=False``,
which reports a queued archive in ``PreparedHome.pending`` and leaves it where it is.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from switchboard import backup, db
from switchboard.paths import Paths

log = logging.getLogger("switchboard.home")


class HomeBusy(Exception):
    """Another process (a broker, or a restore) holds this home's lock."""


class HomeLock:
    """The exclusive, non-blocking lock on a home. ``O_NOFOLLOW``: a planted link isn't followed."""

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    @classmethod
    def acquire(cls, paths: Paths) -> "HomeLock":
        if sys.platform == "win32":
            from switchboard.win_home import lock

            try:
                return cls(lock(paths.lockfile))
            except BlockingIOError:
                raise HomeBusy(str(paths.home)) from None
        import fcntl

        fd = os.open(paths.lockfile, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise HomeBusy(str(paths.home)) from None
        except BaseException:
            os.close(fd)
            raise
        return cls(fd)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        """Free the lock. Safe to call twice."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)


@dataclass
class PreparedHome:
    """A home that is locked and ready: its database exists and is current. Release it after the
    app built on it has closed."""

    paths: Paths
    lock: HomeLock
    restored: backup.Restored | None = None
    # the archive queued in restore/ and left there (``apply_restore=False``); None when there was none
    pending: Path | None = None

    def release(self) -> None:
        self.lock.release()

    def __enter__(self) -> "PreparedHome":
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def prepare(
    paths: Paths,
    hostname: str,
    *,
    before_lock: Callable[[], None] | None = None,
    after_lock: Callable[[], None] | None = None,
    on_restored: Callable[[backup.Restored], None] | None = None,
    from_another_server: bool = False,
    require_instance_id: bool = False,
    apply_restore: bool = True,
    store_url: str = "",
) -> PreparedHome:
    """Take the home's lock and get the home ready, in the daemon's order: ``paths.ensure``,
    ``before_lock``, the lock (``HomeBusy`` when held), ``after_lock``, a pending restore
    (``on_restored`` is told), then the database created or migrated (after a verified backup,
    §27.6) and given its instance id; or, when ``store_url`` (the home's ``Config.store_url``) names
    Postgres, a pending restore refused and the Postgres database reached and brought to the schema's
    head (§4.4). ``db.SchemaError``, ``backup.BackupError`` and ``store_engine.StoreURLError`` propagate
    with the lock already released. ``hostname`` is the one the broker will answer to (a restore warns
    when the archive's passkeys belong to another). ``from_another_server`` and
    ``require_instance_id`` are the restore's own (§57.3, §57.4). With ``apply_restore=False`` a
    queued archive is not applied: it stays in ``restore/`` and is named in ``pending``; an
    interrupted restore is refused either way, since the home's data can't be trusted until it is
    recovered."""
    paths.ensure()
    if before_lock is not None:
        before_lock()
    lock = HomeLock.acquire(paths)
    try:
        if after_lock is not None:
            after_lock()
        restored, pending = None, None
        if apply_restore:
            restored = backup.restore_pending(
                paths,
                hostname,
                from_another_server=from_another_server,
                require_instance_id=require_instance_id,
                store_url=store_url,
            )
            if restored and on_restored is not None:
                on_restored(restored)
        else:
            if backup.interrupted_restore(paths):
                raise backup.BackupError(backup.INTERRUPTED)
            pending = backup.pending_archive(paths)
        from switchboard import store_engine, store_open

        if store_engine.check_start(store_url, paths.db).backend == store_engine.SQLITE:
            con = db.open_db(paths.db)
            try:
                db.ensure_instance_id(con)  # the home's immutable id, made once (§57.3)
            finally:
                con.close()
        else:  # the id names an archive's home, and only SQLite's is archived (§4.4)
            store_open.prepare(store_url, paths.db)
    except BaseException:
        lock.release()
        raise
    return PreparedHome(paths, lock, restored, pending)


async def prepare_async(paths: Paths, hostname: str, **kwargs: object) -> PreparedHome:
    """``prepare`` on a worker thread, so a large migration doesn't hold the host's loop. A thread can't
    be stopped, so a cancel while it runs doesn't drop what it took: once the thread finishes, the home
    it prepared is released (its lock first of all), instead of staying locked until the process ends."""
    work = asyncio.ensure_future(asyncio.to_thread(lambda: prepare(paths, hostname, **kwargs)))  # type: ignore[arg-type]
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        work.add_done_callback(_release_if_prepared)
        raise


def _release_if_prepared(work: asyncio.Future[PreparedHome]) -> None:
    """The cancelled ``prepare_async``'s thread finished: give back the home it prepared. A ``prepare``
    that failed has released its lock itself."""
    if not work.cancelled() and work.exception() is None:
        work.result().release()
