"""Core tests for Inbox review queue, change sets, dedup/merge, staleness, undo, and migration v4 (issue #212)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from chavanni.core.config import Config
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw, write_tx
from chavanni.core.db.migrate import MIGRATIONS_DIR, migrate
from chavanni.core.export_format import EXPORTED_TABLES, LEFT_OUT_TABLES, REBUILT_FROM_FEED_TABLES
from chavanni.core.ledger.corporate_actions import create_action, parse_draft
from chavanni.core.ledger.engine import compute_reconcile, load_ledger
from chavanni.core.review_queue import (
    MAX_REVIEW_PAYLOAD_BYTES,
    ReviewConflictError,
    ReviewPayloadTooLargeError,
    approve_review_item,
    enqueue_change_set,
    enqueue_statement,
    get_review_item,
    list_review_items,
    preview_review_item,
    reject_review_item,
    reopen_review_item,
    undo_review_item,
)


def _setup_db(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at, pan_id) VALUES (?, ?, 1, '2026-01-01T00:00:00+00:00', 'pan_primary')",
            ("ABCDE1234F", "Primary"),
        )
    return cfg, conn


def _seed_equity_holding(conn: sqlite3.Connection, *, isin: str = "INE002A01018", qty: str = "10") -> int:
    with write_tx(conn):
        acc_id = int(
            conn.execute(
                """
                INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at)
                VALUES ('broker', 'Zerodha', 'ZRD-1', 'ABCDE1234F', 'single', 'active', '2026-01-01T00:00:00+00:00')
                """
            ).lastrowid
        )
        inst_id = int(
            conn.execute(
                """
                INSERT INTO instruments (kind, isin, ticker, exchange, name, currency, metadata)
                VALUES ('equity', ?, 'RELIANCE', 'NSE', 'Reliance Industries', 'INR', '{}')
                """,
                (isin,),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO ledger_events (
                event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                currency, source_kind, dedup_key, occurrence_index, detail, created_at, origin
            ) VALUES (
                'BUY', ?, ?, '2024-01-10', ?, '1000.00', '10000.00', '0',
                'INR', 'manual', 'seed-buy-1', 0, '{}', '2026-01-01T00:00:00+00:00', 'manual'
            )
            """,
            (acc_id, inst_id, qty),
        )
    return inst_id


def test_statement_lifecycle_reconcile_provenance_and_exact_undo(tmp_path: Path) -> None:
    cfg, conn = _setup_db(tmp_path)
    try:
        statement = {
            "format": "statement-v1",
            "events": [
                {
                    "account": "FOLIO-99",
                    "pan": "ABCDE1234F",
                    "institution": "Parag Parikh",
                    "kind": "mutual_fund",
                    "isin": "INF879O01027",
                    "name": "PPFAS Flexi Cap",
                    "event_type": "BUY",
                    "trade_date": "2024-05-10",
                    "quantity": "50",
                    "price": "80.00",
                    "amount": "4000.00",
                }
            ],
            "snapshots": [
                {
                    "account": "FOLIO-99",
                    "pan": "ABCDE1234F",
                    "institution": "Parag Parikh",
                    "kind": "mutual_fund",
                    "isin": "INF879O01027",
                    "name": "PPFAS Flexi Cap",
                    "as_of": "2024-05-31",
                    "reported_units": "50",
                    "reported_value": "4100.00",
                }
            ],
        }
        r1 = enqueue_statement(
            conn,
            statement=statement,
            producer="mcp_token:1",
            producer_label="Claude",
            retry_key="rk-1",
            title="PPFAS May",
        )
        assert r1.state == "queued" and r1.deduplicated is False

        # Same retry_key + same content -> idempotent dedup
        r1_dup = enqueue_statement(
            conn,
            statement=statement,
            producer="mcp_token:1",
            producer_label="Claude",
            retry_key="rk-1",
        )
        assert r1_dup.submission_id == r1.submission_id
        assert r1_dup.deduplicated is True

        # Same retry_key + different content -> 409 conflict
        with pytest.raises(ReviewConflictError) as conflict_exc:
            enqueue_statement(
                conn,
                statement={**statement, "title": "Different"},
                producer="mcp_token:1",
                producer_label="Claude",
                retry_key="rk-1",
            )
        assert conflict_exc.value.code == "retry_key_conflict"

        items = list_review_items(conn, state="pending")["items"]
        assert len(items) == 1
        item_id = items[0]["id"]

        prev = preview_review_item(conn, cfg, item_id)
        assert prev["statement_preview"].new_count == 1
        assert prev["statement_preview"].transcribed_by_agent is True

        approved = approve_review_item(conn, cfg, item_id, preview_revision=prev["preview_revision"])
        assert approved["state"] == "applied"
        assert approved["applied_result"]["inserted_events"] == 1
        assert approved["applied_result"]["commit_seq"] is not None

        # Verify Reconcile propagates transcribed_by_agent=True
        ledger = load_ledger(conn, as_of=date(2024, 6, 1))
        rec_rows = compute_reconcile(ledger)
        assert len(rec_rows) == 1
        assert rec_rows[0].transcribed_by_agent is True
        assert rec_rows[0].status == "match"

        # Undo succeeds and reverses the import
        undone = undo_review_item(conn, item_id)
        assert undone["state"] == "undone"
        assert undone["applied_result"]["undo"]["reversed_events"] == 1
        ledger_after = load_ledger(conn, as_of=date(2024, 6, 1))
        assert len(ledger_after.events) == 0

        # Re-submitting an already-imported statement -> approval inserts 0 -> undo refused with 409
        reopen_review_item(conn, item_id)
        prev2 = preview_review_item(conn, cfg, item_id)
        approve_review_item(conn, cfg, item_id, preview_revision=prev2["preview_revision"])
        r2 = enqueue_statement(
            conn, statement=statement, producer="mcp_token:1", producer_label="Claude"
        )
        assert r2.state == "queued"
        dup_item_id = list_review_items(conn, state="pending")["items"][0]["id"]
        dup_prev = preview_review_item(conn, cfg, dup_item_id)
        approve_review_item(conn, cfg, dup_item_id, preview_revision=dup_prev["preview_revision"])
        with pytest.raises(ReviewConflictError) as undo_exc:
            undo_review_item(conn, dup_item_id)
        assert undo_exc.value.code == "undo_blocked"
    finally:
        conn.close()


def test_multi_op_split_and_isin_change_atomic_preview_apply_and_undo(tmp_path: Path) -> None:
    cfg, conn = _setup_db(tmp_path)
    try:
        _seed_equity_holding(conn, isin="INE002A01018", qty="10")
        ops = [
            {
                "action_kind": "SPLIT",
                "isin": "INE002A01018",
                "ex_date": "2024-06-15",
                "ratio_num": "2",
                "ratio_den": "1",
            },
            {
                "action_kind": "ISIN_CHANGE",
                "isin": "INE002A01018",
                "ex_date": "2024-06-15",
                "new_isin": "INE002A01026",
            },
        ]
        enqueue_change_set(
            conn,
            operations=ops,
            producer="mcp_token:1",
            producer_label="Agent A",
            evidence={"source": "NSE circular", "url": "https://example.com/nse", "quote": "2:1 split + ISIN change"},
        )
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]

        prev = preview_review_item(conn, cfg, item_id, as_of=date(2024, 7, 1))
        cs_prev = prev["change_set_preview"]
        assert cs_prev["can_apply"] is True
        assert len(cs_prev["operations"]) == 2
        assert len(cs_prev["account_impacts"]) == 2
        by_isin = {row["isin"]: row for row in cs_prev["account_impacts"]}
        assert by_isin["INE002A01018"]["before_units"] == "10"
        assert by_isin["INE002A01018"]["after_units"] == "0"
        assert by_isin["INE002A01026"]["before_units"] == "0"
        assert by_isin["INE002A01026"]["after_units"] == "20"

        # Preview must not have written anything!
        assert conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0] == 0

        approved = approve_review_item(
            conn, cfg, item_id, preview_revision=prev["preview_revision"], as_of=date(2024, 7, 1)
        )
        assert approved["state"] == "applied"
        ca_ids = approved["applied_result"]["corporate_action_ids"]
        assert len(ca_ids) == 2
        assert conn.execute("SELECT COUNT(*) FROM corporate_actions WHERE retired_at IS NULL").fetchone()[0] == 2

        # Atomic undo reverses both in reverse order (ISIN_CHANGE then SPLIT)
        undone = undo_review_item(conn, item_id)
        assert undone["state"] == "undone"
        assert conn.execute("SELECT COUNT(*) FROM corporate_actions WHERE retired_at IS NULL").fetchone()[0] == 0
    finally:
        conn.close()


def test_same_day_split_and_bonus_stay_separate_and_cross_producer_merge(tmp_path: Path) -> None:
    cfg, conn = _setup_db(tmp_path)
    try:
        inst_id = _seed_equity_holding(conn, isin="INE002A01018", qty="10")

        # Same-day SPLIT and BONUS must NOT merge!
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "2", "ratio_den": "1"}],
            producer="mcp_token:1",
            producer_label="Agent A",
        )
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "BONUS", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "1", "ratio_den": "1"}],
            producer="mcp_token:1",
            producer_label="Agent A",
        )
        pending = list_review_items(conn, state="pending")["items"]
        assert len(pending) == 2

        # Different producer submits differing ratio for the same SPLIT -> merges into options!
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "5", "ratio_den": "1"}],
            producer="mcp_token:2",
            producer_label="Agent B",
        )
        pending_after = list_review_items(conn, state="pending")["items"]
        assert len(pending_after) == 2
        split_item = next(it for it in pending_after if "Split" in it["title"])
        detail = get_review_item(conn, split_item["id"])
        assert detail["source_count"] == 2
        assert len(detail["options"]) == 2

        # Rejecting bonus suppresses identical re-submission, until owner clicks Reopen
        bonus_item = next(it for it in pending_after if "Bonus" in it["title"])
        reject_review_item(conn, bonus_item["id"], reason="Not applicable")
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "BONUS", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "1", "ratio_den": "1"}],
            producer="mcp_token:2",
            producer_label="Agent B",
        )
        assert get_review_item(conn, bonus_item["id"])["state"] == "rejected"
        reopen_review_item(conn, bonus_item["id"])
        assert get_review_item(conn, bonus_item["id"])["state"] == "pending"

        # Already-recorded corporate action creates NO pending item
        create_action(
            conn,
            parse_draft(
                instrument_id=inst_id,
                action_kind="BONUS",
                ex_date="2024-08-01",
                ratio_num="1",
                ratio_den="2",
            ),
        )
        before_count = len(list_review_items(conn, state="all")["items"])
        receipt = enqueue_change_set(
            conn,
            operations=[{"action_kind": "BONUS", "isin": "INE002A01018", "ex_date": "2024-08-01", "ratio_num": "1", "ratio_den": "2"}],
            producer="mcp_token:1",
            producer_label="Agent A",
        )
        assert receipt.state == "queued"
        assert len(list_review_items(conn, state="all")["items"]) == before_count
    finally:
        conn.close()


def test_stale_preview_revision_on_unheld_instrument_and_data_mode_preserves_choices(tmp_path: Path) -> None:
    cfg, conn = _setup_db(tmp_path)
    try:
        _seed_equity_holding(conn, isin="INE002A01018", qty="10")
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "2", "ratio_den": "1"}],
            producer="mcp_token:1",
            producer_label="Agent A",
        )
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "5", "ratio_den": "1"}],
            producer="mcp_token:2",
            producer_label="Agent B",
        )
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]
        prev = preview_review_item(
            conn,
            cfg,
            item_id,
            owner_choices={"selected_option_id": "option-2"},
            as_of=date(2024, 7, 1),
            data_mode_generation="real:1",
        )

        # Adding an UNHELD catalogue instrument must invalidate preview_revision!
        with write_tx(conn):
            conn.execute(
                "INSERT INTO instruments (kind, isin, name, currency, metadata) VALUES ('equity', 'INE999A01011', 'Unheld Co', 'INR', '{}')"
            )
        with pytest.raises(ReviewConflictError) as stale_exc:
            approve_review_item(
                conn,
                cfg,
                item_id,
                preview_revision=prev["preview_revision"],
                as_of=date(2024, 7, 1),
                data_mode_generation="real:1",
            )
        assert stale_exc.value.code == "preview_stale"

        # Refresh preview preserves selected_option_id="option-2"
        refreshed = preview_review_item(
            conn, cfg, item_id, as_of=date(2024, 7, 1), data_mode_generation="real:1"
        )
        assert refreshed["owner_choices"]["selected_option_id"] == "option-2"

        # Changing data_mode_generation must also invalidate preview_revision!
        with pytest.raises(ReviewConflictError) as mode_exc:
            approve_review_item(
                conn,
                cfg,
                item_id,
                preview_revision=refreshed["preview_revision"],
                as_of=date(2024, 7, 1),
                data_mode_generation="sample:2",
            )
        assert mode_exc.value.code == "preview_stale"
    finally:
        conn.close()


def test_5mib_payload_limit_and_v3_to_v4_migration_classification(tmp_path: Path) -> None:
    cfg, conn = _setup_db(tmp_path)
    try:
        huge = {
            "format": "statement-v1",
            "notes": "x" * (MAX_REVIEW_PAYLOAD_BYTES + 100),
            "events": [],
        }
        with pytest.raises(ReviewPayloadTooLargeError):
            enqueue_statement(conn, statement=huge, producer="mcp_token:1", producer_label="A")

        # Verify every table in v4 schema is classified in export_format
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        classified = EXPORTED_TABLES | REBUILT_FROM_FEED_TABLES | set(LEFT_OUT_TABLES.keys())
        assert tables == classified
    finally:
        conn.close()

    # Verify v3 -> v4 upgrade preserves existing mcp_tokens with default ["read"] permissions
    v3_path = tmp_path / "v3.db"
    c = sqlite3.connect(str(v3_path))
    for name in ("001_initial.sql", "002_start_signin_and_passkey_rp_id.sql", "003_broker_recipes.sql"):
        c.executescript((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
    c.execute(
        "INSERT INTO mcp_tokens (label, token_prefix, token_hash, created_at) VALUES ('Old', 'chv_old12345', 'deadbeef', '2026-01-01T00:00:00+00:00')"
    )
    c.execute("PRAGMA user_version = 3")
    c.commit()
    c.close()

    migrate(v3_path, backup=False)
    c4 = connect_rw(v3_path)
    try:
        assert int(c4.execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION
        row = c4.execute("SELECT permissions, paused_at FROM mcp_tokens WHERE label = 'Old'").fetchone()
        assert json.loads(row["permissions"]) == ["read"]
        assert row["paused_at"] is None
    finally:
        c4.close()


def test_reread_preserves_transcribed_by_agent_and_passive_preview_does_not_churn_version(
    tmp_path: Path,
) -> None:
    from chavanni.core.ingest.pipeline.reread import reread_import_preview
    from chavanni.core.review_queue import queue_status

    cfg, conn = _setup_db(tmp_path)
    try:
        statement = {
            "format": "statement-v1",
            "events": [
                {
                    "account": "FOLIO-REREAD",
                    "pan": "ABCDE1234F",
                    "institution": "Parag Parikh",
                    "kind": "mutual_fund",
                    "isin": "INF879O01027",
                    "name": "PPFAS Flexi Cap",
                    "event_type": "BUY",
                    "trade_date": "2024-05-10",
                    "quantity": "25",
                    "price": "80.00",
                    "amount": "2000.00",
                }
            ],
            "snapshots": [
                {
                    "account": "FOLIO-REREAD",
                    "pan": "ABCDE1234F",
                    "institution": "Parag Parikh",
                    "kind": "mutual_fund",
                    "isin": "INF879O01027",
                    "name": "PPFAS Flexi Cap",
                    "as_of": "2024-05-31",
                    "reported_units": "25",
                    "reported_value": "2050.00",
                }
            ],
        }
        enqueue_statement(
            conn, statement=statement, producer="mcp_token:1", producer_label="Claude"
        )
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]

        # Passive preview must NOT churn review_queue_version!
        _cnt1, ver1 = queue_status(conn)
        prev = preview_review_item(conn, cfg, item_id)
        _cnt2, ver2 = queue_status(conn)
        assert ver2 == ver1

        approved = approve_review_item(conn, cfg, item_id, preview_revision=prev["preview_revision"])
        import_file_id = approved["applied_result"]["import_file_id"]

        # Previewing a non-pending (applied) item must be refused with 409 invalid_state
        with pytest.raises(ReviewConflictError) as state_exc:
            preview_review_item(conn, cfg, item_id)
        assert state_exc.value.code == "invalid_state"

        # Re-read of the approved MCP statement preserves transcribed_by_agent=True
        reread_preview, _raw_bytes, _reread_detail = reread_import_preview(
            conn, cfg, import_file_id
        )
        assert reread_preview.transcribed_by_agent is True
    finally:
        conn.close()


def test_multi_rejected_suppression_and_isin_vs_instrument_id_dedup(tmp_path: Path) -> None:
    cfg, conn = _setup_db(tmp_path)
    try:
        inst_id = _seed_equity_holding(conn, isin="INE002A01018", qty="10")

        # Producer 1 submits split 2:1 by ISIN; Producer 2 submits same split 2:1 by instrument_id -> single option!
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "2", "ratio_den": "1"}],
            producer="mcp_token:1",
            producer_label="Agent A",
        )
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "instrument_id": inst_id, "ex_date": "2024-06-15", "ratio_num": "2", "ratio_den": "1"}],
            producer="mcp_token:2",
            producer_label="Agent B",
        )
        pending = list_review_items(conn, state="pending")["items"]
        assert len(pending) == 1
        detail = get_review_item(conn, pending[0]["id"])
        assert detail["source_count"] == 2
        assert len(detail["options"]) == 1

        # Reject option A (2:1), then submit option B (5:1) and reject option B too.
        reject_review_item(conn, pending[0]["id"], reason="Wrong ratio A")
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "isin": "INE002A01018", "ex_date": "2024-06-15", "ratio_num": "5", "ratio_den": "1"}],
            producer="mcp_token:1",
            producer_label="Agent A",
        )
        pending_b = list_review_items(conn, state="pending")["items"]
        assert len(pending_b) == 1
        reject_review_item(conn, pending_b[0]["id"], reason="Wrong ratio B")

        # Re-submitting option A (2:1) — even by instrument_id — must STILL be suppressed!
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "instrument_id": inst_id, "ex_date": "2024-06-15", "ratio_num": "2", "ratio_den": "1"}],
            producer="mcp_token:3",
            producer_label="Agent C",
        )
        assert list_review_items(conn, state="pending")["items"] == []
    finally:
        conn.close()
