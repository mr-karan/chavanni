"""Issue #209: full PAN, raw statements and scheduled backups are protected at rest."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import MIGRATIONS_DIR, migrate
from chavanni.core.db.restore import RestoreError, check_backup_file, restore_database
from chavanni.core.ingest.pipeline import commit_import, preview_import, reread_import_preview
from chavanni.core.ingest.pipeline.undo import _load_actions, _load_commit
from chavanni.core.jobs import run_job
from chavanni.core.ledger.user_actions import action_checksum, commit_checksum, content_checksum
from chavanni.core.pans import pan_rows
from chavanni.core.review_queue import (
    enqueue_statement,
    get_review_item,
    preview_review_item,
    submit_external_file,
)
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.settings import create_mcp_token
from chavanni.core.storage_crypto import (
    BACKUP_MAGIC,
    RAW_MAGIC,
    StorageKey,
    is_encrypted_backup_bytes,
    read_raw_file,
)

PAN_A = "ABCDE1234F"
PAN_B = "FGHIJ5678K"
OTHER_PAN = "QQQQQ1111Q"  # secondary holder PAN not present in `pans`


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _scan_bytes_for(root: Path, needle: bytes) -> list[Path]:
    hits = []
    if root.is_file():
        paths = [root]
    else:
        paths = [p for p in root.rglob("*") if p.is_file() and not p.is_symlink()]
    for path in paths:
        try:
            if needle in path.read_bytes():
                hits.append(path)
        except OSError:
            pass
    return hits


def _scan_db_strings(conn: sqlite3.Connection, needles: set[str]) -> list[tuple[str, str]]:
    leaks: list[tuple[str, str]] = []
    for (table,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall():
        columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        for row in conn.execute(f'SELECT * FROM "{table}"').fetchall():
            for column, value in zip(columns, row, strict=True):
                if isinstance(value, str):
                    for needle in needles:
                        if needle in value:
                            leaks.append((table, column))
                elif isinstance(value, (bytes, bytearray)):
                    for needle in needles:
                        if needle.encode() in bytes(value):
                            leaks.append((table, column))
    return leaks


def test_pan_storage_is_tokenised_and_raw_database_has_no_plain_pan(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        raw = (
            b"account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
            b"NEW-ACC,ABCDE1234F,equity,INE000A01011,ZZZ,Test Ltd,BUY,2026-01-05,1,100,100,0\n"
        )
        prev = preview_import(conn, raw, f"statement-{PAN_A}.csv")
        res = commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: PAN_A for u in prev.unconfirmed_accounts},
        )
        rows = conn.execute(
            "SELECT pan, pan_masked, pan_enc FROM pans ORDER BY label"
        ).fetchall()
        assert len(rows) == 2
        for row in rows:
            assert row["pan"].startswith("pt-") and PAN_A not in row["pan"] and PAN_B not in row["pan"]
            assert row["pan_masked"].startswith("******")
            assert row["pan_enc"] and len(row["pan_enc"]) > 28
        assert {r["pan"] for r in pan_rows(conn)} == {PAN_A, PAN_B}
        assert all(
            str(r["owner_pan"]).startswith("pt-")
            for r in conn.execute("SELECT owner_pan FROM accounts WHERE owner_pan IS NOT NULL")
        )
        # The import history, names and conflict records do not keep the full PAN anywhere.
        assert _scan_db_strings(conn, {PAN_A, PAN_B, OTHER_PAN}) == []
        assert not _scan_bytes_for(cfg.db_path, PAN_A.encode())
        wal = cfg.db_path.with_name(cfg.db_path.name + "-wal")
        if wal.exists():
            assert PAN_A.encode() not in wal.read_bytes()

        stored = cfg.imports_dir / res.file_sha256
        assert stored.read_bytes().startswith(RAW_MAGIC)
        assert raw not in stored.read_bytes()
        assert PAN_A.encode() not in stored.read_bytes()
        # Re-reading still returns the original bytes.
        _preview, again_raw, _context = reread_import_preview(conn, cfg, res.import_file_id)
        assert again_raw == raw
    finally:
        conn.close()


def test_encrypted_review_payload_and_file_roundtrip(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        # A statement submitted by an agent can contain a PAN that is not yet in `pans`.
        statement = {
            "format": "statement-v1",
            "title": "enc:v1:example",
            "notes": "enc:v1:example too",
            "events": [
                {
                    "account": "F-1",
                    "pan": OTHER_PAN,
                    "institution": "Broker",
                    "kind": "equity",
                    "isin": "INE000A01011",
                    "name": "Test Ltd",
                    "event_type": "BUY",
                    "trade_date": "2025-01-01",
                    "quantity": "1",
                    "price": "10",
                    "amount": "10",
                }
            ],
        }
        enqueue_statement(
            conn,
            statement=statement,
            producer="agent",
            producer_label="Agent",
            title="enc:v1:example",
        )
        item = conn.execute("SELECT id FROM review_items WHERE kind = 'statement'").fetchone()[0]
        raw_content = conn.execute("SELECT payload_json FROM review_items WHERE id = ?", (item,)).fetchone()[0]
        assert OTHER_PAN not in raw_content
        preview = preview_review_item(conn, cfg, int(item))
        assert preview["statement_preview"].accounts[0].detected_pan == OTHER_PAN
        detail = get_review_item(conn, int(item))
        assert detail["title"] == "enc:v1:example"

        # File uploads are stored encrypted and previewable.
        token_id, _, _ = create_mcp_token(
            conn, "submitter", permissions=("read", "submit")
        )
        csv = (
            b"account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
            b"F-2,FGHIJ5678K,equity,INE000A01011,ZZZ,Test Ltd,BUY,2026-01-05,1,100,100,0\n"
        )
        submit_external_file(
            conn,
            cfg,
            raw_bytes=csv,
            filename="statement.csv",
            media_type="text/csv",
            producer="agent",
            producer_label="Agent",
            token_id=token_id,
            channel="direct",
        )
        file_item = conn.execute(
            "SELECT review_item_id, content_blob FROM review_item_files ORDER BY review_item_id DESC LIMIT 1"
        ).fetchone()
        assert file_item["content_blob"].startswith(b"CHAVANNI-BLOB-V1\n")
        assert csv not in file_item["content_blob"]
        assert _scan_db_strings(conn, {PAN_A, PAN_B, OTHER_PAN}) == []
        file_preview = preview_review_item(conn, cfg, int(file_item["review_item_id"]))
        assert file_preview["statement_preview"].accounts[0].detected_pan == PAN_B
        assert "FGHIJ5678K" not in json.dumps(
            get_review_item(conn, int(file_item["review_item_id"])), default=str
        )
    finally:
        conn.close()


def test_scheduled_backups_are_encrypted_and_restore_needs_the_key(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    from chavanni.core.backup_folders import configure_second_backup_folder
    from chavanni.core.settings import set_app_settings

    second = tmp_path / "second"
    second.mkdir()
    configure_second_backup_folder(cfg, str(second), confirm=True)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
        set_app_settings(conn, {"backup_second_dir": str(second)})
        result = run_job(cfg, "backup")
    finally:
        conn.close()
    backup = Path(str(result.summary["backup_path"]))
    data = backup.read_bytes()
    assert data.startswith(BACKUP_MAGIC)
    assert not data.startswith(b"SQLite format 3\x00")
    assert PAN_A.encode() not in data and b"SQLite format 3" not in data
    second_files = [
        p for kind in ("daily", "monthly") for p in (second / kind).glob("chavanni-*.db")
    ]
    assert second_files
    for second_file in second_files:
        assert second_file.read_bytes().startswith(BACKUP_MAGIC)
        assert PAN_A.encode() not in second_file.read_bytes()
    check_backup_file(backup, cfg)

    # A fresh installation without the key refuses the backup without touching the live data.
    missing = Config.load(data_dir=tmp_path / "missing" / "data", config_dir=tmp_path / "missing" / "cfg")
    missing.ensure_dirs()
    with pytest.raises(RestoreError, match="master key"):
        restore_database(missing, backup)
    assert not missing.db_path.exists()

    # A wrong key also fails before replacing anything.
    wrong = Config.load(data_dir=tmp_path / "wrong" / "data", config_dir=tmp_path / "wrong" / "cfg")
    wrong.ensure_dirs()
    shutil.copy2(cfg.config_dir / "master.key", wrong.config_dir / "master.key")
    # Replace with a different valid key.
    import os

    os.chmod(wrong.config_dir / "master.key", 0o600)
    (wrong.config_dir / "master.key").write_bytes(os.urandom(32))
    wrong_key_before = wrong.db_path.read_bytes() if wrong.db_path.exists() else None
    with pytest.raises(RestoreError, match="integrity check"):
        restore_database(wrong, backup)
    assert (wrong.db_path.read_bytes() if wrong.db_path.exists() else None) == wrong_key_before

    # With the right key the scheduled backup restores.
    fresh = Config.load(data_dir=tmp_path / "fresh" / "data", config_dir=tmp_path / "fresh" / "cfg")
    fresh.ensure_dirs()
    shutil.copy2(cfg.config_dir / "master.key", fresh.config_dir / "master.key")
    restore_database(fresh, backup)
    fconn = connect_rw(fresh.db_path)
    try:
        assert {r["pan"] for r in pan_rows(fconn)} == {PAN_A, PAN_B}
    finally:
        fconn.close()


def test_v8_migration_scrubs_history_files_and_preserves_links(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    db = cfg.db_path
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(sql_file.name.split("_", 1)[0]) >= 9:
            continue
        conn.executescript(sql_file.read_text(encoding="utf-8"))
    conn.execute("PRAGMA user_version = 8")
    conn.execute(
        "INSERT INTO pans (pan, pan_id, label, is_primary, created_at) "
        "VALUES (?, 'p123456789012', 'A', 1, '2026-01-01')",
        (PAN_A,),
    )
    acc = conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
        "VALUES ('demat', 'CDSL', '1208160012345678', ?, 'single', 'active', '2026-01-01')",
        (PAN_A,),
    ).lastrowid
    broker = conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
        "VALUES ('broker', 'Zerodha', 'Z1', ?, 'single', 'active', '2026-01-01')",
        (PAN_A,),
    ).lastrowid
    conn.execute(
        "INSERT INTO account_links (account_id, target_kind, instrument_id, holds_in_account_id, created_at) "
        "VALUES (?, 'demat', NULL, ?, '2026-01-01')",
        (broker, acc),
    )
    conn.execute(
        "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status, summary) "
        "VALUES (?, ?, 'v', 'chavanni_csv', '2026-01-01', 'committed', '{}')",
        ("a" * 64, f"statement-{PAN_A}.csv"),
    )
    content = json.dumps(
        {
            "statement": {
                "accounts": [
                    {
                        "account_key": f"demat:CDSL:1208160012345678@{PAN_A}",
                        "kind": "demat",
                        "institution": "CDSL",
                        "external_id": "1208160012345678",
                        "detected_pan": PAN_A,
                        "holder_names": [],
                        "holder_pans": [],
                        "coverage_start": None,
                        "coverage_end": None,
                        "holding_pattern": "single",
                        "listing_complete": True,
                    }
                ],
                "instruments": {},
                "events": [],
                "snapshots": [],
                "transcribed_by_agent": False,
            },
            "account_ids": {},
            "confirmations": {f"demat:CDSL:1208160012345678@{PAN_A}": PAN_A},
            "joint_copies": [],
            "account_states": {str(acc): [PAN_A, "active", None]},
            "instrument_ids": {},
            "resolutions": {},
            "answers": {},
            "beside": {},
            "partners": {},
            "held": {},
            "ignored": [],
            "force_reparse": False,
            "mapping": None,
        }
    )
    sha = content_checksum(content)
    conn.execute(
        "INSERT INTO import_commits (seq, import_file_id, instruments, content, content_sha, checksum) "
        "VALUES (1, 1, '[]', ?, ?, ?)",
        (content, sha, commit_checksum(1, 1, "[]", sha)),
    )
    action = json.dumps(
        {"origin": "c1:0", "args": {}, "states": {str(acc): [PAN_A, "active", None]}}
    )
    action_sha = content_checksum(action)
    conn.execute(
        "INSERT INTO user_actions (seq, after_commit, kind, instrument_id, content, content_sha, checksum) "
        "VALUES (1, 1, 'delete', 1, ?, ?, ?)",
        (action, action_sha, action_checksum(1, 1, "delete", 1, action_sha)),
    )
    conn.execute(
        "INSERT INTO instruments (kind, isin, name) VALUES ('equity', 'INE000A01011', 'Test Ltd')"
    )
    conn.execute(
        "INSERT INTO skipped_conflicts (import_file_id, pan, account_kind, account_institution, "
        "account_external_id, incoming_fingerprint, ledger_fingerprint, created_at) "
        "VALUES (1, ?, 'demat', 'CDSL', ?, 'a', 'b', '2026-01-01')",
        (PAN_A, f"acct-{PAN_A}"),
    )
    conn.execute(
        "INSERT INTO review_items (kind, state, producer, producer_label, title, summary, content_sha256, "
        "payload_json, sources_json, owner_choices_json, created_at, updated_at) "
        "VALUES ('statement', 'pending', 'p', 'P', ?, '', 'x', ?, ?, ?, '2026-01-01', '2026-01-01')",
        (
            f"for {PAN_A}",
            json.dumps({"statement": {"detected_pan": PAN_A}}),
            json.dumps([{"evidence": f"statement for {PAN_A}"}]),
            json.dumps({"pan_confirmations": {"k": PAN_A}}),
        ),
    )
    conn.execute(
        "INSERT INTO review_item_files (review_item_id, filename, media_type, raw_size_bytes, "
        "content_blob, content_sha256, created_at) "
        "VALUES (1, 's.csv', 'text/csv', 4, ?, ?, '2026-01-01')",
        (f"PDF {PAN_A}".encode(), __import__("hashlib").sha256(f"PDF {PAN_A}".encode()).hexdigest()),
    )
    conn.commit()
    conn.close()
    cfg.imports_dir.mkdir(parents=True, exist_ok=True)
    (cfg.imports_dir / ("a" * 64)).write_bytes(f"RAW {PAN_A}".encode())
    daily = cfg.backups_dir / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db, daily / "chavanni-2026-01-01.db")

    migrate(db, backups_dir=cfg.backups_dir)

    conn = connect_rw(db)
    try:
        assert conn.execute("SELECT count(*) FROM account_links").fetchone()[0] == 1
        assert {r["pan"] for r in pan_rows(conn)} == {PAN_A}
        assert all(
            str(r["owner_pan"]).startswith("pt-")
            for r in conn.execute("SELECT owner_pan FROM accounts")
        )
        assert str(conn.execute("SELECT pan FROM skipped_conflicts").fetchone()[0]).startswith("pt-")
        assert _scan_db_strings(conn, {PAN_A}) == []
        commit_row = conn.execute("SELECT * FROM import_commits").fetchone()
        loaded = _load_commit(conn, commit_row)
        assert loaded.confirmations == {f"demat:CDSL:1208160012345678@{PAN_A}": PAN_A}
        assert loaded.account_states[acc][0] == PAN_A
        actions = _load_actions(conn, [1])
        assert actions[0].account_states[acc][0] == PAN_A
        assert OTHER_PAN not in json.dumps(
            get_review_item(conn, 1), default=str
        )
        # The file item still opens through the review queue helper.
        from chavanni.core.review_queue import _load_review_file_bytes

        raw_blob, _name, _sha = _load_review_file_bytes(conn, 1)
        assert raw_blob == f"PDF {PAN_A}".encode()
    finally:
        conn.close()
    # Database file and WAL have no plaintext PAN page leftovers.
    assert not _scan_bytes_for(db, PAN_A.encode())
    wal = db.with_name(db.name + "-wal")
    if wal.exists():
        assert not _scan_bytes_for(wal, PAN_A.encode())
    raw_path = cfg.imports_dir / ("a" * 64)
    assert raw_path.read_bytes().startswith(RAW_MAGIC)
    assert read_raw_file(raw_path, StorageKey((cfg.config_dir / "master.key").read_bytes())) == f"RAW {PAN_A}".encode()
    daily_backup = daily / "chavanni-2026-01-01.db"
    assert is_encrypted_backup_bytes(daily_backup.read_bytes())
    assert not _scan_bytes_for(daily_backup, PAN_A.encode())
    pre = list((cfg.backups_dir / "pre-migration").glob("*.db"))
    assert pre and all(is_encrypted_backup_bytes(p.read_bytes()) for p in pre)
    assert not _scan_bytes_for(cfg.backups_dir, PAN_A.encode())


def test_mapped_pan_column_is_not_used_as_an_account_identifier() -> None:
    from chavanni.core.ingest.parsers.mapped import analyze_mapping

    raw = (
        b"Date,Type,Name,ISIN,Quantity,Price,PAN\n"
        b"15-04-2025,BUY,Test Ltd,INE000A01011,10,100,ABCDE1234F\n"
    )
    plan = analyze_mapping(None, raw, "trades.csv")
    pan_col = next(col for col in plan["columns"] if col["name"] == "PAN")
    assert pan_col["field"] == "ignore"
    assert pan_col["suggested_field"] == "ignore"


def test_web_review_preview_reads_encrypted_agent_statement(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from chavanni.web.app import create_app
    from chavanni.web.auth import create_session, session_cookie_name

    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        statement = {
            "format": "statement-v1",
            "events": [
                {
                    "account": "F-9",
                    "pan": OTHER_PAN,
                    "institution": "Broker",
                    "kind": "equity",
                    "isin": "INE000A01011",
                    "name": "Test Ltd",
                    "event_type": "BUY",
                    "trade_date": "2025-01-01",
                    "quantity": "1",
                    "price": "10",
                    "amount": "10",
                }
            ],
        }
        enqueue_statement(
            conn, statement=statement, producer="agent", producer_label="Agent", title="Encrypted"
        )
        item_id = int(conn.execute("SELECT id FROM review_items").fetchone()[0])
        session = create_session(conn, scope="full")
        assert OTHER_PAN not in str(
            conn.execute("SELECT payload_json FROM review_items WHERE id = ?", (item_id,)).fetchone()[0]
        )
    finally:
        conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), session.session_id)
    resp = client.post(
        f"/api/review-items/{item_id}/preview",
        json={},
        headers={"Origin": "https://localhost"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["statement_preview"]["unconfirmed_accounts"][0]["detected_pan"] == OTHER_PAN


def _tiny_v8_db(cfg: Config, *, account_external_id: str, history: str | None = None) -> sqlite3.Connection:
    db = cfg.db_path
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(sql_file.name.split("_", 1)[0]) >= 9:
            continue
        conn.executescript(sql_file.read_text(encoding="utf-8"))
    conn.execute("PRAGMA user_version = 8")
    conn.execute(
        "INSERT INTO pans (pan, pan_id, label, is_primary, created_at) "
        "VALUES (?, 'p123456789012', 'A', 1, '2026-01-01')",
        (PAN_A,),
    )
    conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, status, created_at) "
        "VALUES ('demat', 'Broker', ?, ?, 'active', '2026-01-01')",
        (account_external_id, PAN_A),
    )
    conn.execute(
        "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status, summary) "
        "VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'old.csv', 'v', "
        "'chavanni_csv', '2026-01-01', 'committed', '{}')"
    )
    if history is not None:
        conn.execute(
            "INSERT INTO import_commits (seq, import_file_id, instruments, content, content_sha, checksum) "
            "VALUES (1, 1, '[]', ?, ?, ?)",
            (history, content_checksum(history), commit_checksum(1, 1, "[]", content_checksum(history))),
        )
    conn.commit()
    return conn


def test_v8_migration_scrubs_mapped_account_identifier(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    conn = _tiny_v8_db(cfg, account_external_id=f"acct-{PAN_A}")
    conn.close()
    migrate(cfg.db_path, backups_dir=cfg.backups_dir)
    conn = connect_rw(cfg.db_path)
    try:
        ext = str(conn.execute("SELECT external_id FROM accounts").fetchone()[0])
        assert ext != f"acct-{PAN_A}" and PAN_A not in ext
        assert ext.startswith("acct-pt-")
        assert not _scan_bytes_for(cfg.db_path, PAN_A.encode())
    finally:
        conn.close()


def test_v8_migration_refuses_damaged_history_without_rewriting(tmp_path: Path) -> None:
    from chavanni.core.db.migrate import MigrationError

    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    history = json.dumps({"statement": {"detected_pan": PAN_A}})
    conn = _tiny_v8_db(cfg, account_external_id="A1", history=history)
    conn.execute("UPDATE import_commits SET checksum = 'bad'")
    conn.commit()
    conn.close()
    with pytest.raises(MigrationError, match="damaged"):
        migrate(cfg.db_path, backups_dir=cfg.backups_dir, backup=False)
    check = sqlite3.connect(str(cfg.db_path))
    try:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 8
        assert PAN_A in str(check.execute("SELECT content FROM import_commits").fetchone()[0])
    finally:
        check.close()


def test_v8_migration_refuses_existing_encrypted_secrets_without_matching_key(
    tmp_path: Path,
) -> None:
    from chavanni.core.db.migrate import MigrationError

    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    conn = _tiny_v8_db(cfg, account_external_id="A1")
    conn.execute(
        "INSERT INTO secrets (name, nonce, ciphertext, updated_at) VALUES ('s', ?, ?, '2026-01-01')",
        (b"n" * 12, b"c" * 32),
    )
    conn.commit()
    conn.close()
    with pytest.raises(MigrationError, match="Cannot safely use"):
        migrate(cfg.db_path, backups_dir=cfg.backups_dir, backup=False)
    check = sqlite3.connect(str(cfg.db_path))
    try:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 8
        assert PAN_A in str(check.execute("SELECT pan FROM pans").fetchone()[0])
    finally:
        check.close()


def test_v8_full_backup_without_master_key_restores_with_generated_key(tmp_path: Path) -> None:
    from chavanni.core.db.full_backup import create_full_backup_file, restore_full_backup
    from chavanni.core.ledger.engine import load_ledger

    src = Config.load(data_dir=tmp_path / "src" / "data", config_dir=tmp_path / "src" / "cfg")
    src.ensure_dirs()
    conn = _tiny_v8_db(src, account_external_id="A1")
    conn.close()
    src.imports_dir.mkdir(parents=True, exist_ok=True)
    raw = f"%PDF-1.4 old raw {PAN_A}".encode()
    (src.imports_dir / ("b" * 64)).write_bytes(raw)
    assert not (src.config_dir / "master.key").exists()
    backup = tmp_path / "old.chavanni-backup"
    sconn = sqlite3.connect(str(src.db_path))
    try:
        create_full_backup_file(src, sconn, "a long passphrase", backup)
    finally:
        sconn.close()

    fresh = Config.load(data_dir=tmp_path / "fresh" / "data", config_dir=tmp_path / "fresh" / "cfg")
    restore_full_backup(fresh, backup, "a long passphrase")
    assert (fresh.config_dir / "master.key").is_file()
    fconn = connect_rw(fresh.db_path)
    try:
        ledger = load_ledger(fconn)
        assert set(ledger.pans) == {PAN_A}
    finally:
        fconn.close()
    assert read_raw_file(
        fresh.imports_dir / ("b" * 64), StorageKey((fresh.config_dir / "master.key").read_bytes())
    ) == raw
    assert not _scan_bytes_for(fresh.db_path, PAN_A.encode())


def test_saved_mapping_that_maps_a_pan_column_to_account_is_tokenised(tmp_path: Path) -> None:
    from chavanni.core.ingest.parsers.mapped import analyze_mapping

    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        raw = (
            b"Date,Type,Name,ISIN,Quantity,Price,PAN\n"
            b"15-04-2025,BUY,Test Ltd,INE000A01011,10,100,ABCDE1234F\n"
        )
        plan = analyze_mapping(conn, raw, "trades.csv")
        mapping = dict(plan["mapping"])
        mapping["fields"] = list(mapping["fields"])
        mapping["fields"][-1] = "account"
        mapping["kind"] = "shares_etf"
        mapping["account_name"] = "Broker"
        prev = preview_import(conn, raw, "trades.csv", mapping=mapping)
        commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: PAN_A for u in prev.unconfirmed_accounts},
        )
        ext = str(conn.execute("SELECT external_id FROM accounts").fetchone()[0])
        assert PAN_A not in ext and ext.startswith("pt-")
        assert _scan_db_strings(conn, {PAN_A}) == []
        assert not _scan_bytes_for(cfg.db_path, PAN_A.encode())
    finally:
        conn.close()
