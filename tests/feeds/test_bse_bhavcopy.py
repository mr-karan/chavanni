"""Tests for BSE-only detection, conditional zero-HTTP fetch, chronological transitions, and Data Health."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from chavanni.core.analytics.data_health import build_data_health
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.bse_bhavcopy import (
    held_bse_only_instruments,
    parse_bse_bhavcopy_csv,
    process_bse_bhavcopy_day,
    sync_bse_bhavcopy,
)
from chavanni.core.feeds.ca_ratios import match_price_ratio
from chavanni.core.feeds.corporate_actions_sync import sync_corporate_actions_data
from chavanni.core.feeds.nse_bhavcopy import BhavcopyRow, record_nse_bhavcopy_membership
from chavanni.core.ledger.engine import compute_holdings, load_ledger
from chavanni.core.settings import set_app_settings


def _seed_equity(
    conn,
    *,
    isin: str,
    symbol: str,
    exchange: str = "NSE",
    pan: str | None = "ABCDE1234F",
    qty: str = "10",
    trade_date: str = "2026-01-10",
) -> int:
    with write_tx(conn):
        if pan:
            conn.execute(
                "INSERT OR IGNORE INTO pans (pan, pan_id, label, is_primary, created_at) VALUES (?, ?, ?, 1, '2026-01-01T00:00:00+00:00')",
                (pan, f"p_{pan[:5]}", f"Owner {pan[:5]}"),
            )
        cur_a = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at) VALUES ('demat', 'Zerodha', ?, ?, '2026-01-01T00:00:00+00:00')",
            (f"ACC-{symbol}-{pan or 'MANUAL'}", pan),
        )
        aid = int(cur_a.lastrowid)
        cur_i = conn.execute(
            "INSERT INTO instruments (kind, isin, ticker, exchange, name, currency) VALUES ('equity', ?, ?, ?, ?, 'INR')",
            (isin, symbol, exchange, f"{symbol} Ltd"),
        )
        iid = int(cur_i.lastrowid)
        conn.execute(
            """
            INSERT INTO ledger_events (
                account_id, instrument_id, event_type, trade_date, quantity, price, amount, fees, source_kind, dedup_key, created_at
            ) VALUES (?, ?, 'BUY', ?, ?, '100', '1000', '0', 'manual', ?, '2026-01-10T00:00:00+00:00')
            """,
            (aid, iid, trade_date, qty, f"test:{aid}:{iid}:{trade_date}"),
        )
    return iid


def test_clean_price_ratio_tolerances_and_anti_false_positive() -> None:
    # Ordinary daily drops up to 19.9% MUST NEVER trigger same-ISIN inference.
    for pct_drop in (Decimal("0.05"), Decimal("0.10"), Decimal("0.15"), Decimal("0.199")):
        prev = Decimal("1000")
        close = prev * (Decimal("1") - pct_drop)
        assert match_price_ratio(prev, close, corroborated_new_isin=False) is None

    # Clean forward & reverse ratios match.
    m5 = match_price_ratio(Decimal("1000"), Decimal("202"), corroborated_new_isin=False)
    assert m5 is not None and (m5.num, m5.den) == (5, 1)

    m_rev = match_price_ratio(Decimal("20"), Decimal("100"), corroborated_new_isin=False)
    assert m_rev is not None and (m_rev.num, m_rev.den) == (1, 5)

    # Corroborated 5:4 (1.25x) and 4:3 (1.333x) must NOT overlap.
    m54 = match_price_ratio(Decimal("125"), Decimal("100"), corroborated_new_isin=True)
    assert m54 is not None and (m54.num, m54.den) == (5, 4)
    m43 = match_price_ratio(Decimal("133.33"), Decimal("100"), corroborated_new_isin=True)
    assert m43 is not None and (m43.num, m43.den) == (4, 3)
    # 1.29x falls in the gap between 5:4 (+3% = 1.2875) and 4:3 (-3% = 1.2933) -> None (ambiguous).
    assert match_price_ratio(Decimal("129"), Decimal("100"), corroborated_new_isin=True) is None


def test_zero_http_requests_to_bse_when_all_held_shares_are_on_nse(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    migrate(db_path, backup=False)
    conn = connect_rw(db_path)
    try:
        _seed_equity(conn, isin="INE009A01021", symbol="INFY")
        record_nse_bhavcopy_membership(
            conn,
            [BhavcopyRow(date(2026, 12, 22), "INFY", "EQ", "INE009A01021", Decimal("1500"), Decimal("1490"))],
        )
        calls: list[str] = []

        def fail_if_called(req: httpx.Request) -> httpx.Response:
            calls.append(str(req.url))
            raise AssertionError("BSE should not be called when no BSE-only share is held")

        client = httpx.Client(transport=httpx.MockTransport(fail_if_called))
        res = sync_bse_bhavcopy(conn, client, as_of=date(2026, 12, 23))
        assert res["skipped"] is True
        assert res["reason"] == "no_bse_only_holdings"
        assert calls == []
    finally:
        conn.close()


def test_bse_only_detection_ignores_default_nse_exchange_and_handles_chronological_isin_switch(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "test.db"
    migrate(db_path, backup=False)
    conn = connect_rw(db_path)
    try:
        # Imported with default exchange='NSE', but NOT in NSE bhavcopy membership -> BSE-only!
        bse_iid = _seed_equity(conn, isin="INE999B01015", symbol="BSEONLY", exchange="NSE")
        record_nse_bhavcopy_membership(
            conn,
            [BhavcopyRow(date(2026, 12, 22), "INFY", "EQ", "INE009A01021", Decimal("1500"), Decimal("1490"))],
        )

        bse_only, known = held_bse_only_instruments(conn, as_of=date(2026, 12, 23))
        assert known is True
        assert [h.isin for h in bse_only] == ["INE999B01015"]
        by_isin = {h.isin: h for h in bse_only}

        # Day 1: normal price (establishes scrip_code 500999 -> INE999B01015)
        day1_csv = "\n".join(
            [
                "TradDt,FinInstrmId,ISIN,TckrSymb,FinInstrmNm,SctySrs,ClsPric,PrvsClsgPric",
                "2026-12-21,500999,INE999B01015,BSEONLY,BSE Only Ltd,B,1000.00,990.00",
            ]
        )
        process_bse_bhavcopy_day(
            conn,
            parse_bse_bhavcopy_csv(day1_csv),
            bse_only_by_isin=by_isin,
            source_file="BhavCopy_BSE_CM_0_0_0_20261221_F_0000.CSV",
            source_url="https://www.bseindia.com/day1.csv",
        )
        # Holding is valued via bse_bhavcopy!
        ledger = load_ledger(conn, as_of=date(2026, 12, 21))
        vals = compute_holdings(ledger)
        assert vals[0].latest_price == Decimal("1000.00")
        assert vals[0].market_value == Decimal("10000.00")

        # Day 2: scrip 500999 switches to new ISIN INE999B01023 with 5:1 split price (1000 -> 200)
        day2_csv = "\n".join(
            [
                "TradDt,FinInstrmId,ISIN,TckrSymb,FinInstrmNm,SctySrs,ClsPric,PrvsClsgPric",
                "2026-12-22,500999,INE999B01023,BSEONLY,BSE Only Ltd,B,200.00,1000.00",
            ]
        )
        process_bse_bhavcopy_day(
            conn,
            parse_bse_bhavcopy_csv(day2_csv),
            bse_only_by_isin=by_isin,
            source_file="BhavCopy_BSE_CM_0_0_0_20261222_F_0000.CSV",
            source_url="https://www.bseindia.com/day2.csv",
        )
        # Day 3: subsequent day under new ISIN must NOT re-emit the transition!
        day3_csv = "\n".join(
            [
                "TradDt,FinInstrmId,ISIN,TckrSymb,FinInstrmNm,SctySrs,ClsPric,PrvsClsgPric",
                "2026-12-23,500999,INE999B01023,BSEONLY,BSE Only Ltd,B,205.00,200.00",
            ]
        )
        process_bse_bhavcopy_day(
            conn,
            parse_bse_bhavcopy_csv(day3_csv),
            bse_only_by_isin=by_isin,
            source_file="BhavCopy_BSE_CM_0_0_0_20261223_F_0000.CSV",
            source_url="https://www.bseindia.com/day3.csv",
        )

        # Must NOT have written post-split ₹200 price against old unsplit instrument!
        px_dates = [
            (r["as_of"], r["price"])
            for r in conn.execute(
                "SELECT as_of, price FROM prices WHERE instrument_id = ? ORDER BY as_of",
                (bse_iid,),
            )
        ]
        assert px_dates == [("2026-12-21", "1000.00")]

        # Transition emitted ONCE!
        feed_rows = conn.execute(
            "SELECT ex_date, event_category, isin, new_isin FROM corporate_action_feed"
        ).fetchall()
        assert len(feed_rows) == 1
        assert dict(feed_rows[0]) == {
            "ex_date": "2026-12-22",
            "event_category": "isin_change",
            "isin": "INE999B01015",
            "new_isin": "INE999B01023",
        }
    finally:
        conn.close()


def test_independent_exchange_outcomes_and_data_health_feed_error(tmp_path: Path) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path, backup=False)
    conn = connect_rw(cfg.db_path)
    try:
        _seed_equity(conn, isin="INE009A01021", symbol="INFY")
        _seed_equity(conn, isin="INE999B01015", symbol="BSEONLY")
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
        with pytest.raises(RuntimeError, match="BSE download failed"):
            sync_corporate_actions_data(conn, client, as_of=date(2026, 12, 22))

        # NSE row stayed committed AND proposer still queued the NSE bonus proposal!
        assert conn.execute("SELECT COUNT(*) FROM corporate_action_feed WHERE exchange = 'NSE'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM review_items WHERE state = 'pending'").fetchone()[0] == 1

        # Record failed job_run and verify Data Health surfaces feed_error!
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO job_runs (job_name, status, started_at, finished_at, error)
                VALUES ('sync-corporate-actions', 'failed', '2026-12-22T14:00:00+00:00',
                        '2026-12-22T14:00:05+00:00', 'RuntimeError: BSE download failed: HTTP 403')
                """
            )
        ledger = load_ledger(conn, as_of=date(2026, 12, 22))
        dh = build_data_health(ledger, conn, cfg, today=date(2026, 12, 22))
        err_keys = [it["key"] for it in dh["items"] if it["code"] == "feed_error"]
        assert "feed_error:sync-corporate-actions" in err_keys
    finally:
        conn.close()


def test_bse_gap_fill_does_not_skip_newly_imported_second_bse_only_share(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    migrate(db_path, backup=False)
    conn = connect_rw(db_path)
    try:
        iid_a = _seed_equity(conn, isin="INE999B01015", symbol="BSEA")
        iid_b = _seed_equity(conn, isin="INE999B02013", symbol="BSEB")
        record_nse_bhavcopy_membership(
            conn,
            [BhavcopyRow(date(2026, 12, 22), "INFY", "EQ", "INE009A01021", Decimal("1500"), Decimal("1490"))],
        )
        # Share A already has a price on 2026-12-21, Share B does NOT!
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency)
                VALUES (?, '2026-12-21', 'bse_bhavcopy', '100.00', '99.00', 'INR')
                """,
                (iid_a,),
            )

        day21_csv = "\n".join(
            [
                "TradDt,FinInstrmId,ISIN,TckrSymb,FinInstrmNm,SctySrs,ClsPric,PrvsClsgPric",
                "2026-12-21,500001,INE999B01015,BSEA,BSE A Ltd,B,100.00,99.00",
                "2026-12-21,500002,INE999B02013,BSEB,BSE B Ltd,B,500.00,495.00",
            ]
        )
        day22_csv = "\n".join(
            [
                "TradDt,FinInstrmId,ISIN,TckrSymb,FinInstrmNm,SctySrs,ClsPric,PrvsClsgPric",
                "2026-12-22,500001,INE999B01015,BSEA,BSE A Ltd,B,101.00,100.00",
                "2026-12-22,500002,INE999B02013,BSEB,BSE B Ltd,B,505.00,500.00",
            ]
        )

        def handler(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if "20261221" in u:
                return httpx.Response(200, text=day21_csv)
            if "20261222" in u:
                return httpx.Response(200, text=day22_csv)
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        res = sync_bse_bhavcopy(conn, client, as_of=date(2026, 12, 22), gap_fill_days=3)
        assert "2026-12-21" in res["days_processed"]
        b_px = conn.execute(
            "SELECT as_of, price FROM prices WHERE instrument_id = ? ORDER BY as_of",
            (iid_b,),
        ).fetchall()
        assert [(r["as_of"], r["price"]) for r in b_px] == [
            ("2026-12-21", "500.00"),
            ("2026-12-22", "505.00"),
        ]
    finally:
        conn.close()
