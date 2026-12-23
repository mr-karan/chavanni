"""Checked SQLite backups shared by scheduled backups, migrations and restore."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from pathlib import Path

from chavanni.core.permissions import ensure_private_dir, private_database_files

# How long a backup waits for another connection's lock before giving up. Python's
# Connection.backup() would otherwise retry forever while the database stays locked.
BACKUP_BUSY_TIMEOUT_SECONDS = 30.0


class BackupError(RuntimeError):
    """Raised when a backup copy cannot be written or fails its integrity check."""


class BackupBusyError(BackupError):
    """Raised when the source or destination stayed locked for longer than the timeout."""


def integrity_problems(conn: sqlite3.Connection, *, limit: int = 5) -> list[str]:
    """Return `PRAGMA integrity_check` messages, or an empty list when the database is ok."""
    rows = [str(r[0]) for r in conn.execute(f"PRAGMA integrity_check({int(limit)})").fetchall()]
    return [] if rows == ["ok"] else rows


def fsync_dir(path: Path) -> None:
    """Flush a directory entry change (rename/unlink) to disk where the platform allows it."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def run_backup(
    src: sqlite3.Connection, dst: sqlite3.Connection, *, busy_timeout: float | None = None
) -> None:
    """`src.backup(dst)` in one step, but give up if a lock keeps it busy for `busy_timeout` seconds."""
    limit = BACKUP_BUSY_TIMEOUT_SECONDS if busy_timeout is None else busy_timeout
    busy_since: list[float] = []

    def _progress(status: int, _remaining: int, _total: int) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if not busy_since:
                busy_since.append(time.monotonic())
            elif time.monotonic() - busy_since[0] > limit:
                raise BackupBusyError(
                    f"The database stayed locked by another connection for more than {limit:g}s."
                )
        else:
            busy_since.clear()

    src.backup(dst, progress=_progress)


def write_checked_backup(
    src: sqlite3.Connection,
    dest: Path,
    *,
    busy_timeout: float | None = None,
    key=None,
) -> int:
    """Copy `src` to `dest` with the online backup API, verify it, then move it into place.

    With `key` (a StorageKey) the checked snapshot is written as an authenticated AES-GCM
    container, never as a plain SQLite file. Returns the copy's `PRAGMA user_version`.
    """
    if key is not None:
        return _write_encrypted_backup(src, dest, key, busy_timeout=busy_timeout)
    ensure_private_dir(dest.parent)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            run_backup(src, dst, busy_timeout=busy_timeout)
            problems = integrity_problems(dst)
            if problems:
                raise BackupError(f"Backup integrity_check failed: {'; '.join(problems)}")
            version = int(dst.execute("PRAGMA user_version").fetchone()[0])
        finally:
            dst.close()
        with tmp.open("rb+") as fh:
            os.fsync(fh.fileno())
        private_database_files(tmp)  # mkstemp makes the file 0600; keep any sidecar the same
        tmp.replace(dest)
        fsync_dir(dest.parent)
    except BaseException:
        for leftover in (tmp, tmp.with_name(tmp.name + "-wal"), tmp.with_name(tmp.name + "-shm")):
            leftover.unlink(missing_ok=True)
        raise
    return version


def _write_encrypted_backup(
    src: sqlite3.Connection, dest: Path, key, *, busy_timeout: float | None = None
) -> int:
    import tempfile

    from chavanni.core.permissions import PRIVATE_FILE_MODE
    from chavanni.core.storage_crypto import encrypt_backup_bytes

    mem = sqlite3.connect(":memory:")
    try:
        run_backup(src, mem, busy_timeout=busy_timeout)
        problems = integrity_problems(mem)
        if problems:
            raise BackupError(f"Backup integrity_check failed: {'; '.join(problems)}")
        version = int(mem.execute("PRAGMA user_version").fetchone()[0])
        raw = bytes(mem.serialize())
    finally:
        mem.close()
    encrypted = encrypt_backup_bytes(key, raw)
    ensure_private_dir(dest.parent)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(fd, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(encrypted)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(dest)
        fsync_dir(dest.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return version
