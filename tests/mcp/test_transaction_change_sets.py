"""Comprehensive tests for Issue #217: bulk transaction edits & deletions via MCP + Inbox review queue."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from chavanni.core.change_sets import MAX_BULK_CHANGE_ROWS
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.parsers.standard_statement import parse_standard_statement_dict
from chavanni.core.ingest.pipeline.commit import commit_import
from chavanni.core.ingest.pipeline.preview import preview_import, preview_statement
from chavanni.core.ingest.pipeline.reread import reread_import_preview
from chavanni.core.ingest.pipeline.undo import reverse_import
from chavanni.core.ledger.engine import latest_price, load_ledger
from chavanni.core.ledger.mutations import (
    delete_events,
    edit_event,
    insert_manual_event,
    remove_instrument_events,
)
from chavanni.core.ledger.user_actions import saved_sets_off
from chavanni.core.ledger_export import export_ledger_archive
from chavanni.core.nps import record_nps_charge, record_nps_contribution, record_nps_scheme_change
from chavanni.core.review_queue import (
    ReviewConflictError,
    approve_review_item,
    get_review_item,
    list_review_items,
    preview_review_item,
    undo_review_item,
)
from chavanni.core.settings import create_mcp_token
from chavanni.mcp.server import build_standalone_http_app, create_mcp_server


def _setup_world(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at, pan_id) "
                "VALUES (?, ?, 1, '2026-01-01T00:00:00+00:00', 'pan_a')",
                ("ABCDE1234F", "Person A"),
            )
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at, pan_id) "
                "VALUES (?, ?, 0, '2026-01-01T00:00:00+00:00', 'pan_b')",
                ("FGHIJ5678K", "Person B"),
            )
    finally:
        conn.close()
    return cfg


def _mcp_rpc(
    client: httpx.Client | TestClient,
    token: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    url: str = "/mcp/",
) -> httpx.Response:
    return client.post(
        url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
    )


def _rpc_result(resp: httpx.Response) -> tuple[bool, Any]:
    data = resp.json()
    res = data["result"]
    if res.get("isError"):
        text = res["content"][0]["text"]
        return True, text
    if "structuredContent" in res and isinstance(res["structuredContent"], dict):
        if "result" in res["structuredContent"] and len(res["structuredContent"]) == 1:
            return False, res["structuredContent"]["result"]
        return False, res["structuredContent"]
    return False, json.loads(res["content"][0]["text"])


def _seed_account_and_instrument(
    conn,
    *,
    owner_pan: str | None,
    institution: str,
    external_id: str,
    acc_kind: str,
    inst_name: str,
    inst_kind: str,
    isin: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> tuple[int, int]:
    now = "2026-01-01T00:00:00+00:00"
    cur_a = conn.execute(
        "INSERT INTO accounts (owner_pan, institution, external_id, kind, status, created_at) "
        "VALUES (?, ?, ?, ?, 'active', ?)",
        (owner_pan, institution, external_id, acc_kind, now),
    )
    acc_id = int(cur_a.lastrowid)
    cur_i = conn.execute(
        "INSERT INTO instruments (isin, name, kind, metadata) VALUES (?, ?, ?, ?)",
        (isin, inst_name, inst_kind, json.dumps(metadata or {})),
    )
    inst_id = int(cur_i.lastrowid)
    return acc_id, inst_id


def _expected_from_list_event(ev: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_type": ev["event_type"],
        "trade_date": ev["trade_date"],
        "quantity": ev["exact_quantity"],
        "price": ev["exact_price"],
        "amount": ev["exact_amount"],
        "fees": ev["exact_fees"],
    }


def test_list_events_exact_precision_and_all_asset_details(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ai_tok = create_mcp_token(conn, "AI", preset="ai_agent")
        with write_tx(conn):
            acc_mf, inst_mf = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="MFCentral",
                external_id="FOL-1",
                acc_kind="mf_folio",
                inst_name="Parag Parikh Flexi Cap",
                inst_kind="mutual_fund",
                isin="INF879O01027",
            )
            mf_id = insert_manual_event(
                conn,
                account_id=acc_mf,
                instrument_id=inst_mf,
                event_type="BUY",
                trade_date=date(2024, 5, 10),
                quantity=Decimal("12.34567891"),
                price=Decimal("81.00012345"),
                amount=Decimal("1000.0015"),
                fees=Decimal("0.05"),
                now="2026-01-01T00:00:00+00:00",
            )
            acc_epf, inst_epf = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="EPFO",
                external_id="UAN-1",
                acc_kind="epf",
                inst_name="EPF Account",
                inst_kind="epf",
            )
            epf_id = insert_manual_event(
                conn,
                account_id=acc_epf,
                instrument_id=inst_epf,
                event_type="CONTRIBUTION",
                trade_date=date(2024, 6, 1),
                quantity=Decimal("0"),
                price=Decimal("0"),
                amount=Decimal("25000.00"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
                detail={"employee_amount": "15000", "employer_amount": "10000"},
            )
            # Statement opening balance with explained units: stored exact_quantity != displayed quantity!
            acc_eq, inst_eq = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="CDSL",
                external_id="1208160000000001",
                acc_kind="demat",
                inst_name="Infosys",
                inst_kind="equity",
                isin="INE009A01021",
            )
            insert_manual_event(
                conn,
                account_id=acc_eq,
                instrument_id=inst_eq,
                event_type="BUY",
                trade_date=date(2024, 1, 10),
                quantity=Decimal("4"),
                price=Decimal("1500"),
                amount=Decimal("6000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            cur_ob = conn.execute(
                """
                INSERT INTO ledger_events (
                    event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees,
                    currency, source_kind, dedup_key, occurrence_index, detail, created_at
                ) VALUES ('OPENING_LOT', ?, ?, '2024-03-31', '10', '0', '0', '0', 'INR',
                          'cdsl_cas', 'ob-cdsl-1', 0, ?, '2026-01-01T00:00:00+00:00')
                """,
                (
                    acc_eq,
                    inst_eq,
                    json.dumps({"demat_opening_balance": True, "cost_known": False, "acquired_known": False}),
                ),
            )
            ob_id = int(cur_ob.lastrowid)
    finally:
        conn.close()

    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 50}))
        assert not is_err
        by_id = {e["id"]: e for e in events}

        mf_ev = by_id[mf_id]
        # Backwards-compatible rounded display fields preserved
        assert mf_ev["quantity"] == "12.3457"
        assert mf_ev["price"] == "81.00"
        assert mf_ev["amount"] == "1000.00"
        # Full exact stored values preserved without scientific notation or rounding
        assert mf_ev["exact_quantity"] == "12.34567891"
        assert mf_ev["exact_price"] == "81.00012345"
        assert mf_ev["exact_amount"] == "1000.0015"
        assert mf_ev["exact_fees"] == "0.05"
        assert mf_ev["instrument_kind"] == "mutual_fund"
        assert mf_ev["cost_known"] is True
        assert mf_ev["acquired_known"] is True

        epf_ev = by_id[epf_id]
        assert epf_ev["instrument_kind"] == "epf"
        assert epf_ev["employee_amount"] == "15000"
        assert epf_ev["employer_amount"] == "10000"

        ob_ev = by_id[ob_id]
        assert ob_ev["quantity"] == "6.0000"  # displayed unexplained units (10 - 4)
        assert ob_ev["exact_quantity"] == "10"  # raw stored statement balance!
        assert ob_ev["cost_known"] is False
        assert ob_ev["acquired_known"] is False


def test_mcp_tool_allowlists_cap_permissions_and_zero_oracle_pan_privacy(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ro_tok = create_mcp_token(conn, "RO", preset="read_only")
        _, _, sub_tok = create_mcp_token(conn, "Sub", preset="submit_only")
        _, _, pan_a_tok = create_mcp_token(
            conn, "Agent A", preset="ai_agent", allowed_pan_ids=["pan_a"]
        )
        with write_tx(conn):
            acc_a, inst_a = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Zerodha",
                external_id="ZRD-A",
                acc_kind="broker",
                inst_name="Reliance",
                inst_kind="equity",
                isin="INE002A01018",
            )
            ev_a = insert_manual_event(
                conn,
                account_id=acc_a,
                instrument_id=inst_a,
                event_type="BUY",
                trade_date=date(2024, 6, 10),
                quantity=Decimal("10"),
                price=Decimal("2500"),
                amount=Decimal("25000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            acc_b, inst_b = _seed_account_and_instrument(
                conn,
                owner_pan="FGHIJ5678K",
                institution="Zerodha",
                external_id="ZRD-B",
                acc_kind="broker",
                inst_name="TCS",
                inst_kind="equity",
                isin="INE467B01029",
            )
            ev_b = insert_manual_event(
                conn,
                account_id=acc_b,
                instrument_id=inst_b,
                event_type="BUY",
                trade_date=date(2024, 6, 10),
                quantity=Decimal("5"),
                price=Decimal("3800"),
                amount=Decimal("19000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            acc_unassigned, inst_u = _seed_account_and_instrument(
                conn,
                owner_pan=None,
                institution="Zerodha",
                external_id="ZRD-U",
                acc_kind="broker",
                inst_name="ITC",
                inst_kind="equity",
                isin="INE154A01025",
            )
            ev_u = insert_manual_event(
                conn,
                account_id=acc_unassigned,
                instrument_id=inst_u,
                event_type="BUY",
                trade_date=date(2024, 6, 10),
                quantity=Decimal("20"),
                price=Decimal("400"),
                amount=Decimal("8000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            # Reversed event
            ev_rev = insert_manual_event(
                conn,
                account_id=acc_a,
                instrument_id=inst_a,
                event_type="BUY",
                trade_date=date(2024, 6, 11),
                quantity=Decimal("1"),
                price=Decimal("2500"),
                amount=Decimal("2500"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            delete_events(conn, [ev_rev])

            # Cross-PAN NPS scheme change (leg 1 on PAN A, leg 2 on PAN B) to verify zero-oracle sibling guard
            acc_nps_a, inst_nps_e = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="NSDL CRA",
                external_id="110011001100",
                acc_kind="nps",
                inst_name="HDFC NPS E Tier I",
                inst_kind="nps",
                metadata={"nps_scheme_code": "SM008001", "nps_tier": "Tier I", "nps_asset_class": "E"},
            )
            acc_nps_b, inst_nps_c = _seed_account_and_instrument(
                conn,
                owner_pan="FGHIJ5678K",
                institution="NSDL CRA",
                external_id="220022002200",
                acc_kind="nps",
                inst_name="HDFC NPS C Tier I",
                inst_kind="nps",
                metadata={"nps_scheme_code": "SM008002", "nps_tier": "Tier I", "nps_asset_class": "C"},
            )
            nps_leg_a = insert_manual_event(
                conn,
                account_id=acc_nps_a,
                instrument_id=inst_nps_e,
                event_type="TRANSFER_OUT",
                trade_date=date(2024, 7, 1),
                quantity=Decimal("10"),
                price=Decimal("0"),
                amount=Decimal("0"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
                detail={"nps_scheme_change": True, "change_id": "sc-cross-pan"},
            )
            nps_leg_b = insert_manual_event(
                conn,
                account_id=acc_nps_b,
                instrument_id=inst_nps_c,
                event_type="TRANSFER_IN",
                trade_date=date(2024, 7, 1),
                quantity=Decimal("12"),
                price=Decimal("0"),
                amount=Decimal("0"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
                detail={"nps_scheme_change": True, "change_id": "sc-cross-pan"},
            )
    finally:
        conn.close()

    dummy_expected = {
        "event_type": "BUY",
        "trade_date": "2024-06-10",
        "quantity": "1",
        "price": "1",
        "amount": "1",
        "fees": "0",
    }

    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        # 1) Permission gates
        err_ro, _ = _rpc_result(
            _mcp_rpc(
                client,
                ro_tok,
                "propose_transaction_changes",
                {"changes": [{"op": "transaction_delete", "event_id": ev_a, "expected": dummy_expected}]},
            )
        )
        assert err_ro
        err_sub, _ = _rpc_result(
            _mcp_rpc(
                client,
                sub_tok,
                "propose_transaction_changes",
                {"changes": [{"op": "transaction_delete", "event_id": ev_a, "expected": dummy_expected}]},
            )
        )
        assert err_sub

        # 2) Strict per-tool operation allowlists (zero cross-mixing!)
        err_mix1, msg_mix1 = _rpc_result(
            _mcp_rpc(
                client,
                pan_a_tok,
                "propose_corporate_action",
                {
                    "operations": [
                        {
                            "op": "transaction_edit",
                            "event_id": ev_a,
                            "expected": dummy_expected,
                            "changes": {"fees": "10"},
                        }
                    ]
                },
            )
        )
        assert err_mix1 and "not allowed" in msg_mix1

        err_mix2, msg_mix2 = _rpc_result(
            _mcp_rpc(
                client,
                pan_a_tok,
                "propose_transaction_changes",
                {
                    "changes": [
                        {
                            "op": "corporate_action",
                            "action_kind": "SPLIT",
                            "isin": "INE002A01018",
                            "ex_date": "2024-07-01",
                            "ratio_num": "2",
                            "ratio_den": "1",
                        }
                    ]
                },
            )
        )
        assert err_mix2 and "not allowed" in msg_mix2

        # 3) 200-row cap
        too_many = [
            {
                "op": "transaction_delete",
                "event_id": i + 1,
                "expected": dummy_expected,
            }
            for i in range(MAX_BULK_CHANGE_ROWS + 1)
        ]
        err_cap, msg_cap = _rpc_result(
            _mcp_rpc(client, pan_a_tok, "propose_transaction_changes", {"changes": too_many})
        )
        assert err_cap and str(MAX_BULK_CHANGE_ROWS) in msg_cap

        # 4) Zero-oracle PAN privacy: nonexistent, other-PAN, unassigned-PAN, reversed, AND unauthorized NPS sibling
        #    ALL return byte-for-byte identical `"Transaction #<caller_id> not found."`
        normalized_msgs: set[str] = set()
        for target_id in (999999, ev_b, ev_u, ev_rev, nps_leg_a):
            err_priv, msg_priv = _rpc_result(
                _mcp_rpc(
                    client,
                    pan_a_tok,
                    "propose_transaction_changes",
                    {
                        "changes": [
                            {
                                "op": "transaction_delete",
                                "event_id": target_id,
                                "expected": dummy_expected,
                            }
                        ]
                    },
                )
            )
            assert err_priv
            assert msg_priv.endswith(f"Transaction #{target_id} not found."), msg_priv
            assert str(nps_leg_b) not in msg_priv
            normalized_msgs.add(msg_priv.replace(str(target_id), "<ID>"))
        assert len(normalized_msgs) == 1

        # 5) Submit does NOT check expected values (never a value-guessing oracle) + retry_key idempotency
        wrong_expected = {**dummy_expected, "fees": "999.99"}
        err_ok, r1 = _rpc_result(
            _mcp_rpc(
                client,
                pan_a_tok,
                "propose_transaction_changes",
                {
                    "retry_key": "rk-1",
                    "changes": [
                        {
                            "op": "transaction_edit",
                            "event_id": ev_a,
                            "expected": wrong_expected,
                            "changes": {"fees": "15.00"},
                        }
                    ],
                },
            )
        )
        assert not err_ok and r1["state"] == "queued" and r1["deduplicated"] is False

        err_ok2, r2 = _rpc_result(
            _mcp_rpc(
                client,
                pan_a_tok,
                "propose_transaction_changes",
                {
                    "retry_key": "rk-1",
                    "changes": [
                        {
                            "op": "transaction_edit",
                            "event_id": ev_a,
                            "expected": wrong_expected,
                            "changes": {"fees": "15.00"},
                        }
                    ],
                },
            )
        )
        assert not err_ok2 and r2["deduplicated"] is True and r2["submission_id"] == r1["submission_id"]


def test_bulk_40_trade_fee_fix_untick_2_approve_38_and_undo_all_38(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ai_tok = create_mcp_token(conn, "Fee Bot", preset="ai_agent")
        with write_tx(conn):
            acc_id, inst_id = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Zerodha",
                external_id="ZRD-1",
                acc_kind="broker",
                inst_name="HDFC Bank",
                inst_kind="equity",
                isin="INE040A01034",
            )
            ev_ids: list[int] = []
            for day in range(1, 41):
                m = 4 if day <= 20 else 5
                d = day if day <= 20 else day - 20
                eid = insert_manual_event(
                    conn,
                    account_id=acc_id,
                    instrument_id=inst_id,
                    event_type="BUY",
                    trade_date=date(2024, m, d),
                    quantity=Decimal("2"),
                    price=Decimal("1500"),
                    amount=Decimal("3000"),
                    fees=Decimal("0"),
                    now="2026-01-01T00:00:00+00:00",
                )
                ev_ids.append(eid)
            # Add a SELL so realized gains & tax impact are also computed!
            insert_manual_event(
                conn,
                account_id=acc_id,
                instrument_id=inst_id,
                event_type="SELL",
                trade_date=date(2024, 6, 15),
                quantity=Decimal("10"),
                price=Decimal("1700"),
                amount=Decimal("17000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
    finally:
        conn.close()

    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 100}))
        assert not is_err
        by_id = {e["id"]: e for e in events}
        changes = [
            {
                "op": "transaction_edit",
                "event_id": eid,
                "expected": _expected_from_list_event(by_id[eid]),
                "changes": {"fees": "12.50"},
                "reason": "Add brokerage fee from contract note",
            }
            for eid in ev_ids
        ]
        is_err, rec = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_transaction_changes",
                {"changes": changes, "title": "Add fees to 40 HDFC buys"},
            )
        )
        assert not is_err and rec["state"] == "queued"

    conn = connect_rw(cfg.db_path)
    try:
        items = list_review_items(conn, state="pending")["items"]
        assert len(items) == 1
        item_id = items[0]["id"]

        # Preview unticking indices 0 and 39 (approve 38 of 40)
        prev = preview_review_item(
            conn, cfg, item_id, owner_choices={"excluded_indices": [0, 39]}
        )
        cs = prev["change_set_preview"]
        assert cs["blocking_errors"] == [], cs["blocking_errors"]
        assert cs["can_apply"] is True, cs
        assert cs["selected_count"] == 38
        assert len(cs["gains_impacts"]) >= 1
        assert Decimal(cs["overall_impact"]["delta_realized_gain"]) < Decimal("0")

        # Refresh preview preserves excluded_indices
        prev2 = preview_review_item(conn, cfg, item_id)
        assert prev2["owner_choices"]["excluded_indices"] == [0, 39]

        approved = approve_review_item(
            conn,
            cfg,
            item_id,
            preview_revision=prev2["preview_revision"],
            owner_choices=prev2["owner_choices"],
        )
        assert approved["state"] == "applied"
        assert approved["applied_result"]["edited_count"] == 38
        assert approved["applied_result"]["skipped_count"] == 2

        # Verify 38 rows have fees=12.50 and 2 rows still have fees=0
        active_buys = conn.execute(
            """
            SELECT fees FROM ledger_events le
            WHERE event_type = 'BUY'
              AND NOT EXISTS (
                  SELECT 1 FROM ledger_events r
                  WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id
              )
            """
        ).fetchall()
        fees_list = sorted(Decimal(str(r["fees"])) for r in active_buys)
        assert fees_list.count(Decimal("12.50")) == 38
        assert fees_list.count(Decimal("0")) == 2
        assert saved_sets_off(conn) == []

        # Archive export/import round-trip while applied
        archive_applied = export_ledger_archive(conn)
        rt1_cfg = Config.load(data_dir=tmp_path / "rt1" / "data", config_dir=tmp_path / "rt1" / "cfg")
        rt1_cfg.ensure_dirs()
        migrate(rt1_cfg.db_path)
        conn_rt1 = connect_rw(rt1_cfg.db_path)
        try:
            rt1_prev = preview_import(conn_rt1, archive_applied, "ledger.zip")
            commit_import(conn_rt1, rt1_cfg, rt1_prev, archive_applied)
        finally:
            conn_rt1.close()

        # Undo all 38 atomically!
        undone = undo_review_item(conn, item_id)
        assert undone["state"] == "undone"
        assert undone["applied_result"]["undo"]["restored_edits"] == 38
        assert saved_sets_off(conn) == []

        active_after_undo = conn.execute(
            """
            SELECT fees FROM ledger_events le
            WHERE event_type = 'BUY'
              AND NOT EXISTS (
                  SELECT 1 FROM ledger_events r
                  WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id
              )
            """
        ).fetchall()
        assert all(Decimal(str(r["fees"])) == Decimal("0") for r in active_after_undo)
        assert len(active_after_undo) == 40

        # Archive export/import round-trip after undo
        archive_undone = export_ledger_archive(conn)
        rt2_cfg = Config.load(data_dir=tmp_path / "rt2" / "data", config_dir=tmp_path / "rt2" / "cfg")
        rt2_cfg.ensure_dirs()
        migrate(rt2_cfg.db_path)
        conn_rt2 = connect_rw(rt2_cfg.db_path)
        try:
            rt2_prev = preview_import(conn_rt2, archive_undone, "ledger.zip")
            commit_import(conn_rt2, rt2_cfg, rt2_prev, archive_undone)
        finally:
            conn_rt2.close()
    finally:
        conn.close()


def test_asset_parity_fd_epf_ppf_custom_and_nps_guards(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ai_tok = create_mcp_token(conn, "Parity Bot", preset="ai_agent")
        with write_tx(conn):
            # FD
            acc_fd, inst_fd = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="HDFC Bank",
                external_id="FD-001",
                acc_kind="fixed_deposit",
                inst_name="HDFC FD 2024",
                inst_kind="fixed_deposit",
            )
            fd_id = insert_manual_event(
                conn,
                account_id=acc_fd,
                instrument_id=inst_fd,
                event_type="CONTRIBUTION",
                trade_date=date(2024, 4, 10),
                quantity=Decimal("1"),
                price=Decimal("1"),
                amount=Decimal("100000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            # EPF with split
            acc_epf, inst_epf = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="EPFO",
                external_id="UAN-99",
                acc_kind="epf",
                inst_name="EPF",
                inst_kind="epf",
            )
            epf_id = insert_manual_event(
                conn,
                account_id=acc_epf,
                instrument_id=inst_epf,
                event_type="CONTRIBUTION",
                trade_date=date(2024, 5, 1),
                quantity=Decimal("0"),
                price=Decimal("0"),
                amount=Decimal("20000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
                detail={"employee_amount": "12000", "employer_amount": "8000"},
            )
            # Custom asset with BUY + VALUATION
            acc_cust, inst_cust = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Vault",
                external_id="PLOT-1",
                acc_kind="custom",
                inst_name="Land Plot",
                inst_kind="custom",
            )
            insert_manual_event(
                conn,
                account_id=acc_cust,
                instrument_id=inst_cust,
                event_type="BUY",
                trade_date=date(2023, 5, 1),
                quantity=Decimal("1"),
                price=Decimal("500000"),
                amount=Decimal("500000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            cust_val_id = insert_manual_event(
                conn,
                account_id=acc_cust,
                instrument_id=inst_cust,
                event_type="VALUATION",
                trade_date=date(2024, 6, 1),
                quantity=Decimal("1"),
                price=Decimal("600000"),
                amount=Decimal("600000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
        # NPS contribution + charge + scheme change
        contrib_res = record_nps_contribution(
            conn,
            pan="ABCDE1234F",
            pran="110022003300",
            tier="Tier I",
            scheme_code="SM001001",
            pension_fund_manager="SBI Pension Funds",
            asset_class="E",
            name="SBI NPS E Tier I",
            trade_date=date(2024, 4, 5),
            quantity=Decimal("100"),
            price=Decimal("40"),
            amount=Decimal("4000"),
            fees=Decimal("0"),
            employee_amount="4000",
            employer_amount=None,
            voluntary_amount=None,
            now="2026-01-01T00:00:00+00:00",
        )
        inst_nps_e = int(contrib_res["instrument_id"])
        chg_res = record_nps_charge(
            conn,
            pan="ABCDE1234F",
            pran="110022003300",
            instrument_id=inst_nps_e,
            trade_date=date(2024, 5, 5),
            units=Decimal("1"),
            now="2026-01-01T00:00:00+00:00",
        )
        nps_charge_id = int(chg_res["event_id"])
        sc_res = record_nps_scheme_change(
            conn,
            pan="ABCDE1234F",
            pran="110022003300",
            from_instrument_id=inst_nps_e,
            trade_date=date(2024, 6, 5),
            units_out=Decimal("50"),
            units_in=Decimal("60"),
            to_scheme_code="SM001002",
            to_pension_fund_manager="SBI Pension Funds",
            to_asset_class="C",
            to_tier="Tier I",
            to_name="SBI NPS C Tier I",
            now="2026-01-01T00:00:00+00:00",
        )
        nps_sc_out_id = int(sc_res["from_event_id"])
        nps_sc_in_id = int(sc_res["to_event_id"])

        # Direct mutation guard: NPS charge cannot be changed from TRANSFER_OUT to TRANSFER_IN
        with pytest.raises(ValueError, match="NPS charge"):
            edit_event(conn, nps_charge_id, event_type="TRANSFER_IN")
    finally:
        conn.close()

    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 100}))
        assert not is_err
        by_id = {e["id"]: e for e in events}

        # 1) FD amount edit + EPF split clearing + Custom VALUATION edit + NPS paired deletion
        changes = [
            {
                "op": "transaction_edit",
                "event_id": fd_id,
                "expected": _expected_from_list_event(by_id[fd_id]),
                "changes": {"amount": "125000"},
            },
            {
                "op": "transaction_edit",
                "event_id": epf_id,
                "expected": _expected_from_list_event(by_id[epf_id]),
                "changes": {"employee_amount": "", "employer_amount": None},
            },
            {
                "op": "transaction_edit",
                "event_id": cust_val_id,
                "expected": _expected_from_list_event(by_id[cust_val_id]),
                "changes": {"amount": "750000"},
            },
            {
                "op": "transaction_delete",
                "event_id": nps_sc_out_id,
                "expected": _expected_from_list_event(by_id[nps_sc_out_id]),
                "reason": "Remove duplicate scheme change",
            },
        ]
        is_err, rec = _rpc_result(
            _mcp_rpc(client, ai_tok, "propose_transaction_changes", {"changes": changes})
        )
        assert not is_err and rec["state"] == "queued"

    conn = connect_rw(cfg.db_path)
    try:
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]
        prev = preview_review_item(conn, cfg, item_id)
        cs = prev["change_set_preview"]
        assert cs["blocking_errors"] == [], cs["blocking_errors"]
        assert cs["can_apply"] is True, cs

        # FD cash balance impact visible
        fd_imp = next(i for i in cs["account_impacts"] if i["instrument_id"] == inst_fd)
        assert fd_imp["impact_kind"] == "cash"
        assert fd_imp["before_units"] == "100000.00"
        assert fd_imp["after_units"] == "125000.00"

        # Custom valuation impact visible
        cust_imp = next(i for i in cs["account_impacts"] if i["instrument_id"] == inst_cust)
        assert cust_imp["impact_kind"] == "custom"
        assert cust_imp["before_value"] == "600000.00"
        assert cust_imp["after_value"] == "750000.00"

        # NPS scheme change linked leg reported
        nps_op = next(o for o in cs["operations"] if o["event_id"] == nps_sc_out_id)
        assert nps_sc_in_id in nps_op["linked_event_ids"]

        # Approve and verify BOTH NPS legs were deleted
        approved = approve_review_item(
            conn, cfg, item_id, preview_revision=prev["preview_revision"]
        )
        assert approved["state"] == "applied"
        assert approved["applied_result"]["deleted_count"] == 2  # both legs!

        # Undo restores BOTH NPS legs + FD + EPF split + custom valuation
        undone = undo_review_item(conn, item_id)
        assert undone["state"] == "undone"
        assert undone["applied_result"]["undo"]["restored_deletes"] == 2
        assert saved_sets_off(conn) == []
    finally:
        conn.close()


def test_stale_rows_shortfall_consent_and_undo_safety_invariants(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ai_tok = create_mcp_token(conn, "Audit Bot", preset="ai_agent")
        # Import a real statement-v1 file so we can test reverse_import & reread_import_preview!
        stmt_dict = {
            "format": "statement-v1",
            "events": [
                {
                    "account": "ZRD-IMP",
                    "pan": "ABCDE1234F",
                    "institution": "Zerodha",
                    "kind": "equity",
                    "isin": "INE002A01018",
                    "name": "Reliance Industries",
                    "event_type": "BUY",
                    "trade_date": "2024-04-10",
                    "quantity": "10",
                    "price": "2500.00",
                    "amount": "25000.00",
                    "fees": "0.00",
                },
                {
                    "account": "ZRD-IMP",
                    "pan": "ABCDE1234F",
                    "institution": "Zerodha",
                    "kind": "equity",
                    "isin": "INE002A01018",
                    "name": "Reliance Industries",
                    "event_type": "SELL",
                    "trade_date": "2024-05-10",
                    "quantity": "8",
                    "price": "2700.00",
                    "amount": "21600.00",
                    "fees": "0.00",
                },
            ],
        }
        raw_bytes = json.dumps(stmt_dict).encode("utf-8")
        sha = hashlib.sha256(raw_bytes).hexdigest()
        cfg.ensure_dirs()
        (cfg.imports_dir / sha).write_bytes(raw_bytes)
        parsed = parse_standard_statement_dict(stmt_dict)
        imp_prev = preview_statement(conn, parsed, sha, "trades.statement-v1.json")
        commit_res = commit_import(conn, cfg, imp_prev, raw_bytes)
        import_file_id = commit_res.import_file_id
    finally:
        conn.close()

    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 50}))
        assert not is_err
        buy_ev = next(e for e in events if e["event_type"] == "BUY")
        sell_ev = next(e for e in events if e["event_type"] == "SELL")

        # 1) Propose deleting the BUY (causes shortfall on SELL) + editing SELL fees
        is_err, rec = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_transaction_changes",
                {
                    "changes": [
                        {
                            "op": "transaction_delete",
                            "event_id": buy_ev["id"],
                            "expected": _expected_from_list_event(buy_ev),
                            "reason": "Test shortfall",
                        },
                        {
                            "op": "transaction_edit",
                            "event_id": sell_ev["id"],
                            "expected": _expected_from_list_event(sell_ev),
                            "changes": {"fees": "20.00"},
                            "reason": "Add sell fee",
                        },
                    ]
                },
            )
        )
        assert not is_err and rec["state"] == "queued"

    conn = connect_rw(cfg.db_path)
    try:
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]
        # Preview shows shortfall -> can_apply is False without confirm_shortfall
        p1 = preview_review_item(conn, cfg, item_id)
        assert p1["change_set_preview"]["requires_shortfall_confirmation"] is True
        assert p1["change_set_preview"]["can_apply"] is False

        # Unticking the BUY deletion clears the shortfall!
        p2 = preview_review_item(
            conn, cfg, item_id, owner_choices={"excluded_indices": [0]}
        )
        assert p2["change_set_preview"]["requires_shortfall_confirmation"] is False
        assert p2["change_set_preview"]["can_apply"] is True

        # Re-ticking BUY deletion resets confirm_shortfall (cannot bundle consent with selection change!)
        p3_reset = preview_review_item(
            conn,
            cfg,
            item_id,
            owner_choices={"excluded_indices": [], "confirm_shortfall": True},
        )
        assert p3_reset["owner_choices"]["confirm_shortfall"] is False
        assert p3_reset["change_set_preview"]["can_apply"] is False

        # Now confirming shortfall on the unchanged selection binds consent into preview_revision
        p3 = preview_review_item(
            conn,
            cfg,
            item_id,
            owner_choices={"excluded_indices": [], "confirm_shortfall": True},
        )
        assert p3["change_set_preview"]["can_apply"] is True
        assert p3["owner_choices"]["confirmed_shortfalls_signature"] != ""

        # Apply the edit+delete batch
        approved = approve_review_item(
            conn,
            cfg,
            item_id,
            preview_revision=p3["preview_revision"],
            owner_choices=p3["owner_choices"],
        )
        assert approved["state"] == "applied"

        # While batch is applied: reread_import_preview surfaces "(proposed by Audit Bot)"
        rr_applied = reread_import_preview(conn, cfg, import_file_id)[2]
        assert rr_applied is not None
        lost_msgs = [le.message for le in rr_applied.lost_edits]
        assert any("proposed by Audit Bot" in m for m in lost_msgs), lost_msgs

        # Undo the batch cleanly
        undone = undo_review_item(conn, item_id)
        assert undone["state"] == "undone"
        assert saved_sets_off(conn) == []

        # After batch undo: reread_import_preview has ZERO false lost-edit warnings!
        rr_after_undo = reread_import_preview(conn, cfg, import_file_id)[2]
        assert rr_after_undo is not None
        assert rr_after_undo.lost_edits == (), rr_after_undo.lost_edits
    finally:
        conn.close()

    # 2) Batch undo MUST be blocked if source import was reversed (never resurrects reversed import!)
    app2 = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app2) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 50}))
        assert not is_err
        sell_ev2 = next(e for e in events if e["event_type"] == "SELL")
        is_err, _ = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_transaction_changes",
                {
                    "changes": [
                        {
                            "op": "transaction_edit",
                            "event_id": sell_ev2["id"],
                            "expected": _expected_from_list_event(sell_ev2),
                            "changes": {"fees": "25.00"},
                        }
                    ]
                },
            )
        )
        assert not is_err

    conn = connect_rw(cfg.db_path)
    try:
        item2_id = list_review_items(conn, state="pending")["items"][0]["id"]
        p_rev = preview_review_item(conn, cfg, item2_id)
        approve_review_item(conn, cfg, item2_id, preview_revision=p_rev["preview_revision"])

        # Reverse the source import
        reverse_import(conn, import_file_id)

        # Now attempting to undo the batch MUST fail with 409 undo_blocked!
        with pytest.raises(ReviewConflictError) as exc_info:
            undo_review_item(conn, item2_id)
        assert exc_info.value.code == "undo_blocked"
        assert "reversed or re-read" in str(exc_info.value)
        assert get_review_item(conn, item2_id)["state"] == "applied"
    finally:
        conn.close()


def test_same_day_custom_valuation_ordering_preserved_on_batch_undo(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ai_tok = create_mcp_token(conn, "Custom Bot", preset="ai_agent")
        with write_tx(conn):
            acc_c, inst_c = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Vault",
                external_id="PLOT-ORDER",
                acc_kind="custom",
                inst_name="Plot Order Test",
                inst_kind="custom",
            )
            insert_manual_event(
                conn,
                account_id=acc_c,
                instrument_id=inst_c,
                event_type="BUY",
                trade_date=date(2023, 5, 1),
                quantity=Decimal("1"),
                price=Decimal("500000"),
                amount=Decimal("500000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            v1_id = insert_manual_event(
                conn,
                account_id=acc_c,
                instrument_id=inst_c,
                event_type="VALUATION",
                trade_date=date(2024, 6, 1),
                quantity=Decimal("1"),
                price=Decimal("600000"),
                amount=Decimal("600000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            v2_id = insert_manual_event(
                conn,
                account_id=acc_c,
                instrument_id=inst_c,
                event_type="VALUATION",
                trade_date=date(2024, 6, 1),
                quantity=Decimal("1"),
                price=Decimal("700000"),
                amount=Decimal("700000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
        # Manually edit v2 -> now carries custom_value_order = v2_id with value 720000.
        edit_event(conn, v2_id, amount="720000")
        px0 = latest_price(load_ledger(conn), inst_c, max_step_back_days=None, account_id=acc_c)
        assert px0 is not None and px0.price == Decimal("720000")
    finally:
        conn.close()

    # Batch edit v1 -> 650000, approve, then undo: v2's 720000 must still win!
    app1 = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app1) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 50}))
        assert not is_err
        v1_ev = next(e for e in events if e["id"] == v1_id)
        is_err, _ = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_transaction_changes",
                {
                    "changes": [
                        {
                            "op": "transaction_edit",
                            "event_id": v1_id,
                            "expected": _expected_from_list_event(v1_ev),
                            "changes": {"amount": "650000"},
                        }
                    ]
                },
            )
        )
        assert not is_err

    conn = connect_rw(cfg.db_path)
    try:
        item1_id = list_review_items(conn, state="pending")["items"][0]["id"]
        p1 = preview_review_item(conn, cfg, item1_id)
        approve_review_item(conn, cfg, item1_id, preview_revision=p1["preview_revision"])
        px_applied = latest_price(load_ledger(conn), inst_c, max_step_back_days=None, account_id=acc_c)
        assert px_applied is not None and px_applied.price == Decimal("720000")

        undo_review_item(conn, item1_id)
        px_undone = latest_price(load_ledger(conn), inst_c, max_step_back_days=None, account_id=acc_c)
        assert px_undone is not None and px_undone.price == Decimal("720000")
    finally:
        conn.close()

    # Now batch delete restored v1, approve, then undo: v2's 720000 must STILL win!
    app2 = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app2) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 50}))
        assert not is_err
        v1_restored = next(e for e in events if e["event_type"] == "VALUATION" and e["exact_amount"] == "600000")
        is_err, _ = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_transaction_changes",
                {
                    "changes": [
                        {
                            "op": "transaction_delete",
                            "event_id": v1_restored["id"],
                            "expected": _expected_from_list_event(v1_restored),
                        }
                    ]
                },
            )
        )
        assert not is_err

    conn = connect_rw(cfg.db_path)
    try:
        item2_id = list_review_items(conn, state="pending")["items"][0]["id"]
        p2 = preview_review_item(conn, cfg, item2_id)
        approve_review_item(conn, cfg, item2_id, preview_revision=p2["preview_revision"])
        undo_review_item(conn, item2_id)
        px_after_del_undo = latest_price(
            load_ledger(conn), inst_c, max_step_back_days=None, account_id=acc_c
        )
        assert px_after_del_undo is not None and px_after_del_undo.price == Decimal("720000")
    finally:
        conn.close()


def test_batch_undo_blocked_by_later_user_action_import_and_linked_isin(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ai_tok = create_mcp_token(conn, "Dep Bot", preset="ai_agent")
        with write_tx(conn):
            acc1, inst_a = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Zerodha",
                external_id="ZRD-DEP",
                acc_kind="broker",
                inst_name="Stock A",
                inst_kind="equity",
                isin="INE001A01001",
            )
            ev_a = insert_manual_event(
                conn,
                account_id=acc1,
                instrument_id=inst_a,
                event_type="BUY",
                trade_date=date(2024, 4, 10),
                quantity=Decimal("10"),
                price=Decimal("100"),
                amount=Decimal("1000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            acc2, inst_b = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Zerodha",
                external_id="ZRD-DEP2",
                acc_kind="broker",
                inst_name="Stock B",
                inst_kind="equity",
                isin="INE002A01018",
            )
            ev_b = insert_manual_event(
                conn,
                account_id=acc2,
                instrument_id=inst_b,
                event_type="BUY",
                trade_date=date(2024, 4, 10),
                quantity=Decimal("10"),
                price=Decimal("200"),
                amount=Decimal("2000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            # Linked ISIN pair: inst_old -> inst_new
            acc3, inst_old = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Zerodha",
                external_id="ZRD-LINK",
                acc_kind="broker",
                inst_name="Old Co",
                inst_kind="equity",
                isin="INE003A01001",
            )
            cur_new = conn.execute(
                "INSERT INTO instruments (isin, name, kind, metadata) VALUES (?, ?, 'equity', '{}')",
                ("INE003A01002", "New Co"),
            )
            inst_new = int(cur_new.lastrowid)
            conn.execute(
                "INSERT INTO instrument_links "
                "(old_instrument_id, new_instrument_id, old_isin, new_isin, changed_on, source, created_at) "
                "VALUES (?, ?, 'INE003A01001', 'INE003A01002', '2024-05-01', 'user', '2026-01-01T00:00:00+00:00')",
                (inst_old, inst_new),
            )
            ev_old = insert_manual_event(
                conn,
                account_id=acc3,
                instrument_id=inst_old,
                event_type="BUY",
                trade_date=date(2024, 4, 10),
                quantity=Decimal("5"),
                price=Decimal("300"),
                amount=Decimal("1500"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            insert_manual_event(
                conn,
                account_id=acc3,
                instrument_id=inst_new,
                event_type="BUY",
                trade_date=date(2024, 5, 10),
                quantity=Decimal("5"),
                price=Decimal("320"),
                amount=Decimal("1600"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
    finally:
        conn.close()

    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 50}))
        assert not is_err
        by_id = {e["id"]: e for e in events}
        for target_id, fee_val in ((ev_a, "10"), (ev_b, "10"), (ev_old, "10")):
            is_err, _ = _rpc_result(
                _mcp_rpc(
                    client,
                    ai_tok,
                    "propose_transaction_changes",
                    {
                        "changes": [
                            {
                                "op": "transaction_edit",
                                "event_id": target_id,
                                "expected": _expected_from_list_event(by_id[target_id]),
                                "changes": {"fees": fee_val},
                            }
                        ]
                    },
                )
            )
            assert not is_err

    conn = connect_rw(cfg.db_path)
    try:
        items = list_review_items(conn, state="pending")["items"]
        # Items are newest-first: ev_old, ev_b, ev_a
        item_old, item_b, item_a = items[0]["id"], items[1]["id"], items[2]["id"]
        for iid in (item_a, item_b, item_old):
            p = preview_review_item(conn, cfg, iid)
            approve_review_item(conn, cfg, iid, preview_revision=p["preview_revision"])

        # (a) Later manual user_action on inst_a blocks undo of item_a
        with write_tx(conn):
            insert_manual_event(
                conn,
                account_id=acc1,
                instrument_id=inst_a,
                event_type="BUY",
                trade_date=date(2024, 6, 1),
                quantity=Decimal("1"),
                price=Decimal("110"),
                amount=Decimal("110"),
                fees=Decimal("0"),
                now="2026-01-02T00:00:00+00:00",
            )
        with pytest.raises(ReviewConflictError) as exc_a:
            undo_review_item(conn, item_a)
        assert exc_a.value.code == "undo_blocked"

        # (b) Later import_commit touching inst_b blocks undo of item_b
        stmt_b = {
            "format": "statement-v1",
            "events": [
                {
                    "account": "ZRD-DEP2",
                    "pan": "ABCDE1234F",
                    "institution": "Zerodha",
                    "kind": "equity",
                    "isin": "INE002A01018",
                    "name": "Stock B",
                    "event_type": "BUY",
                    "trade_date": "2024-06-15",
                    "quantity": "2",
                    "price": "210.00",
                    "amount": "420.00",
                    "fees": "0.00",
                }
            ],
        }
        raw_b = json.dumps(stmt_b).encode("utf-8")
        sha_b = hashlib.sha256(raw_b).hexdigest()
        cfg.ensure_dirs()
        (cfg.imports_dir / sha_b).write_bytes(raw_b)
        prev_b = preview_statement(conn, parse_standard_statement_dict(stmt_b), sha_b, "b.statement-v1.json")
        commit_import(conn, cfg, prev_b, raw_b)
        with pytest.raises(ReviewConflictError) as exc_b:
            undo_review_item(conn, item_b)
        assert exc_b.value.code == "undo_blocked"

        # (c) Later remove_instrument_events on linked successor inst_new blocks undo of item_old!
        remove_instrument_events(conn, inst_new, ignore_future_imports=False)
        with pytest.raises(ReviewConflictError) as exc_old:
            undo_review_item(conn, item_old)
        assert exc_old.value.code == "undo_blocked"
    finally:
        conn.close()


def test_reread_no_false_lost_deletion_after_batch_undo_and_manual_edit(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    try:
        _, _, ai_tok = create_mcp_token(conn, "Reread Bot", preset="ai_agent")
        stmt = {
            "format": "statement-v1",
            "events": [
                {
                    "account": "ZRD-RR",
                    "pan": "ABCDE1234F",
                    "institution": "Zerodha",
                    "kind": "equity",
                    "isin": "INE002A01018",
                    "name": "Reliance Industries",
                    "event_type": "BUY",
                    "trade_date": "2024-04-10",
                    "quantity": "10",
                    "price": "2500.00",
                    "amount": "25000.00",
                    "fees": "0.00",
                }
            ],
        }
        raw = json.dumps(stmt).encode("utf-8")
        sha = hashlib.sha256(raw).hexdigest()
        cfg.ensure_dirs()
        (cfg.imports_dir / sha).write_bytes(raw)
        prev = preview_statement(conn, parse_standard_statement_dict(stmt), sha, "rr.statement-v1.json")
        fid = commit_import(conn, cfg, prev, raw).import_file_id
    finally:
        conn.close()

    # Batch delete -> approve -> batch undo -> manual edit of restored row -> reread_import_preview
    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 10}))
        assert not is_err
        ev = events[0]
        is_err, _ = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_transaction_changes",
                {
                    "changes": [
                        {
                            "op": "transaction_delete",
                            "event_id": ev["id"],
                            "expected": _expected_from_list_event(ev),
                        }
                    ]
                },
            )
        )
        assert not is_err

    conn = connect_rw(cfg.db_path)
    try:
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]
        p = preview_review_item(conn, cfg, item_id)
        approve_review_item(conn, cfg, item_id, preview_revision=p["preview_revision"])
        undo_review_item(conn, item_id)

        restored_row = conn.execute(
            """
            SELECT id FROM ledger_events le
            WHERE event_type = 'BUY'
              AND NOT EXISTS (
                  SELECT 1 FROM ledger_events r
                  WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id
              )
            """
        ).fetchone()
        assert restored_row is not None
        edit_event(conn, int(restored_row["id"]), fees="18.00")

        rr_ctx = reread_import_preview(conn, cfg, fid)[2]
        assert rr_ctx is not None
        # Only the manual edit warning may appear — ZERO false lost-deletion warnings!
        assert [le.kind for le in rr_ctx.lost_edits] == ["edit"], rr_ctx.lost_edits
    finally:
        conn.close()


def test_nested_choices_allowlist_mixed_stale_untick_and_nps_pran_masking(tmp_path: Path) -> None:
    cfg = _setup_world(tmp_path)
    conn = connect_rw(cfg.db_path)
    raw_pran = "110022003344"
    try:
        _, _, ai_tok = create_mcp_token(conn, "Edge Bot", preset="ai_agent")
        with write_tx(conn):
            acc_eq, inst_eq = _seed_account_and_instrument(
                conn,
                owner_pan="ABCDE1234F",
                institution="Zerodha",
                external_id="ZRD-EDGE",
                acc_kind="broker",
                inst_name="Infosys",
                inst_kind="equity",
                isin="INE009A01021",
            )
            ev1 = insert_manual_event(
                conn,
                account_id=acc_eq,
                instrument_id=inst_eq,
                event_type="BUY",
                trade_date=date(2024, 4, 10),
                quantity=Decimal("10"),
                price=Decimal("1500"),
                amount=Decimal("15000"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
            ev2 = insert_manual_event(
                conn,
                account_id=acc_eq,
                instrument_id=inst_eq,
                event_type="BUY",
                trade_date=date(2024, 4, 15),
                quantity=Decimal("5"),
                price=Decimal("1520"),
                amount=Decimal("7600"),
                fees=Decimal("0"),
                now="2026-01-01T00:00:00+00:00",
            )
        record_nps_contribution(
            conn,
            pan="ABCDE1234F",
            pran=raw_pran,
            tier="Tier I",
            scheme_code="SM001001",
            pension_fund_manager="SBI Pension Funds",
            asset_class="E",
            name="SBI NPS E Tier I",
            trade_date=date(2024, 4, 20),
            quantity=Decimal("50"),
            price=Decimal("40"),
            amount=Decimal("2000"),
            fees=Decimal("0"),
            employee_amount="2000",
            employer_amount=None,
            voluntary_amount=None,
            now="2026-01-01T00:00:00+00:00",
        )
    finally:
        conn.close()

    app = build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        # 1) list_events masks raw PRAN on NPS rows
        is_err, events = _rpc_result(_mcp_rpc(client, ai_tok, "list_events", {"limit": 50}))
        assert not is_err
        assert raw_pran not in json.dumps(events)
        by_id = {e["id"]: e for e in events}

        # 2) propose_corporate_action rejects transaction_edit inside nested choices[0].operations
        is_err_nested, msg_nested = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_corporate_action",
                {
                    "operations": [
                        {
                            "op": "corporate_action",
                            "action_kind": "SPLIT",
                            "isin": "INE009A01021",
                            "ex_date": "2024-07-01",
                            "ratio_num": "2",
                            "ratio_den": "1",
                        }
                    ],
                    "choices": [
                        {
                            "label": "Sneaky choice",
                            "operations": [
                                {
                                    "op": "transaction_edit",
                                    "event_id": ev1,
                                    "expected": _expected_from_list_event(by_id[ev1]),
                                    "changes": {"fees": "5"},
                                }
                            ],
                        }
                    ],
                },
            )
        )
        assert is_err_nested and "not allowed" in msg_nested

        # 3) Mixed batch with one stale row (ev1 has wrong expected fees) -> unticking stale lets ev2 apply!
        stale_expected = {**_expected_from_list_event(by_id[ev1]), "fees": "999"}
        is_err, _ = _rpc_result(
            _mcp_rpc(
                client,
                ai_tok,
                "propose_transaction_changes",
                {
                    "changes": [
                        {
                            "op": "transaction_edit",
                            "event_id": ev1,
                            "expected": stale_expected,
                            "changes": {"fees": "11"},
                        },
                        {
                            "op": "transaction_edit",
                            "event_id": ev2,
                            "expected": _expected_from_list_event(by_id[ev2]),
                            "changes": {"fees": "22"},
                        },
                    ]
                },
            )
        )
        assert not is_err

    conn = connect_rw(cfg.db_path)
    try:
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]
        p1 = preview_review_item(conn, cfg, item_id)
        assert p1["change_set_preview"]["can_apply"] is False
        assert p1["change_set_preview"]["stale_count"] == 1
        assert p1["change_set_preview"]["operations"][0]["status"] == "stale"

        # Untick index 0 (stale) -> index 1 applies cleanly!
        p2 = preview_review_item(conn, cfg, item_id, owner_choices={"excluded_indices": [0]})
        assert p2["change_set_preview"]["can_apply"] is True
        approved = approve_review_item(
            conn,
            cfg,
            item_id,
            preview_revision=p2["preview_revision"],
            owner_choices=p2["owner_choices"],
        )
        assert approved["state"] == "applied"
        assert approved["applied_result"]["edited_count"] == 1
        assert approved["applied_result"]["skipped_count"] == 1
    finally:
        conn.close()
