"""End-to-end tests for built-in proposer, day-change adjustment, review queue hardening, Reconcile hint, and MCP PAN isolation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.change_sets import ChangeSetValidationError, canonical_ops_fingerprint
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.extensions.corporate_action_proposer import run_corporate_action_proposer
from chavanni.core.feeds.corporate_actions_sync import (
    run_corporate_actions_backfill,
    sync_corporate_actions_data,
)
from chavanni.core.feeds.nse_bhavcopy import BhavcopyRow, record_nse_bhavcopy_membership
from chavanni.core.ledger.corporate_actions import create_action, parse_draft
from chavanni.core.ledger.engine import compute_holdings, compute_reconcile, load_ledger
from chavanni.core.review_queue import (
    ReviewConflictError,
    approve_review_item,
    enqueue_change_set,
    get_review_item,
    list_review_items,
    preview_review_item,
    reject_review_item,
    undo_review_item,
)
from chavanni.core.settings import create_mcp_token, set_app_settings
from chavanni.web.app import create_app


def _setup(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path, backup=False)
    conn = connect_rw(cfg.db_path)
    return cfg, conn


def _add_holding(
    conn,
    *,
    isin: str,
    symbol: str,
    qty: str = "10",
    price: str = "1000",
    trade_date: str = "2026-01-10",
    owner_pan: str | None = "ABCDE1234F",
    account_kind: str = "demat",
) -> tuple[int, int]:
    with write_tx(conn):
        if owner_pan:
            conn.execute(
                "INSERT OR IGNORE INTO pans (pan, pan_id, label, is_primary, created_at) VALUES (?, ?, ?, 1, '2026-01-01T00:00:00+00:00')",
                (owner_pan, f"p_{owner_pan[:5]}", f"Owner {owner_pan[:5]}"),
            )
        cur_a = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES (?, 'Manual', ?, ?, '2026-01-01T00:00:00+00:00')",
            (account_kind, f"EXT-{symbol}-{owner_pan or 'MANUAL'}", owner_pan),
        )
        aid = int(cur_a.lastrowid)
        row_i = conn.execute("SELECT id FROM instruments WHERE isin = ?", (isin,)).fetchone()
        if row_i is not None:
            iid = int(row_i["id"])
        else:
            cur_i = conn.execute(
                "INSERT INTO instruments (kind, isin, ticker, exchange, name, currency) VALUES ('equity', ?, ?, 'NSE', ?, 'INR')",
                (isin, symbol, f"{symbol} Ltd"),
            )
            iid = int(cur_i.lastrowid)
        amt = str(Decimal(qty) * Decimal(price))
        conn.execute(
            """
            INSERT INTO ledger_events (
                account_id, instrument_id, event_type, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at
            ) VALUES (?, ?, 'BUY', ?, ?, ?, ?, '0', 'manual', ?, '2026-01-10T00:00:00+00:00')
            """,
            (aid, iid, trade_date, qty, price, amt, f"test:{aid}:{iid}:{trade_date}"),
        )
    return aid, iid


def _insert_feed(
    conn,
    *,
    source: str = "nse_pr_bc",
    exchange: str = "NSE",
    trade_date: str = "2026-12-23",
    ex_date: str = "2026-12-23",
    symbol: str,
    isin: str,
    new_isin: str | None = None,
    raw_purpose: str,
    event_category: str,
    prev_close: str | None = None,
    close_price: str | None = None,
    scrip_code: str | None = None,
) -> None:
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO corporate_action_feed (
                source, exchange, trade_date, ex_date, record_date, symbol, series,
                scrip_code, isin, new_isin, raw_purpose, event_category,
                prev_close, close_price, source_file, source_url, fetched_at, detail_json
            ) VALUES (?, ?, ?, ?, NULL, ?, 'EQ', ?, ?, ?, ?, ?, ?, ?, 'PR231226.zip/bc231226.csv',
                      'https://nsearchives.nseindia.com/PR231226.zip', '2026-12-23T14:00:00+00:00', '{}')
            """,
            (
                source,
                exchange,
                trade_date,
                ex_date,
                symbol,
                scrip_code,
                isin,
                new_isin,
                raw_purpose,
                event_category,
                prev_close,
                close_price,
            ),
        )


def test_ex_date_day_change_adjustment_and_bosch_20x_roundtrip(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    try:
        _aid, iid = _add_holding(conn, isin="INE323A01026", symbol="BOSCHLTD", qty="10", price="20000")
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency)
                VALUES (?, '2026-12-23', 'nse_bhavcopy', '1000.00', '20000.00', 'INR')
                """,
                (iid,),
            )

        _insert_feed(
            conn,
            symbol="BOSCHLTD",
            isin="INE323A01026",
            raw_purpose="BONUS 3:1 / FVSPLT FRM RS 10 TO RS 2",
            event_category="split_and_bonus",
            prev_close="20000.00",
            close_price="1000.00",
        )
        res = run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        assert res["proposals_submitted"] == 1

        items = list_review_items(conn, state="pending")["items"]
        assert len(items) == 1
        item_id = items[0]["id"]
        detail = get_review_item(conn, item_id)
        # Standardized order: SPLIT -> BONUS
        ops = detail["options"][0]["operations"]
        assert [op["action_kind"] for op in ops] == ["SPLIT", "BONUS"]

        # Preview: 10 units -> 200 units
        prev = preview_review_item(conn, cfg, item_id, as_of=date(2026, 12, 23))
        assert prev["change_set_preview"]["can_apply"] is True
        imp = prev["change_set_preview"]["account_impacts"][0]
        assert imp["before_units"] == "10"
        assert imp["after_units"] == "200"

        # Approve
        approve_review_item(
            conn, cfg, item_id, preview_revision=prev["preview_revision"], as_of=date(2026, 12, 23)
        )
        # Valuation day change on ex-date must be 0% (NOT -95%!), while raw prices row is untouched!
        ledger = load_ledger(conn, as_of=date(2026, 12, 23))
        val = compute_holdings(ledger)[0]
        assert val.units == Decimal("200")
        assert val.market_value == Decimal("200000.00")
        assert val.day_change == Decimal("0")
        assert val.day_change_pct == Decimal("0")
        raw_px = conn.execute("SELECT price, prev_close FROM prices WHERE instrument_id = ?", (iid,)).fetchone()
        assert (raw_px["price"], raw_px["prev_close"]) == ("1000.00", "20000.00")

        # Undo restores 10 units cleanly!
        undo_review_item(conn, item_id)
        ledger_after = load_ledger(conn, as_of=date(2026, 12, 23))
        assert compute_holdings(ledger_after)[0].units == Decimal("10")
    finally:
        conn.close()


def test_proposer_manual_holdings_price_warning_needs_details_and_toggle(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    try:
        # Manual holding with owner_pan=None!
        _aid, iid = _add_holding(
            conn, isin="INE002A01018", symbol="RELIANCE", qty="5", owner_pan=None, account_kind="manual"
        )
        # Official NSE split with conflicting price ratio -> attaches price mismatch warning!
        _insert_feed(
            conn,
            symbol="RELIANCE",
            isin="INE002A01018",
            ex_date="2026-12-20",
            raw_purpose="FVSPLT FRM RS 10 TO RS 2",
            event_category="split",
            prev_close="1000.00",
            close_price="950.00",  # 1.05x instead of 5x -> >20% discrepancy
        )
        # Demerger -> "Needs details" notice
        _insert_feed(
            conn,
            symbol="RELIANCE",
            isin="INE002A01018",
            ex_date="2026-12-22",
            raw_purpose="DEMERGER OF NEWCO",
            event_category="demerger",
        )
        # Future ex-date -> skipped
        _insert_feed(
            conn,
            symbol="RELIANCE",
            isin="INE002A01018",
            ex_date="2026-12-29",
            raw_purpose="BONUS 1:1",
            event_category="bonus",
        )

        res = run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        assert res["proposals_submitted"] == 1
        assert res["notices_submitted"] == 1

        items = list_review_items(conn, state="pending")["items"]
        assert len(items) == 2
        split_item = next(it for it in items if not it["needs_details"])
        notice_item = next(it for it in items if it["needs_details"])

        assert len(split_item["proposal_warnings"]) == 1
        assert "5" in split_item["proposal_warnings"][0]

        # Notice item cannot be approved (409 needs_details)
        n_prev = preview_review_item(conn, cfg, notice_item["id"], as_of=date(2026, 12, 23))
        assert n_prev["change_set_preview"]["can_apply"] is False
        assert n_prev["change_set_preview"]["needs_details"] is True
        with pytest.raises(ReviewConflictError) as exc_info:
            approve_review_item(
                conn,
                cfg,
                notice_item["id"],
                preview_revision=n_prev["preview_revision"],
                as_of=date(2026, 12, 23),
            )
        assert exc_info.value.code == "needs_details"

        # Recording the demerger directly resolves the pending notice!
        create_action(
            conn,
            parse_draft(
                instrument_id=iid,
                action_kind="DEMERGER",
                ex_date="2026-12-22",
                ratio_num="1",
                ratio_den="1",
                retained_cost_pct="90",
                new_isin="INE999D01011",
                new_name="NewCo Ltd",
            ),
        )
        assert get_review_item(conn, notice_item["id"])["state"] == "rejected"

        # Turning off proposer stops new proposals while preserving existing pending items.
        set_app_settings(conn, {"builtin_ca_proposer_enabled": "false"})
        _insert_feed(
            conn,
            symbol="RELIANCE",
            isin="INE002A01018",
            ex_date="2026-12-23",
            raw_purpose="BONUS 1:1",
            event_category="bonus",
        )
        res_off = run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        assert res_off["skipped"] is True
        assert len(list_review_items(conn, state="pending")["items"]) == 1
    finally:
        conn.close()


def test_review_queue_multi_option_suppression_semantic_identity_and_mcp_block(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    try:
        _aid, _iid = _add_holding(conn, isin="INE111C01011", symbol="BSETEST", qty="10")

        # 1. Semantic identity: 10:2 == 5:1 and [BONUS, SPLIT] == [SPLIT, BONUS]
        fp1 = canonical_ops_fingerprint(
            [
                {"op": "corporate_action", "action_kind": "SPLIT", "isin": "INE111C01011", "ex_date": "2026-12-20", "ratio_num": "5", "ratio_den": "1"},
                {"op": "corporate_action", "action_kind": "BONUS", "isin": "INE111C01011", "ex_date": "2026-12-20", "ratio_num": "3", "ratio_den": "1"},
            ],
            conn=conn,
        )
        fp2 = canonical_ops_fingerprint(
            [
                {"op": "corporate_action", "action_kind": "BONUS", "isin": "INE111C01011", "ex_date": "2026-12-20", "ratio_num": "6", "ratio_den": "2"},
                {"op": "corporate_action", "action_kind": "SPLIT", "isin": "INE111C01011", "ex_date": "2026-12-20", "ratio_num": "10", "ratio_den": "2"},
            ],
            conn=conn,
        )
        assert fp1 == fp2

        # 2. BSE same-ISIN 2:1 price drop -> owner-choice (Split 2:1 vs Bonus 1:1)
        _insert_feed(
            conn,
            source="bse_bhavcopy",
            exchange="BSE",
            symbol="BSETEST",
            isin="INE111C01011",
            ex_date="2026-12-21",
            raw_purpose="BSE price ratio 2:1",
            event_category="price_ratio",
            prev_close="1000",
            close_price="500",
            scrip_code="500111",
        )
        run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        items = list_review_items(conn, state="pending")["items"]
        assert len(items) == 1
        item_id = items[0]["id"]
        assert items[0]["inferred_from_prices"] is True
        assert items[0]["option_count"] == 2

        # Repeated run must NOT duplicate sources or clear preview_revision!
        prev = preview_review_item(conn, cfg, item_id, as_of=date(2026, 12, 23))
        run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        detail = get_review_item(conn, item_id)
        assert detail["source_count"] == 1
        assert detail["preview_revision"] == prev["preview_revision"]

        # Official MCP agent proposing matching BONUS merges into the pending choice item!
        enqueue_change_set(
            conn,
            operations=[
                {"action_kind": "BONUS", "isin": "INE111C01011", "ex_date": "2026-12-21", "ratio_num": "1", "ratio_den": "1"}
            ],
            producer="mcp_token:99",
            producer_label="External Agent",
        )
        assert len(list_review_items(conn, state="pending")["items"]) == 1
        merged_detail = get_review_item(conn, item_id)
        assert merged_detail["source_count"] == 2
        # Bonus option is now corroborated (not inferred), Split option stays inferred!
        by_kind = {opt["operations"][0]["action_kind"]: opt for opt in merged_detail["options"]}
        assert by_kind["BONUS"]["inferred_from_prices"] is False
        assert by_kind["SPLIT"]["inferred_from_prices"] is True

        # Rejecting multi-option choice suppresses identical re-submission across producers!
        reject_review_item(conn, item_id, reason="Neither")
        enqueue_change_set(
            conn,
            operations=[{"action_kind": "SPLIT", "isin": "INE111C01011", "ex_date": "2026-12-21", "ratio_num": "2", "ratio_den": "1"}],
            choices=[
                {"id": "s", "label": "Split 2:1", "operations": [{"action_kind": "SPLIT", "isin": "INE111C01011", "ex_date": "2026-12-21", "ratio_num": "2", "ratio_den": "1"}]},
                {"id": "b", "label": "Bonus 1:1", "operations": [{"action_kind": "BONUS", "isin": "INE111C01011", "ex_date": "2026-12-21", "ratio_num": "1", "ratio_den": "1"}]},
            ],
            producer="mcp_token:100",
            producer_label="Another Agent",
        )
        assert len(list_review_items(conn, state="pending")["items"]) == 0

        # 3. Public enqueue_change_set (MCP path) explicitly disallows corporate_action_notice!
        with pytest.raises(ChangeSetValidationError, match="not allowed"):
            enqueue_change_set(
                conn,
                operations=[
                    {
                        "op": "corporate_action_notice",
                        "notice_kind": "DEMERGER",
                        "isin": "INE111C01011",
                        "ex_date": "2026-12-22",
                        "purpose_text": "DEMERGER",
                    }
                ],
                producer="mcp_token:1",
                producer_label="External Agent",
            )
    finally:
        conn.close()


def test_reconcile_clean_ratio_hint_is_read_only_and_ignores_non_clean(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    try:
        aid, iid = _add_holding(conn, isin="INE002A01018", symbol="RELIANCE", qty="20")
        with write_tx(conn):
            cur_f = conn.execute(
                """
                INSERT INTO import_files (filename, sha256, source_kind, parser_version, status, imported_at)
                VALUES ('cdsl.pdf', 'deadbeef1234', 'cdsl_dpc9', '1', 'committed', '2026-12-20T00:00:00+00:00')
                """
            )
            fid = int(cur_f.lastrowid)
            conn.execute(
                """
                INSERT INTO statement_snapshots (
                    account_id, instrument_id, as_of, reported_units, reported_value, source_kind, import_file_id
                ) VALUES (?, ?, '2026-12-20', '100', '100000', 'cdsl_dpc9', ?)
                """,
                (aid, iid, fid),
            )
        ledger = load_ledger(conn, as_of=date(2026, 12, 23))
        rows = compute_reconcile(ledger)
        assert len(rows) == 1
        assert rows[0].status == "mismatch"
        assert rows[0].corporate_action_hint is not None
        assert "5×" in rows[0].corporate_action_hint
        assert "5:1 split or 4:1 bonus" in rows[0].corporate_action_hint
        # Never creates a review_items proposal!
        assert conn.execute("SELECT COUNT(*) FROM review_items").fetchone()[0] == 0
    finally:
        conn.close()


def test_consent_switch_enforced_on_sync_and_backfill(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    try:
        res = sync_corporate_actions_data(conn, as_of=date(2026, 12, 23))
        assert res["skipped"] is True
        assert res["data_date"] is None
        with pytest.raises(RuntimeError, match="Corporate-action data sync is off"):
            run_corporate_actions_backfill(conn, date(2026, 12, 1), date(2026, 12, 2))
    finally:
        conn.close()


def test_mcp_get_corporate_action_feed_and_pan_bse_isolation(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    try:
        # PAN A holds NSE share INFY; PAN B holds BSE-only share BSEONLY
        _add_holding(conn, isin="INE009A01021", symbol="INFY", owner_pan="ABCDE1234F")
        _add_holding(conn, isin="INE999B01015", symbol="BSEONLY", owner_pan="FGHIJ5678K")
        record_nse_bhavcopy_membership(
            conn,
            [BhavcopyRow(date(2026, 12, 22), "INFY", "EQ", "INE009A01021", Decimal("1500"), Decimal("1490"))],
        )
        _insert_feed(
            conn,
            source="nse_pr_bc",
            exchange="NSE",
            symbol="INFY",
            isin="INE009A01021",
            raw_purpose="BONUS 1:1",
            event_category="bonus",
        )
        _insert_feed(
            conn,
            source="bse_bhavcopy",
            exchange="BSE",
            symbol="BSEONLY",
            isin="INE999B01015",
            raw_purpose="BSE price ratio 2:1",
            event_category="price_ratio",
            prev_close="1000",
            close_price="500",
            scrip_code="500999",
        )
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO job_runs (job_name, status, started_at, finished_at, summary, error)
                VALUES (
                    'sync-corporate-actions', 'failed',
                    '2026-12-22T14:00:00+00:00', '2026-12-22T14:00:05+00:00',
                    '{"data_date":"2026-12-22","bse":{"bse_only_count":1},"proposer":{"proposals_submitted":1}}',
                    'RuntimeError: BSE download failed: HTTP 403'
                )
                """
            )

        pan_a_id = conn.execute("SELECT pan_id FROM pans WHERE pan = 'ABCDE1234F'").fetchone()["pan_id"]
        _, _, tok_a = create_mcp_token(conn, "PAN A", allowed_pan_ids=[pan_a_id])

        app = create_app(cfg)
        with TestClient(app, base_url="https://localhost") as client:
            headers = {
                "Authorization": f"Bearer {tok_a}",
                "Accept": "application/json, text/event-stream",
            }
            # 1. Even with held_only=False, PAN A must NEVER see PAN B's conditional BSE row!
            r_feed = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "get_corporate_action_feed",
                        "arguments": {"held_only": False},
                    },
                },
            )
            assert r_feed.status_code == 200
            body_text = r_feed.text
            assert "INE999B01015" not in body_text
            assert "BSEONLY" not in body_text
            assert "HTTP 403" not in body_text
            assert "INE009A01021" in body_text

            # 2. get_job_status must NOT leak PAN B's BSE counts/errors to PAN A!
            r_jobs = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_job_status", "arguments": {}},
                },
            )
            assert r_jobs.status_code == 200
            assert "bse_only_count" not in r_jobs.text
            assert "HTTP 403" not in r_jobs.text
    finally:
        conn.close()
