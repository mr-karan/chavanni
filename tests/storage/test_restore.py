"""`chavanni restore`: checked, refuses bad files and busy databases, and returns the exact earlier state."""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from chavanni.cli.main import main as cli_main
from chavanni.core.config import Config
from chavanni.core.db.backup import write_checked_backup
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.db.restore import (
    DatabaseInUseError,
    RestoreError,
    database_access_lock,
    restore_database,
)
from chavanni.core.jobs import backup_database
from chavanni.core.seed_demo import seed_demo_data


def _snapshot(db_path: Path) -> tuple[int, list[str]]:
    conn = sqlite3.connect(str(db_path))
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        return version, list(conn.iterdump())
    finally:
        conn.close()


def _setup(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
    finally:
        conn.close()
    return cfg


def _take_backup(cfg: Config, tmp_path: Path) -> Path:
    conn = connect_rw(cfg.db_path)
    try:
        produced = Path(str(backup_database(conn, cfg)["backup_path"]))
    finally:
        conn.close()
    # Keep it outside backups/ so retention or later backups cannot touch it.
    kept = tmp_path / "kept-backup.db"
    shutil.copy(produced, kept)
    return kept


def _change_everything(conn: sqlite3.Connection) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ZZZZZ9999Z', 'After', 0, '2026-02-01')"
        )
        conn.execute("UPDATE app_settings SET value = 'false' WHERE key = 'mcp_http_enabled'")
        conn.execute("DELETE FROM app_settings WHERE key = 'staleness_nav_days'")
        conn.execute("CREATE TABLE added_after_backup (x TEXT)")
        conn.execute("INSERT INTO added_after_backup VALUES ('should vanish')")


def _pre_restore_files(cfg: Config) -> list[Path]:
    d = cfg.backups_dir / "pre-restore"
    return sorted(d.iterdir()) if d.exists() else []


def test_backup_change_restore_returns_exact_earlier_state(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)

    conn = connect_rw(cfg.db_path)
    _change_everything(conn)
    conn.close()
    changed = _snapshot(cfg.db_path)
    assert changed != before

    result = restore_database(cfg, backup)

    assert _snapshot(cfg.db_path) == before
    assert result.source_version == SCHEMA_VERSION
    assert result.restored_version == SCHEMA_VERSION
    # The state just before the restore was kept, checked, and is itself restorable.
    assert result.saved_current is not None and result.saved_current.exists()
    assert result.saved_current.parent == cfg.backups_dir / "pre-restore"
    assert _snapshot(result.saved_current) == changed
    sconn = sqlite3.connect(str(result.saved_current))
    assert sconn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    sconn.close()

    # The restored database works for the app and nothing stale is replayed from the WAL.
    conn = connect_rw(cfg.db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('QQQQQ1111Q', 'New', 0, '2026-03-01')"
            )
    finally:
        conn.close()

    # Undo the restore by restoring the saved copy.
    restore_database(cfg, result.saved_current)
    assert _snapshot(cfg.db_path) == changed


def test_restore_replaces_uncheckpointed_wal_content(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)

    # An open connection keeps its writes in chavanni.db-wal (no checkpoint on close yet).
    holder = connect_rw(cfg.db_path)
    holder.execute("PRAGMA wal_autocheckpoint = 0")
    _change_everything(holder)
    wal = cfg.db_path.with_name(cfg.db_path.name + "-wal")
    assert wal.exists() and wal.stat().st_size > 0

    result = restore_database(cfg, backup)

    # The saved copy includes what was only in the WAL.
    saved = _snapshot(result.saved_current)
    assert any("ZZZZZ9999Z" in line for line in saved[1])
    # A connection that was already open sees the restored data, not its old WAL pages.
    assert holder.execute("SELECT count(*) FROM pans WHERE pan = 'ZZZZZ9999Z'").fetchone()[0] == 0
    holder.close()
    assert _snapshot(cfg.db_path) == before


def test_restore_reads_backup_with_wal_sidecar(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    # A copy taken while the source still had un-checkpointed WAL frames.
    src_dir = tmp_path / "copied"
    src_dir.mkdir()
    holder = connect_rw(cfg.db_path)
    holder.execute("PRAGMA wal_autocheckpoint = 0")
    with write_tx(holder):
        holder.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('WWWWW1234W', 'InWal', 0, '2026-01-01')"
        )
    shutil.copy(cfg.db_path, src_dir / "copy.db")
    shutil.copy(cfg.db_path.with_name("chavanni.db-wal"), src_dir / "copy.db-wal")
    expected = _snapshot(cfg.db_path)
    with write_tx(holder):
        holder.execute("DELETE FROM app_settings")
    holder.close()

    restore_database(cfg, src_dir / "copy.db")
    assert _snapshot(cfg.db_path) == expected


def test_garbage_file_is_refused(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    before = _snapshot(cfg.db_path)
    bad = tmp_path / "not-a-db.db"
    bad.write_bytes(os.urandom(8192))

    with pytest.raises(RestoreError, match="not a readable SQLite database"):
        restore_database(cfg, bad)
    assert _snapshot(cfg.db_path) == before
    assert _pre_restore_files(cfg) == []


def test_corrupt_backup_is_refused(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)

    # Damage a b-tree page in the middle of the file but keep the header intact.
    data = bytearray(backup.read_bytes())
    page_size = int.from_bytes(data[16:18], "big")
    assert len(data) > page_size * 6
    for page in (3, 4, 5):
        start = page_size * page
        data[start : start + page_size] = b"\xa5" * page_size
    backup.write_bytes(bytes(data))

    with pytest.raises(RestoreError, match="integrity check"):
        restore_database(cfg, backup)
    assert _snapshot(cfg.db_path) == before
    assert _pre_restore_files(cfg) == []


def test_newer_schema_backup_is_refused(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = tmp_path / "newer-schema.db"
    conn = connect_rw(cfg.db_path)
    try:
        write_checked_backup(conn, backup)
    finally:
        conn.close()
    conn = sqlite3.connect(str(backup))
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    before = _snapshot(cfg.db_path)

    with pytest.raises(RestoreError, match="newer version of Chavanni") as excinfo:
        restore_database(cfg, backup)
    assert f"schema version {SCHEMA_VERSION + 1}" in str(excinfo.value)
    assert _snapshot(cfg.db_path) == before
    assert _pre_restore_files(cfg) == []


def test_non_chavanni_database_is_refused(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    other = tmp_path / "other.db"
    conn = sqlite3.connect(str(other))
    conn.execute("CREATE TABLE something_else (x)")
    conn.commit()
    conn.close()
    before = _snapshot(cfg.db_path)

    with pytest.raises(RestoreError, match="not a Chavanni database"):
        restore_database(cfg, other)
    assert _snapshot(cfg.db_path) == before


def test_older_schema_backup_is_upgraded_during_restore(tmp_path: Path, next_migration) -> None:
    cfg = _setup(tmp_path)
    old = tmp_path / "older.db"
    next_migration.make_older_db(old)
    conn = sqlite3.connect(str(old), isolation_level=None)
    conn.execute(
        "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('OLDPN1234A', 'From older', 1, '2025-01-01')"
    )
    conn.close()
    old_bytes = old.read_bytes()

    result = restore_database(cfg, old)

    assert result.source_version == SCHEMA_VERSION
    assert result.restored_version == next_migration.target_version
    conn = connect_rw(cfg.db_path)  # passes the schema version check
    try:
        assert [r[0] for r in conn.execute("SELECT pan FROM pans")] == ["OLDPN1234A"]
        assert conn.execute("SELECT count(*) FROM app_settings").fetchone()[0] > 0
        assert (
            conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE name = 'migration_next_test'"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()
    # The user's backup file itself was not modified.
    assert old.read_bytes() == old_bytes


def test_restore_refused_while_database_in_use(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    conn = connect_rw(cfg.db_path)
    _change_everything(conn)
    conn.close()
    before = _snapshot(cfg.db_path)

    with database_access_lock(cfg):  # what `chavanni web`, `scheduler`, `mcp`, `run`, ... hold
        with pytest.raises(DatabaseInUseError, match="in use"):
            restore_database(cfg, backup)
    assert _snapshot(cfg.db_path) == before
    assert _pre_restore_files(cfg) == []

    # Once released, the restore goes through.
    restore_database(cfg, backup)
    assert _snapshot(cfg.db_path) != before


def test_app_commands_refused_while_restore_holds_the_lock(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    with database_access_lock(cfg, exclusive=True):
        with pytest.raises(DatabaseInUseError, match="restore"):
            with database_access_lock(cfg):
                pass
    with database_access_lock(cfg):
        with database_access_lock(cfg):  # many app processes can share it
            pass


def test_restore_onto_damaged_live_database(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)
    cfg.db_path.write_bytes(b"this is not sqlite" * 1000)

    result = restore_database(cfg, backup)

    assert _snapshot(cfg.db_path) == before
    # The damaged file was still kept, unverified, as found.
    assert result.saved_current is not None
    assert "unverified" in result.saved_current.name
    assert (result.saved_current / "chavanni.db").read_bytes() == b"this is not sqlite" * 1000


def test_restore_into_empty_data_dir(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)

    fresh = Config.load(data_dir=tmp_path / "fresh", config_dir=tmp_path / "cfg2")
    fresh.config_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cfg.config_dir / "master.key", fresh.config_dir / "master.key")
    result = restore_database(fresh, backup)
    assert result.saved_current is None
    assert _snapshot(fresh.db_path) == before


def test_restore_refuses_the_live_database_itself(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    with pytest.raises(RestoreError, match="live database"):
        restore_database(cfg, cfg.db_path)


def test_cli_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    _change_everything(conn)
    conn.close()
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))

    cli_main(["restore", str(backup)])
    out = capsys.readouterr().out
    assert "Restored" in out and "pre-restore" in out
    assert _snapshot(cfg.db_path) == before

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"\x00" * 4096)
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["restore", str(bad)])
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "Restore refused" in err and "Nothing was changed" in err

    with database_access_lock(cfg):
        with pytest.raises(SystemExit):
            cli_main(["restore", str(backup)])
    assert "in use" in capsys.readouterr().err


def test_backup_with_different_page_size_is_restored(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)
    from chavanni.core.secrets import load_master_key
    from chavanni.core.storage_crypto import StorageKey, decrypt_backup_bytes

    backup.write_bytes(
        decrypt_backup_bytes(StorageKey(load_master_key(cfg)), backup.read_bytes())
    )
    conn = sqlite3.connect(str(backup), isolation_level=None)
    live_page = 4096
    other = 8192 if live_page != 8192 else 16384
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute(f"PRAGMA page_size = {other}")
    conn.execute("VACUUM")
    conn.execute("PRAGMA journal_mode = WAL")
    assert conn.execute("PRAGMA page_size").fetchone()[0] == other
    conn.close()
    conn = connect_rw(cfg.db_path)
    assert conn.execute("PRAGMA page_size").fetchone()[0] == live_page
    _change_everything(conn)
    conn.close()

    restore_database(cfg, backup)
    after = _snapshot(cfg.db_path)
    # The VACUUM that converts the page size may list schema entries in another order; every
    # schema object and row is the same.
    assert after[0] == before[0]
    assert sorted(after[1]) == sorted(before[1])
    conn = connect_rw(cfg.db_path)
    assert conn.execute("PRAGMA page_size").fetchone()[0] == live_page
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_errors_saving_current_db_refuse_without_treating_it_as_damaged(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    conn = connect_rw(cfg.db_path)
    _change_everything(conn)
    conn.close()
    before = _snapshot(cfg.db_path)
    (cfg.backups_dir / "pre-restore").write_text("a file where the folder should be")

    with pytest.raises(RestoreError, match="Could not save the current database"):
        restore_database(cfg, backup)
    assert _snapshot(cfg.db_path) == before
    assert not list(cfg.data_dir.glob(".restore-*"))


def test_live_db_locked_by_outside_program_is_refused_not_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chavanni.core.db import restore as restore_mod

    monkeypatch.setattr(restore_mod, "LOCK_TIMEOUT_SECONDS", 0.3)
    cfg = _setup(tmp_path)
    backup = _take_backup(cfg, tmp_path)
    before = _snapshot(cfg.db_path)

    outsider = sqlite3.connect(str(cfg.db_path), isolation_level=None)
    outsider.execute("PRAGMA locking_mode = EXCLUSIVE")
    outsider.execute("BEGIN EXCLUSIVE")
    outsider.execute("INSERT INTO app_settings (key, value, updated_at) VALUES ('outsider', '1', 'x')")
    try:
        with pytest.raises(RestoreError, match="Nothing was changed"):
            restore_database(cfg, backup)
    finally:
        outsider.execute("ROLLBACK")
        outsider.close()
    assert _pre_restore_files(cfg) == []
    assert not list(cfg.data_dir.glob(".restore-*"))
    assert _snapshot(cfg.db_path) == before


def test_orphan_warning_during_restore_names_the_live_database(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, next_migration
) -> None:
    import logging
    import shlex

    # A data folder with a space in its name, so the printed command must quote the path.
    cfg = Config.load(data_dir=tmp_path / "my data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    old = tmp_path / "older.db"
    next_migration.make_older_db(old)
    conn = sqlite3.connect(str(old), isolation_level=None)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) "
        "VALUES ('demat', 'Broker', 'O1', 'ZZZZZ9999Z', '2025-01-01')"
    )
    conn.close()

    with caplog.at_level(logging.WARNING):
        result = restore_database(cfg, old)
    assert result.restored_version == next_migration.target_version
    warned = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)
    assert "accounts row 1 -> pans" in warned
    assert f"sqlite3 {shlex.quote(str(cfg.db_path))} 'PRAGMA foreign_key_check'" in warned
    assert ".restore-" not in warned
