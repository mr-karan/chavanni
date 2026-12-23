"""Data Health page, API and MCP (issue #18).

All PANs, accounts, instruments, statements and backups here are made up.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core import clock
from chavanni.core.analytics import data_health as data_health_mod
from chavanni.core.config import Config
from chavanni.core.db import restore as restore_mod
from chavanni.core.db.backup import write_checked_backup
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ledger import quality as quality_mod
from chavanni.core.ledger.quality import (
    ReasonSpec,
    build_quality,
    make_reason,
)
from chavanni.core.pans import pan_ids
from chavanni.core.settings import create_mcp_token, set_app_settings
from chavanni.mcp.server import create_mcp_server
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN_A = "QQQQQ1111Q"
PAN_B = "WWWWW1234W"
TODAY = date(2026, 12, 18)
ORIGIN = {"Origin": "https://localhost"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=6)
    monkeypatch.setattr(clock, "now_utc", lambda: fixed)


def _setup(tmp_path: Path) -> tuple[Config, sqlite3.Connection]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)


def _client(cfg: Config, conn: sqlite3.Connection) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def _mcp(cfg: Config, tool: str, args: dict[str, Any]) -> Any:
    res = asyncio.run(create_mcp_server(cfg).call_tool(tool, args))
    sc = getattr(res, "structured_content", None)
    assert isinstance(sc, dict)
    return sc.get("result", sc)


def _rpc(client: TestClient, token: str, method: str, params: dict | None = None):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {token}", **ACCEPT},
    )


def _call_http(client: TestClient, token: str, tool: str, args: dict | None = None) -> Any:
    r = _rpc(client, token, "tools/call", {"name": tool, "arguments": args or {}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    res = body["result"]
    payload = res.get("structuredContent")
    if isinstance(payload, dict) and "result" in payload:
        payload = payload["result"]
    if payload is None and res.get("content"):
        payload = json.loads(res["content"][0]["text"])
    return payload


def _pid(conn: sqlite3.Connection, pan: str = PAN_A) -> str:
    return pan_ids(conn)[pan]


def _pan(conn: sqlite3.Connection, pan: str, label: str = "Sample", primary: bool = False) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, ?, ?)",
            (pan, label, 1 if primary else 0, TODAY.isoformat()),
        )


def _account(
    conn: sqlite3.Connection,
    pan: str,
    external_id: str = "ACC-1",
    *,
    kind: str = "broker",
    institution: str = "Sample Broker",
) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
                "VALUES (?, ?, ?, ?, 'single', 'active', ?)",
                (kind, institution, external_id, pan, TODAY.isoformat()),
            ).lastrowid
        )


def _inst(
    conn: sqlite3.Connection,
    *,
    kind: str = "equity",
    isin: str = "INE000A01001",
    name: str = "Sample Share",
    ticker: str = "SMPL",
    amfi_code: str | None = None,
    category: str | None = None,
    sub_category: str | None = None,
) -> int:
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO instruments (kind, isin, amfi_code, ticker, name, category, sub_category, currency) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'INR')",
                (kind, isin, amfi_code, ticker, name, category, sub_category),
            ).lastrowid
        )


def _event(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    event_type: str,
    trade_date: str,
    qty: str,
    price: str,
    amount: str,
    *,
    detail: dict[str, object] | None = None,
    source_kind: str = "manual",
    import_file_id: int | None = None,
) -> int:
    dedup = f"{event_type}:{inst}:{trade_date}:{qty}:{price}:{amount}:{len(detail or {})}"
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, currency, source_kind, import_file_id, dedup_key, occurrence_index, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, '0', 'INR', ?, ?, ?, 0, ?, ?)",
                (
                    event_type,
                    acc,
                    inst,
                    trade_date,
                    qty,
                    price,
                    amount,
                    source_kind,
                    import_file_id,
                    dedup,
                    json.dumps(detail or {}),
                    f"{TODAY.isoformat()}T00:00:00+00:00",
                ),
            ).lastrowid
        )


def _price(
    conn: sqlite3.Connection,
    inst: int,
    on: str,
    px: str,
    *,
    source: str = "nse_bhavcopy",
) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO prices (instrument_id, as_of, source, price, prev_close, currency) VALUES (?, ?, ?, ?, NULL, 'INR')",
            (inst, on, source, px),
        )


def _ca(
    conn: sqlite3.Connection,
    inst: int,
    action_kind: str,
    ex_date: str,
    ratio_num: str,
    ratio_den: str,
) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, ratio_num, ratio_den, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'manual', ?)",
            (inst, action_kind, ex_date, ratio_num, ratio_den, TODAY.isoformat()),
        )


def _import_file(
    conn: sqlite3.Connection,
    source_kind: str,
    imported_at: str,
    *,
    sha: str | None = None,
) -> int:
    sha = sha or f"sha-{source_kind}-{imported_at}-{conn.execute('SELECT count(*) FROM import_files').fetchone()[0]}"
    with write_tx(conn):
        return int(
            conn.execute(
                "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status) "
                "VALUES (?, ?, '1', ?, ?, 'committed')",
                (sha, f"{source_kind}.dat", source_kind, imported_at),
            ).lastrowid
        )


def _coverage(
    conn: sqlite3.Connection,
    import_id: int,
    account_id: int,
    start: str | None,
    end: str | None,
) -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end) VALUES (?, ?, ?, ?)",
            (import_id, account_id, start, end),
        )


def _snapshot(
    conn: sqlite3.Connection,
    acc: int,
    inst: int,
    *,
    as_of: str,
    reported_units: str,
    reported_value: str | None = None,
    source_kind: str = "cdsl_dpc9",
    imported_at: str | None = None,
) -> int:
    imported_at = imported_at or f"{TODAY.isoformat()}T03:00:00+00:00"
    imp = _import_file(conn, source_kind, imported_at)
    _coverage(conn, imp, acc, as_of, as_of)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO statement_snapshots (import_file_id, account_id, instrument_id, as_of, reported_units, reported_value, source_kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (imp, acc, inst, as_of, reported_units, reported_value, source_kind),
        )
    return imp


def _items_by_code(data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for item in data["items"]:
        out.setdefault(item["code"], []).append(item)
    return out


# --------------------------------------------------------------------------------------
# Empty, completeness, ordering and grouping facts
# --------------------------------------------------------------------------------------


def test_empty_portfolio_says_nothing_to_check_not_all_clear(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    with _client(cfg, conn) as client:
        r = client.get("/api/data-health")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["empty"] is True
        assert d["summary"]["complete_pct"] is None
        assert d["summary"]["attention_count"] == 0
        assert d["summary"]["all_clear"] is False
        assert d["items"] == []
        assert d["summary"]["unpriced_count"] == 0
        mcp = _mcp(cfg, "get_data_health", {})
        assert mcp == d
    conn.close()


def test_completeness_percentage_counts_priced_holdings_and_unpriced_separately(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    complete = _inst(conn, isin="INE000A01001", ticker="OK", name="Complete Share")
    unknown = _inst(conn, isin="INE000A01002", ticker="UK", name="Unknown Cost Share")
    unpriced = _inst(conn, isin="INE000A01003", ticker="NP", name="No Price Share")
    _event(conn, acc, complete, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, complete, "2026-12-17", "120")  # 1200, complete
    _event(
        conn,
        acc,
        unknown,
        "BUY",
        "2025-01-10",
        "5",
        "100",
        "500.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _price(conn, unknown, "2026-12-17", "120")  # 600, has reasons
    _event(conn, acc, unpriced, "BUY", "2025-01-10", "10", "50", "500.00")
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        s = d["summary"]
        assert s["holdings_count"] == 3
        assert s["priced_holdings_count"] == 2
        assert s["unpriced_count"] == 1
        assert s["priced_value"] == "1800.00"
        assert s["complete_value"] == "1200.00"
        assert s["complete_pct"] == "66.7"  # 1200 / 1800
        assert s["complete_holdings_count"] == 1
        codes = _items_by_code(d)
        assert {"cost_unknown", "purchase_date_unknown", "price_missing"} <= set(codes)
        assert codes["cost_unknown"][0]["subject"] == "Unknown Cost Share"
        assert codes["cost_unknown"][0]["value"] == "600.00"
        assert codes["price_missing"][0]["value"] is None
        assert codes["price_missing"][0]["value_unknown"] is True
        # No priced holding -> no percentage, never 0% or 100%.
        with write_tx(conn):
            conn.execute("DELETE FROM prices")
        d2 = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        assert d2["summary"]["priced_holdings_count"] == 0
        assert d2["summary"]["complete_pct"] is None
        assert d2["summary"]["priced_value"] is None
        assert "No priced holdings yet" not in json.dumps(d2)  # wording is the page's job
    conn.close()


def test_one_item_per_reason_and_instrument_not_per_lot_and_ordered_by_value(
    tmp_path: Path,
) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    many_lots = _inst(conn, isin="INE000A01001", ticker="LOTS", name="Many Lots Share")
    smaller = _inst(conn, isin="INE000A01002", ticker="SML", name="Smaller Share")
    # Two unknown-cost lots of the same instrument become one item with count 2.
    _event(
        conn,
        acc,
        many_lots,
        "OPENING_LOT",
        "2026-01-10",
        "4",
        "100",
        "400.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _event(
        conn,
        acc,
        many_lots,
        "OPENING_LOT",
        "2026-02-10",
        "6",
        "100",
        "600.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _price(conn, many_lots, "2026-12-17", "150")  # 10 * 150 = 1500
    _event(
        conn,
        acc,
        smaller,
        "OPENING_LOT",
        "2026-01-10",
        "2",
        "100",
        "200.00",
        detail={"cost_known": False, "acquired_known": True},
    )
    _price(conn, smaller, "2026-12-17", "100")  # 200, sale_price_unknown item also null
    _event(
        conn,
        acc,
        smaller,
        "TRANSFER_OUT",
        "2026-06-10",
        "1",
        "0",
        "0",
        detail={"cdsl_depository_txn": True, "description": "Market Sale"},
    )
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        cost_items = [i for i in d["items"] if i["code"] == "cost_unknown"]
        assert len(cost_items) == 2  # one per instrument, not one per lot
        big = next(i for i in cost_items if i["subject"] == "Many Lots Share")
        assert big["count"] == 2
        assert big["value"] == "1500.00"
        sale = next(i for i in d["items"] if i["code"] == "sale_price_unknown")
        assert sale["value"] is None and sale["value_unknown"] is True
        # Known values descending, unknown values after them.
        known_values = [Decimal(i["value"]) for i in d["items"] if i["value"] is not None]
        assert known_values == sorted(known_values, reverse=True)
        first_unknown = next(idx for idx, i in enumerate(d["items"]) if i["value"] is None)
        assert all(i["value"] is None for i in d["items"][first_unknown:])
    conn.close()


# --------------------------------------------------------------------------------------
# Every reason code, links and the made-up future reason
# --------------------------------------------------------------------------------------


def _all_reasons_case(cfg: Config, conn: sqlite3.Connection) -> None:
    _pan(conn, PAN_A, "Person A", primary=True)
    acc = _account(conn, PAN_A)
    # cost_unknown + purchase_date_unknown
    unknown = _inst(conn, isin="INE000A01001", ticker="UK", name="Unknown Cost")
    _event(
        conn,
        acc,
        unknown,
        "OPENING_LOT",
        "2026-01-10",
        "10",
        "100",
        "1000.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _price(conn, unknown, "2026-12-17", "120")
    # price_missing
    no_price = _inst(conn, isin="INE000A01002", ticker="NP", name="No Price")
    _event(conn, acc, no_price, "BUY", "2025-01-10", "10", "100", "1000.00")
    # price_stale
    stale = _inst(conn, isin="INE000A01003", ticker="ST", name="Old Price")
    _event(conn, acc, stale, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, stale, "2026-12-05", "150")  # 13 days old, equity limit 4
    # fmv_2018_missing
    old = _inst(conn, isin="INE000A01004", ticker="OLD", name="Old Share")
    _event(conn, acc, old, "BUY", "2016-01-10", "10", "50", "500.00")
    _price(conn, old, "2026-12-17", "70")
    # holding_period_unverified (split lot)
    split = _inst(conn, isin="INE000A01005", ticker="SPL", name="Split Share")
    _event(conn, acc, split, "BUY", "2020-01-10", "10", "50", "500.00")
    _ca(conn, split, "SPLIT", "2025-06-01", "2", "1")
    _price(conn, split, "2026-12-17", "35")
    # classification_guessed (real guessed fund class)
    guessed = _inst(
        conn,
        kind="mutual_fund",
        isin="INF000C00010",
        ticker=None,
        name="Test Balanced Advantage Fund - Direct Growth",
        category="Hybrid Scheme",
        sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )
    _event(conn, acc, guessed, "BUY", "2024-01-10", "100", "100", "10000.00")
    _price(conn, guessed, "2026-12-17", "120", source="amfi_nav")
    # sale_price_unknown
    market_sale = _inst(conn, isin="INE000A01006", ticker="MS", name="Market Sale Share")
    _event(conn, acc, market_sale, "BUY", "2025-01-10", "10", "100", "1000.00")
    _event(
        conn,
        acc,
        market_sale,
        "TRANSFER_OUT",
        "2026-06-10",
        "5",
        "0",
        "0",
        detail={"cdsl_depository_txn": True, "description": "Market Sale"},
    )
    _price(conn, market_sale, "2026-12-17", "120")
    # disposal_value_unknown
    transfer = _inst(conn, isin="INE000A01007", ticker="TO", name="Transfer Out Share")
    _event(conn, acc, transfer, "BUY", "2025-01-10", "10", "100", "1000.00")
    _event(conn, acc, transfer, "TRANSFER_OUT", "2026-06-10", "5", "0", "0")
    _price(conn, transfer, "2026-12-17", "120")
    # unmatched_disposal (sold out, no earlier purchase enough)
    unmatched = _inst(conn, isin="INE000A01008", ticker="UM", name="Unmatched Sale Share")
    _event(conn, acc, unmatched, "BUY", "2025-01-10", "5", "100", "500.00")
    _event(conn, acc, unmatched, "SELL", "2026-06-10", "10", "120", "1200.00")
    _price(conn, unmatched, "2026-12-17", "120")
    # units_mismatch on a held instrument
    mismatch = _inst(conn, isin="INE000A01009", ticker="MM", name="Mismatch Share")
    _event(conn, acc, mismatch, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, mismatch, "2026-12-17", "180")
    _snapshot(conn, acc, mismatch, as_of="2026-12-17", reported_units="7", reported_value="1260")


def test_every_reason_code_appears_with_the_right_link_or_no_dead_link(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _all_reasons_case(cfg, conn)
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
    codes = _items_by_code(d)
    expected = {
        "cost_unknown",
        "purchase_date_unknown",
        "sale_price_unknown",
        "disposal_value_unknown",
        "price_missing",
        "unmatched_disposal",
        "fmv_2018_missing",
        "units_mismatch",
        "price_stale",
        "classification_guessed",
        "holding_period_unverified",
    }
    assert expected <= set(codes), sorted(set(codes))
    pid = _pid(conn)
    for code in expected:
        assert codes[code], code
    assert codes["cost_unknown"][0]["link_path"].startswith("/holdings?") and f"pan_id={pid}" in codes["cost_unknown"][0]["link_path"]
    assert codes["cost_unknown"][0]["link_label"]
    assert codes["purchase_date_unknown"][0]["link_path"].startswith("/holdings?")
    sale_link = codes["sale_price_unknown"][0]["link_path"]
    assert sale_link.startswith("/inbox?") and "tab=upload" in sale_link and f"pan_id={pid}" in sale_link
    assert codes["disposal_value_unknown"][0]["link_path"].startswith("/holdings?")
    for code in ("price_missing", "price_stale"):
        link = codes[code][0]["link_path"]
        assert link.startswith("/inbox?") and "tab=jobs" in link and f"pan_id={pid}" in link
    fmv_link = codes["fmv_2018_missing"][0]["link_path"]
    assert fmv_link.startswith("/holdings?") and "fmv=1" in fmv_link and f"pan_id={pid}" in fmv_link
    assert "instrument=" in fmv_link
    assert codes["holding_period_unverified"][0]["link_path"] is None
    assert codes["classification_guessed"][0]["link_path"].startswith("/holdings?")
    assert codes["unmatched_disposal"][0]["link_path"].startswith("/holdings?")
    rec_link = codes["units_mismatch"][0]["link_path"]
    assert rec_link.startswith("/reconcile?") and f"pan_id={pid}" in rec_link
    # No reason carries the raw PAN anywhere in the payload.
    text = json.dumps(d)
    assert PAN_A not in text
    conn.close()


def test_a_made_up_new_reason_appears_without_a_page_change(tmp_path: Path, monkeypatch) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="SMPL", name="Sample Share")
    _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, inst, "2026-12-17", "120")

    monkeypatch.setitem(
        quality_mod._REASON_SPECS,
        "future_reason",
        ReasonSpec(
            "future_reason",
            "Future reason",
            "Do the new thing to fix it.",
            "estimated",
            "/tax",
            "Fix future reason",
        ),
    )
    monkeypatch.setitem(
        quality_mod._REASON_SPECS,
        "future_no_fix",
        ReasonSpec(
            "future_no_fix",
            "Future no fix",
            "Nothing in the app can change this yet; here is what helps.",
            "unknown",
            None,
            None,
        ),
    )
    real_holding_quality = data_health_mod.holding_quality

    def with_future(*args, **kwargs):
        q = real_holding_quality(*args, **kwargs)
        reasons = list(q.reasons) + [
            make_reason("future_reason", value=Decimal("123.45"), detail="New fact."),
            make_reason("future_no_fix", value=None),
        ]
        return build_quality(reasons, pan_id=kwargs.get("pan_id"))

    monkeypatch.setattr(data_health_mod, "holding_quality", with_future)
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
    codes = _items_by_code(d)
    assert codes["future_reason"][0]["label"] == "Future reason"
    assert codes["future_reason"][0]["explanation"] == "Do the new thing to fix it."
    assert codes["future_reason"][0]["detail"] == "New fact."
    assert codes["future_reason"][0]["value"] == "123.45"
    assert codes["future_reason"][0]["link_path"].startswith("/tax?")
    assert codes["future_reason"][0]["link_label"] == "Fix future reason"
    assert codes["future_no_fix"][0]["explanation"].startswith("Nothing in the app")
    assert codes["future_no_fix"][0]["link_path"] is None
    assert codes["future_no_fix"][0]["link_label"] is None
    assert codes["future_no_fix"][0]["value_unknown"] is True
    conn.close()


# --------------------------------------------------------------------------------------
# Sources, feeds and backup
# --------------------------------------------------------------------------------------


def test_sources_have_last_import_coverage_gaps_and_settings_limit(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    _pan(conn, PAN_B, "Person B")
    a_acc = _account(conn, PAN_A, "CPA-1", kind="mf_folio", institution="Fund House A")
    z_acc = _account(conn, PAN_A, "ZRD-1", kind="demat", institution="Zerodha")
    csv_acc = _account(conn, PAN_A, "CSV-1", kind="demat", institution="Manual")
    b_acc = _account(conn, PAN_B, "CPB-1", kind="mf_folio", institution="Fund House B")
    inst = _inst(conn, isin="INE000A01001", ticker="SMPL", name="Sample Share")
    _event(conn, a_acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, inst, "2026-12-17", "120")

    # CAS account: two covered periods with a July gap, last import 40 days ago (35-day limit).
    imp1 = _import_file(conn, "cas_cams", "2026-10-19T04:00:00+00:00")  # IST 2026-10-19, 60 days ago
    _coverage(conn, imp1, a_acc, "2026-01-01", "2026-06-30")
    imp2 = _import_file(conn, "cas_cams", "2026-11-08T04:00:00+00:00")  # IST 2026-11-08, 40 days ago
    _coverage(conn, imp2, a_acc, "2026-08-01", "2026-11-30")
    # Zerodha account: recent (6 days ago) and no limit issue.
    imp3 = _import_file(conn, "zerodha_tradebook", "2026-12-12T04:00:00+00:00")
    _coverage(conn, imp3, z_acc, "2026-11-01", "2026-12-10")
    # Chavanni CSV: old but no renewal limit.
    imp4 = _import_file(conn, "chavanni_csv", "2026-01-01T04:00:00+00:00")
    _coverage(conn, imp4, csv_acc, None, None)
    # Other PAN's source.
    imp5 = _import_file(conn, "cas_cams", "2026-01-01T04:00:00+00:00", sha="pan-b")
    _coverage(conn, imp5, b_acc, "2025-01-01", "2025-12-31")

    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn, PAN_A)}").json()
        rows = {(s["source_kind"], s["account_id"]): s for s in d["sources"]}
        cas = rows[("cas_cams", a_acc)]
        assert cas["source_label"] == "CAMS MF CAS"
        assert cas["last_import_date"] == "2026-11-08"
        assert cas["days_since_import"] == 40
        assert cas["limit_days"] == 35
        assert cas["due"] is True
        assert cas["coverage_periods"] == [
            {"start": "2026-01-01", "end": "2026-06-30"},
            {"start": "2026-08-01", "end": "2026-11-30"},
        ]
        assert cas["gaps"] == [{"start": "2026-07-01", "end": "2026-07-31", "days": 31}]
        assert rows[("zerodha_tradebook", z_acc)]["due"] is False
        csv_row = rows[("chavanni_csv", csv_acc)]
        assert csv_row["limit_days"] is None and csv_row["due"] is False
        assert csv_row["coverage_periods"] == []
        assert not any(s["account_id"] == b_acc for s in d["sources"])
        items = _items_by_code(d)
        assert any(i["subject_kind"] == "account" and i["account_id"] == a_acc for i in items["source_due"])
        gap_item = next(i for i in items["source_gap"] if i["account_id"] == a_acc)
        assert gap_item["count"] == 1
        assert "2026-07-01" in gap_item["detail"]
        assert gap_item["link_path"].startswith("/inbox?")
        assert "tab=upload" in gap_item["link_path"]

        # Changing the Settings limit changes whether it is due.
        set_app_settings(conn, {"staleness_cas_days": "50"})
        d2 = client.get(f"/api/data-health?pan_id={_pid(conn, PAN_A)}").json()
        cas2 = next(s for s in d2["sources"] if s["account_id"] == a_acc)
        assert cas2["limit_days"] == 50
        assert cas2["due"] is False
        assert not any(
            i["code"] == "source_due" and i["account_id"] == a_acc for i in d2["items"]
        )

        # Household includes both PANs; a limited token sees only its PAN's sources.
        fam = client.get("/api/data-health").json()
        assert any(s["account_id"] == b_acc for s in fam["sources"])
        _, _, token_a = create_mcp_token(
            conn, "A only", allowed_pan_ids=[_pid(conn, PAN_A)]
        )
        limited = _call_http(client, token_a, "get_data_health", {})
        assert limited["scope"] == "Selected PANs"
        assert {s["account_id"] for s in limited["sources"]} == {a_acc, z_acc, csv_acc}
        text = json.dumps(limited)
        assert "Fund House B" not in text
        assert "CPB-1" not in text
        assert "2025-12-31" not in text
    conn.close()


def test_feeds_show_data_date_last_run_and_error(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="SMPL", name="Sample Share")
    _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, inst, "2026-12-17", "120")
    now = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=6)
    with write_tx(conn):
        # Earlier successful AMFI run with an old data date.
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) VALUES ('sync-nav', 'ok', ?, ?, ?)",
            (
                (now - timedelta(days=10)).isoformat(),
                (now - timedelta(days=10)).isoformat(),
                json.dumps({"data_date": (TODAY - timedelta(days=10)).isoformat()}),
            ),
        )
        # Latest AMFI run failed; its error must be shown, while data date stays the last good one.
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at, finished_at, error, summary) VALUES ('sync-nav', 'failed', ?, ?, 'AMFI download timed out', '{}')",
            ((now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=1)).isoformat()),
        )
        # Bhavcopy synced successfully today through sync-all's part.
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) VALUES ('sync-all', 'ok', ?, ?, ?)",
            (
                (now - timedelta(hours=1)).isoformat(),
                (now - timedelta(minutes=50)).isoformat(),
                json.dumps(
                    {
                        "sync_nav": {"error": "AMFI download timed out"},
                        "sync_bhavcopy": {"data_date": TODAY.isoformat()},
                        "sync_benchmark": {"data_date": TODAY.isoformat()},
                    }
                ),
            ),
        )
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        feeds = {f["job_name"]: f for f in d["feeds"]}
        nav = feeds["sync-nav"]
        assert nav["data_date"] == (TODAY - timedelta(days=10)).isoformat()
        assert nav["stale"] is True
        assert nav["last_run_status"] == "failed"
        assert nav["last_error"] == "AMFI download timed out"
        assert nav["last_run_at"].startswith((TODAY - timedelta(hours=1)).isoformat()[:10])
        bhav = feeds["sync-bhavcopy"]
        assert bhav["data_date"] == TODAY.isoformat()
        assert bhav["stale"] is False
        assert bhav["last_run_status"] == "ok"
        assert bhav["last_error"] is None
        bench = feeds["sync-benchmark"]
        assert bench["data_date"] == TODAY.isoformat()
        assert bench["stale"] is False
        codes = _items_by_code(d)
        assert codes["feed_error"][0]["subject"] == "AMFI NAV"
        assert codes["feed_error"][0]["detail"] == "AMFI download timed out"
        assert codes["feed_error"][0]["link_path"].startswith("/inbox?")
        assert "tab=jobs" in codes["feed_error"][0]["link_path"]
        assert "job=sync-nav" in codes["feed_error"][0]["link_path"]
        assert codes["feed_stale"][0]["subject"] == "AMFI NAV"
        assert codes["feed_stale"][0]["link_path"].startswith("/inbox?")
        assert "job=sync-nav" in codes["feed_stale"][0]["link_path"]
        # MCP returns the same content.
        mcp = _mcp(cfg, "get_data_health", {"pan": PAN_A})
        assert mcp == d
    conn.close()


def test_last_good_backup_date_and_warning_when_none(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="SMPL", name="Sample Share")
    _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, inst, "2026-12-17", "120")
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        assert d["backup"]["last_good_date"] is None
        assert d["backup"]["status"] == "missing"
        missing = _items_by_code(d)["backup_missing"][0]
        assert missing["link_path"].startswith("/settings?")
        assert "tab=system" in missing["link_path"]
        # A real checked backup of the database is a good backup; junk is not.
        daily = cfg.backups_dir / "daily"
        daily.mkdir(parents=True, exist_ok=True)
        write_checked_backup(conn, daily / "chavanni-2026-12-17.db")
        d2 = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        assert d2["backup"]["last_good_date"] == "2026-12-17"
        assert d2["backup"]["file"] == "chavanni-2026-12-17.db"
        assert d2["backup"]["status"] == "ok"
        assert "backup_missing" not in _items_by_code(d2)
        assert d2["backup"]["limit_days"] == 7
        assert d2["backup"]["stale"] is False
    conn.close()


# --------------------------------------------------------------------------------------
# Fixing an item, scopes and token parity
# --------------------------------------------------------------------------------------


def test_fixing_a_cost_unknown_item_removes_it_without_a_manual_refresh(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="SMPL", name="Sample Share")
    ev = _event(
        conn,
        acc,
        inst,
        "OPENING_LOT",
        "2026-01-10",
        "10",
        "100",
        "1000.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _price(conn, inst, "2026-12-17", "120")
    with _client(cfg, conn) as client:
        before = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        assert {"cost_unknown", "purchase_date_unknown"} <= set(_items_by_code(before))
        r = client.patch(
            f"/api/events/{ev}",
            json={"amount": "1000.00", "cost_known": True, "acquired_on": "2025-01-10"},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        after = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        codes = set(_items_by_code(after))
        assert "cost_unknown" not in codes
        assert "purchase_date_unknown" not in codes
        assert after["summary"]["complete_pct"] == "100.0"
    conn.close()


def test_pan_bucket_and_as_of_scopes_and_mcp_parity(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    _pan(conn, PAN_B, "Person B")
    acc_a = _account(conn, PAN_A, "A-1")
    acc_b = _account(conn, PAN_B, "B-1")
    eq = _inst(conn, isin="INE000A01001", ticker="EQ", name="Equity A")
    mf = _inst(conn, kind="mutual_fund", isin="INF000A01002", ticker=None, name="Fund A")
    eq_b = _inst(conn, isin="INE000B01003", ticker="EQB", name="Equity B")
    _event(conn, acc_a, eq, "BUY", "2025-01-10", "10", "100", "1000.00", detail={"cost_known": False, "acquired_known": False})
    _event(conn, acc_a, mf, "BUY", "2025-01-10", "10", "100", "1000.00", detail={"cost_known": False, "acquired_known": False})
    _event(conn, acc_b, eq_b, "BUY", "2025-01-10", "10", "100", "1000.00", detail={"cost_known": False, "acquired_known": False})
    _price(conn, eq, "2026-12-17", "120")
    _price(conn, mf, "2026-12-17", "120", source="amfi_nav")
    _price(conn, eq_b, "2026-12-17", "120")
    with _client(cfg, conn) as client:
        def held_subjects(payload):
            return {
                i["subject"]
                for i in payload["items"]
                if i["category"] in ("holding", "reconcile")
            }

        family = client.get("/api/data-health").json()
        assert held_subjects(family) >= {"Equity A", "Fund A", "Equity B"}
        stocks = client.get("/api/data-health?bucket=stocks").json()
        assert held_subjects(stocks) == {"Equity A", "Equity B"}
        a = client.get(f"/api/data-health?pan_id={_pid(conn, PAN_A)}").json()
        assert held_subjects(a) == {"Equity A", "Fund A"}
        assert all(f"pan_id={_pid(conn, PAN_A)}" in (i["link_path"] or "") for i in a["items"] if i["link_path"])
        # Web and MCP return the same content for the same scope.
        mcp_a = _mcp(cfg, "get_data_health", {"pan": PAN_A, "bucket": "stocks"})
        web_a_stocks = client.get(f"/api/data-health?pan_id={_pid(conn, PAN_A)}&bucket=stocks").json()
        assert mcp_a == web_a_stocks
        mcp_as_of = _mcp(cfg, "get_data_health", {"pan": PAN_A, "as_of": "2026-12-10"})
        assert mcp_as_of["as_of"] == "2026-12-10"
        assert mcp_as_of["summary"]["complete_pct"] is None  # prices after as_of are not loaded
    conn.close()


def test_mcp_tool_respects_token_pan_limit(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    _pan(conn, PAN_B, "Person B")
    acc_a = _account(conn, PAN_A, "A-1")
    acc_b = _account(conn, PAN_B, "B-1")
    a = _inst(conn, isin="INE000A01001", ticker="A", name="A Share")
    b = _inst(conn, isin="INE000B01002", ticker="B", name="B Share")
    _event(conn, acc_a, a, "BUY", "2025-01-10", "10", "100", "1000.00", detail={"cost_known": False, "acquired_known": False})
    _event(conn, acc_b, b, "BUY", "2025-01-10", "10", "100", "1000.00", detail={"cost_known": False, "acquired_known": False})
    _price(conn, a, "2026-12-17", "120")
    _price(conn, b, "2026-12-17", "120")
    imp_a = _import_file(conn, "cdsl_dpc9", "2026-12-17T04:00:00+00:00")
    _coverage(conn, imp_a, acc_a, "2026-12-01", "2026-12-17")
    imp_b = _import_file(conn, "cas_cams", "2026-02-01T04:00:00+00:00")
    _coverage(conn, imp_b, acc_b, "2025-01-01", "2025-12-31")
    _, _, token_a = create_mcp_token(conn, "A only", allowed_pan_ids=[_pid(conn, PAN_A)])
    with _client(cfg, conn) as client:
        limited = _call_http(client, token_a, "get_data_health", {})
        assert limited["scope"] == "Selected PANs"
        assert {
            i["subject"]
            for i in limited["items"]
            if i["category"] in ("holding", "reconcile")
        } == {"A Share"}
        assert {s["account_id"] for s in limited["sources"]} == {acc_a}
        text = json.dumps(limited)
        assert "B Share" not in text and "B-1" not in text and PAN_B not in text
        # Asking for B by any name is refused like an unknown PAN.
        r = _rpc(
            client,
            token_a,
            "tools/call",
            {"name": "get_data_health", "arguments": {"pan": PAN_B}},
        )
        assert r.status_code == 200
        assert r.json()["result"].get("isError") is True
    conn.close()


# --------------------------------------------------------------------------------------
# Review round (PR #128): sold-out tax rows, damaged backups, empty scopes, links, keys
# --------------------------------------------------------------------------------------


def _valid_backup(cfg: Config, conn: sqlite3.Connection, day: str) -> Path:
    dest = cfg.backups_dir / "daily" / f"chavanni-{day}.db"
    write_checked_backup(conn, dest)
    return dest


def test_sold_out_tax_rows_reasons_values_and_no_duplicate_for_held(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    clean = _inst(conn, isin="INE000A01001", ticker="CLEAN", name="Clean Share")
    _event(conn, acc, clean, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, clean, "2026-12-17", "120")

    # Sold out current FY, guessed fund: Tax reports classification_guessed with sale proceeds.
    guessed = _inst(
        conn,
        kind="mutual_fund",
        isin="INF000C00010",
        ticker=None,
        name="Sold Balanced Advantage Fund - Direct Growth",
        category="Hybrid Scheme",
        sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )
    _event(conn, acc, guessed, "BUY", "2024-01-10", "100", "10000", "1000000.00")
    _event(conn, acc, guessed, "SELL", "2026-06-10", "100", "13000", "1300000.00")

    # Sold out previous FY, pre-2018 lot without 2018 FMV: sale proceeds are the affected value.
    old = _inst(conn, isin="INE000A01002", ticker="OLD", name="Sold Old Share")
    _event(conn, acc, old, "BUY", "2016-01-10", "10", "50", "500.00")
    _event(conn, acc, old, "SELL", "2025-06-10", "10", "5000", "50000.00")

    # Sold out current FY, split lot: holding period not verified.
    split = _inst(conn, isin="INE000A01003", ticker="SPL", name="Sold Split Share")
    _event(conn, acc, split, "BUY", "2020-01-10", "10", "50", "500.00")
    _ca(conn, split, "SPLIT", "2025-06-01", "2", "1")
    _event(conn, acc, split, "SELL", "2026-06-10", "20", "120", "2400.00")

    # Sold out current FY, bonus stripping: two 5,000 sales.
    bonus = _inst(conn, isin="INE000A01004", ticker="BON", name="Sold Bonus Share")
    _event(conn, acc, bonus, "BUY", "2026-04-10", "100", "200", "20000.00")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO corporate_actions (instrument_id, action_kind, ex_date, record_date, ratio_num, ratio_den, source, created_at) "
            "VALUES (?, 'BONUS', '2026-05-01', '2026-05-01', '1', '1', 'manual', ?)",
            (bonus, TODAY.isoformat()),
        )
    _event(conn, acc, bonus, "SELL", "2026-06-01", "100", "50", "5000.00")
    _event(conn, acc, bonus, "SELL", "2026-06-02", "100", "50", "5000.00")

    # Sold out current FY, unknown cost/date: sale proceeds (1,300) are recorded, not "unknown".
    unknown = _inst(conn, isin="INE000A01005", ticker="UK", name="Sold Unknown Cost")
    _event(
        conn,
        acc,
        unknown,
        "OPENING_LOT",
        "2026-01-10",
        "10",
        "100",
        "1000.00",
        detail={"cost_known": False, "acquired_known": False},
    )
    _event(conn, acc, unknown, "SELL", "2026-06-10", "10", "130", "1300.00")

    # Sold part of a still-held guessed fund: one item, not two; includes sale proceeds and value.
    partial = _inst(
        conn,
        kind="mutual_fund",
        isin="INF000C00011",
        ticker=None,
        name="Held Balanced Advantage Fund - Direct Growth",
        category="Hybrid Scheme",
        sub_category="Dynamic Asset Allocation or Balanced Advantage",
    )
    _event(conn, acc, partial, "BUY", "2025-01-10", "200", "100", "20000.00")
    _event(conn, acc, partial, "SELL", "2026-06-10", "100", "200", "20000.00")
    _price(conn, partial, "2026-12-17", "150", source="amfi_nav")

    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        items = d["items"]
        by_code_name = {(i["code"], i["subject"]): i for i in items}
        assert d["summary"]["all_clear"] is False

        q = by_code_name[("classification_guessed", "Sold Balanced Advantage Fund - Direct Growth")]
        assert q["value"] == "1300000.00"
        assert q["link_path"].startswith("/holdings?")
        fmv = by_code_name[("fmv_2018_missing", "Sold Old Share")]
        assert fmv["value"] == "50000.00"
        assert fmv["link_path"].startswith("/holdings?")
        assert "fmv=1" in fmv["link_path"] and "instrument=" in fmv["link_path"]
        split_item = by_code_name[("holding_period_unverified", "Sold Split Share")]
        assert split_item["value"] == "2400.00"
        bonus_item = by_code_name[("bonus_stripping", "Sold Bonus Share")]
        assert bonus_item["value"] == "10000.00"
        cost_unknown = by_code_name[("cost_unknown", "Sold Unknown Cost")]
        assert cost_unknown["value"] == "1300.00", cost_unknown
        date_unknown = by_code_name[("purchase_date_unknown", "Sold Unknown Cost")]
        assert date_unknown["value"] == "1300.00", date_unknown

        partial_items = [
            i for i in items
            if i["code"] == "classification_guessed"
            and i["subject"] == "Held Balanced Advantage Fund - Direct Growth"
        ]
        assert len(partial_items) == 1
        assert partial_items[0]["value"] == "35000.00"  # 15,000 held value + 20,000 sale proceeds
        # Every quality item key includes the opaque person id and never the raw PAN.
        pid = _pid(conn)
        for item in items:
            if item["category"] in ("holding", "tax", "reconcile") and item["subject_kind"] == "instrument":
                assert pid in item["key"]
        assert PAN_A not in json.dumps(d)
        # MCP returns the same content.
        assert _mcp(cfg, "get_data_health", {"pan": PAN_A}) == d
    conn.close()


def test_damaged_backups_are_skipped_and_named_and_cache_holds(tmp_path: Path, monkeypatch) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="SMPL", name="Sample Share")
    _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, inst, "2026-12-17", "120")
    good = _valid_backup(cfg, conn, "2026-12-17")
    daily = cfg.backups_dir / "daily"
    empty = daily / "chavanni-2026-12-18.db"
    empty.write_bytes(b"")
    junk = daily / "chavanni-2026-12-19.db"
    junk.write_bytes(b"not a database")
    truncated = daily / "chavanni-2026-12-20.db"
    raw = good.read_bytes()
    truncated.write_bytes(raw[: len(raw) // 2])

    real_check = restore_mod.check_backup_file
    calls: list[Path] = []

    def counted(path: Path, config=None) -> None:
        calls.append(path)
        real_check(path, config)

    monkeypatch.setattr(restore_mod, "check_backup_file", counted)
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        b = d["backup"]
        assert b["last_good_date"] == "2026-12-17"
        assert b["file"] == good.name
        assert b["status"] == "ok"
        damaged_names = {f["name"] for f in b["damaged_files"]}
        assert damaged_names == {empty.name, junk.name, truncated.name}
        assert "backup_damaged" in _items_by_code(d)
        assert d["summary"]["all_clear"] is False
        first_calls = len(calls)
        d2 = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        assert d2["backup"]["last_good_date"] == "2026-12-17"
        assert len(calls) == first_calls  # cached by path, size and modified time

        # If only damaged files remain, there is no good backup and the page warns.
        good.unlink()
        d3 = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        assert d3["backup"]["last_good_date"] is None
        assert d3["backup"]["status"] == "missing"
        codes = _items_by_code(d3)
        assert "backup_missing" in codes
        assert "backup_damaged" in codes
        assert d3["summary"]["all_clear"] is False
    conn.close()


def test_backup_old_warning_and_failed_latest_run(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    inst = _inst(conn, isin="INE000A01001", ticker="SMPL", name="Sample Share")
    _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, inst, "2026-12-17", "120")
    _valid_backup(cfg, conn, "2026-12-01")  # 17 days before today 18 Dec
    now = f"{TODAY.isoformat()}T06:00:00+00:00"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at, finished_at, error, summary) "
            "VALUES ('backup', 'failed', ?, ?, ?, '{}')",
            (now, now, f"disk full while writing {PAN_A} backup"),
        )
    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        b = d["backup"]
        assert b["last_good_date"] == "2026-12-01"
        assert b["age_days"] == 17
        assert b["limit_days"] == 7
        assert b["stale"] is True
        assert b["status"] == "old"
        assert b["last_run_status"] == "failed"
        assert "disk full" in b["last_error"]
        assert PAN_A not in json.dumps(d)
        assert "******111Q" in b["last_error"]
        codes = _items_by_code(d)
        assert codes["backup_old"][0]["link_path"].startswith("/settings?")
        assert "tab=system" in codes["backup_old"][0]["link_path"]
        assert "disk full" in codes["backup_failed"][0]["detail"]
        assert PAN_A not in codes["backup_failed"][0]["detail"]
        assert d["summary"]["all_clear"] is False
        # A newer successful backup run clears the failed-run item while old backup remains.
        with write_tx(conn):
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('backup', 'ok', ?, ?, '{\"integrity\": \"ok\"}')",
                (now, now),
            )
        d2 = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        assert "backup_failed" not in _items_by_code(d2)
        assert "backup_old" in _items_by_code(d2)
    conn.close()


def test_nothing_to_check_for_person_bucket_and_after_removal_even_with_sources(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    _pan(conn, PAN_B, "Person B")
    acc_a = _account(conn, PAN_A, "A-1")
    acc_b = _account(conn, PAN_B, "B-1")
    eq = _inst(conn, isin="INE000A01001", ticker="EQ", name="Equity A")
    _event(conn, acc_a, eq, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, eq, "2026-12-17", "120")
    imp = _import_file(conn, "cas_cams", "2026-12-17T04:00:00+00:00")
    _coverage(conn, imp, acc_a, "2026-01-01", "2026-12-17")
    imp_b = _import_file(conn, "cdsl_dpc9", "2026-12-17T04:00:00+00:00")
    _coverage(conn, imp_b, acc_b, "2026-01-01", "2026-12-17")

    with _client(cfg, conn) as client:
        # Person with a statement but no holdings or sales.
        b = client.get(f"/api/data-health?pan_id={_pid(conn, PAN_B)}").json()
        assert b["empty"] is True
        assert b["summary"]["all_clear"] is False
        assert len(b["sources"]) == 1
        # Asset type that matches nothing in scope.
        etfs = client.get(f"/api/data-health?pan_id={_pid(conn, PAN_A)}&bucket=etfs").json()
        assert etfs["empty"] is True
        assert etfs["summary"]["all_clear"] is False
        # Removing the last holding leaves the imported statement but nothing to check yet.
        r = client.post(
            f"/api/instruments/{eq}/remove",
            json={"pan": PAN_A, "ignore_future_imports": False, "clear_snapshots": False},
            headers=ORIGIN,
        )
        assert r.status_code == 200, r.text
        after = client.get(f"/api/data-health?pan_id={_pid(conn, PAN_A)}").json()
        assert after["empty"] is True
        assert after["summary"]["all_clear"] is False
        assert after["items"] == []
        assert len(after["sources"]) == 1
        assert after["backup"] is not None and len(after["feeds"]) == 4
    conn.close()


def test_price_and_fmv_reason_links_go_to_auto_sync_and_backups(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    noprice = _inst(conn, isin="INE000A01001", ticker="NP", name="No Price")
    _event(conn, acc, noprice, "BUY", "2025-01-10", "10", "100", "1000.00")
    stale = _inst(conn, isin="INE000A01002", ticker="ST", name="Old Price")
    _event(conn, acc, stale, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, stale, "2026-12-01", "120")
    old = _inst(conn, isin="INE000A01003", ticker="OLD", name="Old Share")
    _event(conn, acc, old, "BUY", "2016-01-10", "10", "50", "500.00")
    _price(conn, old, "2026-12-17", "70")
    with _client(cfg, conn) as client:
        hs = {h["ticker"]: h for h in client.get(f"/api/holdings?pan_id={_pid(conn)}").json()}
        for ticker, code in (("NP", "price_missing"), ("ST", "price_stale")):
            reason = next(r for r in hs[ticker]["quality"]["reasons"] if r["code"] == code)
            assert reason["link_path"] == "/inbox?tab=jobs"
            assert reason["link_label"]
        fmv_reason = next(
            r for r in hs["OLD"]["quality"]["reasons"] if r["code"] == "fmv_2018_missing"
        )
        assert fmv_reason["link_path"] == f"/holdings?instrument={old}&fmv=1"
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        pid = _pid(conn)
        for code in ("price_missing", "price_stale"):
            item = _items_by_code(d)[code][0]
            assert item["link_path"].startswith("/inbox?")
            assert "tab=jobs" in item["link_path"]
            assert f"pan_id={pid}" in item["link_path"]
        fmv_item = _items_by_code(d)["fmv_2018_missing"][0]
        assert fmv_item["link_path"].startswith("/holdings?")
        assert "fmv=1" in fmv_item["link_path"]
        assert f"instrument={old}" in fmv_item["link_path"]
        assert f"pan_id={pid}" in fmv_item["link_path"]
    conn.close()


def test_item_keys_include_person_and_feed_errors_are_pan_masked(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, "Person A", primary=True)
    _pan(conn, PAN_B, "Person B")
    acc_a = _account(conn, PAN_A, "A-1")
    acc_b = _account(conn, PAN_B, "B-1")
    shared = _inst(conn, isin="INE000A01001", ticker="SHR", name="Shared Share")
    _event(conn, acc_a, shared, "BUY", "2025-01-10", "10", "100", "1000.00", detail={"cost_known": False, "acquired_known": False})
    _event(conn, acc_b, shared, "BUY", "2025-01-10", "5", "100", "500.00", detail={"cost_known": False, "acquired_known": False})
    _price(conn, shared, "2026-12-17", "120")
    now = f"{TODAY.isoformat()}T06:00:00+00:00"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at, finished_at, error, summary) "
            "VALUES ('sync-nav', 'failed', ?, ?, ?, '{}')",
            (now, now, f"AMFI failed for {PAN_A} and {PAN_B}"),
        )
    pid_a, pid_b = _pid(conn, PAN_A), _pid(conn, PAN_B)
    with _client(cfg, conn) as client:
        a = client.get(f"/api/data-health?pan_id={pid_a}").json()
        b = client.get(f"/api/data-health?pan_id={pid_b}").json()
        a_cost = _items_by_code(a)["cost_unknown"][0]
        b_cost = _items_by_code(b)["cost_unknown"][0]
        assert a_cost["key"] != b_cost["key"]
        assert pid_a in a_cost["key"] and pid_b in b_cost["key"]
        assert PAN_A not in json.dumps(a) and PAN_B not in json.dumps(b)
        feed = next(f for f in a["feeds"] if f["job_name"] == "sync-nav")
        assert feed["last_error"] == "AMFI failed for ******111Q and ******234W"
        feed_item = _items_by_code(a)["feed_error"][0]
        assert feed_item["detail"] == "AMFI failed for ******111Q and ******234W"
        assert PAN_A not in json.dumps(a)
        # Family item key names both people's opaque ids, never a raw PAN.
        fam = client.get("/api/data-health").json()
        fam_cost = _items_by_code(fam)["cost_unknown"][0]
        assert pid_a in fam_cost["key"] and pid_b in fam_cost["key"]
        assert PAN_A not in json.dumps(fam) and PAN_B not in json.dumps(fam)
    conn.close()


def test_new_epf_and_sgb_reasons_appear_with_working_links(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A, "EPF-1", kind="fixed_income", institution="EPFO")

    # EPF contribution without employee amount and interest credit in the previous FY.
    epf = _inst(conn, kind="epf", isin=None, ticker="EPF-A", name="EPF Account")
    contribution = _event(
        conn, acc, epf, "CONTRIBUTION", "2025-05-01", "1", "1", "600000.00"
    )
    _event(conn, acc, epf, "INTEREST", "2026-03-31", "1", "1", "60000.00")
    # EPF interest with no contribution/balance on record: split unknown.
    epf2 = _inst(conn, kind="epf", isin=None, ticker="EPF-B", name="EPF No Split")
    _event(conn, acc, epf2, "INTEREST", "2026-03-31", "1", "1", "10000.00")
    # SGB with unknown issue details and an exchange price -> estimated price reason.
    sgb = _inst(conn, kind="sgb", isin="IN0020999999", ticker="SGBUNK", name="Unknown SGB")
    _event(conn, acc, sgb, "BUY", "2024-02-01", "10", "1000", "10000.00")
    _price(conn, sgb, "2026-12-17", "1020", source="nse_bhavcopy")

    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        pid = _pid(conn)
        items = d["items"]
        by_code = {}
        for item in items:
            by_code.setdefault(item["code"], []).append(item)

        employee = by_code["epf_employee_amount_missing"][0]
        assert employee["subject"] == "EPF Account"
        assert employee["value"] == "60000.00"
        assert employee["link_path"].startswith("/holdings?")
        assert f"instrument={epf}" in employee["link_path"]
        assert f"edit_event={contribution}" in employee["link_path"]
        assert f"pan_id={pid}" in employee["link_path"]
        assert employee["link_label"] == "Edit contribution"

        split_item = by_code["epf_split_unknown"][0]
        assert split_item["subject"] == "EPF No Split"
        assert split_item["value"] == "10000.00"
        assert split_item["link_path"].startswith("/holdings?")
        assert f"instrument={epf2}" in split_item["link_path"]

        sgb_item = by_code["sgb_price_estimated"][0]
        assert sgb_item["subject"] == "Unknown SGB"
        assert sgb_item["value"] == "10200.00"
        assert sgb_item["link_path"].startswith("/holdings?")
        assert f"instrument={sgb}" in sgb_item["link_path"]
        assert _mcp(cfg, "get_data_health", {"pan": PAN_A}) == d
    conn.close()


def test_lookthrough_disclosure_and_unknown_class_reasons_but_not_not_equity(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A, "DEMAT-LT", kind="demat")
    hdfc = "INE001A01036"
    infy = "INE009A01021"

    def fund(kind: str, isin: str, name: str, category: str | None,
             sub_category: str | None) -> int:
        inst = _inst(
            conn, kind=kind, isin=isin, ticker=None, name=name,
            category=category, sub_category=sub_category,
        )
        _event(conn, acc, inst, "BUY", "2025-01-10", "10", "100", "1000.00")
        _price(conn, inst, TODAY.isoformat(), "100")
        return inst

    no_disc = fund(
        "etf", "INF000A05001", "Nifty BeES", "Exchange Traded Funds (ETFs)", "Equity ETF"
    )
    stale = fund(
        "mutual_fund", "INF000A05002", "Old Fund", "Equity Scheme", "Large Cap Fund"
    )
    invalid = fund(
        "mutual_fund", "INF000A05003", "Bad Weights Fund", "Equity Scheme", "Mid Cap Fund"
    )
    unknown = fund("mutual_fund", "INF000A05004", "Mystery Fund", None, None)
    partial = fund(
        "mutual_fund", "INF000A05005", "Partial Fund", "Equity Scheme", "Flexi Cap Fund"
    )
    gold = fund(
        "etf", "INF000A05006", "Gold ETF", "Exchange Traded Funds (ETFs)", "Gold ETF"
    )

    def disclosure(scheme: int, rows: list[tuple[str, str, str]], month: str) -> None:
        with write_tx(conn):
            for isin, name, weight in rows:
                conn.execute(
                    "INSERT INTO mf_portfolio_holdings "
                    "(scheme_id, month, holding_isin, holding_name, weight, asset_type, "
                    "sector, market_cap, is_hedged, source) "
                    "VALUES (?, ?, ?, ?, ?, 'equity', NULL, NULL, 0, 'test')",
                    (scheme, month, isin, name, weight),
                )

    disclosure(stale, [(hdfc, "HDFC Bank Ltd", "80")], "2026-09")
    disclosure(
        invalid,
        [(hdfc, "HDFC Bank Ltd", "90"), (infy, "Infosys Ltd", "30")],
        "2026-12",
    )
    disclosure(partial, [(hdfc, "HDFC Bank Ltd", "80")], "2026-12")

    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        pid = _pid(conn)
        by_code: dict[str, list[dict[str, Any]]] = {}
        for item in d["items"]:
            by_code.setdefault(item["code"], []).append(item)

        assert "not_equity" not in by_code
        assert "cost_unknown" not in by_code
        for code, inst in (
            ("no_disclosure", no_disc),
            ("disclosure_stale", stale),
            ("disclosure_invalid", invalid),
            ("unknown_class", unknown),
            ("partial_disclosure", partial),
        ):
            item = by_code[code][0]
            assert item["instrument_id"] == inst
            assert item["label"]

        for code in ("no_disclosure", "disclosure_stale", "partial_disclosure"):
            item = by_code[code][0]
            assert item["link_path"].startswith("/inbox?")
            assert f"pan_id={pid}" in item["link_path"]
            assert "tab=jobs" in item["link_path"]
            assert "job=sync-mf-portfolios" in item["link_path"]
            assert item["link_label"] == "Sync MF holdings"
        invalid_item = by_code["disclosure_invalid"][0]
        assert invalid_item["link_path"] is None
        assert invalid_item["value"] == "1000.00"
        partial_item = by_code["partial_disclosure"][0]
        assert partial_item["value"] == "200.00"
        unknown_item = by_code["unknown_class"][0]
        assert unknown_item["link_path"].startswith("/holdings?")
        assert f"instrument={unknown}" in unknown_item["link_path"]
        assert f"pan_id={pid}" in unknown_item["link_path"]
        assert unknown_item["link_label"] == "Set fund class"
        # The gold ETF is not listed as a problem at all.
        gold_items = [i for i in d["items"] if i["instrument_id"] == gold]
        assert gold_items == []
        assert _mcp(cfg, "get_data_health", {"pan": PAN_A}) == d
    conn.close()


def test_affected_value_adds_every_sale_once_and_the_part_still_held(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    unknown = {"cost_known": False, "acquired_known": False}

    sold = _inst(conn, isin="INE000A01011", ticker="TWO", name="Sold In Two Parts")
    _event(conn, acc, sold, "OPENING_LOT", "2026-01-10", "30", "0", "0", detail=unknown)
    _event(conn, acc, sold, "SELL", "2026-06-10", "10", "130", "1300.00")
    _event(conn, acc, sold, "SELL", "2026-07-10", "20", "130", "2600.00")

    # One of these sales is in the previous tax year.
    naked = _inst(conn, isin="INE000A01012", ticker="NKD", name="Sold Without Purchase")
    _event(conn, acc, naked, "SELL", "2026-01-12", "10", "100", "1000.00")
    _event(conn, acc, naked, "SELL", "2026-06-12", "20", "100", "2000.00")

    part = _inst(conn, isin="INE000A01013", ticker="PRT", name="Part Sold")
    _event(conn, acc, part, "OPENING_LOT", "2026-01-10", "30", "0", "0", detail=unknown)
    _event(conn, acc, part, "SELL", "2026-06-10", "20", "130", "2600.00")
    _price(conn, part, "2026-12-17", "120")

    # One sale that uses two unknown lots is one item, with its whole proceeds.
    lots = _inst(conn, isin="INE000A01014", ticker="LOT", name="One Sale Two Lots")
    _event(conn, acc, lots, "OPENING_LOT", "2026-01-10", "10", "0", "0", detail=unknown)
    _event(conn, acc, lots, "OPENING_LOT", "2026-01-11", "10", "0", "0", detail=unknown)
    _event(conn, acc, lots, "SELL", "2026-06-10", "20", "50", "1000.00")

    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        got = {(i["code"], i["subject"]): (i["count"], i["value"]) for i in d["items"]}
        for code in ("cost_unknown", "purchase_date_unknown"):
            assert got[(code, "Sold In Two Parts")] == (2, "3900.00")
            assert got[(code, "Part Sold")] == (2, "3800.00")  # 2,600 sold + 1,200 held
            assert got[(code, "One Sale Two Lots")] == (1, "1000.00")
        assert got[("unmatched_disposal", "Sold Without Purchase")] == (2, "3000.00")
        values = [Decimal(i["value"]) for i in d["items"] if i["value"] is not None]
        assert values == sorted(values, reverse=True)
        assert _mcp(cfg, "get_data_health", {"pan": PAN_A}) == d
    conn.close()


def test_affected_value_leaves_out_known_units_and_never_drops_older_sales(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A)
    unknown = {"cost_known": False, "acquired_known": False}
    for n, (name, opened, sold) in enumerate(
        (("Sold This Year", "2026-01-10", "2026-06-10"), ("Sold Long Ago", "2022-01-10", "2022-06-10"))
    ):
        inst = _inst(conn, isin=f"INE000A0102{n}", ticker=f"KN{n}", name=name)
        _event(conn, acc, inst, "OPENING_LOT", opened, "10", "0", "0", detail=unknown)
        _event(conn, acc, inst, "SELL", sold, "10", "130", "1300.00")
        _event(conn, acc, inst, "BUY", "2026-08-10", "100", "100", "10000.00")
        _price(conn, inst, "2026-12-17", "120")
    naked = _inst(conn, isin="INE000A01023", ticker="OLD2", name="Sold Without Purchase")
    _event(conn, acc, naked, "SELL", "2022-06-12", "10", "500", "5000.00")
    _event(conn, acc, naked, "SELL", "2026-06-12", "20", "100", "2000.00")

    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        got = {(i["code"], i["subject"]): (i["count"], i["value"]) for i in d["items"]}
        for code in ("cost_unknown", "purchase_date_unknown"):
            assert got[(code, "Sold This Year")] == (1, "1300.00")
            assert got[(code, "Sold Long Ago")] == (1, None)
        assert got[("unmatched_disposal", "Sold Without Purchase")] == (2, None)
    conn.close()


def test_a_backup_check_that_could_not_run_is_tried_again(tmp_path: Path, monkeypatch) -> None:
    from chavanni.core.analytics import data_health as dh

    path = tmp_path / "chavanni-2026-12-18.db"
    path.write_bytes(b"x")
    calls: list[int] = []

    def check(_path: Path, config=None) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("could not copy") from OSError(28, "No space left on device")

    monkeypatch.setattr(dh.restore_mod, "check_backup_file", check)
    assert dh._backup_file_is_good(path) is False
    assert dh._backup_file_is_good(path) is True
    assert dh._backup_file_is_good(path) is True
    assert len(calls) == 2


def test_data_health_quality_honors_mf_portfolios_from_config(tmp_path: Path) -> None:
    cfg, conn = _setup(tmp_path)
    (cfg.config_dir / "config.toml").write_text(
        "[staleness_days]\nmf_portfolios = 120\n", encoding="utf-8"
    )
    cfg = Config.load(data_dir=cfg.data_dir, config_dir=cfg.config_dir)
    _pan(conn, PAN_A, primary=True)
    acc = _account(conn, PAN_A, "DEMAT-MF", kind="demat")
    fund = _inst(
        conn, kind="mutual_fund", isin="INF000A05009", ticker=None, name="September Fund",
        category="Equity Scheme", sub_category="Large Cap Fund",
    )
    _event(conn, acc, fund, "BUY", "2025-01-10", "10", "100", "1000.00")
    _price(conn, fund, TODAY.isoformat(), "100")
    with write_tx(conn):
        conn.execute(
            "INSERT INTO mf_portfolio_holdings "
            "(scheme_id, month, holding_isin, holding_name, weight, asset_type, "
            "sector, market_cap, is_hedged, source) "
            "VALUES (?, '2026-09', 'INE001A01036', 'HDFC Bank Ltd', '80', 'equity', NULL, NULL, 0, 'test')",
            (fund,),
        )

    with _client(cfg, conn) as client:
        d = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        stale_items = [i for i in d["items"] if i["code"] == "disclosure_stale"]
        assert stale_items == []
        # The 79-day-old disclosure is now within the 120-day limit, so it is partial, not stale.
        assert any(i["code"] == "partial_disclosure" and i["instrument_id"] == fund for i in d["items"])
        summary = client.get("/api/settings/summary").json()
        assert summary["preferences"]["staleness_mf_portfolios_days"] == "120"

        # A saved Settings value overrides config.toml and takes effect without a restart.
        set_app_settings(conn, {"staleness_mf_portfolios_days": "20"})
        d2 = client.get(f"/api/data-health?pan_id={_pid(conn)}").json()
        stale2 = [i for i in d2["items"] if i["code"] == "disclosure_stale"]
        assert any(i["instrument_id"] == fund for i in stale2)
        assert client.get("/api/settings/summary").json()["preferences"]["staleness_mf_portfolios_days"] == "20"
    conn.close()


def test_staleness_precedence_maps_config_and_saved_settings(tmp_path: Path) -> None:
    from chavanni.core.settings import effective_staleness_days

    cfg, conn = _setup(tmp_path)
    (cfg.config_dir / "config.toml").write_text(
        "[staleness_days]\n"
        "cas_kfintech = 11\n"
        "cdsl_dpc9 = 12\n"
        "chavanni_csv = 77\n"
        "mf_portfolios = 88\n",
        encoding="utf-8",
    )
    cfg = Config.load(data_dir=cfg.data_dir, config_dir=cfg.config_dir)
    limits = effective_staleness_days(conn, cfg)
    assert limits["cas_kfintech"] == 11
    assert limits["cas_cams"] == 35
    assert limits["cdsl_dpc9"] == 12
    assert limits["chavanni_csv"] == 77
    assert limits["mf_portfolios"] == 88

    set_app_settings(conn, {"staleness_mf_portfolios_days": "20"})
    limits_one = effective_staleness_days(conn, cfg)
    assert limits_one["mf_portfolios"] == 20
    assert limits_one["cas_kfintech"] == 11  # untouched config value stays in force

    set_app_settings(
        conn,
        {
            "staleness_cas_days": "50",
            "staleness_broker_days": "60",
            "staleness_chavanni_csv_days": "7",
            "staleness_mf_portfolios_days": "20",
        },
    )
    limits2 = effective_staleness_days(conn, cfg)
    assert limits2["cas_cams"] == limits2["cas_kfintech"] == 50
    assert limits2["zerodha_tradebook"] == limits2["cdsl_dpc9"] == 60
    assert limits2["chavanni_csv"] == 7
    assert limits2["mf_portfolios"] == 20
    conn.close()
