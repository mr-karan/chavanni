"""Issue #33: complete encrypted backup and restore on a new machine."""

from __future__ import annotations

import io
import stat
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.cli.main import main as cli_main
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.full_backup import (
    FULL_BACKUP_MAGIC,
    MIN_PASSPHRASE_LENGTH,
    PassphraseError,
    create_full_backup_bytes,
    create_full_backup_file,
    is_encrypted_full_backup_file,
    restore_full_backup,
)
from chavanni.core.db.migrate import migrate
from chavanni.core.db.restore import RestoreError
from chavanni.core.secrets import get_secret, master_key_path, set_secret
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PASS = "a long test passphrase 33"


def _cfg(tmp_path: Path, name: str) -> Config:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _snapshot(db_path: Path) -> list[str]:
    conn = connect_rw(db_path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def _made_backup(tmp_path: Path) -> tuple[Config, Path]:
    cfg = _cfg(tmp_path, "src")
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        set_secret(conn, cfg, "cas_password_primary", "made-up-cas-password-123")
        with write_tx(conn):
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) "
                "VALUES ('staleness_nav_days', '5', '2026-01-01T00:00:00+00:00') "
                "ON CONFLICT(key) DO UPDATE SET value = '5'"
            )
    finally:
        conn.close()
    statement = b"%PDF-1.4 made-up raw statement bytes for issue 33"
    (cfg.imports_dir / ("a" * 64)).write_bytes(statement)
    (cfg.imports_dir / ("a" * 64)).chmod(0o600)
    (cfg.config_dir / "config.toml").write_text(
        '[web]\nhostname = "chavanni.test"\n', encoding="utf-8"
    )
    backup = tmp_path / "complete.chavanni-backup"
    conn = connect_rw(cfg.db_path)
    try:
        create_full_backup_file(cfg, conn, PASS, backup)
    finally:
        conn.close()
    return cfg, backup


def test_full_backup_contains_no_plaintext_and_restores_everything_on_empty_folder(
    tmp_path: Path,
) -> None:
    cfg, backup = _made_backup(tmp_path)
    assert is_encrypted_full_backup_file(backup)
    assert backup.read_bytes().startswith(FULL_BACKUP_MAGIC)
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    raw = backup.read_bytes()
    assert b"SQLite format 3" not in raw
    assert b"made-up raw statement bytes" not in raw
    assert b"made-up-cas-password-123" not in raw
    key_bytes = master_key_path(cfg).read_bytes()
    assert key_bytes not in raw
    # No unencrypted temporary file was left behind.
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".complete")] == []

    fresh = Config.load(data_dir=tmp_path / "fresh" / "data", config_dir=tmp_path / "fresh" / "cfg")
    result = restore_full_backup(fresh, backup, PASS)
    assert result.source_version == result.restored_version
    assert result.master_key_restored is True
    assert result.statements_restored == 1
    assert result.config_restored is True
    assert result.saved_current is None
    assert _snapshot(fresh.db_path) == _snapshot(cfg.db_path)
    # The saved CAS password decrypts with the restored master key.
    conn = connect_rw(fresh.db_path)
    try:
        assert get_secret(conn, fresh, "cas_password_primary") == "made-up-cas-password-123"
    finally:
        conn.close()
    from chavanni.core.storage_crypto import StorageKey, read_raw_file

    assert read_raw_file(
        fresh.imports_dir / ("a" * 64), StorageKey(master_key_path(fresh).read_bytes())
    ) == b"%PDF-1.4 made-up raw statement bytes for issue 33"
    assert (fresh.config_dir / "config.toml").read_text() == '[web]\nhostname = "chavanni.test"\n'
    assert master_key_path(fresh).read_bytes() == key_bytes
    assert stat.S_IMODE(fresh.db_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(master_key_path(fresh).stat().st_mode) == 0o600
    assert stat.S_IMODE(fresh.imports_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((fresh.imports_dir / ("a" * 64)).stat().st_mode) == 0o600

    # Existing data is refused unless told to overwrite, and then the old data is saved first.
    before = _snapshot(fresh.db_path)
    with pytest.raises(RestoreError, match="--yes"):
        restore_full_backup(fresh, backup, PASS)
    assert _snapshot(fresh.db_path) == before
    result2 = restore_full_backup(fresh, backup, PASS, allow_overwrite=True)
    assert result2.saved_current is not None
    assert result2.saved_current.parent == fresh.backups_dir / "pre-restore"
    assert result2.saved_master_key is not None
    assert result2.saved_master_key.exists()
    assert result2.saved_config is not None
    assert result2.saved_config.exists()


def test_consistent_copy_of_open_wal_database(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "wal")
    conn = connect_rw(cfg.db_path)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    try:
        seed_demo_data(conn)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) "
                "VALUES ('ZZZZZ9999Z', 'Only in WAL', 0, '2026-01-01')"
            )
        assert cfg.db_path.with_name("chavanni.db-wal").stat().st_size > 0
        data = create_full_backup_bytes(cfg, conn, PASS)
    finally:
        conn.close()
    fresh = Config.load(data_dir=tmp_path / "freshwal" / "data", config_dir=tmp_path / "freshwal" / "cfg")
    backup = tmp_path / "wal.chavanni-backup"
    backup.write_bytes(data)
    restore_full_backup(fresh, backup, PASS)
    conn = connect_rw(fresh.db_path)
    try:
        assert conn.execute("SELECT label FROM pans WHERE pan = 'ZZZZZ9999Z'").fetchone()[0] == "Only in WAL"
    finally:
        conn.close()


def test_wrong_passphrase_cut_off_changed_byte_and_reordered_chunks_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, backup = _made_backup(tmp_path)
    good = backup.read_bytes()
    fresh = Config.load(data_dir=tmp_path / "n" / "data", config_dir=tmp_path / "n" / "cfg")

    with pytest.raises(RestoreError, match="Wrong passphrase") as excinfo:
        restore_full_backup(fresh, backup, "definitely wrong passphrase")
    assert "Nothing was changed" in str(excinfo.value)
    assert not fresh.data_dir.exists() and not fresh.config_dir.exists()

    # Cut-off file at the end/middle and a changed ciphertext byte.
    for bad_bytes, words in (
        (good[: len(good) // 2], ("cut off", "incomplete", "damaged")),
        (good[:-1], ("cut off", "incomplete", "damaged")),
        (good[:40], ("cut off", "incomplete", "header")),
    ):
        bad = tmp_path / "cut.chavanni-backup"
        bad.write_bytes(bad_bytes)
        with pytest.raises(RestoreError) as excinfo:
            restore_full_backup(fresh, bad, PASS)
        assert any(w in str(excinfo.value).lower() for w in words), str(excinfo.value)
        assert "Nothing was changed" in str(excinfo.value)

    changed = bytearray(good)
    changed[-40] ^= 0x01
    bad = tmp_path / "changed.chavanni-backup"
    bad.write_bytes(bytes(changed))
    with pytest.raises(RestoreError) as excinfo:
        restore_full_backup(fresh, bad, PASS)
    msg = str(excinfo.value).lower()
    assert "damaged" in msg or "authentication" in msg
    assert not fresh.data_dir.exists()

    # Reordering two encrypted chunks is detected by the chunk index/AAD.
    # Find the first record after the fixed header and swap it with the next record.
    header_len = len(FULL_BACKUP_MAGIC) + 16 + 16 + 32  # magic + fixed header fields + verifier
    pos = header_len
    records = []
    while pos < len(good):
        kind, index, length = struct.unpack_from(">BQI", good, pos)
        end = pos + 13 + 12 + length
        records.append((pos, end))
        pos = end
    assert len(records) >= 3
    first, second = records[0], records[1]
    swapped = good[: first[0]] + good[second[0] : second[1]] + good[first[0] : first[1]] + good[second[1] :]
    bad.write_bytes(swapped)
    with pytest.raises(RestoreError) as excinfo:
        restore_full_backup(fresh, bad, PASS)
    assert "out of order" in str(excinfo.value).lower() or "damaged" in str(excinfo.value).lower()
    assert not fresh.data_dir.exists()


def test_minimum_passphrase_length_and_never_echoed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    cfg = _cfg(tmp_path, "pw")
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        with pytest.raises(PassphraseError, match=str(MIN_PASSPHRASE_LENGTH)):
            create_full_backup_bytes(cfg, conn, "short")
        with caplog.at_level("DEBUG"):
            create_full_backup_bytes(cfg, conn, PASS)
    finally:
        conn.close()
    assert PASS not in caplog.text


def test_cli_encrypted_backup_and_restore_new_machine_and_overwrite_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, backup = _made_backup(tmp_path)
    fresh = Config.load(data_dir=tmp_path / "cli" / "data", config_dir=tmp_path / "cli" / "cfg")
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(fresh.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(fresh.config_dir))
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASS + "\n"))
    cli_main(["restore", str(backup)])
    out = capsys.readouterr().out
    assert "Restored full backup" in out
    assert "master key" in out.lower()
    assert PASS not in out
    conn = connect_rw(fresh.db_path)
    try:
        assert get_secret(conn, fresh, "cas_password_primary") == "made-up-cas-password-123"
    finally:
        conn.close()

    # Restoring over existing data needs --yes.
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASS + "\n"))
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["restore", str(backup)])
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "--yes" in err and "Nothing was changed" in err
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASS + "\n"))
    cli_main(["restore", str(backup), "--yes"])
    out = capsys.readouterr().out
    assert "pre-restore" in out

    # CLI backup prompts via stdin, not a command-line passphrase argument.
    dest = tmp_path / "from-cli.chavanni-backup"
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASS + "\n"))
    cli_main(["backup-encrypted", str(dest)])
    out = capsys.readouterr().out
    assert "Wrote encrypted full backup" in out and PASS not in out
    assert is_encrypted_full_backup_file(dest)
    assert not any("passphrase" in arg.lower() for arg in sys.argv)


def test_web_full_backup_endpoint_needs_full_session_and_short_passphrase_is_clean(
    tmp_path: Path,
) -> None:
    cfg, _backup = _made_backup(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        sess = create_session(conn, scope="full")
    finally:
        conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    hdrs = {"Origin": "https://localhost"}
    r = client.post("/api/backup/full", json={"passphrase": "short"}, headers=hdrs)
    assert r.status_code == 400
    assert "short" not in r.text
    r = client.post("/api/backup/full", json={"passphrase": PASS}, headers=hdrs)
    assert r.status_code == 200
    assert r.content.startswith(FULL_BACKUP_MAGIC)
    assert "attachment" in r.headers["content-disposition"]
    other = TestClient(create_app(cfg), base_url="https://localhost")
    r2 = other.post("/api/backup/full", json={"passphrase": PASS}, headers=hdrs)
    assert r2.status_code in (401, 403)
