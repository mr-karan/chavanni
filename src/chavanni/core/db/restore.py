"""Restore the database from a backup file, and the lock that keeps it from happening under the app.

"In use" detection
------------------
Every `chavanni` command that opens the database (`web`, `scheduler`, `mcp`, `run`, `import`,
`migrate`, `seed-demo`, `secret`, `auth`, `mcp-token`) holds a *shared* `flock` on
`locks/database.lock` for as long as it runs. `chavanni restore` takes the same lock *exclusively*
and without waiting, so it refuses to run while any of those processes is alive, and they refuse to
start while a restore is running. This covers processes started through the `chavanni` CLI on the
same machine (including Docker containers sharing the data volume). It does not cover other
programs that open the file directly (the `sqlite3` shell, a Python session, a server started
without the CLI) or file systems where `flock` is not shared between hosts (for example some NFS
setups). Even then the swap below goes through SQLite's own locking, so such a reader sees either
the old or the new database, never a mix.

Restore steps
-------------
1. Copy the backup (and any `-wal`/`-journal` file next to it) into a private staging folder, so
   the user's file is never modified and what is checked is exactly what is installed.
2. Refuse unless the copy opens, passes `PRAGMA integrity_check`, is a Chavanni database and its
   `user_version` is not newer than this code. An older schema is upgraded on the staging copy
   (with the normal migrations) before anything else happens, so the live database is never left
   at an old version and a failed upgrade changes nothing.
3. Save the current database to `backups/pre-restore/` as a checked backup. Only if SQLite reports
   it as corrupt / not a database, or its copy fails the integrity check, are its files
   (`chavanni.db`, `-wal`, `-shm`) copied as found into a `...-unverified/` folder instead. Any
   other failure (permissions, full disk, a lock held by another program) refuses the restore with
   nothing changed. Waits on locks held outside the CLI are bounded (`LOCK_TIMEOUT_SECONDS`).
4. Write the staged copy into the live path with SQLite's online backup API, which replaces the
   whole database in one transaction and keeps the live `-wal`/`-shm` consistent, then checkpoint
   and truncate the WAL. A backup with a different page size is first rewritten (`VACUUM`) to the
   live page size, because the backup API cannot change the page size of a WAL database. A damaged
   live file is instead replaced by renaming the (fsynced) staged file over it after deleting the
   old `-wal`/`-shm`.
5. Re-open the result with the normal schema check and run `PRAGMA integrity_check` again.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from chavanni.core.clock import now_ist
from chavanni.core.config import Config
from chavanni.core.db.backup import (
    BackupBusyError,
    BackupError,
    fsync_dir,
    integrity_problems,
    run_backup,
    write_checked_backup,
)
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw
from chavanni.core.db.migrate import MigrationError, migrate
from chavanni.core.permissions import ensure_private_dir, open_private_lock_file

LOCK_FILENAME = "database.lock"
RESTORE_MUTEX_FILENAME = "restore.lock"
RESTORE_JOURNAL_FILENAME = ".restore-journal.json"
PRE_RESTORE_DIRNAME = "pre-restore"
REQUIRED_TABLES = frozenset({"pans", "accounts", "instruments", "ledger_events"})
_SIDECARS = ("-wal", "-shm", "-journal")
_NOTHING_CHANGED = "Nothing was changed."
# How long restore waits for a lock held by a program outside the CLI before giving up.
LOCK_TIMEOUT_SECONDS = 5.0


class RestoreError(RuntimeError):
    """The backup file was refused or could not be restored."""


class DatabaseInUseError(RuntimeError):
    """Another Chavanni process holds the database lock."""


@dataclass(frozen=True, slots=True)
class RestoreResult:
    source: Path
    source_version: int
    restored_version: int
    # Where the database that was replaced was saved (None if there was none).
    saved_current: Path | None
    saved_current_verified: bool


@contextmanager
def _restore_mutex(config: Config) -> Iterator[None]:
    """Acquire the non-blocking exclusive restore mutex on `locks/restore.lock`.

    Every restore path (CLI restore, web restore via `DatabaseAccessLock.exclusive()`, and
    `recover_restore_journal()`) acquires this mutex BEFORE acquiring or converting
    `locks/database.lock` and holds it until after conversion/downgrade completes. This closes the
    Linux/macOS non-atomic `flock` upgrade/downgrade gap.
    """
    ensure_private_dir(config.locks_dir)
    mutex_fh = open_private_lock_file(config.locks_dir / RESTORE_MUTEX_FILENAME, "a")
    try:
        try:
            fcntl.flock(mutex_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DatabaseInUseError(
                "Another backup restore is already in progress. Wait for it to finish, then try "
                f"again. {_NOTHING_CHANGED}"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(mutex_fh.fileno(), fcntl.LOCK_UN)
    finally:
        mutex_fh.close()


class DatabaseAccessLock:
    """Handle for a held `locks/database.lock` file descriptor.

    Long-running processes (such as `chavanni web` and `chavanni start`) hold this handle in
    shared mode and can temporarily upgrade it to exclusive mode for an in-app restore via
    `exclusive()`.
    """

    def __init__(self, config: Config, fh: IO[str], *, exclusive: bool = False) -> None:
        self.config = config
        self._fh = fh
        self._exclusive = exclusive
        self._lock = threading.RLock()

    @contextmanager
    def exclusive(self, *, recovering: bool = False) -> Iterator[None]:
        """Temporarily upgrade a held shared database lock to exclusive under `restore.lock`."""
        with self._lock:
            if self._exclusive:
                if not recovering and os.path.lexists(
                    self.config.data_dir / RESTORE_JOURNAL_FILENAME
                ):
                    raise DatabaseInUseError(
                        "A restore was interrupted just now and has to be finished or undone "
                        "first. Run the command again; that happens automatically at the start."
                    )
                yield
                return
            with _restore_mutex(self.config):
                if not recovering and os.path.lexists(
                    self.config.data_dir / RESTORE_JOURNAL_FILENAME
                ):
                    raise DatabaseInUseError(
                        "A restore was interrupted just now and has to be finished or undone "
                        "first. Run the command again; that happens automatically at the start."
                    )
                fd = self._fh.fileno()
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    # On Linux/macOS a failed LOCK_SH -> LOCK_EX conversion can drop the shared
                    # lock; re-acquire LOCK_SH while still holding restore.lock so no other
                    # restore can slip in.
                    fcntl.flock(fd, fcntl.LOCK_SH)
                    raise DatabaseInUseError(
                        "The database is in use by another Chavanni process (web server, "
                        "scheduler, MCP server, or a running command such as `run`, `import` or "
                        f"`migrate`). Stop them, then run the restore again. {_NOTHING_CHANGED}"
                    ) from exc
                self._exclusive = True
                try:
                    yield
                finally:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH)
                    finally:
                        self._exclusive = False


@contextmanager
def database_access_lock(
    config: Config, *, exclusive: bool = False, recovering: bool = False
) -> Iterator[DatabaseAccessLock]:
    """Hold the data directory's database lock: shared for app processes, exclusive for restore.

    A restore writes its journal only while it holds the lock exclusively. So a journal found after
    getting the lock was left by a restore that was killed, and the files may be a mix of old and
    new: only the recovery itself (`recovering`) may go on.
    """
    ensure_private_dir(config.locks_dir)
    with ExitStack() as stack:
        if exclusive:
            stack.enter_context(_restore_mutex(config))
        fh = open_private_lock_file(config.locks_dir / LOCK_FILENAME, "a")
        stack.callback(fh.close)
        try:
            fcntl.flock(fh.fileno(), (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if exclusive:
                raise DatabaseInUseError(
                    "The database is in use by another Chavanni process (web server, scheduler, MCP "
                    "server, or a running command such as `run`, `import` or `migrate`). Stop them, "
                    f"then run the restore again. {_NOTHING_CHANGED}"
                ) from exc
            raise DatabaseInUseError(
                "A `chavanni restore` is replacing the database right now. Wait for it to finish, "
                "then try again."
            ) from exc
        try:
            if not recovering and os.path.lexists(config.data_dir / RESTORE_JOURNAL_FILENAME):
                raise DatabaseInUseError(
                    "A restore was interrupted just now and has to be finished or undone first. "
                    "Run the command again; that happens automatically at the start."
                )
            yield DatabaseAccessLock(config, fh, exclusive=exclusive)
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _sidecar(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def _stamp() -> str:
    return now_ist().strftime("%Y%m%dT%H%M%S")


def _unique(path: Path) -> Path:
    candidate, n = path, 1
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
    return candidate


def _stage(source: Path, staging_dir: Path, *, key=None) -> Path:
    staged = staging_dir / "staged.db"
    try:
        head = source.open("rb").read(64)
    except OSError as exc:
        raise RestoreError(f"Could not read {source} ({exc}). {_NOTHING_CHANGED}") from exc
    from chavanni.core.storage_crypto import BACKUP_MAGIC, decrypt_backup_bytes

    if head.startswith(BACKUP_MAGIC):
        if key is None:
            raise RestoreError(
                "This backup is encrypted and needs this installation's master key. "
                f"{_NOTHING_CHANGED}"
            )
        try:
            data = decrypt_backup_bytes(key, source.read_bytes())
        except Exception as exc:
            raise RestoreError(
                f"Could not decrypt {source} (it failed its encryption integrity check: {exc}). "
                f"{_NOTHING_CHANGED}"
            ) from exc
        staged.write_bytes(data)
        return staged
    shutil.copyfile(source, staged)
    # A copy of a database that was open may keep recent changes (or an unfinished transaction to
    # roll back) in its -wal / -journal file; SQLite applies it when the staged copy is opened.
    for suffix in ("-wal", "-journal"):
        side = _sidecar(source, suffix)
        if side.is_file():
            shutil.copyfile(side, _sidecar(staged, suffix))
    return staged


def _inspect(staged: Path, source: Path) -> int:
    """Return the staged copy's schema version, or raise RestoreError explaining why it is refused."""
    try:
        conn = sqlite3.connect(str(staged))
        try:
            problems = integrity_problems(conn)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_NOTADB:
            raise RestoreError(
                f"{source} is not a readable SQLite database ({exc}). {_NOTHING_CHANGED}"
            ) from exc
        raise RestoreError(
            f"{source} failed the SQLite integrity check ({exc}). The file is damaged; choose another "
            f"backup. {_NOTHING_CHANGED}"
        ) from exc

    if problems:
        raise RestoreError(
            f"{source} failed the SQLite integrity check: {'; '.join(problems)}. The file is damaged; "
            f"choose another backup. {_NOTHING_CHANGED}"
        )
    if version > SCHEMA_VERSION:
        raise RestoreError(
            f"{source} has schema version {version}, which was written by a newer version of Chavanni "
            f"than this one (schema version {SCHEMA_VERSION}). Upgrade Chavanni first, then restore. "
            f"{_NOTHING_CHANGED}"
        )
    if version < 1 or not REQUIRED_TABLES <= tables:
        raise RestoreError(
            f"{source} is not a Chavanni database (schema version {version}, missing tables: "
            f"{', '.join(sorted(REQUIRED_TABLES - tables)) or 'none'}). {_NOTHING_CHANGED}"
        )
    return version


def _finish_running_jobs(staged: Path) -> None:
    """Mark jobs that were still running when a backup was taken as interrupted by the restore.

    A backup taken while the backup job (or any other job) was running contains its `running`
    row with no finish time. Restoring that copy must not leave the job looking alive.
    """
    conn = sqlite3.connect(str(staged), isolation_level=None)
    try:
        now = datetime.now(UTC).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE job_runs
            SET status = 'failed',
                finished_at = ?,
                error = CASE
                    WHEN error IS NULL OR trim(error) = '' THEN 'Interrupted by restore'
                    ELSE error
                END
            WHERE status = 'running'
            """,
            (now,),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


def _pause_write_mcp_tokens(conn: sqlite3.Connection, now: str) -> None:
    """Pause active MCP tokens that can submit statements, propose changes, or auto-apply after a restore."""
    cols = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(mcp_tokens)").fetchall()
    }
    if "permissions" not in cols or "paused_at" not in cols:
        return
    auto_apply_clause = " OR auto_apply_cas = 1" if "auto_apply_cas" in cols else ""
    conn.execute(
        f"""
        UPDATE mcp_tokens
        SET paused_at = COALESCE(paused_at, ?)
        WHERE revoked_at IS NULL
          AND (
              (
                  json_valid(permissions)
                  AND EXISTS (
                      SELECT 1 FROM json_each(permissions)
                      WHERE value IN ('submit', 'propose')
                  )
              ){auto_apply_clause}
          )
        """,
        (now,),
    )


def _pause_alert_webhook(conn: sqlite3.Connection, now: str) -> None:
    """Pause enabled alert webhooks and retire queued/in-flight deliveries after a restore."""
    tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if "alert_webhook_config" in tables:
        conn.execute(
            """
            UPDATE alert_webhook_config
            SET paused_at = COALESCE(paused_at, ?),
                pause_reason = CASE
                    WHEN paused_at IS NULL THEN 'restored_from_backup'
                    ELSE COALESCE(pause_reason, 'restored_from_backup')
                END,
                config_revision = config_revision + 1,
                updated_at = ?
            WHERE id = 1 AND enabled = 1
            """,
            (now, now),
        )
    if "alert_deliveries" in tables:
        conn.execute(
            """
            UPDATE alert_deliveries
            SET status = 'skipped_paused',
                next_attempt_at = NULL,
                claim_token = NULL,
                claimed_at = NULL,
                last_error = 'Paused after backup restore.',
                updated_at = ?
            WHERE status IN ('pending', 'claimed')
            """,
            (now,),
        )


def _pause_user_plugins_and_clear_cards(conn: sqlite3.Connection, now: str) -> None:
    """Pause enabled user-installed WASM plugins and clear cached cards after a restore."""
    tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    if "plugin_state" in tables and "user_plugins" in tables:
        conn.execute(
            """
            UPDATE plugin_state
            SET paused_at = COALESCE(paused_at, ?),
                pause_reason = CASE
                    WHEN paused_at IS NULL THEN 'restored_from_backup'
                    ELSE COALESCE(pause_reason, 'restored_from_backup')
                END,
                updated_at = ?
            WHERE enabled = 1
              AND plugin_id IN (SELECT id FROM user_plugins)
            """,
            (now, now),
        )
    if "plugin_cards" in tables:
        conn.execute("DELETE FROM plugin_cards")


def finalize_staged_database(
    staged: Path,
    *,
    post_stage_hook: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    """Finalize a staged, migrated database before saving the live DB or swapping files.

    Marks any in-flight `job_runs` rows as interrupted, pauses active MCP tokens with write
    permissions (`submit` or `propose`), pauses enabled alert webhooks and user-installed WASM
    plugins, clears cached plugin cards, and when `post_stage_hook` is provided, runs it inside a
    single IMMEDIATE transaction on the staged database.
    """
    _finish_running_jobs(staged)
    conn = sqlite3.connect(str(staged), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = datetime.now(UTC).isoformat()
            _pause_write_mcp_tokens(conn, now)
            _pause_alert_webhook(conn, now)
            _pause_user_plugins_and_clear_cards(conn, now)
            if post_stage_hook is not None:
                post_stage_hook(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def check_backup_file(source: Path, config: Config | None = None) -> None:
    """Check one backup file exactly as restore does, without changing it.

    Stages a private copy (with any `-wal`/`-journal` sidecar) and runs the same `_inspect` that
    `restore_database()` uses, so Data Health accepts only files restore would accept. Raises
    `RestoreError` when the file is missing, damaged, not a Chavanni database or too new.
    """
    source = source.expanduser()
    if not source.is_file():
        raise RestoreError(f"Backup file not found: {source}.")
    key = None
    from chavanni.core.storage_crypto import storage_key_for_db_path

    if config is not None:
        from chavanni.core.secrets import load_master_key
        from chavanni.core.storage_crypto import StorageKey

        try:
            key = StorageKey(load_master_key(config))
        except Exception:
            key = None
    if key is None:
        key = storage_key_for_db_path(source, create=False)
    with tempfile.TemporaryDirectory(prefix="chavanni-check-") as tmp:
        try:
            staged = _stage(source, Path(tmp), key=key)
        except OSError as exc:
            raise RestoreError(f"Could not copy {source} for checking ({exc}).") from exc
        _inspect(staged, source)
        staged_bytes = staged.read_bytes()
        from chavanni.core.storage_crypto import (
            StorageKeyError,
            db_has_encrypted_content,
            validate_key_against_db_bytes,
        )

        if key is None:
            if db_has_encrypted_content(staged_bytes):
                raise RestoreError(
                    "This backup contains encrypted data and needs this installation's master key."
                )
        else:
            try:
                validate_key_against_db_bytes(key, staged_bytes)
            except StorageKeyError as exc:
                raise RestoreError(
                    "This backup's encrypted data does not match this installation's master key."
                ) from exc


def _primary_code(exc: sqlite3.Error) -> int:
    return int(getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF


def _save_current(config: Config) -> tuple[Path | None, bool]:
    """Save the live database before it is replaced. Returns (where, checked).

    Only a live file that SQLite reports as corrupt / not a database, or whose copy fails the
    integrity check, is treated as damaged and copied as found. Anything else (permissions, a full
    disk, a lock held by another program) refuses the restore with nothing changed.
    """
    from chavanni.core.data_mode import guard_sample_write

    live = config.db_path
    if not live.exists():
        return None, False
    pre_dir = guard_sample_write(config, config.backups_dir / PRE_RESTORE_DIRNAME)
    stamp = _stamp()
    try:
        dest = _unique(pre_dir / f"chavanni-pre-restore-{stamp}.db")
        conn = sqlite3.connect(str(live), timeout=LOCK_TIMEOUT_SECONDS)
        try:
            write_checked_backup(conn, dest, busy_timeout=LOCK_TIMEOUT_SECONDS)
        finally:
            conn.close()
        return dest, True
    except BackupBusyError as exc:
        raise RestoreError(
            f"Could not save the current database before restoring: {exc} Is another program using "
            f"{live}? {_NOTHING_CHANGED}"
        ) from exc
    except BackupError:
        pass  # The copy failed its integrity check: the live database is damaged.
    except sqlite3.DatabaseError as exc:
        if _primary_code(exc) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise RestoreError(
                f"Could not save the current database before restoring ({exc}). {_NOTHING_CHANGED}"
            ) from exc
    except OSError as exc:
        raise RestoreError(
            f"Could not save the current database to {pre_dir} ({exc}). {_NOTHING_CHANGED}"
        ) from exc

    # Too damaged for a checked copy: keep the files exactly as found instead.
    try:
        raw_dir = _unique(pre_dir / f"chavanni-pre-restore-{stamp}-unverified")
        raw_dir.mkdir(parents=True)
        for suffix in ("", *_SIDECARS):
            src = _sidecar(live, suffix)
            if src.is_file():
                shutil.copy2(src, raw_dir / src.name)
        fsync_dir(raw_dir)
    except OSError as exc:
        raise RestoreError(
            f"The current database is damaged and could not be copied to {pre_dir} ({exc}). "
            f"{_NOTHING_CHANGED}"
        ) from exc
    return raw_dir, False


def _match_page_size(staged: Path, page_size: int) -> None:
    """Rewrite the private staged copy with `page_size`: SQLite cannot change a WAL database's
    page size through the backup API, so a backup made with another page size is converted first."""
    conn = sqlite3.connect(str(staged), isolation_level=None)
    try:
        if int(conn.execute("PRAGMA page_size").fetchone()[0]) == page_size:
            return
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(f"PRAGMA page_size = {int(page_size)}")
        conn.execute("VACUUM")  # keeps user_version and every row; only the page layout changes
        conn.execute("PRAGMA journal_mode = WAL")
        got = int(conn.execute("PRAGMA page_size").fetchone()[0])
        if got != page_size:
            raise RestoreError(
                f"Could not convert the backup to the live database's page size ({got} != {page_size}). "
                f"{_NOTHING_CHANGED}"
            )
    finally:
        conn.close()


def _replace_file(staged: Path, live: Path) -> None:
    """Swap the staged file into place when the live file is not a usable SQLite database."""
    conn = sqlite3.connect(str(staged))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in _SIDECARS:
        _sidecar(staged, suffix).unlink(missing_ok=True)
    with staged.open("rb+") as fh:
        os.fsync(fh.fileno())
    # Old -wal frames would be replayed onto the new file, so they must go before the rename.
    for suffix in _SIDECARS:
        _sidecar(live, suffix).unlink(missing_ok=True)
    os.replace(staged, live)
    fsync_dir(live.parent)


def _install(staged: Path, live: Path, *, live_existed: bool, live_damaged: bool) -> None:
    if live_damaged:
        # SQLite cannot open it, or it is corrupt: nothing can be using it through SQLite, and its
        # files were already copied aside, so swap the file itself.
        _replace_file(staged, live)
        return
    try:
        dst = sqlite3.connect(str(live), timeout=LOCK_TIMEOUT_SECONDS)
        try:
            if live_existed:
                _match_page_size(staged, int(dst.execute("PRAGMA page_size").fetchone()[0]))
            src = sqlite3.connect(str(staged))
            try:
                run_backup(src, dst, busy_timeout=LOCK_TIMEOUT_SECONDS)
            finally:
                src.close()
            dst.execute("PRAGMA journal_mode = WAL")
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            dst.close()
    except (sqlite3.DatabaseError, BackupBusyError) as exc:
        busy = isinstance(exc, BackupBusyError) or (
            isinstance(exc, sqlite3.DatabaseError)
            and _primary_code(exc) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        )
        hint = " Another program is holding a lock on the database." if busy else ""
        raise RestoreError(f"Could not write the backup into {live} ({exc}).{hint} {_NOTHING_CHANGED}") from exc


def restore_database(
    config: Config,
    source: Path,
    *,
    db_lock: DatabaseAccessLock | None = None,
    post_stage_hook: Callable[[sqlite3.Connection], None] | None = None,
) -> RestoreResult:
    """Replace the live database with `source` after checking it. See the module docstring."""
    source = source.expanduser()
    if source.is_dir():
        from chavanni.core.db.atomic_restore import restore_bundle_atomically

        return restore_bundle_atomically(
            config,
            source,
            db_lock=db_lock,
            post_stage_hook=post_stage_hook,
        )  # type: ignore[return-value]
    if not source.is_file():
        raise RestoreError(f"Backup file not found: {source}. {_NOTHING_CHANGED}")
    live = config.db_path
    if live.exists() and source.resolve() == live.resolve():
        raise RestoreError(f"{source} is the live database itself; choose a backup file. {_NOTHING_CHANGED}")

    config.ensure_dirs()
    lock_cm = db_lock.exclusive() if db_lock is not None else database_access_lock(config, exclusive=True)
    with lock_cm:
        with tempfile.TemporaryDirectory(dir=config.data_dir, prefix=".restore-") as tmp:
            from chavanni.core.secrets import (
                SecretKeyError,
                ensure_master_key,
                load_master_key,
                master_key_path,
            )
            from chavanni.core.storage_crypto import (
                BACKUP_MAGIC,
                StorageKey,
                StorageKeyError,
                db_has_encrypted_content,
                validate_key_against_db_bytes,
            )

            with source.open("rb") as head_fh:
                head = head_fh.read(len(BACKUP_MAGIC))
            restore_key: StorageKey | None = None
            if head.startswith(BACKUP_MAGIC):
                try:
                    restore_key = StorageKey(load_master_key(config))
                except SecretKeyError as exc:
                    raise RestoreError(
                        "This backup is encrypted and needs this installation's master key. "
                        f"Restore it on the original installation, or restore a full backup that "
                        f"contains the key. {_NOTHING_CHANGED}"
                    ) from exc
                try:
                    staged = _stage(source, Path(tmp), key=restore_key)
                except OSError as exc:
                    raise RestoreError(
                        f"Could not copy {source} for checking ({exc}). {_NOTHING_CHANGED}"
                    ) from exc
                source_version = _inspect(staged, source)
                try:
                    validate_key_against_db_bytes(restore_key, staged.read_bytes())
                except StorageKeyError as exc:
                    raise RestoreError(
                        "The backup's encrypted data does not match this installation's master "
                        f"key. {_NOTHING_CHANGED}"
                    ) from exc
            else:
                try:
                    staged = _stage(source, Path(tmp))
                except OSError as exc:
                    raise RestoreError(
                        f"Could not copy {source} for checking ({exc}). {_NOTHING_CHANGED}"
                    ) from exc
                source_version = _inspect(staged, source)
                staged_bytes = staged.read_bytes()
                has_encrypted = db_has_encrypted_content(staged_bytes)
                key_path = master_key_path(config)
                if has_encrypted:
                    if not key_path.exists() and not key_path.is_symlink():
                        raise RestoreError(
                            "This backup contains encrypted data and needs this installation's "
                            "master key. Restore it on the original installation, or use a full "
                            f"backup that contains the key. {_NOTHING_CHANGED}"
                        )
                    try:
                        restore_key = StorageKey(load_master_key(config))
                    except SecretKeyError as exc:
                        raise RestoreError(
                            "Could not read this installation's master key. "
                            f"{_NOTHING_CHANGED}"
                        ) from exc
                    try:
                        validate_key_against_db_bytes(restore_key, staged_bytes)
                    except StorageKeyError as exc:
                        raise RestoreError(
                            "This backup's encrypted data does not match this installation's "
                            f"master key. {_NOTHING_CHANGED}"
                        ) from exc
                elif key_path.exists() or key_path.is_symlink():
                    try:
                        restore_key = StorageKey(load_master_key(config))
                    except SecretKeyError as exc:
                        raise RestoreError(
                            "Could not read this installation's master key. "
                            f"{_NOTHING_CHANGED}"
                        ) from exc
                elif source_version < SCHEMA_VERSION:
                    restore_key = StorageKey(ensure_master_key(config))
            if source_version < SCHEMA_VERSION:
                try:
                    migrate(staged, backup=False, report_path=live, storage_key=restore_key)
                except MigrationError as exc:
                    raise RestoreError(
                        f"{source} has schema version {source_version} and could not be upgraded to "
                        f"{SCHEMA_VERSION}: {exc} {_NOTHING_CHANGED}"
                    ) from exc
            finalize_staged_database(staged, post_stage_hook=post_stage_hook)

            saved, verified = _save_current(config)
            _install(
                staged,
                live,
                live_existed=saved is not None,
                live_damaged=saved is not None and not verified,
            )

        # The file, its WAL files and the saved copies were written under the caller's umask.
        config.tighten_permissions()
        conn = connect_rw(live)
        try:
            problems = integrity_problems(conn)
            restored_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
        if problems:
            raise RestoreError(
                f"The restored database failed its integrity check: {'; '.join(problems)}. "
                f"The database as it was before the restore is saved at {saved}."
            )

    return RestoreResult(
        source=source,
        source_version=source_version,
        restored_version=restored_version,
        saved_current=saved,
        saved_current_verified=verified,
    )
