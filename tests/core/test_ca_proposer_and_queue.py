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
            trade_date="2026-12-20",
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


def test_format_reconcile_ratio_hint_preserves_integer_trailing_zeros() -> None:
    from chavanni.core.feeds.ca_ratios import format_reconcile_ratio_hint, match_clean_unit_ratio

    for rep, cmp_, expected_pair in (
        (Decimal("100"), Decimal("20"), "(100 vs 20)"),
        (Decimal("100.50"), Decimal("20.10"), "(100.5 vs 20.1)"),
        (Decimal("1000"), Decimal("200"), "(1000 vs 200)"),
    ):
        m = match_clean_unit_ratio(rep, cmp_)
        assert m is not None
        hint = format_reconcile_ratio_hint(rep, cmp_, m)
        assert expected_pair in hint, hint


def test_day2_nse_bc_relisting_no_retry_conflict_and_no_preview_churn(tmp_path: Path) -> None:
    import io
    import zipfile

    from chavanni.core.feeds.corporate_actions_nse import ingest_nse_pr_zip_bytes

    def _pr_zip(name: str, csv_text: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, csv_text.encode("utf-8"))
        return buf.getvalue()

    cfg, conn = _setup(tmp_path)
    try:
        _add_holding(conn, isin="INE009A01021", symbol="INFY", qty="10")
        csv_text = "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE\nEQ,INFY,2026-12-22,2026-12-22,BONUS 1:1\n"
        bhav = [BhavcopyRow(date(2026, 12, 20), "INFY", "EQ", "INE009A01021", Decimal("1500"), Decimal("1490"))]

        # Day 1 ingestion + proposer + owner preview
        ingest_nse_pr_zip_bytes(conn, trade_date=date(2026, 12, 20), pr_zip_bytes=_pr_zip("bc201226.csv", csv_text), bhavcopy_rows=bhav)
        run_corporate_action_proposer(conn, as_of=date(2026, 12, 22))
        items = list_review_items(conn, state="pending")["items"]
        assert len(items) == 1
        item_id = items[0]["id"]
        prev = preview_review_item(conn, cfg, item_id, as_of=date(2026, 12, 22))

        # Day 2 re-listing (different PR filename/URL, unchanged action): must NOT crash or churn!
        ingest_nse_pr_zip_bytes(conn, trade_date=date(2026, 12, 21), pr_zip_bytes=_pr_zip("bc211226.csv", csv_text), bhavcopy_rows=bhav)
        run_corporate_action_proposer(conn, as_of=date(2026, 12, 22))
        detail = get_review_item(conn, item_id)
        assert detail["source_count"] == 1
        assert detail["preview_revision"] == prev["preview_revision"]
        # Zero false price-mismatch warning from pre-ex day bhavcopy!
        assert detail["proposal_warnings"] == []
    finally:
        conn.close()


def test_multi_option_rejection_suppresses_single_option_and_reordered_resubmission(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    try:
        _add_holding(conn, isin="INE111C01011", symbol="BSETEST", qty="10")
        split_op = {"action_kind": "SPLIT", "isin": "INE111C01011", "ex_date": "2026-12-21", "ratio_num": "2", "ratio_den": "1"}
        bonus_op = {"action_kind": "BONUS", "isin": "INE111C01011", "ex_date": "2026-12-21", "ratio_num": "1", "ratio_den": "1"}

        enqueue_change_set(
            conn,
            operations=[split_op],
            choices=[
                {"id": "split", "label": "Split 2:1", "operations": [split_op]},
                {"id": "bonus", "label": "Bonus 1:1", "operations": [bonus_op]},
            ],
            producer="builtin:corporate_actions",
            producer_label="Built-in",
        )
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]
        reject_review_item(conn, item_id, reason="Neither")

        # Subsequent single-option BONUS submission (different primary dedup_key!) must be suppressed!
        enqueue_change_set(
            conn,
            operations=[bonus_op],
            producer="mcp_token:5",
            producer_label="External Agent",
        )
        # Reordered multi-option [BONUS, SPLIT] must ALSO be suppressed!
        enqueue_change_set(
            conn,
            operations=[bonus_op],
            choices=[
                {"id": "b", "label": "Bonus 1:1", "operations": [bonus_op]},
                {"id": "s", "label": "Split 2:1", "operations": [split_op]},
            ],
            producer="mcp_token:6",
            producer_label="Another Agent",
        )
        assert list_review_items(conn, state="pending")["items"] == []
    finally:
        conn.close()


def test_recorded_demerger_suppression_and_distinct_same_day_demerger_disambiguation(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    try:
        _aid, iid = _add_holding(conn, isin="INE002A01018", symbol="PARENT", qty="10")
        _insert_feed(
            conn,
            symbol="PARENT",
            isin="INE002A01018",
            ex_date="2026-12-22",
            raw_purpose="DEMERGER OF ALPHA HOTELS",
            event_category="demerger",
        )
        _insert_feed(
            conn,
            symbol="PARENT",
            isin="INE002A01018",
            ex_date="2026-12-22",
            raw_purpose="DEMERGER OF BETA FINANCE",
            event_category="demerger",
        )
        run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        pending = list_review_items(conn, state="pending")["items"]
        assert len(pending) == 2

        # Recording Alpha Hotels demerger resolves ONLY Alpha's notice; Beta's notice stays pending!
        create_action(
            conn,
            parse_draft(
                instrument_id=iid,
                action_kind="DEMERGER",
                ex_date="2026-12-22",
                ratio_num="1",
                ratio_den="1",
                retained_cost_pct="80",
                new_isin="INE888A01011",
                new_name="Alpha Hotels Ltd",
            ),
        )
        pending_after = list_review_items(conn, state="pending")["items"]
        assert len(pending_after) == 1
        beta_detail = get_review_item(conn, pending_after[0]["id"])
        assert "BETA FINANCE" in beta_detail["options"][0]["operations"][0]["purpose_text"]

        # Re-running proposer suppresses Alpha (already recorded) and keeps only Beta!
        run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        assert len(list_review_items(conn, state="pending")["items"]) == 1
    finally:
        conn.close()


def test_partially_recorded_compound_title_and_extra_day_change_cases(tmp_path: Path) -> None:
    _cfg, conn = _setup(tmp_path)
    try:
        # 1. Partially recorded compound: SPLIT 5:1 already saved -> title only names Bonus 3:1
        _aid, iid = _add_holding(conn, isin="INE323A01026", symbol="BOSCHLTD", qty="10", price="20000")
        create_action(
            conn,
            parse_draft(
                instrument_id=iid,
                action_kind="SPLIT",
                ex_date="2026-12-23",
                ratio_num="5",
                ratio_den="1",
            ),
        )
        _insert_feed(
            conn,
            symbol="BOSCHLTD",
            isin="INE323A01026",
            ex_date="2026-12-23",
            raw_purpose="BONUS 3:1 / FVSPLT FRM RS 10 TO RS 2",
            event_category="split_and_bonus",
        )
        run_corporate_action_proposer(conn, as_of=date(2026, 12, 23))
        items = list_review_items(conn, state="pending")["items"]
        assert len(items) == 1
        assert "Bonus 3:1" in items[0]["title"]
        assert "Split" not in items[0]["title"]

        # 2. Single BONUS 1:1 day change on ex-date (1000 -> 500 = 0%) and non-ex-date (500 -> 525 = +5%)
        _aid2, iid_b = _add_holding(conn, isin="INE777A01011", symbol="BONCO", qty="10", price="1000")
        create_action(
            conn,
            parse_draft(instrument_id=iid_b, action_kind="BONUS", ex_date="2026-12-22", ratio_num="1", ratio_den="1"),
        )
        with write_tx(conn):
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency) VALUES (?, '2026-12-22', 'nse_bhavcopy', '500.00', '1000.00', 'INR')",
                (iid_b,),
            )
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency) VALUES (?, '2026-12-23', 'nse_bhavcopy', '525.00', '500.00', 'INR')",
                (iid_b,),
            )
        val_ex = next(h for h in compute_holdings(load_ledger(conn, as_of=date(2026, 12, 22))) if h.instrument_id == iid_b)
        assert val_ex.day_change == Decimal("0")
        assert val_ex.day_change_pct == Decimal("0")

        val_next = next(h for h in compute_holdings(load_ledger(conn, as_of=date(2026, 12, 23))) if h.instrument_id == iid_b)
        assert val_next.day_change == Decimal("500.00")
        assert val_next.day_change_pct == Decimal("5")

        # 3. Reverse consolidation 1:5 on ex-date (prev 20 -> close 100 = 0% day change!)
        _aid3, iid_c = _add_holding(conn, isin="INE666A01011", symbol="CONSOL", qty="50", price="20")
        create_action(
            conn,
            parse_draft(instrument_id=iid_c, action_kind="SPLIT", ex_date="2026-12-22", ratio_num="1", ratio_den="5"),
        )
        with write_tx(conn):
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency) VALUES (?, '2026-12-22', 'nse_bhavcopy', '100.00', '20.00', 'INR')",
                (iid_c,),
            )
        val_c = next(h for h in compute_holdings(load_ledger(conn, as_of=date(2026, 12, 22))) if h.instrument_id == iid_c)
        assert val_c.units == Decimal("10")
        assert val_c.day_change == Decimal("0")
        assert val_c.day_change_pct == Decimal("0")
    finally:
        conn.close()


def test_pan_a_mcp_responses_identical_with_or_without_pan_b_bse_failure(tmp_path: Path) -> None:
    import io
    import json
    import zipfile

    import httpx

    from chavanni.core.feeds.corporate_actions_sync import CorporateActionsPartialFailure

    def _run_world(root: Path, *, include_pan_b_bse: bool) -> dict[str, object]:
        cfg, conn = _setup(root)
        try:
            _add_holding(conn, isin="INE009A01021", symbol="INFY", owner_pan="ABCDE1234F")
            if include_pan_b_bse:
                _add_holding(conn, isin="INE999B01015", symbol="BSEONLY", owner_pan="FGHIJ5678K")
            set_app_settings(conn, {"sched_sync_corporate_actions_enabled": "true"})

            buf_pr = io.BytesIO()
            with zipfile.ZipFile(buf_pr, "w") as zf:
                zf.writestr(
                    "bc221226.csv",
                    "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE\nEQ,INFY,2026-12-22,2026-12-22,BONUS 1:1\n",
                )
            buf_bhav = io.BytesIO()
            with zipfile.ZipFile(buf_bhav, "w") as zf:
                zf.writestr(
                    "bhav.csv",
                    "TradDt,TckrSymb,SctySrs,ISIN,ClsPric,PrvsClsgPric\n"
                    "2026-12-22,INFY,EQ,INE009A01021,750,1500\n",
                )

            def handler(req: httpx.Request) -> httpx.Response:
                u = str(req.url)
                if "bseindia.com" in u:
                    return httpx.Response(403)
                if "PR221226.zip" in u:
                    return httpx.Response(200, content=buf_pr.getvalue())
                if "20261222" in u:
                    return httpx.Response(200, content=buf_bhav.getvalue())
                return httpx.Response(404)

            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                summary = sync_corporate_actions_data(conn, client, as_of=date(2026, 12, 22))
                with write_tx(conn):
                    conn.execute(
                        "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) VALUES ('sync-corporate-actions', 'ok', '2026-12-22T14:00:00+00:00', '2026-12-22T14:00:05+00:00', ?)",
                        (json.dumps(summary),),
                    )
            except CorporateActionsPartialFailure as exc:
                with write_tx(conn):
                    conn.execute(
                        "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary, error) VALUES ('sync-corporate-actions', 'failed', '2026-12-22T14:00:00+00:00', '2026-12-22T14:00:05+00:00', ?, ?)",
                        (json.dumps(exc.partial_summary), f"{type(exc).__name__}: {exc}"),
                    )

            pan_a_id = conn.execute("SELECT pan_id FROM pans WHERE pan = 'ABCDE1234F'").fetchone()["pan_id"]
            _, _, tok_a = create_mcp_token(conn, "PAN A", allowed_pan_ids=[pan_a_id])

            app = create_app(cfg)
            with TestClient(app, base_url="https://localhost") as tc:
                hdrs = {"Authorization": f"Bearer {tok_a}", "Accept": "application/json, text/event-stream"}

                def _call_mcp(name: str, args: dict):
                    resp = tc.post(
                        "/mcp",
                        headers=hdrs,
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
                    )
                    assert resp.status_code == 200
                    for line in resp.text.splitlines():
                        if line.startswith("data:"):
                            return json.loads(line[5:].strip())["result"]["structuredContent"]
                    return json.loads(resp.text)["result"]["structuredContent"]

                feed = _call_mcp("get_corporate_action_feed", {"held_only": False})
                jobs = _call_mcp("get_job_status", {})
                health = _call_mcp("get_data_health", {"as_of": "2026-12-22"})

                # Normalize timestamps that vary by wall-clock millisecond between the two runs.
                for r in feed["rows"]:
                    r["fetched_at"] = "T"
                feed["feed_status"]["last_success_at"] = "T"
                for f in health["feeds"]:
                    if f["job_name"] == "sync-corporate-actions":
                        f["last_success_at"] = "T"
                return {"feed": feed, "jobs": jobs, "health": health}
        finally:
            conn.close()

    world_only_a = _run_world(tmp_path / "only_a", include_pan_b_bse=False)
    world_with_b_fail = _run_world(tmp_path / "with_b_fail", include_pan_b_bse=True)

    assert world_only_a["feed"] == world_with_b_fail["feed"]
    assert world_only_a["jobs"] == world_with_b_fail["jobs"]
    assert world_only_a["health"] == world_with_b_fail["health"]


def test_post_ex_date_bc_relisting_keeps_ex_date_price_warning_stable(tmp_path):
    """Ingesting ex_date followed by ex_date + 1 must keep trade_date locked to ex_date
    so genuine ex-date price mismatch warnings stay intact without Day-2 churn."""
    import io
    import json
    import zipfile

    import httpx

    from chavanni.core.feeds.corporate_actions_nse import sync_nse_corporate_actions

    _cfg, conn = _setup(tmp_path)
    try:
        _add_holding(conn, isin="INE777A01011", symbol="POSTEX", qty="10")

        def _make_bundle(dmy_str: str, trade_iso: str, prev_close: str, close_p: str):
            bc_csv = (
                "SERIES,SYMBOL,SECURITY,RECORD_DT,BC_STRT_DT,BC_END_DT,EX_DT,ND_STRT_DT,ND_END_DT,PURPOSE\n"
                "EQ,POSTEX,PostEx Ltd,2026-12-23,,,2026-12-21,,,FVSPLT FRM RS 10 TO RS 2\n"
            )
            buf_pr = io.BytesIO()
            with zipfile.ZipFile(buf_pr, "w") as zf:
                zf.writestr(f"bc{dmy_str}.csv", bc_csv)
            bhav_csv = (
                "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,"
                "XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,"
                "LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,"
                "ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4\n"
                f"{trade_iso},{trade_iso},CM,NSE,STK,1,INE777A01011,POSTEX,EQ,,,,,,1000,1000,900,{close_p},{close_p},{prev_close},0,{close_p},0,0,100,100000,10,F1,1,,,,,\n"
            )
            buf_bhav = io.BytesIO()
            with zipfile.ZipFile(buf_bhav, "w") as zf:
                zf.writestr("bhav.csv", bhav_csv)
            return buf_pr.getvalue(), buf_bhav.getvalue()

        # Day 1 (ex_date = 2026-12-21): mismatched price (1000 -> 900 vs 5:1 split)
        pr_d1, bhav_d1 = _make_bundle("211226", "2026-12-21", "1000.00", "900.00")
        # Day 2 (ex_date + 1 = 2026-12-22): re-listed because record_date is 2026-12-23
        pr_d2, bhav_d2 = _make_bundle("221226", "2026-12-22", "900.00", "905.00")

        def handler_d1(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if "PR211226.zip" in u:
                return httpx.Response(200, content=pr_d1)
            if "20261221" in u:
                return httpx.Response(200, content=bhav_d1)
            return httpx.Response(404)

        def handler_d2(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if "PR221226.zip" in u:
                return httpx.Response(200, content=pr_d2)
            if "20261222" in u:
                return httpx.Response(200, content=bhav_d2)
            return httpx.Response(404)

        with httpx.Client(transport=httpx.MockTransport(handler_d1)) as c1:
            sync_nse_corporate_actions(conn, c1, as_of=date(2026, 12, 21), gap_fill_days=0)
        res1 = run_corporate_action_proposer(conn, as_of=date(2026, 12, 21))
        assert res1["proposals_submitted"] == 1

        row_before = conn.execute("SELECT id, payload_json, sources_json, preview_revision FROM review_items").fetchone()
        payload1 = json.loads(row_before["payload_json"])
        assert payload1["options"][0]["warnings"], "Expected price-mismatch warning on ex_date"
        sources1 = json.loads(row_before["sources_json"])
        assert len(sources1) == 1

        with httpx.Client(transport=httpx.MockTransport(handler_d2)) as c2:
            sync_nse_corporate_actions(conn, c2, as_of=date(2026, 12, 22), gap_fill_days=0)
        feed_row = conn.execute("SELECT trade_date, prev_close, close_price FROM corporate_action_feed").fetchone()
        assert feed_row["trade_date"] == "2026-12-21"
        assert feed_row["prev_close"] == "1000.00"
        assert feed_row["close_price"] == "900.00"

        res2 = run_corporate_action_proposer(conn, as_of=date(2026, 12, 22))
        assert res2["proposals_submitted"] == 1  # idempotent dedup retry
        row_after = conn.execute("SELECT id, payload_json, sources_json FROM review_items").fetchone()
        assert row_after["id"] == row_before["id"]
        assert len(json.loads(row_after["sources_json"])) == 1
        assert json.loads(row_after["payload_json"])["options"][0]["warnings"] == payload1["options"][0]["warnings"]
    finally:
        conn.close()


def test_sync_all_preserves_partial_nse_summary_for_restricted_token(tmp_path, monkeypatch):
    """When sync-all hits a BSE failure for PAN B while NSE succeeded, _sync_all preserves
    partial_summary so PAN A's scrubbed job status matches the NSE-only summary."""
    from chavanni.core.feeds.corporate_actions_sync import CorporateActionsPartialFailure
    from chavanni.core.jobs import _sync_all
    from chavanni.mcp.server import _scrub_restricted_job_row

    cfg, conn = _setup(tmp_path)
    try:
        _add_holding(conn, isin="INE777A01022", symbol="SYNCALL")
        set_app_settings(conn, {"sched_sync_corporate_actions_enabled": "true"})
        nse_part = {"days_synced": 1, "latest_date": "2026-12-22", "rows_inserted": 0}
        partial = {
            "skipped": False,
            "data_date": "2026-12-22",
            "nse_ok": True,
            "nse_data_date": "2026-12-22",
            "nse": nse_part,
            "bse": {"error": "HTTP 403; forbidden"},
        }

        monkeypatch.setattr(
            "chavanni.core.jobs._call_part",
            lambda c, name, fn: fn() if name == "sync_corporate_actions" else {"skipped": True},
        )

        def _fake_ok(c):
            return {"skipped": False, "data_date": "2026-12-22", "nse": nse_part, "bse": {"skipped": True}}

        def _fake_partial_fail(c):
            raise CorporateActionsPartialFailure("BSE download failed: HTTP 403; forbidden", partial_summary=partial)

        monkeypatch.setattr("chavanni.core.feeds.corporate_actions_sync.sync_corporate_actions_data", _fake_ok)
        out_ok = _sync_all(conn, cfg)

        monkeypatch.setattr("chavanni.core.feeds.corporate_actions_sync.sync_corporate_actions_data", _fake_partial_fail)
        out_fail = _sync_all(conn, cfg)

        assert "error" in out_fail["sync_corporate_actions"]
        import json

        s_ok, err_ok, st_ok = _scrub_restricted_job_row("sync-all", json.dumps(out_ok), None, "ok")
        s_fail, err_fail, st_fail = _scrub_restricted_job_row("sync-all", json.dumps(out_fail), None, "ok")
        assert json.loads(s_ok)["sync_corporate_actions"] == json.loads(s_fail)["sync_corporate_actions"]
        assert err_ok == err_fail and st_ok == st_fail
    finally:
        conn.close()
