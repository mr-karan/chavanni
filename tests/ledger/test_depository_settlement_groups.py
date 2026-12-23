"""Issue #14 round-6: per-(PAN, instrument) add/skip groups and read-time preview.

All figures are made-up sample data.
"""

from __future__ import annotations

import random
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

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
from chavanni.core.ledger.models import Ledger
from chavanni.core.ledger.settlement import classify_narration
from chavanni.core.tax.gains import realized_gains

PAN = "ABCDE1234F"
OTHER_PAN = "ZZZZZ9999Z"
REL = "INE002A01018"
INFY = "INE009A01021"
ACME = "INE001A01001"
BETA = "INE002A01002"
SGB = "IN0020210228"
MF = "INF879O01027"
BO = "1208160012345678"

ZERODHA_HEADER = (
    "symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,"
    "order_id,order_execution_time\n"
)


def zerodha(*rows: tuple[str, str, str, str, str, str, str], segment: str = "EQ") -> bytes:
    lines = [ZERODHA_HEADER]
    for sym, isin, day, side, qty, price, tid in rows:
        lines.append(
            f"{sym},{isin},{day},NSE,{segment},EQ,{side},false,{qty},{price},{tid},9{tid},{day}T10:00:00\n"
        )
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


def cdsl_multi_bo(
    blocks: list[tuple[str, str, list[tuple[str, str, str, str, str, str]]]],
) -> bytes:
    """blocks: [(bo, pan, [(dd-mm-yyyy, isin, CR|DR, qty, narration, settle_id)])]."""
    out: list[str] = []
    for bo, pan, txns in blocks:
        out.append(f'"BO ID","{bo}"\n"PAN","{pan}"\n"Period","01-05-2025 to 31-05-2025"\n\n')
        out.append(
            '"Txn Date","Settlement ID","ISIN","Security Description","Debit/Credit","Quantity",'
            '"Current Balance","Counter Party BO ID","Description"\n'
        )
        for day, isin, drcr, qty, narration, sid in txns:
            out.append(
                f'"{day}","{sid}","{isin}","SECURITY {isin}","{drcr}","{qty}","0","1208160000000000","{narration}"\n'
            )
        out.append("\n")
    return "".join(out).encode()


@pytest.fixture
def env(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    yield cfg, conn
    conn.close()


def groups(prev: ImportPreview, isin: str, pan: str = PAN):
    found = [
        g
        for g in getattr(prev, "depository_groups", [])
        if g.isin == isin and (g.pan is None or g.pan == pan)
    ]
    assert len(found) == 1, (
        isin,
        pan,
        [(g.isin, g.pan, g.add_units, g.skip_units, g.question_kind) for g in getattr(prev, "depository_groups", [])],
    )
    return found[0]


def preview(conn, raw: bytes, name: str, **kwargs) -> ImportPreview:
    return preview_import(conn, raw, name, **kwargs)


def commit(
    env,
    prev: ImportPreview,
    raw: bytes,
    answers: dict[str, str] | None = None,
    *,
    pan: str | None = None,
    conflict_resolutions: dict[int, str] | None = None,
):
    cfg, conn = env
    confs = {u.account_key: (pan or u.detected_pan or u.existing_pan or PAN) for u in prev.unconfirmed_accounts}
    if pan:
        confs = {u.account_key: pan for u in prev.unconfirmed_accounts}
    return commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations=confs,
        conflict_resolutions=conflict_resolutions or {},
        depository_answers=answers or {},
    )


def do_import(
    env,
    raw: bytes,
    name: str,
    *,
    answers: dict[str, str] | str | None = None,
    pan: str | None = None,
) -> tuple[ImportPreview, int]:
    cfg, conn = env
    prev = preview(conn, raw, name)
    if isinstance(answers, str):
        ans = {
            g.group_key: answers
            for g in getattr(prev, "depository_groups", [])
            if g.question_kind is not None
        }
        if not ans:
            ans = {d.row_index: answers for d in prev.diff_events if d.status == "question"}
    elif answers:
        ans = dict(answers)
    else:
        ans = {}
    res = commit(env, prev, raw, ans, pan=pan)
    return prev, res.import_file_id


def holding(conn, isin: str, pan: str | None = None):
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    rows = [h for h in compute_holdings(ledger, rep, pan=pan) if h.isin == isin]
    return rows[0] if rows else None


def units(conn, isin: str, pan: str | None = None) -> Decimal:
    h = holding(conn, isin, pan=pan)
    return h.units if h else Decimal("0")


def realized(conn, fy: str = "2026-27", pan: str = PAN):
    return realized_gains(load_ledger(conn), fy, pan)


def reconcile(conn, pan: str | None = PAN):
    return compute_reconcile(load_ledger(conn), pan=pan)


def _run_cli_import(monkeypatch, cfg, raw: bytes, name: str, *extra: str) -> None:
    path = Path(cfg.config_dir).parent / name
    path.write_bytes(raw)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    cli_main(["import", str(path), "--pan", PAN, *extra])


# --------------------------------------------------------------------------------------
# Round-5 blocking repros
# --------------------------------------------------------------------------------------


def test_cross_instrument_displacement_is_per_group(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(
            ("RELIANCE", REL, "2025-05-10", "buy", "10", "1000.00", "R1"),
            ("INFY", INFY, "2025-05-10", "buy", "10", "1500.00", "I1"),
        ),
        "tb.csv",
    )
    do_import(
        env,
        cdsl(
            [("14-05-2025", REL, "CR", "10", "Market Purchase")],
            settle_id="C1",
        ),
        "c1.csv",
    )
    raw2 = cdsl(
        [
            ("11-05-2025", REL, "CR", "10", "Market Purchase"),
            ("12-05-2025", INFY, "CR", "10", "Market Purchase"),
        ],
        settle_ids=["C2-REL", "C2-INFY"],
    )
    prev = preview(conn, raw2, "c2.csv")
    rel = groups(prev, REL)
    inf = groups(prev, INFY)
    assert rel.question_kind is not None
    assert rel.add_units == Decimal("10") and rel.skip_units == Decimal("0")
    assert "adds 10 units" in rel.reason and "RELIANCE" in rel.reason
    assert "add them (cost unknown) or skip them" in rel.reason
    assert inf.question_kind is None
    assert inf.add_units == Decimal("0") and inf.skip_units == Decimal("0")
    assert prev.question_count == 1

    before_rel, before_inf = units(conn, REL), units(conn, INFY)
    commit(env, prev, raw2, {rel.group_key: "skip"})
    assert units(conn, REL) - before_rel == rel.skip_units == Decimal("0")
    assert units(conn, INFY) - before_inf == inf.skip_units == Decimal("0")
    assert units(conn, REL) == 10 and holding(conn, REL).cost_known is True
    assert units(conn, INFY) == 10
    stored = conn.execute(
        "SELECT count(*) FROM ledger_events WHERE json_extract(detail, '$.cdsl_depository_txn') = 1"
    ).fetchone()[0]
    assert stored == 2  # c1 (REL) and INFY from c2; REL from c2 skipped


@pytest.mark.parametrize("answer", ["add", "skip"])
def test_cross_pan_displacement_is_per_group(env, answer: str) -> None:
    cfg, conn = env
    bo_a = "1208160011111111"
    bo_b = "1208160022222222"
    do_import(
        env,
        zerodha(("RELIANCE", REL, "2025-05-10", "buy", "10", "1000.00", "A1")),
        "tradebook-AA1234.csv",
        pan=PAN,
    )
    do_import(
        env,
        zerodha(("RELIANCE", REL, "2025-05-10", "buy", "10", "1100.00", "B1")),
        "tradebook-BB5678.csv",
        pan=OTHER_PAN,
    )
    do_import(
        env,
        cdsl(
            [("14-05-2025", REL, "CR", "10", "Market Purchase")],
            bo=bo_a,
            pan=PAN,
            settle_id="S-A1",
        ),
        "c1.csv",
    )
    raw2 = cdsl_multi_bo(
        [
            (bo_a, PAN, [("11-05-2025", REL, "CR", "10", "Market Purchase", "S-A2")]),
            (bo_b, OTHER_PAN, [("12-05-2025", REL, "CR", "10", "Market Purchase", "S-B1")]),
        ]
    )
    prev = preview(conn, raw2, "c2.csv")
    ga = groups(prev, REL, PAN)
    gb = groups(prev, REL, OTHER_PAN)
    assert ga.question_kind is not None and ga.add_units == Decimal("10") and ga.skip_units == Decimal("0")
    assert gb.question_kind is None and gb.add_units == Decimal("0") and gb.skip_units == Decimal("0")
    assert "CDSL · 1208160011111111" not in gb.reason
    assert prev.question_count == 1
    before_a, before_b = units(conn, REL, PAN), units(conn, REL, OTHER_PAN)
    commit(env, prev, raw2, {ga.group_key: answer})
    if answer == "skip":
        assert units(conn, REL, PAN) == before_a == Decimal("10")
        assert holding(conn, REL, PAN).cost_known is True
    else:
        assert units(conn, REL, PAN) == before_a + 10 == Decimal("20")
        assert holding(conn, REL, PAN).cost_unknown_units == Decimal("10")
    assert units(conn, REL, OTHER_PAN) == before_b == Decimal("10")
    assert holding(conn, REL, OTHER_PAN).cost_known is True


@pytest.mark.parametrize("answers", [{"ACME": "add", "SGB": "add"}, {"ACME": "skip", "SGB": "skip"}])
def test_seed189_two_row_per_group_preview_and_commit(env, answers: dict[str, str]) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(
            ("ACME", ACME, "2025-05-03", "buy", "9", "100.00", "A1"),
            ("ACME", ACME, "2025-05-06", "buy", "4", "110.00", "A2"),
            ("SGB", SGB, "2025-05-03", "buy", "4", "5000.00", "G1"),
            ("SGB", SGB, "2025-05-06", "buy", "10", "5100.00", "G2"),
        ),
        "tb.csv",
    )
    c1 = cdsl(
        [
            ("06-05-2025", ACME, "CR", "9", "Market Purchase"),
            ("10-05-2025", ACME, "CR", "4", "Market Purchase"),
            ("08-05-2025", SGB, "CR", "10", "Market Purchase"),
        ],
        settle_ids=["A9", "A4", "G10"],
    )
    prev1 = preview(conn, c1, "c1.csv")
    q1 = {
        g.group_key: "add"
        for g in prev1.depository_groups
        if g.question_kind is not None
    }
    commit(env, prev1, c1, q1)
    # Every credit delivers a trade: 9 + 4 shares and 10 of the 14 bonds. Nothing to ask.
    assert q1 == {}
    assert units(conn, ACME) == Decimal("13") and units(conn, SGB) == Decimal("14")

    c2 = cdsl(
        [
            ("05-05-2025", ACME, "CR", "7", "Market Purchase"),
            ("07-05-2025", SGB, "CR", "8", "Market Purchase"),
        ],
        bo="1208160000000002",
        settle_ids=["A7", "G8"],
    )
    prev2 = preview(conn, c2, "c2.csv")
    ga = groups(prev2, ACME)
    gs = groups(prev2, SGB)
    assert ga.question_kind is not None and ga.add_units == Decimal("7") and ga.skip_units == Decimal("0")
    assert gs.question_kind is not None and gs.add_units == Decimal("4") and gs.skip_units == Decimal("0")
    assert prev2.question_count == 2
    ans = {
        ga.group_key: answers["ACME"],
        gs.group_key: answers["SGB"],
    }
    before = {ACME: units(conn, ACME), SGB: units(conn, SGB)}
    commit(env, prev2, c2, ans)
    expected = {
        "add": {ACME: Decimal("7"), SGB: Decimal("4")},
        "skip": {ACME: Decimal("0"), SGB: Decimal("0")},
    }
    assert units(conn, ACME) - before[ACME] == expected[answers["ACME"]][ACME]
    assert units(conn, SGB) - before[SGB] == expected[answers["SGB"]][SGB]
    assert units(conn, ACME) == before[ACME] + expected[answers["ACME"]][ACME]
    assert units(conn, SGB) == before[SGB] + expected[answers["SGB"]][SGB]


def test_seed132_same_day_cdsl_rows_settle_without_conflict(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(("ACME", ACME, "2025-05-05", "buy", "10", "100.00", "T1")),
        "tb.csv",
    )
    do_import(
        env,
        cdsl([("06-05-2025", ACME, "CR", "4", "Market Purchase")], settle_id="S1"),
        "c1.csv",
    )
    raw = cdsl(
        [
            ("06-05-2025", ACME, "CR", "6", "Market Purchase"),
            ("07-05-2025", ACME, "CR", "6", "Market Purchase"),
        ],
        settle_ids=["S2", "S3"],
    )
    prev = preview(conn, raw, "c2.csv")
    assert all(d.status != "conflict" for d in prev.diff_events)
    g = groups(prev, ACME)
    assert g.question_kind is not None
    assert g.add_units == Decimal("6") and g.skip_units == Decimal("0")
    assert prev.question_count == 1
    before = units(conn, ACME)
    commit(env, prev, raw, {g.group_key: "skip"})
    assert units(conn, ACME) == before == Decimal("10")

    # Fresh DB to check the add answer too.
    cfg2 = Config.load(
        data_dir=Path(cfg.data_dir).parent / "data132b",
        config_dir=Path(cfg.config_dir).parent / "cfg132b",
    )
    cfg2.ensure_dirs()
    migrate(cfg2.db_path)
    c2 = connect_rw(cfg2.db_path)
    try:
        e2 = (cfg2, c2)
        do_import(e2, zerodha(("ACME", ACME, "2025-05-05", "buy", "10", "100.00", "T1")), "tb.csv")
        do_import(e2, cdsl([("06-05-2025", ACME, "CR", "4", "Market Purchase")], settle_id="S1"), "c1.csv")
        prev2 = preview(c2, raw, "c2.csv")
        g2 = groups(prev2, ACME)
        commit(e2, prev2, raw, {g2.group_key: "add"})
        assert units(c2, ACME) == Decimal("16")
    finally:
        c2.close()


def test_same_day_cdsl_partial_and_offmarket_do_not_conflict(env) -> None:
    cfg, conn = env
    do_import(env, zerodha(("ACME", ACME, "2025-05-05", "buy", "10", "100.00", "T1")), "tb.csv")
    do_import(env, cdsl([("06-05-2025", ACME, "CR", "4", "Market Purchase")], settle_id="S1"), "c1.csv")
    raw_partial = cdsl([("06-05-2025", ACME, "CR", "6", "Market Purchase")], settle_id="S2")
    prev = preview(conn, raw_partial, "c2.csv")
    assert prev.diff_events[0].status == "settles"
    assert prev.diff_events[0].settled_quantity == Decimal("6")
    g = groups(prev, ACME)
    assert g.question_kind is None and g.add_units == 0 and g.skip_units == 0
    commit(env, prev, raw_partial, {})
    assert units(conn, ACME) == Decimal("10")

    # Off-market same-day credit after a market purchase from another statement.
    raw_off = cdsl([("06-05-2025", ACME, "CR", "5", "Off-Market Transfer")], settle_id="S3")
    prev2 = preview(conn, raw_off, "c3.csv")
    assert prev2.diff_events[0].status == "question"
    g2 = groups(prev2, ACME)
    assert g2.question_kind == "credit" and g2.add_units == Decimal("5") and g2.skip_units == 0
    commit(env, prev2, raw_off, {g2.group_key: "skip"})
    assert units(conn, ACME) == Decimal("10")


def test_chain_displacement_1c_per_group(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(
            ("ACME", ACME, "2025-05-01", "buy", "10", "100.00", "T1"),
            ("ACME", ACME, "2025-05-04", "buy", "10", "110.00", "T2"),
            ("ACME", ACME, "2025-05-10", "buy", "10", "120.00", "T3"),
        ),
        "tb.csv",
    )
    c1 = cdsl(
        [
            ("05-05-2025", ACME, "CR", "10", "Market Purchase"),
            ("06-05-2025", ACME, "CR", "10", "Market Purchase"),
        ],
        settle_ids=["S1", "S2"],
    )
    prev1 = preview(conn, c1, "c1.csv")
    commit(env, prev1, c1, {})
    assert units(conn, ACME) == Decimal("30")
    raw2 = cdsl(
        [
            ("04-05-2025", ACME, "CR", "10", "Market Purchase"),
            ("10-05-2025", ACME, "CR", "10", "Market Purchase"),
        ],
        settle_ids=["S3", "S4"],
    )
    prev2 = preview(conn, raw2, "c2.csv")
    g = groups(prev2, ACME)
    assert g.question_kind is not None
    assert g.add_units == Decimal("10") and g.skip_units == Decimal("0")
    assert set(g.row_indices) == {0, 1}
    assert prev2.diff_events[0].status == "question"
    assert prev2.diff_events[1].status == "settles"
    before = units(conn, ACME)
    commit(env, prev2, raw2, {g.group_key: "skip"})
    assert units(conn, ACME) == before == Decimal("30")
    assert prev2.question_count == 1


def test_multi_instrument_same_date_displacement_1b(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(
            ("ACME", ACME, "2025-05-05", "buy", "10", "100.00", "A1"),
            ("BETA", BETA, "2025-05-05", "buy", "10", "200.00", "B1"),
        ),
        "tb.csv",
    )
    do_import(env, cdsl([("07-05-2025", ACME, "CR", "10", "Market Purchase")], settle_id="C1"), "c1.csv")
    raw2 = cdsl(
        [
            ("05-05-2025", ACME, "CR", "10", "Market Purchase"),
            ("05-05-2025", BETA, "CR", "10", "Market Purchase"),
        ],
        settle_ids=["C2-A", "C2-B"],
    )
    prev = preview(conn, raw2, "c2.csv")
    ga = groups(prev, ACME)
    gb = groups(prev, BETA)
    assert ga.question_kind is not None and ga.add_units == Decimal("10") and ga.skip_units == 0
    assert "ACME" in ga.reason
    assert gb.question_kind is None and gb.add_units == 0 and gb.skip_units == 0
    assert "ACME" not in gb.reason and "RELIANCE" not in gb.reason
    before_a, before_b = units(conn, ACME), units(conn, BETA)
    commit(env, prev, raw2, {ga.group_key: "add"})
    assert units(conn, ACME) - before_a == Decimal("10")
    assert units(conn, BETA) - before_b == Decimal("0")


# --------------------------------------------------------------------------------------
# Round-5 blocking #2 (order flip), non-blocking regex, MF and SGB pooling
# --------------------------------------------------------------------------------------


def _order_flip_cdsl(rows: list[tuple[str, str, str, str, str]]) -> bytes:
    return cdsl(rows, settle_ids=[f"S{i}" for i in range(len(rows))])


@pytest.mark.parametrize("row_order", ["market_first", "offmarket_first"])
def test_same_day_debits_and_broker_sell_order_independent(env, row_order: str) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(
            ("RELIANCE", REL, "2024-01-01", "buy", "5", "1000.00", "B1"),
            ("RELIANCE", REL, "2025-06-01", "buy", "5", "1200.00", "B2"),
            ("RELIANCE", REL, "2025-06-15", "buy", "5", "1400.00", "B3"),
            ("RELIANCE", REL, "2025-07-01", "sell", "5", "1500.00", "S1"),
        ),
        "tb.csv",
    )
    rows = [
        ("01-07-2025", REL, "DR", "10", "Market Sale"),
        ("01-07-2025", REL, "DR", "5", "Off-Market Transfer"),
    ]
    if row_order == "offmarket_first":
        rows.reverse()
    raw = _order_flip_cdsl(rows)
    prev = preview(conn, raw, "cdsl.csv")
    g = groups(prev, REL)
    assert g.question_kind is not None
    commit(env, prev, raw, {g.group_key: "add"})
    assert units(conn, REL) == Decimal("0")
    rep = realized(conn, fy="2025-26")
    assert rep.stcg_111a_gain == Decimal("500.00")
    assert rep.estimated_stcg_111a_tax == Decimal("100.00")
    assert rep.ltcg_112a_gain == Decimal("0")
    assert len(rep.incomplete_rows) == 1
    assert rep.incomplete_rows[0].units == Decimal("5")
    assert rep.incomplete_rows[0].actual_cost == Decimal("6000.00")


@pytest.mark.parametrize(
    "narration",
    [
        "Corporate-Action Bonus_Issue",
        "Corporate_Action",
        "Bonus-Issue",
        "Off_Market Transfer",
    ],
)
def test_off_market_regex_treats_hyphen_underscore_and_space_alike(env, narration: str) -> None:
    assert classify_narration({"narration": narration}) == "off_market"
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2025-05-10", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl([("12-05-2025", REL, "CR", "10", narration)], settle_id="S1")
    prev = preview(conn, raw, "c.csv")
    g = groups(prev, REL)
    assert g.question_kind is not None and g.add_units == Decimal("10")
    assert prev.question_count == 1


def test_mutual_fund_demat_sale_pools_and_reports_incomplete(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(
            ("PPFAS FLEXI CAP", MF, "2025-05-05", "buy", "10", "100.00", "M1"),
            segment="MF",
        ),
        "tb_mf.csv",
    )
    raw = cdsl([("15-05-2025", MF, "DR", "10", "Market Sale")], settle_id="MFS1")
    prev = preview(conn, raw, "cdsl_mf.csv")
    g = groups(prev, MF)
    assert g.question_kind == "market_sale"
    assert g.add_units == Decimal("-10") and g.skip_units == Decimal("0")
    commit(env, prev, raw, {g.group_key: "add"})
    assert units(conn, MF) == Decimal("0")
    assert replay_lots(load_ledger(conn)).unmatched_disposals == []
    rep = realized(conn, fy="2025-26")
    assert rep.excluded_sales_count == 1
    assert not rep.totals_complete
    assert len(rep.incomplete_rows) == 1
    assert rep.incomplete_rows[0].status == "needs_sale_price"
    assert rep.incomplete_rows[0].units == Decimal("10")
    assert rep.incomplete_rows[0].sale_consideration is None


def test_mutual_fund_demat_credit_sold_through_broker_pools(env) -> None:
    cfg, conn = env
    raw_cdsl = cdsl([("05-05-2025", MF, "CR", "10", "Market Purchase")], settle_id="MFC1")
    prev = preview(conn, raw_cdsl, "cdsl_mf.csv")
    assert prev.diff_events[0].status == "new"
    commit(env, prev, raw_cdsl, {})
    assert units(conn, MF) == Decimal("10")
    do_import(
        env,
        zerodha(
            ("PPFAS FLEXI CAP", MF, "2025-06-05", "sell", "10", "120.00", "M2"),
            segment="MF",
        ),
        "tb_mf_sell.csv",
    )
    assert units(conn, MF) == Decimal("0")
    rep = realized(conn, fy="2025-26")
    assert rep.excluded_sales_count == 1
    assert rep.incomplete_rows[0].status == "needs_cost_and_purchase_date"
    assert rep.incomplete_rows[0].units == Decimal("10")


def test_sgb_redemption_pools_across_same_pan_accounts(env) -> None:
    cfg, conn = env
    csv = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        f"D1,{PAN},sgb,{SGB},SGB,Sovereign Gold Bond,SGB_ISSUE,2020-01-01,10,5000,50000,0\n"
        f"R1,{PAN},sgb,{SGB},SGB,Sovereign Gold Bond,REDEMPTION,2026-01-01,10,6000,60000,0\n"
    ).encode()
    do_import(env, csv, "sgb.csv", pan=PAN)
    assert units(conn, SGB) == Decimal("0")
    rep = replay_lots(load_ledger(conn))
    assert rep.unmatched_disposals == []


def test_sgb_redemption_does_not_pool_across_pans(env) -> None:
    cfg, conn = env
    csv = (
        "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        f"D1,{PAN},sgb,{SGB},SGB,Sovereign Gold Bond,SGB_ISSUE,2020-01-01,10,5000,50000,0\n"
        f"R1,{OTHER_PAN},sgb,{SGB},SGB,Sovereign Gold Bond,REDEMPTION,2026-01-01,10,6000,60000,0\n"
    ).encode()
    prev = preview(conn, csv, "sgb.csv")
    cfg_conf = {u.account_key: (u.detected_pan or PAN) for u in prev.unconfirmed_accounts}
    res = commit_import(conn, cfg, prev, csv, pan_confirmations=cfg_conf)
    assert res.inserted_events == 2
    assert units(conn, SGB, PAN) == Decimal("10")
    assert units(conn, SGB, OTHER_PAN) == Decimal("0")
    rep = replay_lots(load_ledger(conn))
    assert len(rep.unmatched_disposals) == 1
    assert rep.unmatched_disposals[0][3] == Decimal("10")


# --------------------------------------------------------------------------------------
# Commit recomputation and stale preview refusal
# --------------------------------------------------------------------------------------


def test_commit_refuses_when_preview_change_no_longer_matches(env) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2025-05-10", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw = cdsl([("11-05-2025", REL, "CR", "10", "Market Purchase")], settle_id="S1")
    prev = preview(conn, raw, "c.csv")
    g = groups(prev, REL)
    assert g.question_kind is None and g.add_units == 0 and g.skip_units == 0
    # Another file settles the same trade before the preview is committed.
    do_import(env, cdsl([("12-05-2025", REL, "CR", "10", "Market Purchase")], settle_id="S2"), "c2.csv")
    count_before = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
    with pytest.raises(IngestionError, match="preview"):
        commit(env, prev, raw, {})
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == count_before


def test_cli_unmatched_depository_applies_to_every_question_group(env, monkeypatch) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(
            ("ACME", ACME, "2025-05-03", "buy", "9", "100.00", "A1"),
            ("SGB", SGB, "2025-05-03", "buy", "4", "5000.00", "G1"),
        ),
        "tb.csv",
    )
    raw = cdsl(
        [
            ("05-05-2025", ACME, "CR", "3", "Off-Market Transfer"),
            ("05-05-2025", SGB, "CR", "2", "Off-Market Transfer"),
        ],
        settle_ids=["A3", "G2"],
    )
    _run_cli_import(monkeypatch, cfg, raw, "q.csv", "--unmatched-depository", "skip", "--commit")
    assert units(conn, ACME) == Decimal("9") and units(conn, SGB) == Decimal("4")
    assert (
        conn.execute(
            "SELECT count(*) FROM ledger_events WHERE json_extract(detail, '$.cdsl_depository_txn') = 1"
        ).fetchone()[0]
        == 0
    )


def test_commit_refuses_when_preview_group_disappeared_as_duplicate(env) -> None:
    cfg, conn = env
    do_import(env, zerodha(("RELIANCE", REL, "2025-05-10", "buy", "10", "1000.00", "T1")), "tb.csv")
    raw1 = cdsl([("12-05-2025", REL, "CR", "5", "Off-Market Transfer")], settle_id="S1")
    prev = preview(conn, raw1, "c1.csv")
    g = groups(prev, REL)
    assert g.needs_answer and g.add_units == Decimal("5")
    # Another statement stores the same source row with different narration (same dedup key).
    raw2 = cdsl([("12-05-2025", REL, "CR", "5", "Gift")], settle_id="S1")
    prev2 = preview(conn, raw2, "c2.csv")
    g2 = groups(prev2, REL)
    commit(env, prev2, raw2, {g2.group_key: "add"})
    count_before = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
    with pytest.raises(IngestionError, match="preview"):
        commit(env, prev, raw1, {g.group_key: "add"})
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == count_before


def test_mutual_fund_folio_never_pools_with_broker(env) -> None:
    cfg, conn = env
    do_import(
        env,
        zerodha(("PPFAS FLEXI CAP", MF, "2025-05-05", "buy", "10", "100.00", "M1"), segment="MF"),
        "tb_mf.csv",
    )
    inst_id = conn.execute("SELECT id FROM instruments WHERE isin = ?", (MF,)).fetchone()[0]
    cur = conn.execute(
        """
        INSERT INTO accounts (
            kind, institution, external_id, owner_pan, holding_pattern, status, created_at
        ) VALUES ('mf_folio', 'CAMS', '12345/67', ?, 'single', 'active', '2025-01-01T00:00:00+00:00')
        """,
        (__import__("chavanni.core.pans", fromlist=["pan_db_value"]).pan_db_value(conn, PAN),),
    )
    acc_id = int(cur.lastrowid)
    conn.execute(
        """
        INSERT INTO ledger_events (
            event_type, account_id, instrument_id, trade_date, settle_date,
            quantity, price, amount, fees, currency, source_kind,
            import_file_id, dedup_key, occurrence_index, detail, created_at
        ) VALUES ('SELL', ?, ?, '2025-06-05', '2025-06-05', '10', '120', '1200', '0',
                  'INR', 'manual_edit', NULL, 'r6-folio-sell', 0, '{}', '2025-06-05T00:00:00+00:00')
        """,
        (acc_id, inst_id),
    )
    conn.commit()
    assert units(conn, MF) == Decimal("10")
    rep = replay_lots(load_ledger(conn))
    assert any(m[3] == Decimal("10") for m in rep.unmatched_disposals)


# --------------------------------------------------------------------------------------
# Randomized property test
# --------------------------------------------------------------------------------------


def _portfolio_facts(conn, pans: list[str]) -> dict:
    ledger = load_ledger(conn)
    replay = replay_lots(ledger)
    out = {}
    for p in pans:
        holdings = {
            h.isin: (h.units, h.cost_basis, h.cost_unknown_units)
            for h in compute_holdings(ledger, replay, pan=p)
        }
        gains = realized_gains(ledger, "2025-26", p, replay=replay)
        out[p] = (
            holdings,
            compute_reconcile(ledger, pan=p),
            gains.stcg_111a_gain,
            gains.ltcg_112a_gain,
            gains.estimated_stcg_111a_tax,
            gains.estimated_ltcg_112a_tax,
            gains.excluded_sales_count,
        )
    return out


def _units_by_key(conn, pans: list[str]) -> dict[tuple[str, str], Decimal]:
    ledger = load_ledger(conn)
    replay = replay_lots(ledger)
    result: dict[tuple[str, str], Decimal] = {}
    for p in pans:
        for h in compute_holdings(ledger, replay, pan=p):
            result[(p, h.isin)] = h.units
    return result


def _isolated_clone(ledger: Ledger) -> tuple[Ledger, dict[int, int]]:
    """Clone with one instrument id per (account, instrument) so no PAN pooling happens."""
    groups: dict[tuple[int, int], int] = {}
    back: dict[int, int] = {}
    instruments = {}
    events = []
    next_id = 1
    for ev in ledger.events:
        key = (ev.account_id, ev.instrument_id)
        if key not in groups:
            groups[key] = next_id
            back[next_id] = ev.instrument_id
            instruments[next_id] = replace(ledger.instruments[ev.instrument_id], id=next_id)
            next_id += 1
        events.append(replace(ev, instrument_id=groups[key]))
    clone = Ledger(
        as_of=ledger.as_of,
        pans=ledger.pans,
        accounts=ledger.accounts,
        instruments=instruments,
        events=events,
        corporate_actions={},
        prices_by_inst={},
        scheme_classes=ledger.scheme_classes,
        nav_2018={},
        snapshots=[],
        mf_holdings={},
        import_latest_dates={},
        settlement_remainders={},
    )
    return clone, back


def _commit_on(
    conn,
    cfg,
    prev: ImportPreview,
    raw: bytes,
    answers: dict[str, str],
    pan: str | None,
    conflict_resolutions: dict[int, str] | None = None,
) -> int:
    confs = {
        u.account_key: (pan or u.detected_pan or u.existing_pan or PAN)
        for u in prev.unconfirmed_accounts
    }
    res = commit_import(
        conn,
        cfg,
        prev,
        raw,
        pan_confirmations=confs,
        depository_answers=answers,
        conflict_resolutions=conflict_resolutions or {},
    )
    return res.import_file_id


def _ledger_rows(conn):
    return [tuple(row) for row in conn.execute("SELECT * FROM ledger_events ORDER BY id")]


@pytest.mark.parametrize("seed", range(60))
def test_randomized_groups_preview_commit_undo_and_no_cdsl_parity(env, seed: int) -> None:
    cfg, template = env
    rng = random.Random(seed)
    pans = [PAN] if seed % 2 == 0 or rng.random() < 0.45 else [PAN, OTHER_PAN]
    account_count = rng.randint(len(pans), 3)
    # 1-3 accounts across the PANs, with a broker for each PAN and often a demat too.
    accounts: list[tuple[str, str, str]] = [
        ("broker", f"AB{seed:02d}{i:02d}", pan) for i, pan in enumerate(pans)
    ]
    while len(accounts) < account_count:
        pan = rng.choice(pans)
        idx = len(accounts)
        if rng.random() < 0.55:
            accounts.append(("broker", f"CD{seed:02d}{idx:02d}", pan))
        else:
            accounts.append(("demat", f"12081600{seed:04d}{idx:04d}", pan))
    if account_count >= 2 and not any(kind == "demat" for kind, _, _ in accounts) and rng.random() < 0.7:
        idx = len(accounts) - 1
        _, _, pan = accounts[idx]
        accounts[idx] = ("demat", f"12081600{seed:04d}{idx:04d}", pan)

    all_instruments = [
        (REL, "RELIANCE", "equity"),
        (INFY, "INFY", "equity"),
        (SGB, "SGB", "sgb"),
        (BETA, "BETA", "equity"),
        (MF, "PPFAS FLEXI CAP", "mutual_fund"),
    ]
    chosen_instruments = rng.sample(all_instruments, rng.randint(2, len(all_instruments)))

    files: dict[str, bytes] = {}
    file_meta: dict[str, dict] = {}
    for _acc_i, (kind, ext, pan) in enumerate(accounts):
        if kind == "broker":
            rows = []
            for i, (isin, name, _ikind) in enumerate(chosen_instruments):
                if rng.random() < 0.15:
                    continue
                qty_buy = rng.randint(5, 25)
                buy_day = date(2025, 5, 1 + rng.randint(0, 6))
                rows.append((name, isin, buy_day.isoformat(), "buy", str(qty_buy), "100.00", f"{ext}-B{i}"))
                if rng.random() < 0.6:
                    sell_qty = rng.randint(1, qty_buy)
                    rows.append(
                        (name, isin, "2025-05-20", "sell", str(sell_qty), "120.00", f"{ext}-S{i}")
                    )
            if not rows:
                continue
            lines = [ZERODHA_HEADER]
            for name, isin, day, side, qty, price, tid in rows:
                segment = "MF" if isin == MF else "EQ"
                lines.append(
                    f"{name},{isin},{day},NSE,{segment},EQ,{side},false,{qty},{price},{tid},9{tid},{day}T10:00:00\n"
                )
            key = f"tradebook-{ext}.csv"
            files[key] = "".join(lines).encode()
            file_meta[key] = {"kind": "broker", "pan": pan, "account": ext}

    if seed % 7 != 0:
        demat_accounts = [a for a in accounts if a[0] == "demat"]
        # Also let some files target a new CDSL BO when there is room for another account? Keep
        # the account count bounded by using the generated demat accounts (and a CDSL-only first
        # import when CDSL is imported before brokers, which still exercises new instruments).
        if not demat_accounts and rng.random() < 0.5:
            demat_accounts = [("demat", f"12081600{seed:04d}9999", rng.choice(pans))]
        for d_i, (_, bo, pan) in enumerate(demat_accounts):
            for f_i in range(rng.randint(1, 2)):
                txns = []
                for i, (isin, _name, _ikind) in enumerate(chosen_instruments):
                    if rng.random() < 0.8:
                        day = date(2025, 5, 2 + rng.randint(0, 10))
                        kind = rng.choice(
                            ["Market Purchase", "Market Purchase", "Off-Market Transfer", "Bonus Issue"]
                        )
                        qty = rng.randint(1, 15)
                        txns.append(
                            (day.strftime("%d-%m-%Y"), isin, "CR", str(qty), kind, f"F{d_i}-{f_i}-C{i}")
                        )
                    if rng.random() < 0.4:
                        day = date(2025, 5, 12 + rng.randint(0, 12))
                        kind = rng.choice(["Market Sale", "Off-Market Transfer", "Pay-in"])
                        qty = rng.randint(1, 10)
                        txns.append(
                            (day.strftime("%d-%m-%Y"), isin, "DR", str(qty), kind, f"F{d_i}-{f_i}-D{i}")
                        )
                if not txns:
                    continue
                key = f"cdsl_{d_i}_{f_i}_{seed}.csv"
                files[key] = cdsl_multi_bo([(bo, pan, txns)])
                file_meta[key] = {"kind": "cdsl", "pan": pan}

    with closing(connect_rw(Path(":memory:"), check_version=False)) as conn:
        template.backup(conn)
        order = list(files)
        rng.shuffle(order)
        history = _ledger_rows(conn)

        def check_append_only():
            nonlocal history
            current = _ledger_rows(conn)
            assert current[: len(history)] == history
            history = current

        baseline_facts = _portfolio_facts(conn, pans)
        imported: list[dict] = []
        for key in order:
            raw = files[key]
            meta = file_meta[key]
            pan = meta.get("pan")
            facts_before = _portfolio_facts(conn, pans)
            prev = preview(conn, raw, key)
            if prev.already_imported:
                continue
            question_groups = [g for g in prev.depository_groups if g.needs_answer]
            answers = {
                g.group_key: rng.choice(["add", "skip"]) for g in question_groups
            }
            before = _units_by_key(conn, pans)
            # Also check the opposite answer for every group on a clone of the same state.
            if question_groups:
                alt_answers = {
                    g.group_key: "skip" if answers[g.group_key] == "add" else "add"
                    for g in question_groups
                }
                with closing(connect_rw(Path(":memory:"), check_version=False)) as clone:
                    conn.backup(clone)
                    clone_before = _units_by_key(clone, pans)
                    _commit_on(clone, cfg, prev, raw, alt_answers, pan)
                    clone_after = _units_by_key(clone, pans)
                    for g in question_groups:
                        expected = g.skip_units if alt_answers[g.group_key] == "skip" else g.add_units
                        gp = g.pan or pan or PAN
                        actual = clone_after.get((gp, g.isin), Decimal("0")) - clone_before.get(
                            (gp, g.isin), Decimal("0")
                        )
                        assert actual == expected, (seed, key, g.group_key, "alt", actual, expected)
            import_id = _commit_on(conn, cfg, prev, raw, answers, pan)
            after = _units_by_key(conn, pans)
            for g in question_groups:
                expected = g.skip_units if answers[g.group_key] == "skip" else g.add_units
                gp = g.pan or pan or PAN
                actual = after.get((gp, g.isin), Decimal("0")) - before.get((gp, g.isin), Decimal("0"))
                assert actual == expected, (seed, key, g.group_key, answers[g.group_key], actual, expected)
            check_append_only()
            imported.append(
                {
                    "key": key,
                    "raw": raw,
                    "pan": pan,
                    "answers": answers,
                    "import_id": import_id,
                    "facts_before": facts_before,
                }
            )

        facts = _portfolio_facts(conn, pans)

        # No-CDSL portfolios must match per-account main FIFO order/lots and same gains/tax.
        if not any(m["kind"] == "cdsl" for m in file_meta.values()):
            ledger = load_ledger(conn)
            normal_replay = replay_lots(ledger)
            clone, back = _isolated_clone(ledger)
            clone_replay = replay_lots(clone)
            assert sorted(
                (m.account_id, m.instrument_id, m.lot_id, m.sell_date, m.units, m.cost_amount, m.sale_amount)
                for m in normal_replay.closed_matches
            ) == sorted(
                (m.account_id, back[m.instrument_id], m.lot_id, m.sell_date, m.units, m.cost_amount, m.sale_amount)
                for m in clone_replay.closed_matches
            )
            assert sorted(
                (lot.account_id, lot.instrument_id, lot.acq_date, lot.remaining_units, lot.remaining_cost)
                for lot in normal_replay.open_lots
            ) == sorted(
                (lot.account_id, back[lot.instrument_id], lot.acq_date, lot.remaining_units, lot.remaining_cost)
                for lot in clone_replay.open_lots
            )
            for p in pans:
                a = realized_gains(ledger, "2025-26", p)
                b = realized_gains(clone, "2025-26", p)
                assert a.stcg_111a_gain == b.stcg_111a_gain
                assert a.ltcg_112a_gain == b.ltcg_112a_gain
                assert a.estimated_stcg_111a_tax == b.estimated_stcg_111a_tax
                assert a.estimated_ltcg_112a_tax == b.estimated_ltcg_112a_tax

        # Undo the latest import: every figure must return exactly to the state before it.
        if imported:
            last = imported[-1]
            reverse_import(conn, last["import_id"])
            check_append_only()
            assert _portfolio_facts(conn, pans) == last["facts_before"]
            # Re-importing the same file with the same answers restores all figures exactly.
            prev2 = preview_import(conn, last["raw"], last["key"])
            _commit_on(
                conn,
                cfg,
                prev2,
                last["raw"],
                last["answers"],
                last["pan"],
                conflict_resolutions={
                    d.row_index: "keep_both"
                    for d in prev2.diff_events
                    if d.status == "conflict"
                },
            )
            check_append_only()
            assert _portfolio_facts(conn, pans) == facts
            # Undo every import in a random order and confirm the ledger returns to baseline.
            rng.shuffle(imported)
            for entry in imported:
                # The last entry was re-committed with a new import id (same file id).
                row = conn.execute(
                    "SELECT id FROM import_files WHERE filename = ? AND status = 'committed' ORDER BY id DESC LIMIT 1",
                    (entry["key"],),
                ).fetchone()
                if row is None:
                    continue
                reverse_import(conn, int(row[0]))
                check_append_only()
        assert _portfolio_facts(conn, pans) == baseline_facts
        assert units(conn, REL, PAN) == Decimal("0")
        assert units(conn, INFY, PAN) == Decimal("0")
        _ = facts
