"""Schema migration runner using PRAGMA user_version.

Safety rules:

- Before an existing database is upgraded, a checked copy is written to
  `backups/pre-migration/chavanni-v<old>-to-v<new>-<IST timestamp>.db`. A brand-new database
  (no tables, `user_version` 0) is not backed up. A SHA-256 fingerprint of the database files is
  stored next to the copy (`.db.fingerprint`); when a later attempt finds the database unchanged
  since that copy (for example a service restart loop around a failing migration) it reuses the
  copy instead of writing another one, after checking that the copy still passes
  `PRAGMA integrity_check` and is at the expected version (a damaged copy is logged, loses its
  fingerprint and is replaced by a new copy; the damaged file itself is kept). Fingerprint files for
  every version the database has moved past are removed after each run, so none are left once the
  upgrade succeeds.
- The fingerprint and the copy are taken while the migration connection holds the write lock
  (`BEGIN IMMEDIATE`), and that same transaction then runs the first migration, so the copy is exactly
  the state the migration starts from. If another process holds the write lock for longer than
  `LOCK_TIMEOUT_SECONDS` (typically another `chavanni` command inside the same slow migration),
  `migrate()` gives up with `MigrationBusyError` before hashing or copying anything, instead of
  fingerprinting that process's unfinished WAL and writing another full copy.
- Each numbered migration runs inside one `BEGIN IMMEDIATE` transaction together with its
  `PRAGMA user_version` bump. If any statement fails, the whole migration is rolled back and the
  database stays at the previous version, unchanged and usable.
- Foreign keys are switched off on the migration connection (outside the transaction, which is the
  only place SQLite honours it), so SQLite's documented table-rebuild procedure works. Inside each
  migration's transaction the runner runs `PRAGMA foreign_key_check` before the first statement and
  again before COMMIT. Only violations the migration added roll it back; rows that already broke a
  foreign key (for example orphans left by edits in the `sqlite3` shell, which has foreign keys off
  by default) are logged as a warning naming the rows, and left as they are. A violating row is
  identified by its table, parent table and the values of its foreign-key columns, not by rowid, so
  a table rebuild that renumbers rows still recognises an old orphan; a migration that renames such
  a table or column is treated as adding a violation and is rolled back.
- Because foreign keys are off, `ON DELETE` / `ON UPDATE` actions (`CASCADE`, `SET NULL`,
  `SET DEFAULT`) do NOT fire inside a migration. A migration that deletes or re-keys parent rows must
  update or delete the child rows itself; otherwise the closing `foreign_key_check` finds the new
  orphans and rolls the migration back.
- Migration files must not contain transaction control (`BEGIN`, `COMMIT`, `END`,
  `ROLLBACK`, `SAVEPOINT`, `RELEASE`), statements SQLite refuses inside a transaction
  (`VACUUM`, `PRAGMA journal_mode`) or `PRAGMA foreign_keys` (the runner handles it). Those are
  rejected before anything runs.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from chavanni.core.clock import now_ist
from chavanni.core.db.backup import BackupError, integrity_problems, write_checked_backup
from chavanni.core.db.connect import (
    SCHEMA_VERSION,
    DatabaseNeedsRecoveryError,
    has_sidecars,
    run_read_only,
)
from chavanni.core.permissions import ensure_private_dir, private_database_files, private_file

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
PRE_MIGRATION_DIRNAME = "pre-migration"

_FORBIDDEN_KEYWORDS = {"BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE", "VACUUM"}
_LEADING_COMMENTS = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.DOTALL)
_JOURNAL_MODE = re.compile(r"\APRAGMA\s+(?:\w+\s*\.\s*)?journal_mode\b", re.IGNORECASE)
_FOREIGN_KEYS = re.compile(r"\APRAGMA\s+(?:\w+\s*\.\s*)?foreign_keys\b", re.IGNORECASE)
FINGERPRINT_SUFFIX = ".fingerprint"
_BACKUP_NAME = re.compile(r"\Achavanni-v(\d+)-to-v(\d+)-")
# How long the migration connection waits for another connection's lock (busy timeout).
LOCK_TIMEOUT_SECONDS = 5.0

log = logging.getLogger(__name__)


class MigrationError(RuntimeError):
    """Raised when migrations cannot be applied. The database is left at a known version."""


def split_statements(script: str) -> list[str]:
    """Split a SQL script into complete statements (trigger bodies and quoted `;` stay intact)."""
    statements: list[str] = []
    current = ""
    for part in script.split(";"):
        current += part + ";"
        if sqlite3.complete_statement(current):
            statements.append(current)
            current = ""
    # The final `+ ";"` was synthetic: drop a trailing fragment that is only whitespace/comments.
    if current.strip(" \t\r\n;") and _LEADING_COMMENTS.sub("", current[:-1]).strip():
        statements.append(current[:-1])
    return [s for s in statements if _LEADING_COMMENTS.sub("", s).strip(" \t\r\n;")]


def check_statement_allowed(statement: str, filename: str) -> None:
    """Reject statements that would break the one-transaction-per-migration guarantee."""
    body = _LEADING_COMMENTS.sub("", statement).lstrip()
    first = re.match(r"[A-Za-z]+", body)
    keyword = first.group(0).upper() if first else ""
    if keyword in _FORBIDDEN_KEYWORDS or _JOURNAL_MODE.match(body):
        shown = " ".join(body.split())[:60]
        raise MigrationError(
            f"Migration {filename} contains `{shown}`. Migrations run inside one transaction, so they "
            "must not use BEGIN/COMMIT/END/ROLLBACK/SAVEPOINT/RELEASE, VACUUM or PRAGMA journal_mode. "
            "Nothing was applied."
        )
    if _FOREIGN_KEYS.match(body):
        raise MigrationError(
            f"Migration {filename} contains `PRAGMA foreign_keys`. SQLite ignores it inside a "
            "transaction; the migration runner already turns foreign keys off for every migration and "
            "runs PRAGMA foreign_key_check before committing. Remove the line. Nothing was applied."
        )


class ForeignKeyCheckError(MigrationError):
    """A migration left rows that break a foreign key; it was rolled back."""


class MigrationBusyError(MigrationError):
    """Another connection held the write lock too long; nothing was backed up or applied."""


@dataclass(frozen=True, slots=True)
class DatabaseInspection:
    """What a read-only look at a database file can tell without creating or changing anything."""

    exists: bool
    version: int
    # Missing, or an empty SQLite file with user_version 0 and no tables (as migrate() treats it).
    is_new: bool


# (child table, parent table, foreign-key columns, their values) -> how a violation is matched
# before and after a migration; the shown text names the row by table and rowid only.
_FkKey = tuple[str, str, tuple[str, ...], tuple[object, ...]]


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _fk_violations(conn: sqlite3.Connection) -> tuple[Counter[_FkKey], dict[_FkKey, list[str]]]:
    """Current `PRAGMA foreign_key_check` rows, keyed independently of rowids."""
    counts: Counter[_FkKey] = Counter()
    shown: dict[_FkKey, list[str]] = {}
    fk_cols: dict[str, dict[int, tuple[str, ...]]] = {}
    for table, rowid, parent, fkid in conn.execute("PRAGMA foreign_key_check").fetchall():
        if table not in fk_cols:
            by_id: dict[int, list[tuple[int, str]]] = {}
            for r in conn.execute(f"PRAGMA foreign_key_list({_quote(table)})"):
                by_id.setdefault(int(r[0]), []).append((int(r[1]), str(r[3])))
            fk_cols[table] = {i: tuple(col for _, col in sorted(cols)) for i, cols in by_id.items()}
        cols = fk_cols[table].get(int(fkid), ())
        values: tuple[object, ...] = (int(fkid),)
        if rowid is not None and cols:
            row = conn.execute(
                f"SELECT {', '.join(_quote(c) for c in cols)} FROM {_quote(table)} WHERE rowid = ?", (rowid,)
            ).fetchone()
            if row is not None:
                values = tuple(row)
        key: _FkKey = (table, parent, cols, values)
        counts[key] += 1
        shown.setdefault(key, []).append(f"{table} row {rowid} -> {parent}")
    return counts, shown


def _describe(rows: list[str], limit: int = 5) -> str:
    more = f"; and {len(rows) - limit} more" if len(rows) > limit else ""
    return "; ".join(rows[:limit]) + more


def _pending(current: int, migrations_dir: Path) -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    for sql_file in sorted(migrations_dir.glob("*.sql")):
        version = int(sql_file.name.split("_", 1)[0])
        if version > current:
            found.append((version, sql_file))
    return sorted(found)


def _is_new_database(conn: sqlite3.Connection, current: int) -> bool:
    if current != 0:
        return False
    return conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_HEADER_BYTES = 100
# SQLite stores its schema version as a 4-byte big-endian integer at byte offset 60.
_USER_VERSION_OFFSET = 60


def _not_a_database(db_path: Path) -> MigrationError:
    return MigrationError(
        f"Database {db_path} is not a valid Chavanni database (not a SQLite format 3 file). "
        "Nothing was changed."
    )


def _stat_key(st: os.stat_result) -> tuple[int, int, int]:
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _read_stable_header(db_path: Path) -> tuple[os.stat_result, bytes] | None:
    """Read the first 100 bytes twice with stable stats, or None if the file may be changing.

    Only safe when no `-wal`, `-shm` or `-journal` exists: the header on disk is then
    authoritative. Reading the first 100 bytes creates no files and does not invoke SQLite.
    The stat before and after must match so a concurrent write or replacement falls back to
    the SQLite read path.
    """
    try:
        before = db_path.stat()
        with db_path.open("rb") as fh:
            header = fh.read(_SQLITE_HEADER_BYTES)
            middle = db_path.stat()
            fh.seek(0)
            header_again = fh.read(_SQLITE_HEADER_BYTES)
        after = db_path.stat()
    except OSError as exc:
        raise MigrationError(
            f"Could not read database {db_path}: {exc}. Nothing was changed."
        ) from exc
    if (
        header != header_again
        or _stat_key(before) != _stat_key(middle)
        or _stat_key(middle) != _stat_key(after)
        or has_sidecars(db_path)
    ):
        return None
    return after, header


def _decode_user_version(header: bytes) -> int:
    # SQLite's PRAGMA user_version is a signed 32-bit integer.
    return int.from_bytes(header[_USER_VERSION_OFFSET : _USER_VERSION_OFFSET + 4], "big", signed=True)


def _sqlite_inspection_error(db_path: Path, exc: sqlite3.Error) -> MigrationError:
    message = str(exc)
    if message.startswith("Could not read "):
        # run_read_only() already names the path, explains the cause and gives the safe next step.
        return MigrationError(message)
    return MigrationError(f"Could not open database {db_path}: {message}. Nothing was changed.")


def _is_wal_mode(header: bytes) -> bool:
    """True when the SQLite header's file format read/write versions (bytes 18 and 19) say WAL."""
    return len(header) >= 20 and (header[18] == 2 or header[19] == 2)


def _inspect_header(db_path: Path) -> DatabaseInspection | None:
    """Read the schema version from the SQLite header, or None if the file may be changing."""
    snapshot = _read_stable_header(db_path)
    if snapshot is None:
        return None
    before, header = snapshot
    if before.st_size == 0:
        return DatabaseInspection(exists=True, version=0, is_new=True)
    if (
        len(header) < _SQLITE_HEADER_BYTES
        or not header.startswith(_SQLITE_MAGIC)
        or before.st_size < 512
    ):
        raise _not_a_database(db_path)
    version = _decode_user_version(header)
    if version != 0:
        return DatabaseInspection(exists=True, version=version, is_new=False)
    # Version 0 can be a brand-new database or one with stray tables; count the schema with a
    # one-shot read. `_read_stable_header()` above confirmed no sidecar exists, so count with
    # `immutable=1` to leave no `-shm`/`-wal` beside a synthetic v0 WAL file in a writable folder;
    # the header and stat are re-checked below, and a SQLite error, change or sidecar falls back.
    try:
        tables = run_read_only(
            db_path,
            lambda conn: int(conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]),
            check_version=False,
            immutable_if_clean=True,
        )
    except DatabaseNeedsRecoveryError as exc:
        raise MigrationError(str(exc)) from exc
    except sqlite3.Error as exc:
        # A concurrent writer can change the pages being counted under the immutable read and
        # make SQLite raise DatabaseError. If the file changed (or a sidecar appeared), let the
        # locked SQLite read path read the current state instead of refusing a passing race.
        again = _read_stable_header(db_path)
        if again is None or _stat_key(again[0]) != _stat_key(before) or again[1] != header:
            return None
        # The file did not change, so this is not a race. A rollback-journal file can still be
        # re-read with plain `?mode=ro`, which creates nothing. A WAL-mode file must not be: that
        # open would leave `-shm`/`-wal` beside it in a writable folder, so refuse as it stands.
        if not _is_wal_mode(header):
            return None
        raise _sqlite_inspection_error(db_path, exc) from exc
    # Re-check the header after counting tables: if a concurrent v0 -> vN migration committed in
    # between (or a sidecar appeared), fall back to the SQLite read path so the caller sees its
    # new version instead of a stale version 0 inspection.
    again = _read_stable_header(db_path)
    if again is None:
        return None
    after, header_again = again
    if (
        after.st_size < 512
        or len(header_again) < _SQLITE_HEADER_BYTES
        or not header_again.startswith(_SQLITE_MAGIC)
        or header_again != header
        or _stat_key(after) != _stat_key(before)
        or _decode_user_version(header_again) != 0
    ):
        return None
    return DatabaseInspection(exists=True, version=0, is_new=tables == 0)


def _inspect_with_sqlite(db_path: Path) -> DatabaseInspection:
    """Read version and schema with plain `?mode=ro` (required when sidecars may exist)."""

    def read(conn: sqlite3.Connection) -> tuple[int, int]:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = int(conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0])
        return version, tables

    try:
        version, tables = run_read_only(
            db_path, read, check_version=False, allow_immutable=False
        )
    except DatabaseNeedsRecoveryError as exc:
        raise MigrationError(str(exc)) from exc
    except sqlite3.Error as exc:
        raise _sqlite_inspection_error(db_path, exc) from exc
    return DatabaseInspection(exists=True, version=version, is_new=version == 0 and tables == 0)


def inspect_database(db_path: Path) -> DatabaseInspection:
    """Inspect a database file read-only, without creating it, a lock, or any sidecar changes.

    With no `-wal`/`-shm`/`-journal` beside it, the schema version is read from the SQLite file
    header (no SQLite connection and no files created). If any sidecar exists, or the header read
    races a change, plain `?mode=ro` is used so SQLite sees live WAL frames and recovery state; a
    hot rollback journal that read-only SQLite cannot recover is refused with a clear message.
    """
    if not db_path.exists():
        return DatabaseInspection(exists=False, version=0, is_new=True)
    if not db_path.is_file():
        raise MigrationError(f"Database path {db_path} is not a regular file. Nothing was changed.")
    if not has_sidecars(db_path):
        from_header = _inspect_header(db_path)
        if from_header is not None:
            return from_header
    return _inspect_with_sqlite(db_path)


_WAL_HEADER_BYTES = 32
_WAL_FRAME_HEADER_BYTES = 24


def _fingerprint(side: sqlite3.Connection, db_path: Path) -> str | None:
    """SHA-256 of the committed database content as stored on disk, or None if it cannot be known.

    Must be called while another connection holds the write lock, so nothing can commit meanwhile.
    A PASSIVE checkpoint (which works alongside a writer and never waits) folds the committed WAL
    frames into the main file and reports how many committed frames the WAL holds. Bytes past those
    frames are left over from transactions that rolled back (for example another process's failed
    migration) and are not part of the database, so they are never hashed. If a reader kept some
    committed frames from being folded in, those frames are hashed too, so the fingerprint can only
    become stricter, never looser.

    If the checkpoint could not run (another connection holds the checkpoint lock, e.g. a
    `wal_checkpoint(TRUNCATE)` from the sqlite3 shell or Litestream waiting for our write lock, which
    SQLite reports as `(1, -1, -1)`), the number of committed WAL frames is unknown, and so is
    whether the main file alone is the whole database. Then None is returned: no earlier copy is
    reused and the fresh copy gets no fingerprint, so a stale copy is never named as the safe one.
    """
    busy, wal_frames, folded = side.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    if busy or wal_frames < 0 or folded < 0:
        return None
    page_size = int(side.execute("PRAGMA page_size").fetchone()[0])
    h = hashlib.sha256()
    parts: list[tuple[Path, int | None]] = [(db_path, None)]
    if wal_frames > 0 and folded < wal_frames:
        wal_bytes = _WAL_HEADER_BYTES + wal_frames * (_WAL_FRAME_HEADER_BYTES + page_size)
        parts.append((db_path.with_name(db_path.name + "-wal"), wal_bytes))
    for path, limit in parts:
        h.update(path.name.encode() + b"\0")
        remaining = limit
        with path.open("rb") as fh:
            while remaining is None or remaining > 0:
                chunk = fh.read(1 << 20 if remaining is None else min(1 << 20, remaining))
                if not chunk:
                    break
                h.update(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
    return h.hexdigest()


def _fingerprint_file(backup: Path) -> Path:
    return backup.with_name(backup.name + FINGERPRINT_SUFFIX)


def _backup_problem(candidate: Path, version: int, key=None) -> str | None:
    """Why an existing backup copy can no longer be trusted, or None if it is intact."""
    from chavanni.core.storage_crypto import BACKUP_MAGIC, decrypt_backup_bytes

    try:
        raw = candidate.read_bytes()
    except OSError as exc:
        return str(exc)
    try:
        if raw.startswith(BACKUP_MAGIC):
            if key is None:
                return "it is encrypted with an installation key that is unavailable"
            try:
                raw = decrypt_backup_bytes(key, raw)
            except Exception as exc:
                return f"it could not be decrypted ({exc})"
        data = bytearray(raw)
        if len(data) >= 20 and data[18] == 2 and data[19] == 2:
            data[18] = 1
            data[19] = 1
        bconn = sqlite3.connect(":memory:")
        try:
            bconn.deserialize(bytes(data))
            problems = integrity_problems(bconn)
            if problems:
                return "integrity_check: " + "; ".join(problems)
            found = int(bconn.execute("PRAGMA user_version").fetchone()[0])
            if found != version:
                return f"it is at schema version {found}, not {version}"
            return None
        finally:
            bconn.close()
    except (sqlite3.Error, ValueError) as exc:
        return str(exc)


def _reusable_backup(backups_dir: Path, old: int, new: int, fingerprint: str, key=None) -> Path | None:
    """An earlier checked `v<old>-to-v<new>` copy taken when the database looked exactly like now.

    The copy is checked again before it is reused; one that fails is logged and loses its
    fingerprint (the file itself is kept), so a fresh copy is written instead.
    """
    for candidate in sorted((backups_dir / PRE_MIGRATION_DIRNAME).glob(f"chavanni-v{old}-to-v{new}-*.db")):
        marker = _fingerprint_file(candidate)
        try:
            if not candidate.is_file() or marker.read_text(encoding="utf-8").strip() != fingerprint:
                continue
        except OSError:
            continue
        problem = _backup_problem(candidate, old, key)
        if problem is None:
            if key is not None:
                from chavanni.core.storage_crypto import BACKUP_MAGIC, encrypt_backup_bytes

                raw = candidate.read_bytes()
                if not raw.startswith(BACKUP_MAGIC):
                    _atomic_write_private(candidate, encrypt_backup_bytes(key, raw))
            return candidate
        log.warning(
            "The pre-migration backup %s no longer passes its check (%s). It is kept but will not be "
            "reused; a new backup is being written.",
            candidate,
            problem,
        )
        marker.unlink(missing_ok=True)
    return None


def _drop_stale_fingerprints(backups_dir: Path, reached: int) -> None:
    """Delete fingerprints of `v<old>-to-...` copies for every `old` the database has moved past.

    The backup copies themselves are kept; only the markers that would offer them for reuse go.
    """
    pre = backups_dir / PRE_MIGRATION_DIRNAME
    try:
        if not pre.is_dir():
            return
        for marker in pre.glob(f"chavanni-v*-to-v*.db{FINGERPRINT_SUFFIX}"):
            m = _BACKUP_NAME.match(marker.name)
            if m and int(m.group(1)) < reached:
                marker.unlink(missing_ok=True)
    except OSError:
        pass  # a stale marker can only ever match a byte-identical older database; harmless


def _is_locked(exc: sqlite3.OperationalError) -> bool:
    return getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or (
        "locked" in str(exc)
    )


def _pre_migration_backup(
    conn: sqlite3.Connection,
    db_path: Path,
    backups_dir: Path,
    old: int,
    new: int,
    key=None,
) -> Path | None:
    """Take (or reuse) the pre-migration copy. On return `conn` holds the write lock (an open
    `BEGIN IMMEDIATE`), so the first migration starts from exactly the state that was copied.

    The write lock is taken first. If another connection holds it for longer than
    `LOCK_TIMEOUT_SECONDS`, `MigrationBusyError` is raised before anything is hashed or copied.
    Returns None, with the transaction still open, if another process already moved the database
    past `old`; the per-migration version re-check then skips the work it already did.
    """
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if not _is_locked(exc):
            raise
        raise MigrationBusyError(
            "Another process is writing to the database (most likely another `chavanni` command "
            f"running the same migration) and held the lock for more than {LOCK_TIMEOUT_SECONDS:g}s. "
            "Nothing was backed up or applied; try again once it has finished."
        ) from exc
    # A second connection does the checkpoint and the copy: SQLite refuses both on a connection that
    # is inside a write transaction. It reads the committed state, which nobody can change while
    # `conn` holds the write lock.
    side: sqlite3.Connection | None = None
    try:
        actual = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if actual >= new:
            return None
        if actual != old:
            # Another process moved the database past the version this run started from. If
            # migrations still remain, back up exactly the intermediate state we are about to
            # change, under its real version, instead of skipping the backup entirely.
            old = actual
        side = sqlite3.connect(str(db_path), autocommit=True, timeout=LOCK_TIMEOUT_SECONDS)
        side.execute(f"PRAGMA busy_timeout = {int(LOCK_TIMEOUT_SECONDS * 1000)}")
        fingerprint = _fingerprint(side, db_path)
        if fingerprint is None:
            log.warning(
                "Could not checkpoint the WAL to fingerprint the database (another connection "
                "holds the checkpoint lock). Writing a fresh pre-migration backup without a "
                "fingerprint; byte-identical copies in the same migration range are deduplicated."
            )
        else:
            reused = _reusable_backup(backups_dir, old, new, fingerprint, key)
            if reused is not None:
                return reused
        return _write_pre_migration_copy(side, backups_dir, old, new, fingerprint, key)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        if side is not None:
            side.close()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _identical_pre_migration_copy(
    backups_dir: Path, old: int, new: int, dest: Path, digest: str, size: int
) -> Path | None:
    """An existing intact copy with exactly the bytes just written, if there is one."""
    prefix = f"chavanni-v{old}-to-v{new}-"
    for candidate in sorted((backups_dir / PRE_MIGRATION_DIRNAME).glob(f"{prefix}*.db")):
        if candidate == dest or not candidate.is_file():
            continue
        try:
            if candidate.stat().st_size != size or _file_sha256(candidate) != digest:
                continue
        except OSError:
            continue
        if _backup_problem(candidate, old) is None:
            return candidate
    return None


def _write_pre_migration_copy(
    src: sqlite3.Connection,
    backups_dir: Path,
    old: int,
    new: int,
    fingerprint: str | None,
    key=None,
) -> Path:
    stamp = now_ist().strftime("%Y%m%dT%H%M%S")
    base = backups_dir / PRE_MIGRATION_DIRNAME / f"chavanni-v{old}-to-v{new}-{stamp}.db"
    dest = base
    n = 1
    while dest.exists():
        n += 1
        dest = base.with_name(f"{base.stem}-{n}{base.suffix}")
    copied_version = write_checked_backup(src, dest, key=key)
    if copied_version != old:  # cannot happen while the write lock is held; never name a wrong copy
        dest.unlink(missing_ok=True)
        raise BackupError(f"the copy is at schema version {copied_version}, expected {old}")
    if fingerprint is None:
        # The checkpoint lock was held, so no earlier copy could be offered for reuse. After
        # writing, remove the fresh copy again when its bytes equal an intact older copy in the
        # same range: retries while the lock is held keep one backup, not one per attempt.
        try:
            digest = _file_sha256(dest)
            size = dest.stat().st_size
            existing = _identical_pre_migration_copy(backups_dir, old, new, dest, digest, size)
        except OSError:
            existing = None
        if existing is not None and key is None:
            dest.unlink(missing_ok=True)
            return existing
        return dest  # state unknown: never offer this copy for reuse
    marker = _fingerprint_file(dest)
    tmp_marker = marker.with_name(f".{marker.name}.tmp")
    tmp_marker.write_text(fingerprint + "\n", encoding="utf-8")
    private_file(tmp_marker)
    tmp_marker.replace(marker)
    return dest


def _protect_json_value(text: str, key) -> tuple[str, bool]:
    import json

    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return text, False
    protected_obj = key.protect_obj(value)
    if protected_obj == value:
        return text, False
    protected = json.dumps(protected_obj)
    return protected, True


def _migrate_pan_privacy(conn: sqlite3.Connection, key) -> None:
    """Convert a v8 database's plaintext PANs/history to the encrypted v9 representation."""
    from chavanni.core.ledger.user_actions import action_checksum, commit_checksum, content_checksum
    from chavanni.core.secrets import mask_pan
    from chavanni.core.storage_crypto import PAN_EXACT, PAN_PATTERN, mask_pan_text

    old_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    trigger = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_account_links_account_changed'"
    ).fetchone()
    if trigger is not None and trigger[0]:
        conn.execute("DROP TRIGGER trg_account_links_account_changed")
    try:
        legacy = conn.execute(
            "SELECT pan FROM pans WHERE pan_enc IS NULL AND pan IS NOT NULL AND pan != ''"
        ).fetchall()
        for row in legacy:
            old = str(row[0])
            if not PAN_EXACT.fullmatch(old.upper()):
                continue
            full = old.upper()
            token = key.pan_token(full)
            conn.execute(
                "UPDATE accounts SET owner_pan = ? WHERE owner_pan = ?", (token, old)
            )
            conn.execute(
                "UPDATE skipped_conflicts SET pan = ? WHERE pan = ?", (token, old)
            )
            conn.execute(
                "UPDATE pans SET pan = ?, pan_masked = ?, pan_enc = ? WHERE pan = ?",
                (token, mask_pan(full), key.encrypt_pan(token, full), old),
            )
        # Mapped imports may have put a PAN into an account's external_id; replace it with the
        # keyed token so it cannot leak and future matching stays deterministic.
        for row in conn.execute("SELECT id, external_id FROM accounts").fetchall():
            ext = str(row["external_id"] or "")
            if PAN_PATTERN.search(ext):
                cleaned = PAN_PATTERN.sub(
                    lambda match: key.pan_token(match.group(0).upper()), ext
                )
                conn.execute(
                    "UPDATE accounts SET external_id = ? WHERE id = ?",
                    (cleaned, int(row["id"])),
                )
        # The same scrub for identifiers saved with skipped conflict decisions.
        for row in conn.execute(
            "SELECT id, account_external_id FROM skipped_conflicts"
        ).fetchall():
            ext = str(row["account_external_id"] or "")
            if PAN_PATTERN.search(ext):
                cleaned = PAN_PATTERN.sub(
                    lambda match: key.pan_token(match.group(0).upper()), ext
                )
                conn.execute(
                    "UPDATE skipped_conflicts SET account_external_id = ? WHERE id = ?",
                    (cleaned, int(row["id"])),
                )
        # Any stray PAN-shaped conflict owner not present in pans (orphan) is tokenised too.
        for row in conn.execute(
            "SELECT id, pan FROM skipped_conflicts WHERE pan IS NOT NULL AND pan != ''"
        ).fetchall():
            value = str(row[1])
            if PAN_EXACT.fullmatch(value.upper()):
                full = value.upper()
                token = key.pan_token(full)
                conn.execute("UPDATE skipped_conflicts SET pan = ? WHERE id = ?", (token, row[0]))

        for row in conn.execute(
            "SELECT seq, import_file_id, instruments, content, content_sha, checksum FROM import_commits"
        ).fetchall():
            old_text = str(row["content"])
            if content_checksum(old_text) != str(row["content_sha"]) or commit_checksum(
                int(row["seq"]),
                int(row["import_file_id"]),
                str(row["instruments"]),
                str(row["content_sha"]),
            ) != str(row["checksum"]):
                raise MigrationError(
                    "Saved import history is damaged; refusing to rewrite it. "
                    "Nothing was changed."
                )
            new_text, changed = _protect_json_value(old_text, key)
            if not changed:
                continue
            new_sha = content_checksum(new_text)
            new_checksum = commit_checksum(
                int(row["seq"]), int(row["import_file_id"]), str(row["instruments"]), new_sha
            )
            conn.execute(
                "UPDATE import_commits SET content = ?, content_sha = ?, checksum = ? WHERE seq = ?",
                (new_text, new_sha, new_checksum, int(row["seq"])),
            )
        for row in conn.execute(
            "SELECT seq, after_commit, kind, instrument_id, content, content_sha, checksum FROM user_actions"
        ).fetchall():
            old_text = str(row["content"])
            if content_checksum(old_text) != str(row["content_sha"]) or action_checksum(
                int(row["seq"]),
                int(row["after_commit"]),
                str(row["kind"]),
                row["instrument_id"],
                str(row["content_sha"]),
            ) != str(row["checksum"]):
                raise MigrationError(
                    "Saved user actions are damaged; refusing to rewrite them. "
                    "Nothing was changed."
                )
            new_text, changed = _protect_json_value(old_text, key)
            if not changed:
                continue
            new_sha = content_checksum(new_text)
            new_checksum = action_checksum(
                int(row["seq"]), int(row["after_commit"]), str(row["kind"]), row["instrument_id"], new_sha
            )
            conn.execute(
                "UPDATE user_actions SET content = ?, content_sha = ?, checksum = ? WHERE seq = ?",
                (new_text, new_sha, new_checksum, int(row["seq"])),
            )
        for table, cols in (
            ("review_items", ("payload_json", "owner_choices_json", "sources_json", "applied_result_json")),
        ):
            for row in conn.execute(f"SELECT id, {', '.join(cols)} FROM {table}").fetchall():
                updates = []
                params: list[object] = []
                for col in cols:
                    text = row[col]
                    if text is None:
                        continue
                    new_text, changed = _protect_json_value(str(text), key)
                    if changed:
                        updates.append(f"{col} = ?")
                        params.append(new_text)
                if updates:
                    params.append(int(row["id"]))
                    conn.execute(f"UPDATE {table} SET {', '.join(updates)} WHERE id = ?", params)
        for row in conn.execute(
            "SELECT review_item_id, content_blob FROM review_item_files"
        ).fetchall():
            blob = bytes(row["content_blob"])
            if blob and not blob.startswith(b"CHAVANNI-BLOB-V1\n"):
                conn.execute(
                    "UPDATE review_item_files SET content_blob = ? WHERE review_item_id = ?",
                    (key.encrypt_blob(blob), int(row["review_item_id"])),
                )
        # Display-only text columns: mask PAN-shaped text in place.
        for table, cols in (
            ("import_files", ("filename", "summary")),
            ("review_items", ("title", "summary", "producer_label", "error")),
            ("review_item_files", ("filename",)),
            ("alerts", ("title", "body", "link")),
            ("job_runs", ("summary", "error")),
            ("column_mappings", ("mapping_json",)),
            ("broker_recipes", ("toml_text",)),
        ):
            for row in conn.execute(f"SELECT rowid AS rid, {', '.join(cols)} FROM {table}"):
                updates = []
                params: list[object] = []
                for col in cols:
                    value = row[col]
                    if not isinstance(value, str) or not value:
                        continue
                    masked = mask_pan_text(value)
                    if masked != value:
                        updates.append(f"{col} = ?")
                        params.append(masked)
                if updates:
                    params.append(int(row["rid"]))
                    conn.execute(
                        f"UPDATE {table} SET {', '.join(updates)} WHERE rowid = ?", params
                    )
        # Old action account-state snapshots held plaintext PANs; hydrate maps them through
        # pan_db_value on replay, so no extra rewrite is needed.
        # Mark page cleanup pending inside this same transaction, so a crash before the
        # VACUUM/checkpoint/file sweep below can always resume it on the next run.
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, '1', ?)",
            (PAN_CLEANUP_MARKER, now_ist().isoformat()),
        )
    finally:
        if trigger is not None and trigger[0]:
            conn.execute(str(trigger[0]))
        conn.row_factory = old_factory


def _apply_one(
    conn: sqlite3.Connection,
    version: int,
    sql_file: Path,
    statements: list[str],
    preexisting: list[str] | None = None,
    key=None,
) -> bool:
    """Apply one migration atomically. Returns False if another process already applied it.

    Continues the transaction `conn` already holds (the one the pre-migration backup was taken
    under), or opens its own. Rows that broke foreign keys before the migration are appended to
    `preexisting` (if given) and do not fail it; only violations the migration adds do.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-read under the write lock: a concurrent `chavanni` start may have migrated already.
        if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= version:
            conn.execute("ROLLBACK")
            return False
        before, before_shown = _fk_violations(conn)
        if preexisting is not None and before:
            preexisting[:] = [row for rows in before_shown.values() for row in rows]
        for stmt in statements:
            conn.execute(stmt)
        if version == 9 and key is not None:
            _migrate_pan_privacy(conn, key)
        after, after_shown = _fk_violations(conn)
        added = after - before
        if added:
            new_rows = [row for key, n in added.items() for row in after_shown[key][-n:]]
            already = (
                f" The database already had {sum(before.values())} such row(s) before this migration; "
                "those are not blamed on it"
                if before
                else ""
            )
            raise ForeignKeyCheckError(
                f"it leaves new rows that break foreign keys ({_describe(new_rows)}).{already}"
            )
        conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _create_private_file(path: Path) -> None:
    """Create an empty database file as 0600 so it is never readable by others, even briefly."""
    if not path.exists():
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))


def recover_hot_journal(db_path: Path) -> None:
    """Open read-write once so SQLite rolls back a hot `-journal` left by a crashed writer.

    Only `chavanni migrate` calls this (after interactive confirmation or with `--yes`); inspect
    and listing reads never recover a journal themselves.
    """
    try:
        conn = sqlite3.connect(str(db_path), autocommit=True, timeout=LOCK_TIMEOUT_SECONDS)
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(LOCK_TIMEOUT_SECONDS * 1000)}")
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise MigrationError(
            f"Could not recover database {db_path}: {exc}. Nothing was changed."
        ) from exc


def migrate(
    db_path: Path,
    *,
    backups_dir: Path | None = None,
    backup: bool = True,
    report_path: Path | None = None,
    used_backup: list[Path] | None = None,
    storage_key=None,
) -> int:
    """Ensure WAL mode and apply pending numbered SQL migrations, each in its own transaction.

    `backups_dir` defaults to `<db dir>/backups` (the same place as `Config.backups_dir`).
    `backup=False` skips the pre-migration copy; only for throwaway copies (restore staging).
    `report_path` is the database named in warnings (default `db_path`); restore passes the live
    path, because the staging copy it migrates is deleted afterwards.
    If `used_backup` is given, the path of the pre-migration backup actually used (new or reused)
    is appended to it.
    """
    ensure_private_dir(db_path.parent)
    backups_root = backups_dir if backups_dir is not None else db_path.parent / "backups"
    _create_private_file(db_path)
    # autocommit=True: the sqlite3 module never opens or commits transactions on its own, so the
    # explicit BEGIN/COMMIT below are the only transaction boundaries.
    conn = sqlite3.connect(str(db_path), autocommit=True, timeout=LOCK_TIMEOUT_SECONDS)
    try:
        version = _migrate(
            conn, db_path, backups_root, backup, report_path, used_backup, storage_key=storage_key
        )
        if storage_key is None and version >= 9:
            from chavanni.core.storage_crypto import (
                StorageKeyError,
                _conn_has_encrypted_data,
                storage_key_for_db_path,
                validate_key_against_conn,
            )

            marker = conn.execute(
                "SELECT 1 FROM app_settings WHERE key = ?", (PAN_CLEANUP_MARKER,)
            ).fetchone()
            retry_key = storage_key_for_db_path(db_path, create=False)
            if retry_key is not None:
                try:
                    validate_key_against_conn(retry_key, conn)
                except StorageKeyError as exc:
                    raise MigrationError(
                        f"Cannot safely use the installation master key: {exc} "
                        "Nothing was changed."
                    ) from exc
            elif marker is not None and _conn_has_encrypted_data(conn):
                raise MigrationError(
                    "Cannot finish encryption cleanup: the installation master key is missing "
                    "but this database has encrypted data."
                )
            if marker is not None:
                _run_pan_cleanup(conn, db_path, retry_key)
            elif retry_key is not None:
                try:
                    _encrypt_legacy_files(db_path, retry_key)
                except OSError as exc:
                    raise MigrationError(
                        f"Could not finish encrypting legacy statements/backups ({exc}); "
                        "rerun `chavanni migrate --yes` to retry."
                    ) from exc
        return version
    finally:
        conn.close()
        # The database, its WAL files and the backups were created under the caller's umask.
        private_database_files(db_path)


def _migrate(
    conn: sqlite3.Connection,
    db_path: Path,
    backups_root: Path,
    backup: bool,
    report_path: Path | None,
    used_backup: list[Path] | None = None,
    *,
    storage_key=None,
) -> int:
    # Off for the whole run (it cannot change inside a transaction); each migration is checked
    # with PRAGMA foreign_key_check before it commits, and it is switched back on at the end.
    # While it is off, ON DELETE / ON UPDATE actions such as CASCADE do not fire (see above).
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(f"PRAGMA busy_timeout = {int(LOCK_TIMEOUT_SECONDS * 1000)}")
    # journal_mode cannot change inside a transaction, so it is set before any migration.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    start = current

    pending = _pending(current, MIGRATIONS_DIR)
    known = max([SCHEMA_VERSION, *(v for v, _ in pending)])
    if current > known:
        raise MigrationError(
            f"Database schema version {current} is newer than this version of Chavanni supports "
            f"({SCHEMA_VERSION}). Upgrade Chavanni, or restore a backup made by this version."
        )
    if not pending:
        if current != SCHEMA_VERSION:
            raise MigrationError(f"Expected schema version {SCHEMA_VERSION}, got {current}")
        if backup:
            # Normally a no-op; catches fingerprints left by a run that was killed after committing.
            _drop_stale_fingerprints(backups_root, current)
        return current

    key = storage_key
    if key is None and any(v == 9 for v, _ in pending) and not _is_new_database(conn, current):
        from chavanni.core.storage_crypto import (
            StorageKeyError,
            _config_for_db,
            storage_key_for_db_path,
            validate_key_against_conn,
            validate_or_create_key_for_config,
        )

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        has_private_rows = False
        for table in (
            "pans",
            "accounts",
            "import_commits",
            "user_actions",
            "review_items",
            "review_item_files",
            "import_files",
        ):
            if table in tables and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                has_private_rows = True
                break
        if has_private_rows:
            cfg = _config_for_db(db_path)
            try:
                if cfg is not None:
                    key = validate_or_create_key_for_config(cfg, conn)
                else:
                    key = storage_key_for_db_path(db_path, create=True)
                    if key is not None:
                        validate_key_against_conn(key, conn)
            except StorageKeyError as exc:
                raise MigrationError(
                    f"Cannot safely use the installation master key to encrypt existing data: {exc} "
                    "Nothing was changed."
                ) from exc
            if key is None:
                raise MigrationError(
                    "Cannot encrypt existing PANs without the installation master key."
                )

    # Parse and vet every pending file before touching the database.
    planned: list[tuple[int, Path, list[str]]] = []
    for version, sql_file in pending:
        statements = split_statements(sql_file.read_text(encoding="utf-8"))
        for stmt in statements:
            check_statement_allowed(stmt, sql_file.name)
        planned.append((version, sql_file, statements))

    backup_path: Path | None = None
    if backup and not _is_new_database(conn, current):
        try:
            backup_path = (
                _pre_migration_backup(
                    conn, db_path, backups_root, current, pending[-1][0], key=key
                )
                if key is not None
                else _pre_migration_backup(
                    conn, db_path, backups_root, current, pending[-1][0]
                )
            )
            if used_backup is not None and backup_path is not None:
                used_backup.append(backup_path)
        except MigrationBusyError:
            raise
        except (OSError, sqlite3.Error, BackupError) as exc:
            raise MigrationError(
                f"Could not write the pre-migration backup to {backups_root / PRE_MIGRATION_DIRNAME} "
                f"({exc}). Nothing was applied; the database is still at schema version {current}."
            ) from exc

    preexisting: list[str] = []
    warned = False
    try:
        for version, sql_file, statements in planned:
            try:
                _apply_one(
                    conn, version, sql_file, statements, None if warned else preexisting, key
                )
            except (sqlite3.Error, ForeignKeyCheckError) as exc:
                at = int(conn.execute("PRAGMA user_version").fetchone()[0])
                where = f" A backup taken before migrating is at {backup_path}." if backup_path else ""
                detail = str(exc).rstrip(".")
                raise MigrationError(
                    f"Migration {sql_file.name} failed and was rolled back: {detail}. "
                    f"The database is unchanged by it and still at schema version {at}.{where}"
                ) from exc
            if preexisting and not warned:
                warned = True
                log.warning(
                    "The database already has %d row(s) that break foreign keys (%s). They were "
                    "there before this upgrade and were left as they are; the app may not show "
                    "them correctly. List them with: sqlite3 %s 'PRAGMA foreign_key_check'",
                    len(preexisting),
                    _describe(preexisting),
                    shlex.quote(str(report_path if report_path is not None else db_path)),
                )
    finally:
        if backup:
            # Fingerprints for versions the database has moved past can never match again, even
            # when a later migration in this run failed (the database is then part-way up).
            try:
                reached = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if reached > start:
                    _drop_stale_fingerprints(backups_root, reached)
            except (OSError, sqlite3.Error):
                pass  # cleanup only; never hide the migration's own outcome

    if start < 9 <= int(conn.execute("PRAGMA user_version").fetchone()[0]):
        _run_pan_cleanup(conn, db_path, key)
    conn.execute("PRAGMA foreign_keys = ON")
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current != SCHEMA_VERSION:
        raise MigrationError(f"Expected schema version {SCHEMA_VERSION}, got {current}")
    return current


def _atomic_write_private(path: Path, data: bytes) -> None:
    import tempfile

    from chavanni.core.permissions import PRIVATE_FILE_MODE

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(fd, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


PAN_CLEANUP_MARKER = "privacy_v9_cleanup_pending"


def _run_pan_cleanup(conn: sqlite3.Connection, db_path: Path, key) -> None:
    """Finish VACUUM/checkpoint/file encryption for schema v9; idempotent and retryable."""
    try:
        conn.execute("VACUUM")
        checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error as exc:
        raise MigrationError(
            f"Database upgraded, but the plaintext-page cleanup failed ({exc}); "
            "rerun `chavanni migrate --yes` to finish it."
        ) from exc
    if checkpoint is not None and int(checkpoint[0]) != 0:
        raise MigrationError(
            "Database upgraded, but the WAL checkpoint could not finish because another "
            "connection is reading the database; rerun `chavanni migrate --yes` to finish it."
        )
    if key is not None:
        try:
            _encrypt_legacy_files(db_path, key)
        except OSError as exc:
            raise MigrationError(
                f"Could not encrypt legacy statements/backups ({exc}). The database was "
                "upgraded; rerun `chavanni migrate --yes` to retry."
            ) from exc
    conn.execute(
        "DELETE FROM app_settings WHERE key = ?", (PAN_CLEANUP_MARKER,)
    )


def _encrypt_file_if_plain_backup(path: Path, key) -> None:
    from chavanni.core.storage_crypto import encrypt_backup_bytes

    if not path.is_file() or path.is_symlink():
        return
    data = path.read_bytes()
    if not data.startswith(b"SQLite format 3\x00"):
        return
    _atomic_write_private(path, encrypt_backup_bytes(key, data))


def _encrypt_legacy_files(db_path: Path, key) -> None:
    from chavanni.core.backup_folders import (
        SECOND_DAILY_RE,
        SECOND_MONTHLY_RE,
        is_own_second_copy,
        marker_problem,
        write_second_copy_metadata,
    )
    from chavanni.core.installation import installation_id
    from chavanni.core.storage_crypto import (
        RAW_MAGIC,
        _config_for_db,
        encrypt_backup_bytes,
    )

    imports = db_path.parent / "imports"
    if imports.is_dir() and not imports.is_symlink():
        for dirpath, dirnames, filenames in os.walk(imports, followlinks=False):
            base = Path(dirpath)
            for dirname in list(dirnames):
                if (base / dirname).is_symlink():
                    dirnames.remove(dirname)
            for filename in sorted(filenames):
                path = base / filename
                if not path.is_file() or path.is_symlink():
                    continue
                data = path.read_bytes()
                if data.startswith(RAW_MAGIC):
                    continue
                _atomic_write_private(path, key.encrypt_raw(data))
    backups = db_path.parent / "backups"
    if backups.is_symlink() or not backups.is_dir():
        backups = None
    for kind in ("daily", "monthly", "pre-migration", "pre-upgrade"):
        if backups is None:
            break
        folder = backups / kind
        if not folder.is_dir() or folder.is_symlink():
            continue
        for path in sorted(folder.glob("*.db")):
            if not path.is_file() or path.is_symlink():
                continue
            data = path.read_bytes()
            if data.startswith(b"SQLite format 3\x00"):
                _atomic_write_private(path, encrypt_backup_bytes(key, data))
    # Optional second backup folder: only this installation's marked folder and verified copies.
    cfg = _config_for_db(db_path)
    if cfg is None:
        return
    try:
        live_db = Path(cfg.db_path).resolve()
        if Path(db_path).resolve() != live_db:
            return
    except OSError:
        return
    conn2 = sqlite3.connect(str(db_path))
    try:
        row = conn2.execute(
            "SELECT value FROM app_settings WHERE key = 'backup_second_dir'"
        ).fetchone()
        folder_text = str(row[0] or "").strip() if row else ""
    except sqlite3.Error:
        folder_text = ""
    finally:
        conn2.close()
    if not folder_text:
        return
    folder = Path(folder_text)
    if marker_problem(folder, cfg) is not None:
        return
    install_id = installation_id(cfg)
    for kind, pattern in (("daily", SECOND_DAILY_RE), ("monthly", SECOND_MONTHLY_RE)):
        sub = folder / kind
        if not sub.is_dir() or sub.is_symlink():
            continue
        for path in sorted(sub.iterdir()):
            if not path.is_file() or path.is_symlink() or not pattern.match(path.name):
                continue
            if not is_own_second_copy(path, install_id):
                continue
            data = path.read_bytes()
            if not data.startswith(b"SQLite format 3\x00"):
                continue
            _atomic_write_private(path, encrypt_backup_bytes(key, data))
            write_second_copy_metadata(path, install_id, kind)
