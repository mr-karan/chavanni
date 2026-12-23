"""Issue #14: depository (CDSL) rows and broker trades describe the same shares.

Settlement and debit routing are derived at read time from the live source rows, so holdings,
Reconcile, tax and preview do not depend on import or undo order or on stored settlement metadata.
Everything here uses made-up PANs, ISINs and statements.
"""

from __future__ import annotations

import json
import random
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.cli.main import main as cli_main
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.models import ImportPreview, IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.ledger.engine import (
    compute_holdings,
    compute_reconcile,
    load_ledger,
    replay_lots,
)
from chavanni.core.ledger.mutations import delete_events, edit_event
from chavanni.core.ledger.settlement import find_possible_double_counts, is_depository_row
from chavanni.core.tax.gains import realized_gains
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "ABCDE1234F"
OTHER_PAN = "ZZZZZ9999Z"
REL = "INE002A01018"
INFY = "INE009A01021"
BO = "1208160012345678"

FORBIDDEN_DETAIL_KEYS = {
    "settles",
    "settled_quantity",
    "remainder_of_event_id",
    "source_occurrence_index",
    "confirmed_transfer",
    "depository_account_id",
}

ZERODHA_HEADER = (
    "symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,"
    "order_id,order_execution_time\n"
)


def zerodha(*rows: tuple[str, str, str, str, str, str, str]) -> bytes:
    """Rows are (symbol, isin, date, side, qty, price, trade_id)."""
    lines = [ZERODHA_HEADER]
    for sym, isin, day, side, qty, price, tid in rows:
        lines.append(f"{sym},{isin},{day},NSE,EQ,EQ,{side},false,{qty},{price},{tid},9{tid},{day}T10:00:00\n")
    return "".join(lines).encode()


def cdsl(
    txns: list[tuple[str, str, str, str, str]],
    holdings: list[tuple[str, str, str]] | None = None,
    *,
    bo: str = BO,
    pan: str = PAN,
    settle_id: str | None = None,
    settle_ids: list[str] | None = None,
) -> bytes:
    """UDiFF CSV. txns are (dd-mm-yyyy, isin, CR|DR, qty, narration); holdings (isin, name, qty)."""
    out = [
        f'"BO ID","{bo}"\n"PAN","{pan}"\n"Period","01-11-2026 to 30-11-2026"\n\n',
        '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit","Quantity",'
        '"Current Balance","Counter Party BO ID","Description"\n',
    ]
    for i, (day, isin, drcr, qty, narration) in enumerate(txns):
        if settle_ids is not None:
            sid = settle_ids[i]
        elif settle_id is not None:
            sid = settle_id
        else:
            sid = f"20262{i:02d}"
        out.append(
            f'"{day}","{sid}","{isin}","SECURITY {isin}","{drcr}","{qty}","0","1208160000000000","{narration}"\n'
        )
    if holdings:
        out.append("\n")
        out.append(
            '"ISIN","Security Description","Free Quantity","Locked Quantity","Pledged Quantity",'
            '"Earmarked Quantity","Total Holding Quantity","Market Value (INR)"\n'
        )
        for isin, name, qty in holdings:
            out.append(f'"{isin}","{name}","{qty}","0","0","0","{qty}","1000.00"\n')
    return "".join(out).encode()


@pytest.fixture
def env(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    yield cfg, conn
    conn.close()


def do_import(
    env,
    raw: bytes,
    name: str,
    *,
    answers: dict[int, str] | str | None = None,
    pan: str = PAN,
    answers_by_row: dict[int, str] | None = None,
) -> tuple[ImportPreview, int]:
    cfg, conn = env
    prev = preview_import(conn, raw, name)
    resolutions: dict[int, str] = {}
    if answers_by_row:
        resolutions = dict(answers_by_row)
    elif isinstance(answers, str):
        resolutions = {d.row_index: answers for d in prev.diff_events if d.status == "question"}
    elif answers:
        resolutions = dict(answers)
    res = commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: pan for u in prev.unconfirmed_accounts},
        conflict_resolutions=resolutions,
    )
    return prev, res.import_file_id


def holding(conn, isin: str, pan: str | None = None):
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    rows = [
        h
        for h in compute_holdings(ledger, rep, pan=pan)
        if h.isin == isin
    ]
    return rows[0] if rows else None


def units(conn, isin: str, pan: str | None = None) -> Decimal:
    h = holding(conn, isin, pan=pan)
    return h.units if h else Decimal("0")


def realized(conn, fy: str = "2026-27", pan: str = PAN):
    return realized_gains(load_ledger(conn), fy, pan)


def reconcile(conn, pan: str | None = PAN):
    return compute_reconcile(load_ledger(conn), pan=pan)


def assert_no_settlement_detail(conn) -> None:
    found: set[str] = set()
    for row in conn.execute("SELECT detail FROM ledger_events"):
        detail = json.loads(row["detail"] or "{}")
        if isinstance(detail, dict):
            found |= set(detail)
    assert not (found & FORBIDDEN_DETAIL_KEYS), found & FORBIDDEN_DETAIL_KEYS


def assert_decimal_text(conn) -> None:
    types = conn.execute(
        "SELECT DISTINCT typeof(quantity), typeof(price), typeof(amount), typeof(fees) FROM ledger_events"
    ).fetchall()
    assert all(tuple(r) == ("text", "text", "text", "text") for r in types)


# --------------------------------------------------------------------------------------
# The issue example and scenarios (a)-(h)
# --------------------------------------------------------------------------------------


FILLS = zerodha(
    ("RELIANCE", REL, "2026-11-23", "buy", "4", "2950.00", "T1"),
    ("RELIANCE", REL, "2026-11-23", "buy", "6", "2951.00", "T2"),
)
CREDIT_10 = cdsl([("24-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")])
BUY10_10600 = zerodha(
    ("RELIANCE", REL, "2026-11-23", "buy", "4", "1000.00", "T1"),
    ("RELIANCE", REL, "2026-11-23", "buy", "6", "1100.00", "T2"),
)
CREDIT_10_10600 = cdsl(
    [("24-11-2026", REL, "CR", "10.000", "Market Purchase")],
    [(REL, "RELIANCE", "10.000")],
)


@pytest.mark.parametrize("cdsl_first", [False, True])
def test_example_gives_ten_units_in_both_import_orders(env, cdsl_first: bool) -> None:
    _, conn = env
    order = [(CREDIT_10, "cdsl.csv"), (FILLS, "tradebook.csv")]
    if cdsl_first:
        for raw, name in order:
            prev, _ = do_import(env, raw, name)
    else:
        for raw, name in reversed(order):
            prev, _ = do_import(env, raw, name)
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h is not None and h.cost_known is True and h.cost_basis == Decimal("29506.00")
    rows = reconcile(conn)
    assert len(rows) == 1 and rows[0].status == "match"
    assert rows[0].computed_units == Decimal("10") and rows[0].reported_units == Decimal("10")
    assert_no_settlement_detail(conn)
    assert_decimal_text(conn)


def test_preview_labels_settles_new_and_question(env) -> None:
    _, conn = env
    do_import(env, BUY10_10600, "tradebook.csv")
    prev, _ = do_import(env, CREDIT_10_10600, "cdsl.csv")
    d = prev.diff_events[0]
    assert d.status == "settles"
    assert d.settled_quantity == Decimal("10") and d.question_kind is None

    cfg, _ = env
    cfg2 = Config.load(
        data_dir=Path(cfg.data_dir).parent / "data2",
        config_dir=Path(cfg.config_dir).parent / "cfg2",
    )
    cfg2.ensure_dirs()
    migrate(cfg2.db_path)
    c = connect_rw(cfg2.db_path)
    try:
        prev2, _ = do_import((cfg2, c), CREDIT_10_10600, "cdsl.csv")
        assert prev2.diff_events[0].status == "new"
        assert units(c, REL) == Decimal("10")
        assert holding(c, REL).cost_known is False
    finally:
        c.close()


def test_scenario_a_both_orders_keep_broker_cost(env) -> None:
    _, conn = env
    do_import(env, BUY10_10600, "tb.csv")
    do_import(env, CREDIT_10_10600, "c.csv")
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("10600.00")


def test_scenario_b_partial_match_both_directions(env) -> None:
    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw6 = cdsl([("24-11-2026", REL, "CR", "6.000", "Market Purchase")], [(REL, "RELIANCE", "6.000")])
    prev, _ = do_import(env, raw6, "c6.csv")
    assert prev.diff_events[0].status == "settles"
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("10000.00")
    rows = reconcile(conn)
    assert rows and rows[0].status == "mismatch" and rows[0].diff_units == Decimal("4")

    # Broker 6 then CDSL 10: 6 settle, 4 stay as a question until answered.
    cfg, _ = env
    # Use a separate database for the reverse direction.
    cfg_b = Config.load(
        data_dir=Path(cfg.data_dir).parent / "data_b",
        config_dir=Path(cfg.config_dir).parent / "cfg_b",
    )
    cfg_b.ensure_dirs()
    migrate(cfg_b.db_path)
    c2 = connect_rw(cfg_b.db_path)
    try:
        e2 = (cfg_b, c2)
        do_import(e2, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "6", "1000.00", "T1")), "tb6.csv")
        raw10 = cdsl([("24-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")])
        prev2 = preview_import(c2, raw10, "c10.csv")
        assert prev2.diff_events[0].status == "question"
        assert prev2.diff_events[0].settled_quantity == Decimal("6")
        with pytest.raises(IngestionError):
            commit_import(
                c2,
                cfg_b,
                prev2,
                raw10,
                pan_confirmations={u.account_key: PAN for u in prev2.unconfirmed_accounts},
            )
        do_import(e2, raw10, "c10.csv", answers="add")
        assert units(c2, REL) == Decimal("10")
        h2 = holding(c2, REL)
        assert h2.cost_unknown_units == Decimal("4") and h2.cost_known is False
        rows2 = reconcile(c2)
        assert rows2 and all(r.status == "match" for r in rows2)
    finally:
        c2.close()


C_BROKER = zerodha(
    ("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1"),
    ("RELIANCE", REL, "2026-11-23", "sell", "5", "1200.00", "T2"),
)
C_CDSL = cdsl(
    [
        ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
        ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
    ],
    [(REL, "RELIANCE", "5.000")],
)


@pytest.mark.parametrize("cdsl_first", [False, True])
def test_scenario_c_market_sale_debit_next_to_broker_sell(env, cdsl_first: bool) -> None:
    _, conn = env
    order = [(C_CDSL, "cdsl.csv"), (C_BROKER, "tb.csv")]
    for raw, name in order if cdsl_first else reversed(order):
        do_import(env, raw, name)
    assert units(conn, REL) == Decimal("5")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("5000.00")
    rep = realized(conn)
    assert len(rep.rows) == 1 and rep.rows[0].units == Decimal("5") and rep.rows[0].gain == Decimal("1000.00")
    assert rep.excluded_sales_count == 0 and rep.totals_complete
    rows = reconcile(conn)
    assert rows and all(r.status == "match" for r in rows)
    assert_no_settlement_detail(conn)


def test_scenario_d_market_sale_without_broker_trades_is_unknown_price_sale(env) -> None:
    _, conn = env
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
    )
    do_import(env, raw, "c.csv")
    assert units(conn, REL) == Decimal("5")
    assert holding(conn, REL).cost_known is False
    rows = reconcile(conn)
    assert rows and all(r.status == "match" for r in rows)
    rep = realized(conn)
    assert rep.rows == [] and rep.excluded_sales_count == 1 and not rep.totals_complete
    (ir,) = rep.incomplete_rows
    assert ir.status == "needs_sale_price"
    assert ir.units == Decimal("5") and ir.sale_consideration is None
    assert "sale_price_unknown" in ir.reasons and "cost_unknown" in ir.reasons


def test_scenario_e_off_market_credit_needs_answer_add_or_skip(env) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("25-11-2026", REL, "CR", "5.000", "Off Market Transfer Credit"),
        ],
        [(REL, "RELIANCE", "15.000")],
    )
    prev = preview_import(conn, raw, "c.csv")
    assert [d.status for d in prev.diff_events] == ["settles", "question"]
    assert prev.diff_events[1].question_kind == "credit"
    with pytest.raises(IngestionError):
        commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        )
    assert units(conn, REL) == Decimal("10")
    do_import(env, raw, "c.csv", answers="add")
    assert units(conn, REL) == Decimal("15")
    h = holding(conn, REL)
    assert h.cost_unknown_units == Decimal("5")
    assert all(r.status == "match" for r in reconcile(conn))


def test_scenario_f_cdsl_only_keeps_units_cost_unknown(env) -> None:
    _, conn = env
    raw = cdsl([("24-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")])
    prev, _ = do_import(env, raw, "c.csv")
    assert [d.status for d in prev.diff_events] == ["new"]
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_known is False and h.acquired_known is False and h.cost_basis is None
    assert all(r.status == "match" for r in reconcile(conn))


def test_scenario_g_doubled_ledger_mismatch_reported_not_changed(env) -> None:
    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    # A duplicate second credit beyond the broker's capacity stays active: 20 units vs snapshot 10.
    raw = cdsl(
        [
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
        ],
        [(REL, "RELIANCE", "10.000")],
        settle_ids=["DUP-A", "DUP-B"],
    )
    prev = preview_import(conn, raw, "c.csv")
    assert [d.status for d in prev.diff_events] == ["settles", "question"]
    do_import(env, raw, "c.csv", answers="add")
    assert units(conn, REL) == Decimal("20")
    before = conn.execute("SELECT count(*), max(id) FROM ledger_events").fetchone()
    assert tuple(before) == (3, 3)
    rows = reconcile(conn)
    assert len(rows) == 1 and rows[0].status == "mismatch"
    assert rows[0].reported_units == Decimal("10") and rows[0].computed_units == Decimal("20")
    assert rows[0].diff_units == Decimal("10") and rows[0].scope == "pan"
    found = find_possible_double_counts(load_ledger(conn))
    assert len(found) == 1 and found[0].units == Decimal("10")
    assert found[0].depository_noun == "depository credit"
    assert tuple(conn.execute("SELECT count(*), max(id) FROM ledger_events").fetchone()) == (3, 3)
    # Undo and re-import answering skip fixes it without touching old rows.
    cdsl_imp = conn.execute("SELECT id FROM import_files WHERE source_kind = 'cdsl_dpc9'").fetchone()[0]
    reverse_import(conn, int(cdsl_imp))
    assert units(conn, REL) == Decimal("10")
    do_import(env, raw, "c.csv", answers="skip")
    assert units(conn, REL) == Decimal("10")
    assert find_possible_double_counts(load_ledger(conn)) == []
    assert all(r.status == "match" for r in reconcile(conn))


def test_scenario_h_undo_either_import_in_both_orders(env) -> None:
    cfg, conn = env
    tb_id = do_import(env, BUY10_10600, "tb.csv")[1]
    c_id = do_import(env, CREDIT_10_10600, "c.csv")[1]
    reverse_import(conn, c_id)
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_known is True
    reverse_import(conn, tb_id)
    assert holding(conn, REL) is None

    # Fresh DB: undo the broker first.
    cfg2 = Config.load(
        data_dir=Path(cfg.data_dir).parent / "data_h2",
        config_dir=Path(cfg.config_dir).parent / "cfg_h2",
    )
    cfg2.ensure_dirs()
    migrate(cfg2.db_path)
    c2 = connect_rw(cfg2.db_path)
    try:
        e2 = (cfg2, c2)
        tb2 = do_import(e2, BUY10_10600, "tb.csv")[1]
        do_import(e2, CREDIT_10_10600, "c.csv")
        reverse_import(c2, tb2)
        assert units(c2, REL) == Decimal("10") and holding(c2, REL).cost_known is False
        assert all(r.status == "match" for r in reconcile(c2))
    finally:
        c2.close()


# --------------------------------------------------------------------------------------
# Window, matching, capacity, partials, bonus, Pay-in, no storage of settlement state
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("credit_day", "status"),
    [("22-11-2026", "question"), ("23-11-2026", "settles"), ("28-11-2026", "settles"), ("29-11-2026", "question")],
)
def test_settlement_window_zero_to_five_days(env, credit_day: str, status: str) -> None:
    _, conn = env
    do_import(env, FILLS, "tb.csv")
    prev = preview_import(conn, cdsl([(credit_day, REL, "CR", "10.000", "Market Purchase")]), "c.csv")
    assert prev.diff_events[0].status == status


def test_net_same_day_buy_and_sell_settles_net_credit(env) -> None:
    _, conn = env
    tb = zerodha(
        ("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1"),
        ("RELIANCE", REL, "2026-11-23", "sell", "3", "1100.00", "T2"),
    )
    do_import(env, tb, "tb.csv")
    prev, _ = do_import(env, cdsl([("24-11-2026", REL, "CR", "7.000", "Market Purchase")]), "c.csv")
    assert [d.status for d in prev.diff_events] == ["settles"]
    assert units(conn, REL) == Decimal("7")


def test_matching_earliest_trade_first_one_to_one(env) -> None:
    _, conn = env
    tb = zerodha(
        ("RELIANCE", REL, "2026-11-20", "buy", "10", "2950.00", "T1"),
        ("RELIANCE", REL, "2026-11-23", "buy", "10", "2960.00", "T2"),
    )
    do_import(env, tb, "tb.csv")
    two = cdsl(
        [
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
        ]
    )
    a = preview_import(conn, two, "two.csv")
    assert [d.status for d in a.diff_events] == ["settles", "settles"]
    assert "2026-11-20" in a.diff_events[0].reason
    assert "2026-11-23" in a.diff_events[1].reason
    three = cdsl(
        [
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
        ]
    )
    assert [d.status for d in preview_import(conn, three, "three.csv").diff_events] == [
        "settles",
        "settles",
        "question",
    ]


def test_reimporting_overlapping_cdsl_file_adds_nothing(env) -> None:
    _, conn = env
    do_import(env, FILLS, "tb.csv")
    do_import(env, CREDIT_10, "c.csv")
    prev = preview_import(conn, CREDIT_10, "c_again.csv")
    assert prev.already_imported or [d.status for d in prev.diff_events] == ["duplicate"]
    assert units(conn, REL) == Decimal("10")


def test_partial_match_add_skips_or_records_the_remainder(env) -> None:
    _, conn = env
    do_import(env, BUY10_10600, "tb.csv")
    raw15 = cdsl([("24-11-2026", REL, "CR", "15.000", "Market Purchase")], [(REL, "RELIANCE", "15.000")])
    prev = preview_import(conn, raw15, "c15.csv")
    assert prev.diff_events[0].status == "question"
    assert prev.diff_events[0].settled_quantity == Decimal("10")
    _, skipped_id = do_import(env, raw15, "c15.csv", answers="skip")
    assert units(conn, REL) == Decimal("10")
    assert reverse_import(conn, skipped_id).reversed_events == 0
    do_import(env, raw15, "c15.csv", answers="add")
    assert units(conn, REL) == Decimal("15")
    h = holding(conn, REL)
    assert h.cost_unknown_units == Decimal("5")


def test_bonus_question_is_cost_zero_and_never_matched(env) -> None:
    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "5", "1000.00", "T1")), "tb.csv")
    raw = cdsl([("24-11-2026", REL, "CR", "10.000", "Bonus Issue")], [(REL, "RELIANCE", "15.000")])
    prev = preview_import(conn, raw, "bonus.csv")
    (d,) = prev.diff_events
    assert d.status == "question" and d.question_kind == "bonus"
    assert "cost unknown" not in d.reason.lower() and "cost \u20b90" in d.reason
    assert "later broker tradebook" not in d.reason.lower()
    do_import(env, raw, "bonus.csv", answers="add")
    assert units(conn, REL) == Decimal("15")
    rep = realized(conn)
    assert rep.excluded_sales_count == 0


@pytest.mark.parametrize("narration", ["Market Sale", "Pay-in", "Early Pay-In"])
def test_market_sale_and_pay_in_narrations(env, narration: str) -> None:
    from chavanni.core.ledger.settlement import classify_narration, is_market_sale

    detail = {"cdsl_depository_txn": True, "narration": narration}
    assert classify_narration(detail) == "market"
    assert is_market_sale("TRANSFER_OUT", detail) is True

    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", narration),
        ]
    )
    do_import(env, raw, "c.csv", answers="add")
    assert units(conn, REL) == Decimal("5")
    rep = realized(conn)
    assert rep.excluded_sales_count == 1
    assert rep.incomplete_rows[0].status == "needs_sale_price"
    assert rep.incomplete_rows[0].units == Decimal("5")
    # The sale is matched to the broker's later sell; gains then use the real price.
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "sell", "5", "1200.00", "T2")), "sell.csv")
    rep2 = realized(conn)
    assert rep2.excluded_sales_count == 0 and rep2.rows[0].gain == Decimal("1000.00")


def test_added_market_sale_is_taken_over_by_later_broker_sell(env) -> None:
    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "4.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "6.000")],
    )
    do_import(env, raw, "c.csv", answers="add")
    assert units(conn, REL) == Decimal("6") and realized(conn).excluded_sales_count == 1
    prev2 = preview_import(conn, zerodha(("RELIANCE", REL, "2026-11-23", "sell", "4", "1200.00", "T2")), "sell.csv")
    assert len(prev2.settled_depository) == 1
    assert "now explain" in prev2.settled_depository[0].reason.lower()
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "sell", "4", "1200.00", "T2")), "sell.csv")
    assert units(conn, REL) == Decimal("6")
    rep = realized(conn)
    assert rep.excluded_sales_count == 0 and len(rep.rows) == 1
    assert rep.rows[0].units == Decimal("4") and rep.rows[0].gain == Decimal("800.00")
    assert all(r.status == "match" for r in reconcile(conn))


def test_added_partial_remainder_is_taken_over_by_second_broker_file(env) -> None:
    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-10", "buy", "4", "1000.00", "T1")), "tb1.csv")
    raw = cdsl([("11-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")])
    do_import(env, raw, "c.csv", answers="add")
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_unknown_units == Decimal("6")
    prev2 = preview_import(conn, zerodha(("RELIANCE", REL, "2026-11-10", "buy", "6", "1100.00", "T2")), "tb2.csv")
    assert len(prev2.settled_depository) == 1
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-10", "buy", "6", "1100.00", "T2")), "tb2.csv")
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("10600.00")


def test_other_pans_trades_do_not_settle_this_pans_credit(env) -> None:
    _, conn = env
    do_import(env, FILLS, "tb.csv", pan=OTHER_PAN)
    prev = preview_import(conn, CREDIT_10, "c.csv")
    assert [d.status for d in prev.diff_events] == ["new"]


def test_two_demat_accounts_same_pan_sum_for_reconcile(env) -> None:
    _, conn = env
    other_bo = "1208160099999999"
    raw1 = cdsl([("24-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")])
    do_import(env, FILLS, "tradebook.csv")
    do_import(env, raw1, "c1.csv")
    raw2 = cdsl(
        [("24-11-2026", REL, "CR", "5.000", "Off Market Transfer")],
        [(REL, "RELIANCE", "5.000")],
        bo=other_bo,
    )
    prev = preview_import(conn, raw2, "c2.csv")
    assert prev.diff_events[0].status == "question"
    do_import(env, raw2, "c2.csv", answers="add")
    assert units(conn, REL) == Decimal("15")
    assert all(r.status == "match" for r in reconcile(conn))


def test_later_broker_sell_replaces_stored_market_sale_for_tax(env) -> None:
    _, conn = env
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
    )
    do_import(env, raw, "c.csv")
    assert realized(conn).excluded_sales_count == 1
    do_import(env, C_BROKER, "tb.csv")
    assert units(conn, REL) == Decimal("5")
    rep = realized(conn)
    assert rep.excluded_sales_count == 0 and rep.rows[0].gain == Decimal("1000.00")


# --------------------------------------------------------------------------------------
# Round-2 scenarios (i)-(viii) and findings A#1-A#4, B#1-B#4
# --------------------------------------------------------------------------------------


def test_round2_i_two_consecutive_edits_keep_credit_settled(env) -> None:
    from chavanni.core.ledger.mutations import edit_event

    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    do_import(env, CREDIT_10_10600, "c.csv")
    buy_id = int(conn.execute("SELECT id FROM ledger_events WHERE event_type = 'BUY'").fetchone()[0])
    edit_event(conn, buy_id, fees="5.00")
    assert units(conn, REL) == Decimal("10")
    live_buy = int(
        conn.execute(
            "SELECT id FROM ledger_events le WHERE event_type = 'BUY' AND NOT EXISTS "
            "(SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = le.id)"
        ).fetchone()[0]
    )
    edit_event(conn, live_buy, fees="10.00")
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("10010.00")
    assert all(r.status == "match" for r in reconcile(conn))


def _commit_conflict_replace(env, raw: bytes, name: str) -> int:
    cfg, conn = env
    prev = preview_import(conn, raw, name)
    conflict = next(d for d in prev.diff_events if d.status == "conflict")
    res = commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        conflict_resolutions={conflict.row_index: "replace_existing"},
    )
    return res.import_file_id


def test_round2_ii_two_replace_existing_then_undo_restores_original(env) -> None:
    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb1.csv")
    do_import(env, CREDIT_10_10600, "c.csv")
    _commit_conflict_replace(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1001.00", "T1")), "tb2.csv")
    v3 = _commit_conflict_replace(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1002.00", "T1")), "tb3.csv")
    assert units(conn, REL) == Decimal("10")
    reverse_import(conn, v3)
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_basis == Decimal("10010.00")
    assert all(r.status == "match" for r in reconcile(conn))


def test_round2_iv_delete_one_fill_of_settled_day(env) -> None:
    from chavanni.core.ledger.mutations import delete_events

    _, conn = env
    tb = zerodha(
        ("RELIANCE", REL, "2026-11-23", "buy", "4", "1000.00", "T1"),
        ("RELIANCE", REL, "2026-11-23", "buy", "6", "1100.00", "T2"),
    )
    do_import(env, tb, "tb.csv")
    do_import(env, cdsl([("24-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")]), "c.csv")
    t1 = int(conn.execute("SELECT id FROM ledger_events WHERE json_extract(detail,'$.trade_id')='T1'").fetchone()[0])
    delete_events(conn, [t1])
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_unknown_units == Decimal("4")
    assert all(r.status == "match" for r in reconcile(conn))


def test_round2_vi_closed_off_market_lot_then_debit(env) -> None:
    _, conn = env
    do_import(
        env,
        cdsl(
            [
                ("01-11-2026", REL, "CR", "2.000", "Off-Market Transfer"),
                ("05-11-2026", REL, "DR", "2.000", "Off-Market Transfer"),
            ],
            settle_id="",
        ),
        "old.csv",
    )
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
        settle_id="",
    )
    prev = preview_import(conn, raw, "c.csv")
    assert [d.status for d in prev.diff_events] == ["settles", "question"]
    do_import(env, raw, "c.csv", answers="add")
    assert units(conn, REL) == Decimal("5")
    rep = realized(conn)
    assert rep.excluded_sales_count == 1
    ir = rep.incomplete_rows[0]
    assert ir.units == Decimal("5") and ir.actual_cost == Decimal("5000.00")
    assert all(r.status == "match" for r in reconcile(conn))


def test_round2_a1_b1_undo_both_orders_after_rehome_gone(env) -> None:
    cfg, conn = env
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
    )
    _, c_id = do_import(env, raw, "c.csv")
    tb_id = do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")[1]
    reverse_import(conn, c_id)
    assert units(conn, REL) == Decimal("10")
    assert holding(conn, REL).cost_basis == Decimal("10000.00")
    rep = realized(conn)
    assert rep.excluded_sales_count == 0 and rep.incomplete_rows == [] and rep.totals_complete
    reverse_import(conn, tb_id)
    assert holding(conn, REL) is None


def test_round2_a2_shared_capacity_partial_remainder_undo_broker_file(env) -> None:
    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2025-04-10", "buy", "4", "1000.00", "T1")), "tb1.csv")
    do_import(env, cdsl([("11-04-2025", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")]), "c.csv", answers="add")
    _, z2 = do_import(env, zerodha(("RELIANCE", REL, "2025-04-10", "buy", "6", "1100.00", "T2")), "tb2.csv")
    reverse_import(conn, z2)
    assert units(conn, REL) == Decimal("10")
    assert holding(conn, REL).cost_unknown_units == Decimal("6")
    assert all(r.status == "match" for r in reconcile(conn))


def test_round2_a2_shared_capacity_edit_buy_down(env) -> None:
    from chavanni.core.ledger.mutations import edit_event

    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    do_import(
        env,
        cdsl(
            [
                ("24-11-2026", REL, "CR", "4.000", "Market Purchase"),
                ("25-11-2026", REL, "CR", "6.000", "Market Purchase"),
            ],
            [(REL, "RELIANCE", "10.000")],
        ),
        "c.csv",
    )
    buy = int(conn.execute("SELECT id FROM ledger_events WHERE event_type='BUY'").fetchone()[0])
    edit_event(conn, buy, quantity="6", amount="6000")
    assert units(conn, REL) == Decimal("10")
    assert holding(conn, REL).cost_unknown_units == Decimal("4")
    assert all(r.status == "match" for r in reconcile(conn))


def test_round2_a3_b3_deleted_fill_replacement_preserves_units(env) -> None:
    from chavanni.core.ledger.mutations import delete_events

    _, conn = env
    do_import(
        env,
        zerodha(
            ("RELIANCE", REL, "2026-11-23", "buy", "4", "1000.00", "T1"),
            ("RELIANCE", REL, "2026-11-23", "buy", "6", "1100.00", "T2"),
        ),
        "tb1.csv",
    )
    do_import(env, cdsl([("24-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")]), "c.csv")
    t1 = int(conn.execute("SELECT id FROM ledger_events WHERE json_extract(detail,'$.trade_id')='T1'").fetchone()[0])
    delete_events(conn, [t1])
    _, z2 = do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "4", "1005.00", "T3")), "tb2.csv")
    # Unrelated CR 6 stays a question because all 10 units of that day are already settled.
    unrelated = cdsl([("25-11-2026", REL, "CR", "6.000", "Market Purchase")], settle_id="UNRELATED")
    assert preview_import(conn, unrelated, "new6.csv").diff_events[0].status == "question"
    t2 = int(conn.execute("SELECT id FROM ledger_events WHERE json_extract(detail,'$.trade_id')='T2'").fetchone()[0])
    delete_events(conn, [t2])
    assert units(conn, REL) == Decimal("10")
    assert holding(conn, REL).cost_unknown_units == Decimal("6")
    assert all(r.status == "match" for r in reconcile(conn))
    reverse_import(conn, z2)
    assert units(conn, REL) == Decimal("10")


@pytest.mark.parametrize("narration", ["Off-Market Transfer", "Market Sale"])
def test_round2_a4_b2_covered_demat_debit_stays_on_demat(env, narration: str) -> None:
    _, conn = env
    raw = cdsl(
        [
            ("20-11-2026", REL, "CR", "5.000", "Off-Market Transfer"),
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", narration),
        ],
        [(REL, "RELIANCE", "10.000")],
        settle_id="",
    )
    do_import(env, raw, "c.csv")
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    h = holding(conn, REL)
    assert h.units == Decimal("10") and h.cost_known is True and h.cost_basis == Decimal("10000.00")
    assert h.cost_unknown_units == Decimal("0")
    do_import(env, zerodha(("RELIANCE", REL, "2026-12-01", "sell", "10", "1200.00", "T2")), "sell.csv")
    assert units(conn, REL) == Decimal("0")
    rep = realized(conn)
    if narration == "Market Sale":
        assert [(r.status, r.units, r.actual_cost) for r in rep.incomplete_rows] == [
            ("needs_sale_price", Decimal("5"), None),
        ]
    else:
        assert rep.incomplete_rows == []
    assert sum((r.units for r in rep.rows), Decimal("0")) == Decimal("10")
    assert sum((r.gain for r in rep.rows), Decimal("0")) == Decimal("2000.00")


@pytest.mark.parametrize("action", ["edit", "delete"])
def test_round2_b4_edit_or_delete_source_row_overlapping_import_not_dropped(env, action: str) -> None:
    from chavanni.core.ledger.mutations import delete_events, edit_event

    cfg, conn = env
    first = cdsl([("11-04-2025", REL, "CR", "15.000", "Market Purchase")], [(REL, "RELIANCE", "15.000")], settle_id="")
    do_import(env, first, "c1.csv")
    do_import(env, zerodha(("RELIANCE", REL, "2025-04-10", "buy", "10", "3500.00", "T1")), "tb.csv")
    credit_id = int(
        conn.execute(
            "SELECT id FROM ledger_events WHERE event_type='TRANSFER_IN' AND NOT EXISTS "
            "(SELECT 1 FROM ledger_events r WHERE r.event_type='REVERSAL' AND r.related_event_id=ledger_events.id)"
        ).fetchone()[0]
    )
    if action == "edit":
        edit_event(conn, credit_id, amount="22500.00", cost_known=True, acquired_on="2025-04-08")
    else:
        delete_events(conn, [credit_id])
    overlap = cdsl(
        [
            ("11-04-2025", REL, "CR", "15.000", "Market Purchase"),
            ("11-04-2025", REL, "CR", "15.000", "Market Purchase"),
        ],
        settle_id="",
    )
    prev = preview_import(conn, overlap, "c2.csv")
    statuses = [d.status for d in prev.diff_events]
    assert statuses[0] == "duplicate"
    assert statuses[1] in ("question", "conflict")
    resolutions = {
        d.row_index: ("add" if d.status == "question" else "keep_both")
        for d in prev.diff_events
        if d.status in ("question", "conflict")
    }
    commit_import(
        conn,
        cfg,
        prev,
        overlap,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        conflict_resolutions=resolutions,
    )
    # The second identical credit is not silently dropped.
    if action == "edit":
        assert units(conn, REL) == Decimal("30")
    else:
        assert units(conn, REL) == Decimal("15")


# --------------------------------------------------------------------------------------
# Round-3 scenarios (ix)-(xiv) and findings A#1-A#3, B#1-B#4 (1A/1B/1C)
# --------------------------------------------------------------------------------------


def test_round3_ix_cdsl_first_sale_then_broker_undo_reimport_cycle(env) -> None:
    _, conn = env
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
    )
    _, c_id = do_import(env, raw, "c.csv")
    # 1. CDSL only
    assert units(conn, REL) == Decimal("5") and holding(conn, REL).cost_known is False
    assert realized(conn).excluded_sales_count == 1
    # 2. Broker buy settles the credit; debit still a sale with broker cost.
    tb = zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1"))
    _, tb_id = do_import(env, tb, "tb.csv")
    assert units(conn, REL) == Decimal("5")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("5000.00")
    ir = realized(conn).incomplete_rows[0]
    assert ir.status == "needs_sale_price" and ir.units == Decimal("5") and ir.actual_cost == Decimal("5000.00")
    assert all(r.status == "match" for r in reconcile(conn))
    # 3. Undo broker -> exact CDSL-only state.
    reverse_import(conn, tb_id)
    assert units(conn, REL) == Decimal("5") and holding(conn, REL).cost_known is False
    assert realized(conn).excluded_sales_count == 1
    # 4. Re-import broker -> same as step 2.
    do_import(env, tb, "tb.csv")
    assert units(conn, REL) == Decimal("5") and holding(conn, REL).cost_basis == Decimal("5000.00")
    # 5. Undo CDSL -> clean broker-only state.
    reverse_import(conn, c_id)
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("10000.00")
    rep = realized(conn)
    assert rep.incomplete_rows == [] and rep.totals_complete
    assert rep.ltcg_112a_headroom == Decimal("125000.00")


def test_round3_x_three_credits_edit_buy_down_and_back(env) -> None:
    from chavanni.core.ledger.mutations import edit_event

    _, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("24-11-2026", REL, "CR", "3.000", "Market Purchase"),
            ("24-11-2026", REL, "CR", "3.000", "Market Purchase"),
            ("24-11-2026", REL, "CR", "4.000", "Market Purchase"),
        ],
        [(REL, "RELIANCE", "10.000")],
    )
    prev, _ = do_import(env, raw, "c.csv")
    assert [d.status for d in prev.diff_events] == ["settles", "settles", "settles"]
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_known is True
    buy = int(conn.execute("SELECT id FROM ledger_events WHERE event_type='BUY'").fetchone()[0])
    edit_event(conn, buy, quantity="7", amount="7000")
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_unknown_units == Decimal("3") and h.cost_known is False
    assert find_possible_double_counts(load_ledger(conn)) == []
    live_buy = int(
        conn.execute(
            "SELECT id FROM ledger_events le WHERE event_type='BUY' AND NOT EXISTS "
            "(SELECT 1 FROM ledger_events r WHERE r.event_type='REVERSAL' AND r.related_event_id=le.id)"
        ).fetchone()[0]
    )
    edit_event(conn, live_buy, quantity="10", amount="10000")
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("10000.00")


def test_round3_xi_delete_reimport_broker_fills_then_undo_reverse(env) -> None:
    from chavanni.core.ledger.mutations import delete_events

    _, conn = env
    _, z1 = do_import(env, BUY10_10600, "z1.csv")
    _, c1 = do_import(env, cdsl([("24-11-2026", REL, "CR", "10.000", "Market Purchase")], [(REL, "RELIANCE", "10.000")]), "c1.csv")
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_basis == Decimal("10600.00")
    t1 = int(conn.execute("SELECT id FROM ledger_events WHERE json_extract(detail,'$.trade_id')='T1'").fetchone()[0])
    delete_events(conn, [t1])
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_unknown_units == Decimal("4")
    z2 = do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "4", "1005.00", "T3")), "z2.csv")[1]
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_basis == Decimal("10620.00")
    t2 = int(conn.execute("SELECT id FROM ledger_events WHERE json_extract(detail,'$.trade_id')='T2'").fetchone()[0])
    delete_events(conn, [t2])
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_unknown_units == Decimal("6")
    z3 = do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "6", "1105.00", "T4")), "z3.csv")[1]
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_basis == Decimal("10650.00")
    reverse_import(conn, z3)
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_unknown_units == Decimal("6")
    reverse_import(conn, z2)
    assert units(conn, REL) == Decimal("10") and holding(conn, REL).cost_unknown_units == Decimal("10")
    reverse_import(conn, c1)
    assert units(conn, REL) == Decimal("0")
    reverse_import(conn, z1)
    assert units(conn, REL) == Decimal("0")
    assert conn.execute(
        "SELECT count(*) FROM ledger_events le WHERE le.event_type != 'REVERSAL' AND NOT EXISTS "
        "(SELECT 1 FROM ledger_events r WHERE r.event_type='REVERSAL' AND r.related_event_id=le.id)"
    ).fetchone()[0] == 0


@pytest.mark.parametrize("same_day", [True, False])
def test_round3_xii_same_and_different_date_covered_debits(env, same_day: bool) -> None:
    _, conn = env
    if same_day:
        txns = [
            ("10-11-2026", REL, "CR", "5.000", "Off-Market Transfer"),
            ("10-11-2026", REL, "CR", "3.000", "Off-Market Transfer"),
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Off-Market Transfer"),
            ("24-11-2026", REL, "DR", "3.000", "Off-Market Transfer"),
            ("24-11-2026", REL, "DR", "4.000", "Market Sale"),
        ]
    else:
        txns = [
            ("10-11-2026", REL, "CR", "5.000", "Off-Market Transfer"),
            ("11-11-2026", REL, "CR", "3.000", "Off-Market Transfer"),
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Off-Market Transfer"),
            ("25-11-2026", REL, "DR", "3.000", "Off-Market Transfer"),
            ("26-11-2026", REL, "DR", "4.000", "Market Sale"),
        ]
    raw = cdsl(txns, [(REL, "RELIANCE", "6.000")], settle_id="")
    do_import(env, raw, "c.csv")
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    assert units(conn, REL) == Decimal("6")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("6000.00")
    rep = realized(conn)
    assert rep.excluded_sales_count == 1
    assert rep.incomplete_rows[0].units == Decimal("4")
    assert rep.incomplete_rows[0].actual_cost == Decimal("4000.00")
    assert all(r.status == "match" for r in reconcile(conn))


def test_round3_xiii_edit_reverted_and_overlapping_files(env) -> None:
    from chavanni.core.ledger.mutations import edit_event

    _, conn = env
    first = cdsl([("11-04-2025", REL, "CR", "15.000", "Market Purchase")], [(REL, "RELIANCE", "15.000")], settle_id="")
    do_import(env, first, "c1.csv")
    do_import(env, zerodha(("RELIANCE", REL, "2025-04-10", "buy", "10", "1000.00", "T1")), "tb.csv")
    assert units(conn, REL) == Decimal("15")
    assert holding(conn, REL).cost_unknown_units == Decimal("5")
    credit = int(conn.execute("SELECT id FROM ledger_events WHERE event_type='TRANSFER_IN'").fetchone()[0])
    edit_event(conn, credit, amount="13500.00", cost_known=True, acquired_on="2025-04-08")
    h = holding(conn, REL)
    assert h.units == Decimal("15") and h.cost_known is True
    assert h.cost_basis == Decimal("14500.00")
    overlap1 = cdsl([("11-04-2025", REL, "CR", "15.000", "Market Purchase")], settle_id="")
    assert [d.status for d in preview_import(conn, overlap1, "o1.csv").diff_events] == ["duplicate"]
    overlap2 = cdsl(
        [
            ("11-04-2025", REL, "CR", "15.000", "Market Purchase"),
            ("11-04-2025", REL, "CR", "15.000", "Market Purchase"),
        ],
        settle_id="",
    )
    prev = preview_import(conn, overlap2, "o2.csv")
    assert [d.status for d in prev.diff_events] == ["duplicate", "question"]
    assert prev.question_count == 1
    _, overlap_id = do_import(env, overlap2, "o2.csv", answers={1: "add"})
    assert units(conn, REL) == Decimal("30")
    assert holding(conn, REL).cost_unknown_units == Decimal("15")
    reverse_import(conn, overlap_id)
    # Undo the edit (append a new row with the original unknown cost/date facts).
    live_credit = int(
        conn.execute(
            "SELECT id FROM ledger_events le WHERE event_type='TRANSFER_IN' AND NOT EXISTS "
            "(SELECT 1 FROM ledger_events r WHERE r.event_type='REVERSAL' AND r.related_event_id=le.id)"
        ).fetchone()[0]
    )
    edit_event(conn, live_credit, amount="0", cost_known=False, acquired_on="")
    h = holding(conn, REL)
    assert h.units == Decimal("15") and h.cost_unknown_units == Decimal("5")


def test_round3_xiv_a_two_pans_same_isin_are_independent(env) -> None:
    cfg, conn = env
    other = "FGHIJ5678K"
    raw1 = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
        pan=PAN,
    )
    raw2 = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
        pan=other,
        bo="1208160011111111",
    )
    do_import(env, raw1, "c1.csv", pan=PAN)
    do_import(env, raw2, "c2.csv", pan=other)
    tb1 = zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1"))
    tb2 = zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1200.00", "T2"))
    _, tb1_id = do_import(env, tb1, "tb1.csv", pan=PAN)
    do_import(env, tb2, "tb2.csv", pan=other)
    assert units(conn, REL, pan=PAN) == Decimal("5")
    assert units(conn, REL, pan=other) == Decimal("5")
    assert holding(conn, REL, pan=PAN).cost_basis == Decimal("5000.00")
    assert holding(conn, REL, pan=other).cost_basis == Decimal("6000.00")
    assert realized(conn, pan=PAN).incomplete_rows[0].actual_cost == Decimal("5000.00")
    assert realized(conn, pan=other).incomplete_rows[0].actual_cost == Decimal("6000.00")
    assert all(r.status == "match" for r in reconcile(conn, pan=PAN))
    assert all(r.status == "match" for r in reconcile(conn, pan=other))


def test_round3_xiv_b_two_demat_accounts_one_pan_routing_and_undo(env) -> None:
    _, conn = env
    d1 = "1208160011111111"
    d2 = "1208160022222222"
    raw_d1 = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
        bo=d1,
        settle_id="",
    )
    raw_d2 = cdsl(
        [
            ("20-11-2026", REL, "CR", "8.000", "Off-Market Transfer"),
            ("24-11-2026", REL, "DR", "3.000", "Off-Market Transfer"),
        ],
        [(REL, "RELIANCE", "5.000")],
        bo=d2,
        settle_id="",
    )
    _, d1_id = do_import(env, raw_d1, "d1.csv")
    do_import(env, raw_d2, "d2.csv", answers="add")
    _, tb_id = do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    assert units(conn, REL) == Decimal("10")
    h = holding(conn, REL)
    assert h.cost_unknown_units == Decimal("5")
    rep = realized(conn)
    assert rep.excluded_sales_count == 1 and rep.incomplete_rows[0].units == Decimal("5")
    assert rep.incomplete_rows[0].actual_cost == Decimal("5000.00")
    assert all(r.status == "match" for r in reconcile(conn))
    reverse_import(conn, tb_id)
    assert units(conn, REL) == Decimal("10")
    assert holding(conn, REL).cost_unknown_units == Decimal("10")
    assert all(r.status == "match" for r in reconcile(conn))
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    reverse_import(conn, d1_id)
    assert units(conn, REL) == Decimal("15")
    assert holding(conn, REL).cost_unknown_units == Decimal("5")
    rows = reconcile(conn)
    assert len(rows) == 1 and rows[0].status == "mismatch"
    assert rows[0].reported_units == Decimal("5") and rows[0].diff_units == Decimal("10")
    assert realized(conn).incomplete_rows == [] and realized(conn).totals_complete


def test_round3_a1_same_date_covered_debit_stays_covered(env) -> None:
    # Round-3 A#1 / round-2 A#4 same-date case: covered debits stay on demat, only DR 4 uses broker.
    _, conn = env
    raw = cdsl(
        [
            ("10-11-2026", REL, "CR", "5.000", "Off-Market Transfer"),
            ("10-11-2026", REL, "CR", "3.000", "Off-Market Transfer"),
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Off-Market Transfer"),
            ("24-11-2026", REL, "DR", "3.000", "Off-Market Transfer"),
            ("24-11-2026", REL, "DR", "4.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "6.000")],
        settle_id="",
    )
    do_import(env, raw, "c.csv")
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    assert units(conn, REL) == Decimal("6")
    h = holding(conn, REL)
    assert h.cost_known is True and h.cost_basis == Decimal("6000.00")
    ir = realized(conn).incomplete_rows[0]
    assert ir.units == Decimal("4") and ir.actual_cost == Decimal("4000.00")
    assert all(r.status == "match" for r in reconcile(conn))
    do_import(env, zerodha(("RELIANCE", REL, "2026-12-01", "sell", "6", "1200", "T2")), "sell.csv")
    assert units(conn, REL) == 0
    assert [(r.units, r.gain) for r in realized(conn).rows] == [(Decimal("6"), Decimal("1200"))]


@pytest.mark.parametrize("cdsl_first", [True, False])
def test_round3_a2_undo_broker_buy_keeps_later_sell_settled(env, cdsl_first: bool) -> None:
    _, conn = env
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "10.000")],
    )
    if cdsl_first:
        do_import(env, raw, "c.csv")
        zb1 = do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "zb1.csv")[1]
    else:
        zb1 = do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "zb1.csv")[1]
        do_import(env, raw, "c.csv", answers="add")
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "sell", "5", "1200.00", "T2")), "zs.csv")
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-01", "buy", "5", "900.00", "T0")), "zb0.csv")
    assert units(conn, REL) == Decimal("10")
    rep = realized(conn)
    assert len(rep.rows) == 1 and rep.rows[0].gain == Decimal("1500.00")
    assert rep.incomplete_rows == []
    assert all(r.status == "match" for r in reconcile(conn))
    reverse_import(conn, zb1)
    assert units(conn, REL) == Decimal("10")
    rep2 = realized(conn)
    assert len(rep2.rows) == 1 and rep2.rows[0].gain == Decimal("1500.00")
    assert rep2.incomplete_rows == []
    assert all(r.status == "match" for r in reconcile(conn))
    assert find_possible_double_counts(load_ledger(conn)) == []


def test_round3_a3_undo_reimport_cdsl_then_undo_broker_no_duplicates(env) -> None:
    _, conn = env
    raw = cdsl(
        [
            ("21-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "DR", "5.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5.000")],
    )
    c_id = do_import(env, raw, "c.csv")[1]
    tb_id = do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")[1]
    reverse_import(conn, c_id)
    do_import(env, raw, "c.csv", answers="add")
    reverse_import(conn, tb_id)
    assert units(conn, REL) == Decimal("5")
    assert all(r.status == "match" for r in reconcile(conn))
    rep = realized(conn)
    assert rep.excluded_sales_count == 1 and len(rep.incomplete_rows) == 1
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-20", "buy", "10", "1000.00", "T1")), "tb.csv")
    assert units(conn, REL) == Decimal("5")
    rows = realized(conn).incomplete_rows
    assert len(rows) == 1 and rows[0].units == Decimal("5") and rows[0].actual_cost == Decimal("5000.00")


def test_round3_b2_earlier_credits_in_same_cdsl_file_route_correctly(env) -> None:
    _, conn = env
    do_import(
        env,
        zerodha(
            ("RELIANCE", REL, "2025-05-01", "buy", "7", "100.00", "T1"),
            ("RELIANCE", REL, "2025-06-02", "sell", "3", "120.00", "T2"),
        ),
        "tb.csv",
    )
    raw = cdsl(
        [
            ("03-05-2025", REL, "CR", "7.000", "Market Purchase"),
            ("09-05-2025", REL, "CR", "7.000", "Off-Market Transfer"),
            ("25-05-2025", REL, "DR", "5.000", "Off-Market Transfer"),
            ("04-06-2025", REL, "DR", "3.000", "Market Sale"),
        ],
        [(REL, "RELIANCE", "6.000")],
        settle_id="",
    )
    prev = preview_import(conn, raw, "c.csv")
    assert [d.status for d in prev.diff_events] == ["settles", "question", "question", "settles"]
    do_import(env, raw, "c.csv", answers="add")
    assert units(conn, REL) == Decimal("6")
    rep = realized(conn, fy="2025-26")
    # The broker and its demat are one queue (issue #129): the 25 May transfer out takes 5 of the
    # oldest (known) units, so the sale takes the last 2 of them and 1 off-market unit.
    assert len(rep.rows) == 1 and rep.rows[0].units == Decimal("2") and rep.rows[0].gain == Decimal("40.00")
    assert [r.units for r in rep.incomplete_rows] == [Decimal("1")]
    assert all(r.status == "match" for r in reconcile(conn))


def test_round3_b3_cdsl_first_with_separate_broker_files_order_independent(env) -> None:
    cfg, conn = env
    cdsl_raw = cdsl(
        [
            ("01-05-2025", REL, "CR", "2.000", "Off-Market Transfer"),
            ("11-05-2025", REL, "CR", "2.000", "Market Purchase"),
            ("19-05-2025", REL, "DR", "2.000", "Market Sale"),
            ("25-05-2025", REL, "DR", "1.000", "Off-Market Transfer"),
        ],
        [(REL, "RELIANCE", "1.000")],
        settle_id="",
    )
    tb1 = zerodha(("RELIANCE", REL, "2025-05-09", "buy", "2", "100.00", "T1"))
    tb2 = zerodha(("RELIANCE", REL, "2025-05-17", "sell", "2", "120.00", "T2"))

    def run_order(order: list[str], cfg_local: Config):
        conn_local = connect_rw(cfg_local.db_path)
        env_local = (cfg_local, conn_local)
        try:
            files = {"c": cdsl_raw, "b1": tb1, "b2": tb2}
            for name in order:
                do_import(env_local, files[name], f"{name}.csv", answers="add" if name == "c" else None)
            return units(conn_local, REL), reconcile(conn_local), realized(conn_local)
        finally:
            conn_local.close()

    u1, r1, t1 = run_order(["c", "b1", "b2"], cfg)
    assert u1 == Decimal("1")
    assert all(r.status == "match" for r in r1)
    cfg2 = Config.load(
        data_dir=Path(cfg.data_dir).parent / "data_b3_2",
        config_dir=Path(cfg.config_dir).parent / "cfg_b3_2",
    )
    cfg2.ensure_dirs()
    migrate(cfg2.db_path)
    u2, r2, t2 = run_order(["b1", "b2", "c"], cfg2)
    assert u2 == Decimal("1")
    assert all(r.status == "match" for r in r2)
    assert [(r.units, r.gain) for r in t1.rows] == [(r.units, r.gain) for r in t2.rows]


@pytest.mark.parametrize("case", ["Bonus Issue", "IPO Allotment", "Off-Market Transfer", "mixed"])
def test_round3_b4_bonus_and_off_market_shares_sold_through_broker(env, case: str) -> None:
    _, conn = env
    if case != "mixed":
        raw = cdsl(
            [
                ("01-05-2025", REL, "CR", "10.000", case),
                ("19-05-2025", REL, "DR", "10.000", "Market Sale"),
            ],
            [(REL, "RELIANCE", "0.000")],
            settle_id="",
        )
        do_import(env, raw, "c.csv", answers="add")
        do_import(env, zerodha(("RELIANCE", REL, "2025-05-18", "sell", "10", "1200.00", "T1")), "tb.csv")
        assert units(conn, REL) == Decimal("0")
        assert all(r.status == "match" for r in reconcile(conn))
        rep = realized(conn, fy="2025-26")
        if case == "Bonus Issue":
            assert len(rep.rows) == 1 and rep.rows[0].units == Decimal("10")
            assert rep.rows[0].actual_cost == 0
        else:
            assert len(rep.incomplete_rows) == 1 and rep.incomplete_rows[0].units == Decimal("10")
            assert rep.incomplete_rows[0].actual_cost is None
    else:
        do_import(
            env,
            zerodha(
                ("RELIANCE", REL, "2025-05-01", "buy", "10", "100.00", "T1"),
                ("RELIANCE", REL, "2025-05-18", "sell", "15", "120.00", "T2"),
            ),
            "tb.csv",
        )
        raw = cdsl(
            [
                ("02-05-2025", REL, "CR", "10.000", "Market Purchase"),
                ("05-05-2025", REL, "CR", "10.000", "Off-Market Transfer"),
                ("19-05-2025", REL, "DR", "15.000", "Market Sale"),
            ],
            [(REL, "RELIANCE", "5.000")],
            settle_id="",
        )
        prev = preview_import(conn, raw, "c.csv")
        assert [d.status for d in prev.diff_events] == ["settles", "question", "settles"]
        do_import(env, raw, "c.csv", answers="add")
        assert units(conn, REL) == Decimal("5")
        assert all(r.status == "match" for r in reconcile(conn))
        rep = realized(conn, fy="2025-26")
        assert [(r.units, r.gain) for r in rep.rows] == [(Decimal("10"), Decimal("200"))]
        assert [r.units for r in rep.incomplete_rows] == [Decimal("5")]
        assert replay_lots(load_ledger(conn)).unmatched_disposals == []


# --------------------------------------------------------------------------------------
# API, storage, MCP, and doubled-debit reporting
# --------------------------------------------------------------------------------------


def _api_client(cfg: Config, conn) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def test_api_unmatched_credit_needs_answer_and_can_be_added_or_skipped(env) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    credit15 = cdsl([("24-11-2026", REL, "CR", "15.000", "Market Purchase")], [(REL, "RELIANCE", "15.000")])
    hdrs = {"Origin": "https://localhost"}
    with _api_client(cfg, conn) as client:
        resp = client.post("/api/imports/preview", files={"file": ("cdsl15.csv", credit15, "text/csv")}, headers=hdrs)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["question_count"] == 1 and body["settles_count"] == 0
        diff = body["diff_events"][0]
        assert diff["status"] == "question" and diff["question_kind"] == "credit"
        assert diff["settled_quantity"] == "10.0000"
        group = body["depository_groups"][0]
        assert group["add_units"] == "5.0000" and group["skip_units"] == "0.0000"
        assert "adds 5 units of RELIANCE" in group["reason"]
        assert "add them (cost unknown) or skip them" in group["reason"]
        confirmations = {u["account_key"]: PAN for u in body["unconfirmed_accounts"]}
        refused = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"], "pan_confirmations": confirmations, "conflict_resolutions": {}},
            headers=hdrs,
        )
        detail = refused.json()["detail"]
        assert refused.status_code == 400 and "unmatched" in detail["message"].lower()
        assert detail["missing"] == [group["question_prompt"]]
        assert units(conn, REL) == Decimal("10")
        r2 = client.post("/api/imports/preview", files={"file": ("cdsl15.csv", credit15, "text/csv")}, headers=hdrs)
        body2 = r2.json()
        commit = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body2["preview_token"],
                "pan_confirmations": {u["account_key"]: PAN for u in body2["unconfirmed_accounts"]},
                "conflict_resolutions": {"0": "add"},
            },
            headers=hdrs,
        )
        assert commit.status_code == 200, commit.text
        assert commit.json()["settled_events"] == 1
        assert units(conn, REL) == Decimal("15")


def test_api_reports_doubled_ledger_without_changing_it(env) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
            ("24-11-2026", REL, "CR", "10.000", "Market Purchase"),
        ],
        [(REL, "RELIANCE", "10.000")],
        settle_ids=["API-A", "API-B"],
    )
    do_import(env, raw, "c.csv", answers="add")
    before = conn.execute("SELECT count(*), max(id) FROM ledger_events").fetchone()
    with _api_client(cfg, conn) as client:
        doubles = client.get("/api/reconcile/possible-double-counts")
        assert doubles.status_code == 200
        body = doubles.json()
        assert len(body) == 1 and body[0]["isin"] == REL and body[0]["units"] == "10.0000"
        rec = client.get("/api/reconcile").json()
        assert len(rec) == 1 and rec[0]["status"] == "mismatch" and rec[0]["scope"] == "pan"
        assert rec[0]["reported_units"] == "10.0000" and rec[0]["computed_units"] == "20.0000"
        overview = client.get("/api/overview").json()
        assert any(n["note_key"].startswith("reconcile:double_counts:") for n in overview["risk_notes"])
    assert tuple(conn.execute("SELECT count(*), max(id) FROM ledger_events").fetchone()) == tuple(before)


def test_risk_note_for_doubled_debit_says_depository_debit(env) -> None:
    from chavanni.core.analytics.risk_notes import compute_risk_notes

    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-11-23", "sell", "10", "1200.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("24-11-2026", REL, "DR", "10.000", "Market Sale"),
            ("24-11-2026", REL, "DR", "10.000", "Market Sale"),
        ],
        settle_ids=["D-DEB1", "D-DEB2"],
    )
    do_import(env, raw, "c.csv", answers="add")
    found = find_possible_double_counts(load_ledger(conn))
    assert found and found[0].depository_noun == "depository debit"
    notes = compute_risk_notes(load_ledger(conn), cfg, dismissed={}, pan_ids={PAN: "p123456789012"})
    note = next(n for n in notes if n.note_key.startswith("reconcile:double_counts:"))
    assert "depository debit" in note.body and "depository credit" not in note.body


def test_legacy_doubled_database_is_settled_at_read_time_without_writes(env) -> None:
    """Old rows that main double-counted need no migration: read-time settlement hides the credit."""
    cfg, conn = env
    do_import(env, FILLS, "tradebook.csv")
    acc = conn.execute(
        "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
        "VALUES ('demat', 'CDSL', ?, ?, 'single', 'active', '2026-11-30')",
        (BO, __import__("chavanni.core.pans", fromlist=["pan_db_value"]).pan_db_value(conn, PAN)),
    ).lastrowid
    inst = conn.execute("SELECT id FROM instruments WHERE isin = ?", (REL,)).fetchone()[0]
    imp = conn.execute(
        "INSERT INTO import_files (sha256, filename, parser_version, source_kind, imported_at, status, summary) "
        "VALUES ('legacy', 'cdsl_old.csv', 'cdsl-dpc9-v2', 'cdsl_dpc9', '2026-11-30T00:00:00+00:00', 'committed', '{}')"
    ).lastrowid
    conn.execute(
        "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, price, amount, fees, "
        "currency, source_kind, import_file_id, dedup_key, occurrence_index, detail, created_at) "
        "VALUES ('TRANSFER_IN', ?, ?, '2026-11-24', '10', '0', '0', '0', 'INR', 'cdsl_dpc9', ?, 'legacykey', 0, ?, '2026-11-30')",
        (
            acc,
            inst,
            imp,
            json.dumps({"cdsl_depository_txn": True, "description": "Market Purchase"}),
        ),
    )
    conn.commit()
    before = tuple(conn.execute("SELECT count(*), max(id) FROM ledger_events").fetchone())
    assert units(conn, REL) == Decimal("10")
    assert all(r.status == "match" for r in reconcile(conn))
    assert find_possible_double_counts(load_ledger(conn)) == []
    assert tuple(conn.execute("SELECT count(*), max(id) FROM ledger_events").fetchone()) == before


@pytest.mark.parametrize("action", ["sell", "delete", "edit"])
def test_round3_b1_undo_buy_preserves_live_sale_or_user_change(env, action: str) -> None:
    _, conn = env
    statement = cdsl(
        [
            ("11-01-2026", REL, "CR", "10", "Market Purchase"),
            ("15-01-2026", REL, "DR", "5", "Market Sale"),
        ],
        [(REL, "RELIANCE", "5")],
    )
    do_import(env, statement, "cdsl.csv")
    _, buy = do_import(
        env, zerodha(("RELIANCE", REL, "2026-01-10", "buy", "10", "1000", "T1")), "buy.csv",
    )
    debit = next(e for e in load_ledger(conn).events if e.event_type == "TRANSFER_OUT")
    if action == "sell":
        do_import(
            env, zerodha(("RELIANCE", REL, "2026-01-14", "sell", "5", "1200", "T2")), "sell.csv",
        )
        expected = Decimal("5")
    elif action == "delete":
        delete_events(conn, [debit.id])
        expected = Decimal("10")
    else:
        edit_event(conn, debit.id, quantity="4")
        expected = Decimal("6")
    assert units(conn, REL) == expected

    reverse_import(conn, buy)
    assert units(conn, REL) == expected
    ledger = load_ledger(conn)
    assert find_possible_double_counts(ledger) == []
    report = realized(conn, fy="2025-26")
    if action == "edit":
        assert [(r.status, r.units) for r in report.incomplete_rows] == [
            ("needs_sale_price", Decimal("4")),
        ]
    elif action == "sell":
        assert [r.units for r in report.incomplete_rows] == [Decimal("5")]
        assert all("sale_price_unknown" not in r.reasons for r in report.incomplete_rows)
        assert all(r.status == "match" for r in reconcile(conn))
    else:
        assert report.incomplete_rows == []


def test_round3_b3_newer_debit_before_broker_and_older_credit(env) -> None:
    _, conn = env
    do_import(
        env,
        cdsl([("24-11-2026", REL, "DR", "2", "Off-Market Transfer")], [(REL, "RELIANCE", "1")]),
        "newer.csv",
    )
    do_import(
        env, zerodha(("RELIANCE", REL, "2026-11-19", "buy", "3", "100", "T1")), "buy.csv",
    )
    credit = cdsl([("21-11-2026", REL, "CR", "3", "Market Purchase")])
    prev, _ = do_import(env, credit, "older.csv")
    assert [d.status for d in prev.diff_events] == ["settles"]
    assert holding(conn, REL).cost_basis == Decimal("100")
    assert [r.status for r in reconcile(conn)] == ["match"]


def test_preview_and_replay_break_same_day_ties_by_demat_identity(env) -> None:
    _, conn = env
    do_import(env, FILLS, "buy.csv")
    earlier_account = cdsl(
        [("24-11-2026", REL, "CR", "10", "Market Purchase")], bo="1208160011111111",
    )
    later_account = cdsl(
        [("24-11-2026", REL, "CR", "10", "Market Purchase")], bo="1208160022222222",
    )
    do_import(env, later_account, "later.csv")
    preview, import_id = do_import(env, earlier_account, "earlier.csv", answers="add")
    assert [d.status for d in preview.diff_events] == ["question"]
    assert units(conn, REL) == 20
    excess = find_possible_double_counts(load_ledger(conn))
    assert excess[0].depository_accounts == ("CDSL · 1208160022222222",)
    reverse_import(conn, import_id)
    assert units(conn, REL) == 10


def test_skipped_row_releases_its_capacity_for_the_same_commit(env) -> None:
    cfg, conn = env
    do_import(env, FILLS, "buy.csv")
    raw = cdsl(
        [
            ("24-11-2026", REL, "CR", "15", "Market Purchase"),
            ("25-11-2026", REL, "CR", "10", "Market Purchase"),
        ],
    )
    prev = preview_import(conn, raw, "cdsl.csv")
    assert [(d.status, d.settled_quantity) for d in prev.diff_events] == [
        ("question", Decimal("10")), ("settles", Decimal("10")),
    ]
    assert prev.question_count == 1
    result = commit_import(conn, cfg, prev, raw, conflict_resolutions={0: "skip"})
    assert result.settled_events == 1
    assert result.inserted_events == 0
    assert units(conn, REL) == 10
    assert reverse_import(conn, result.import_file_id).reversed_events == 1


def test_api_cost_edit_uses_full_source_row_for_partial_match(env) -> None:
    cfg, conn = env
    do_import(env, FILLS, "buy.csv")
    raw = cdsl([("24-11-2026", REL, "CR", "15", "Market Purchase")])
    do_import(env, raw, "cdsl.csv", answers="add")
    with _api_client(cfg, conn) as client:
        events = client.get("/api/events").json()
        credit = next(e for e in events if e["event_type"] == "TRANSFER_IN")
        assert credit["quantity"] == "15.0000"
        response = client.patch(
            f"/api/events/{credit['id']}",
            json={"quantity": credit["quantity"], "amount": "15000", "cost_known": True,
                  "acquired_on": "2026-11-20"},
            headers={"Origin": "https://localhost"},
        )
        assert response.status_code == 200, response.text
    h = holding(conn, REL)
    assert h.units == 15 and h.cost_basis == Decimal("34506.00")




def test_same_day_buys_use_fixed_content_order_without_depository_files(env) -> None:
    _, conn = env
    raw = (
        b"account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        b"Z1,ABCDE1234F,equity,INE002A01018,RELIANCE,Reliance Industries,BUY,2025-04-10,6,1100,6600,0\n"
        b"Z1,ABCDE1234F,equity,INE002A01018,RELIANCE,Reliance Industries,BUY,2025-04-10,4,1000,4000,0\n"
        b"Z1,ABCDE1234F,equity,INE002A01018,RELIANCE,Reliance Industries,SELL,2025-05-10,5,1200,6000,0\n"
    )
    do_import(env, raw, "single.csv", pan=PAN)
    # Issue #138 fixes same-day order by content: the lower price (₹1000) comes first, so the
    # sale takes 4 @ 1000 + 1 @ 1100 = 5100 and leaves 5 @ 1100 = 5500.
    h = holding(conn, REL)
    assert h is not None and h.cost_basis == Decimal("5500.00")
    rep = realized(conn, fy="2025-26")
    assert rep.stcg_111a_gain == Decimal("900.00")
    assert rep.estimated_stcg_111a_tax == Decimal("180.00")


def test_same_day_buys_keep_main_fifo_for_same_second_trade_ids(env) -> None:
    _, conn = env
    raw = zerodha(
        ("RELIANCE", REL, "2025-04-10", "buy", "6", "1100.00", "999"),
        ("RELIANCE", REL, "2025-04-10", "buy", "4", "1000.00", "1000"),
        ("RELIANCE", REL, "2025-05-10", "sell", "5", "1200.00", "1001"),
    )
    do_import(env, raw, "same_second.csv", pan=PAN)
    h = holding(conn, REL)
    assert h is not None and h.cost_basis == Decimal("5100.00")
    rep = realized(conn, fy="2025-26")
    assert rep.stcg_111a_gain == Decimal("500.00")
    assert rep.estimated_stcg_111a_tax == Decimal("100.00")


def _run_cli_import(monkeypatch, cfg, raw: bytes, name: str, *extra: str) -> None:
    path = Path(cfg.config_dir).parent / name
    path.write_bytes(raw)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    cli_main(["import", str(path), "--pan", PAN, *extra])


def test_cli_unmatched_depository_skip_keeps_new_and_settles_rows(env, monkeypatch) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1000.00", "T1")), "tb.csv")
    mixed = cdsl(
        [
            ("11-04-2026", REL, "CR", "10", "Market Purchase"),
            ("12-04-2026", REL, "CR", "5", "Off-Market Transfer"),
            ("13-04-2026", INFY, "CR", "20", "Market Purchase"),
        ],
        [(REL, "RELIANCE", "15"), (INFY, "INFOSYS", "20")],
        pan=PAN,
        settle_ids=["S-REL-BUY", "S-REL-OM", "S-INFY-BUY"],
    )
    _run_cli_import(monkeypatch, cfg, mixed, "mixed.csv", "--unmatched-depository", "skip", "--commit")
    assert units(conn, REL) == Decimal("10")
    assert units(conn, INFY) == Decimal("20")
    h = holding(conn, INFY)
    assert h is not None and h.cost_known is False
    stored = conn.execute(
        "SELECT count(*) FROM ledger_events WHERE event_type IN ('TRANSFER_IN','TRANSFER_OUT') "
        "AND json_extract(detail, '$.cdsl_depository_txn') = 1"
    ).fetchone()[0]
    assert stored == 2
    rows = {r.isin: r for r in reconcile(conn)}
    assert rows[INFY].status == "match"
    tb_id = conn.execute("SELECT id FROM import_files WHERE filename = 'tb.csv'").fetchone()[0]
    reverse_import(conn, int(tb_id))
    # The skip answered "these 5 units are already counted", about trades that are gone now. As on a
    # database that never had the broker file, the statement is imported whole (and asks nothing).
    assert units(conn, REL) == Decimal("15")
    assert units(conn, INFY) == Decimal("20")
    assert all(r.status == "match" for r in reconcile(conn))


def test_cli_unmatched_depository_skip_keeps_cdsl_only_rows(env, monkeypatch) -> None:
    cfg, conn = env
    raw = cdsl(
        [("02-05-2025", REL, "CR", "10", "Market Purchase")],
        [(REL, "RELIANCE", "10")],
        pan=PAN,
        settle_id="S1",
    )
    _run_cli_import(monkeypatch, cfg, raw, "cdsl_only.csv", "--unmatched-depository", "skip", "--commit")
    assert units(conn, REL) == Decimal("10")
    rows = reconcile(conn)
    assert len(rows) == 1 and rows[0].status == "match"


def test_cli_unmatched_depository_skip_is_dropped_when_its_broker_trades_are_undone(
    env, monkeypatch
) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2025-05-01", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl(
        [
            ("02-05-2025", REL, "CR", "10", "Market Purchase"),
            ("05-05-2025", REL, "CR", "5", "Off-Market Transfer"),
        ],
        [(REL, "RELIANCE", "10")],
        pan=PAN,
        settle_ids=["S1", "S2"],
    )
    _run_cli_import(monkeypatch, cfg, raw, "c1.csv", "--unmatched-depository", "skip", "--commit")
    assert units(conn, REL) == Decimal("10")
    stored = conn.execute(
        "SELECT count(*) FROM ledger_events WHERE event_type = 'TRANSFER_IN' "
        "AND json_extract(detail, '$.cdsl_depository_txn') = 1"
    ).fetchone()[0]
    assert stored == 1
    tb_id = conn.execute("SELECT id FROM import_files WHERE filename = 'tb.csv'").fetchone()[0]
    reverse_import(conn, int(tb_id))
    # The skip was an answer about the broker trade that is gone: the 5 units come in, as on a
    # database that never had the broker file (the statement's own closing balance says 10).
    assert units(conn, REL) == Decimal("15")


@pytest.mark.parametrize("answer", ["skip", "add"])
def test_incoming_cdsl_row_displacing_stored_settled_row_is_question(env, answer: str) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2025-05-01", "buy", "10", "1000.00", "T1")), "tb.csv")
    c1 = cdsl(
        [("03-05-2025", REL, "CR", "10", "Market Purchase")],
        [(REL, "RELIANCE", "10")],
        pan=PAN,
        settle_id="S2",
    )
    do_import(env, c1, "c1.csv")
    assert units(conn, REL) == Decimal("10")
    assert holding(conn, REL).cost_known is True
    c2 = cdsl(
        [("02-05-2025", REL, "CR", "10", "Market Purchase")],
        [(REL, "RELIANCE", "10")],
        pan=PAN,
        settle_id="S1",
    )
    prev = preview_import(conn, c2, "c2.csv")
    (d,) = prev.diff_events
    assert d.status == "question"
    assert "No units are added" not in d.reason
    assert prev.question_count == 1
    (group,) = prev.depository_groups
    assert group.add_units == Decimal("10") and group.skip_units == Decimal("0")
    with pytest.raises(IngestionError):
        commit_import(
            conn,
            cfg,
            prev,
            c2,
            pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        )
    assert units(conn, REL) == Decimal("10")
    commit_import(
        conn,
        cfg,
        prev,
        c2,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        conflict_resolutions={d.row_index: answer},
    )
    if answer == "skip":
        assert units(conn, REL) == Decimal("10")
        assert holding(conn, REL).cost_known is True
        assert all(r.status == "match" for r in reconcile(conn))
    else:
        assert units(conn, REL) == Decimal("20")
        h = holding(conn, REL)
        assert h.cost_known is False and h.cost_unknown_units == Decimal("10")




def test_multi_pan_preview_accepts_pan_confirmation_for_cdsl_without_header(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(("RELIANCE", REL, "2025-05-01", "buy", "10", "1000.00", "T1")),
        "tb1.csv",
        pan=PAN,
    )
    do_import(
        env,
        zerodha(("RELIANCE", REL, "2025-05-01", "buy", "5", "1100.00", "T2")),
        "tb2.csv",
        pan=OTHER_PAN,
    )
    raw = cdsl(
        [("02-05-2025", REL, "CR", "10", "Market Purchase")],
        [(REL, "RELIANCE", "10")],
        bo="1208160033333333",
        settle_id="S-NEW",
    ).replace(f'"PAN","{PAN}"\n'.encode(), b"")
    first = preview_import(conn, raw, "cdsl_no_pan.csv")
    account_key = first.unconfirmed_accounts[0].account_key
    assert [d.status for d in first.diff_events] == ["new"]
    second = preview_import(
        conn, raw, "cdsl_no_pan.csv", pan_confirmations={account_key: PAN},
    )
    assert [d.status for d in second.diff_events] == ["settles"]
    commit_import(
        conn,
        cfg,
        second,
        raw,
        pan_confirmations={account_key: PAN},
    )
    assert units(conn, REL, pan=PAN) == Decimal("10")
    assert units(conn, REL, pan=OTHER_PAN) == Decimal("5")


def test_multi_pan_web_preview_accepts_pan_confirmations(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(("RELIANCE", REL, "2025-05-01", "buy", "10", "1000.00", "T1")),
        "tb1.csv",
        pan=PAN,
    )
    do_import(
        env,
        zerodha(("RELIANCE", REL, "2025-05-01", "buy", "5", "1100.00", "T2")),
        "tb2.csv",
        pan=OTHER_PAN,
    )
    raw = cdsl(
        [("02-05-2025", REL, "CR", "10", "Market Purchase")],
        [(REL, "RELIANCE", "10")],
        bo="1208160033333333",
        settle_id="S-NEW",
    ).replace(f'"PAN","{PAN}"\n'.encode(), b"")
    hdrs = {"Origin": "https://localhost"}
    with _api_client(cfg, conn) as client:
        r1 = client.post(
            "/api/imports/preview",
            files={"file": ("cdsl_no_pan.csv", raw, "text/csv")},
            headers=hdrs,
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        account_key = body1["unconfirmed_accounts"][0]["account_key"]
        assert body1["diff_events"][0]["status"] == "new"
        r2 = client.post(
            "/api/imports/preview",
            files={"file": ("cdsl_no_pan.csv", raw, "text/csv")},
            data={"pan_confirmations": json.dumps({account_key: PAN})},
            headers=hdrs,
        )
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        assert body2["diff_events"][0]["status"] == "settles"
        r3 = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body2["preview_token"],
                "pan_confirmations": {account_key: PAN},
                "conflict_resolutions": {},
            },
            headers=hdrs,
        )
        assert r3.status_code == 200, r3.text
        assert units(conn, REL, pan=PAN) == Decimal("10")


def test_second_pans_zerodha_file_previews_and_commits_on_that_pans_own_account(env) -> None:
    """A trade both PANs made is new for the second PAN (preview and commit pick the same account)."""
    cfg, conn = env
    row = ("RELIANCE", REL, "2025-05-01", "buy", "10", "1000.00", "T1")
    do_import(env, zerodha(row), "tb1.csv", pan=PAN)
    raw = zerodha(row, ("RELIANCE", REL, "2025-06-01", "buy", "2", "1100.00", "T9"))
    hdrs = {"Origin": "https://localhost"}
    key = "demat:Zerodha:ZERODHA-PRIMARY"
    with _api_client(cfg, conn) as client:
        before = client.post(
            "/api/imports/preview", files={"file": ("tb2.csv", raw, "text/csv")}, headers=hdrs
        )
        assert before.status_code == 200, before.text
        assert [a["account_key"] for a in before.json()["unconfirmed_accounts"]] == [key]
        after = client.post(
            "/api/imports/preview",
            files={"file": ("tb2.csv", raw, "text/csv")},
            data={"pan_confirmations": json.dumps({key: OTHER_PAN})},
            headers=hdrs,
        )
        assert after.status_code == 200, after.text
        assert [d["status"] for d in after.json()["diff_events"]] == ["new", "new"]
        done = client.post(
            "/api/imports/commit",
            json={
                "preview_token": after.json()["preview_token"],
                "pan_confirmations": {key: OTHER_PAN},
                "conflict_resolutions": {},
            },
            headers=hdrs,
        )
        assert done.status_code == 200, done.text
    assert units(conn, REL, pan=PAN) == Decimal("10")
    assert units(conn, REL, pan=OTHER_PAN) == Decimal("12")


def _effective_depository_units(conn) -> tuple[Decimal, dict[int, Decimal]]:
    ledger = load_ledger(conn)
    remainders = {
        ev.id: abs(ev.quantity)
        for ev in ledger.events
        if is_depository_row(ev)
    }
    signed = sum(
        (ev.quantity for ev in ledger.events if is_depository_row(ev)),
        Decimal("0"),
    )
    return signed, remainders


def _preview_depository_change(
    conn, prev: ImportPreview, answer: str | None
) -> Decimal:
    """Predicted holdings change for the preview's per-group answers."""
    total = Decimal("0")
    for g in getattr(prev, "depository_groups", []):
        if g.needs_answer and answer == "skip":
            total += g.skip_units
        else:
            total += g.add_units
    return total

def _ledger_rows(conn):
    return [tuple(row) for row in conn.execute("SELECT * FROM ledger_events ORDER BY id")]


def _portfolio_facts(conn):
    ledger = load_ledger(conn)
    replay = replay_lots(ledger)
    holdings = {
        row.isin: (row.units, row.cost_basis, row.cost_unknown_units)
        for row in compute_holdings(ledger, replay, pan=PAN)
    }
    reconciliation = {
        row.isin: (row.status, row.computed_units, row.reported_units, row.breakdown)
        for row in compute_reconcile(ledger, pan=PAN)
    }
    gains = realized_gains(ledger, "2026-27", PAN, replay=replay)
    tax = (
        sorted(
            (r.isin, r.sell_date, r.acq_date, r.account_label, r.units, r.actual_cost,
             r.sale_consideration, r.gain, r.term)
            for r in gains.rows
        ),
        sorted(
            (r.isin, r.sell_date, r.account_label, r.units, str(r.actual_cost),
             str(r.sale_consideration), r.reasons)
            for r in gains.incomplete_rows
        ),
        gains.stcg_111a_gain,
        gains.ltcg_112a_gain,
        gains.excluded_sales_count,
    )
    return holdings, reconciliation, tax


@pytest.mark.parametrize("seed", range(300))
def test_randomized_source_order_and_undo_preserve_portfolio(env, seed: int) -> None:
    cfg, template = env
    rng = random.Random(seed)
    west, east = [], []
    sales, primary, overlap, snapshot, unwanted = [], [], [], [], []
    expected_units = {}
    securities = [("RELIANCE", REL), ("INFY", INFY), ("SAMPLE", "INE123A01016")]
    for i, (symbol, isin) in enumerate(securities[:rng.randint(1, 3)]):
        a, b, received = rng.randint(2, 9), rng.randint(1, 7), rng.randint(1, 5)
        bonus, sent, sold = rng.randint(1, 5), rng.randint(1, received), rng.randint(1, a + b)
        unpriced = rng.randint(1, a + b + received + bonus - sent - sold)
        west.append((symbol, isin, "2026-11-02", "buy", str(a), str(rng.randint(75, 110)), f"A{i}"))
        east.append((symbol, isin, "2026-11-02", "buy", str(b), str(rng.randint(75, 110)), f"B{i}"))
        sales.append((symbol, isin, "2026-11-17", "sell", str(sold), str(rng.randint(125, 200)), f"S{i}"))
        credit = ("04-11-2026", isin, "CR", str(a + b), "Market Purchase")
        primary += [
            credit,
            ("07-11-2026", isin, "CR", str(received), "Off-Market Transfer"),
            ("08-11-2026", isin, "CR", str(bonus), "Bonus Issue"),
        ]
        overlap += [
            credit,
            ("14-11-2026", isin, "DR", str(sent), "Off-Market Transfer"),
            ("19-11-2026", isin, "DR", str(sold), rng.choice(["Market Sale", "Pay-in", "Early Pay-In"])),
            ("23-11-2026", isin, "DR", str(unpriced), "Market Sale"),
        ]
        unwanted.append(("24-11-2026", isin, "CR", str(rng.randint(1, 7)), "Off-Market Transfer"))
        true_position = a + b + received + bonus - sent - sold - unpriced
        expected_units[isin] = Decimal(true_position)
        snapshot.append((isin, symbol, str(true_position)))

    files = {
        "a": zerodha(*west),
        "b": zerodha(*east),
        "sell": zerodha(*sales),
        "cdsl": cdsl(primary, snapshot, settle_id=""),
        "overlap": cdsl(overlap, settle_id=""),
    }
    change = rng.choice(("edit", "delete"))
    trade_id = f"A{rng.randrange(len(west))}"
    undo_keys = ["b", "sell"]

    def run():
        with closing(connect_rw(Path(":memory:"), check_version=False)) as conn:
            template.backup(conn)
            case_env = (cfg, conn)
            history = []

            def check_append_only():
                nonlocal history
                current = _ledger_rows(conn)
                assert current[:len(history)] == history
                history = current

            def _units_by_isin():
                ledger_now = load_ledger(conn)
                rep_now = replay_lots(ledger_now)
                return {
                    h.isin: h.units
                    for h in compute_holdings(ledger_now, rep_now, pan=PAN)
                }

            def import_file(key, raw, answers="add"):
                before = _ledger_rows(conn)
                prev = preview_import(conn, raw, f"{key}.csv")
                assert prev == preview_import(conn, raw, f"{key}.csv")
                assert _ledger_rows(conn) == before
                units_before = _units_by_isin()
                predicted: dict[str, Decimal] = {}
                for g in getattr(prev, "depository_groups", []):
                    if g.isin is None:
                        continue
                    chosen = g.skip_units if (g.needs_answer and answers == "skip") else g.add_units
                    predicted[g.isin] = predicted.get(g.isin, Decimal("0")) + chosen
                _, import_id = do_import(case_env, raw, f"{key}.csv", answers=answers)
                units_after = _units_by_isin()
                for isin, delta in predicted.items():
                    actual = units_after.get(isin, Decimal("0")) - units_before.get(isin, Decimal("0"))
                    assert actual == delta, (key, isin, actual, delta)
                check_append_only()
                return import_id

            order = list(files)
            rng.shuffle(order)
            imports = {key: import_file(key, files[key]) for key in order}
            import_file("skip", cdsl(unwanted), answers="skip")
            initial = _portfolio_facts(conn)
            holdings, reconciliation, _ = initial
            assert {isin: holdings[isin][0] if isin in holdings else 0 for isin in expected_units} == expected_units
            assert {isin: row[:3] for isin, row in reconciliation.items()} == {
                isin: ("match", qty, qty) for isin, qty in expected_units.items()
            }

            target = next(e for e in load_ledger(conn).events if e.detail.get("trade_id") == trade_id)
            actions = rng.sample([change, *undo_keys], len(undo_keys) + 1)
            for action in actions:
                if action == "edit":
                    edit_event(conn, target.id, amount=str(target.amount + 13))
                elif action == "delete":
                    delete_events(conn, [target.id])
                else:
                    reverse_import(conn, imports[action])
                check_append_only()
            undone = _portfolio_facts(conn)
            for key in rng.sample(undo_keys, len(undo_keys)):
                import_file(key, files[key])
            restored = _portfolio_facts(conn)
            for facts in (undone, restored):
                assert {isin: row[:3] for isin, row in facts[1].items()} == {
                    isin: ("match", qty, qty) for isin, qty in expected_units.items()
                }
            return initial, undone, restored

    assert run() == run()


@pytest.mark.parametrize(
    "seed", sorted(set(range(100)) | {72, 220, 241, 768, 902})
)
def test_randomized_displacing_cdsl_preview_matches_commit(env, seed: int) -> None:
    cfg, conn = env
    rng = random.Random(seed)
    qty = rng.randint(2, 20)
    first_fill = rng.randint(1, qty - 1)
    second_fill = qty - first_fill
    do_import(
        env,
        zerodha(
            ("RELIANCE", REL, "2025-05-01", "buy", str(first_fill), "1000.00", f"F1-{seed}"),
            ("RELIANCE", REL, "2025-05-01", "buy", str(second_fill), "1010.00", f"F2-{seed}"),
        ),
        "tb.csv",
        pan=PAN,
    )
    stored_qty = rng.randint(1, qty)
    c1 = cdsl(
        [("03-05-2025", REL, "CR", str(stored_qty), "Market Purchase")],
        [(REL, "RELIANCE", str(stored_qty))],
        pan=PAN,
        settle_id=f"C1-{seed}",
    )
    do_import(env, c1, "c1.csv")
    first_steal = rng.randint(max(1, qty - stored_qty + 1), qty)
    rows = [
        ("02-05-2025", REL, "CR", str(first_steal), "Market Purchase"),
    ]
    settle_ids = [f"C2A-{seed}"]
    if rng.random() < 0.5:
        rows.append(("01-05-2025", REL, "CR", str(rng.randint(1, qty)), "Market Purchase"))
        settle_ids.append(f"C2B-{seed}")
    c2 = cdsl(rows, pan=PAN, settle_ids=settle_ids)
    prev = preview_import(conn, c2, "c2.csv")
    before_h = holding(conn, REL)
    units_before = before_h.units if before_h else Decimal("0")
    labelled = _preview_depository_change(conn, prev, "add")
    assert any(g.needs_answer for g in prev.depository_groups)
    assert any(d.status == "question" for d in prev.diff_events)
    for d in prev.diff_events:
        if d.status == "question":
            assert "No units are added" not in d.reason
    commit_import(
        conn,
        cfg,
        prev,
        c2,
        pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        conflict_resolutions={
            d.row_index: "add" for d in prev.diff_events if d.status == "question"
        },
    )
    after_h = holding(conn, REL)
    units_after = after_h.units if after_h else Decimal("0")
    assert labelled == units_after - units_before


def test_shared_tradebook_undo_keeps_cdsl_settlement_and_same_day_match(env, tmp_path: Path) -> None:
    _, conn = env
    shared = ("RELIANCE", REL, "2026-11-23", "buy", "10", "1000.00", "T1")
    sell = ("RELIANCE", REL, "2026-11-23", "sell", "3", "1100.00", "T2")
    older = do_import(env, zerodha(shared), "older.csv")[1]
    newer = zerodha(shared, sell)
    preview, _ = do_import(env, newer, "newer.csv")
    assert preview.duplicate_count == 1
    credit = cdsl([("24-11-2026", REL, "CR", "7.000", "Market Purchase")], [(REL, "RELIANCE", "7.000")])
    do_import(env, credit, "credit.csv")

    cfg = Config.load(data_dir=tmp_path / "oracle-data", config_dir=tmp_path / "oracle-config")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    oracle = connect_rw(cfg.db_path)
    do_import((cfg, oracle), newer, "newer.csv")
    do_import((cfg, oracle), credit, "credit.csv")

    reverse_import(conn, older)
    for pan in (None, PAN):
        actual = holding(conn, REL, pan)
        expected = holding(oracle, REL, pan)
        assert actual.units == expected.units == Decimal("7")
        assert actual.cost_basis == expected.cost_basis == Decimal("7000.00")
        assert [(r.reported_units, r.computed_units, r.status) for r in reconcile(conn, pan)] == [
            (r.reported_units, r.computed_units, r.status) for r in reconcile(oracle, pan)
        ]
    assert_no_settlement_detail(conn)
    oracle.close()
