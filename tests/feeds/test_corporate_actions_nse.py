"""Tests for NSE PR zip (`bc*.csv`) corporate-action parser, ISIN resolution, and backfill."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.corporate_actions_nse import (
    backfill_nse_corporate_actions,
    extract_bc_csv_from_pr_zip,
    ingest_nse_pr_zip_bytes,
    parse_nse_bc_csv,
    parse_nse_ca_date,
    sync_nse_corporate_actions,
)
from chavanni.core.feeds.nse_bhavcopy import BhavcopyRow


def _make_pr_zip(bc_name: str, csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(bc_name, csv_text.encode("utf-8"))
    return buf.getvalue()


def _make_bhav_zip(csv_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("BhavCopy_NSE_CM.csv", csv_text.encode("utf-8"))
    return buf.getvalue()


def _db(tmp_path: Path):
    db_path = tmp_path / "test.db"
    migrate(db_path, backup=False)
    return connect_rw(db_path)


def test_parse_nse_ca_date_formats_and_errors() -> None:
    assert parse_nse_ca_date("23/12/2026") == date(2026, 12, 23)
    assert parse_nse_ca_date("2026-12-23") == date(2026, 12, 23)
    assert parse_nse_ca_date("23-Dec-2026") == date(2026, 12, 23)
    assert parse_nse_ca_date("") is None
    assert parse_nse_ca_date("-") is None
    assert parse_nse_ca_date("NIL") is None
    with pytest.raises(ValueError, match="Unrecognized NSE corporate-action date"):
        parse_nse_ca_date("2026/99/99")


def test_parse_nse_bc_csv_filters_routine_keeps_compound_and_validates_headers() -> None:
    csv_text = "\n".join(
        [
            "SERIES,SYMBOL,SECURITY,RECORD_DT,BC_STRT_DT,BC_END_DT,EX_DT,ND_STRT_DT,ND_END_DT,PURPOSE",
            "EQ,INFY,Infosys Ltd,15/12/2026,-,-,14/12/2026,-,-,INTERIM DIVIDEND - RS 20 PER SHARE",
            "EQ,TCS,TCS Ltd,15/12/2026,-,-,14/12/2026,-,-,ANNUAL GENERAL MEETING/DIVIDEND - RS 10",
            "EQ,BOSCHLTD,Bosch Ltd,2026-12-23,-,-,2026-12-23,-,-,DIVIDEND RS 50 / BONUS 3:1 / FVSPLT FRM RS 10 TO RS 2",
            "EQ,RELIANCE,Reliance Ind,2026-12-20,-,-,2026-12-20,-,-,DEMERGER OF JIO FINANCIAL",
            "N1,BONDCO,Bond Co,2026-12-20,-,-,2026-12-20,-,-,BONUS 1:1",
        ]
    )
    rows = parse_nse_bc_csv(csv_text, trade_date=date(2026, 12, 23))
    assert len(rows) == 2
    by_sym = {r.symbol: r for r in rows}
    assert by_sym["BOSCHLTD"].event_category == "split_and_bonus"
    assert by_sym["BOSCHLTD"].ex_date == date(2026, 12, 23)
    assert by_sym["RELIANCE"].event_category == "demerger"

    # Missing required column must raise loudly.
    with pytest.raises(ValueError, match="missing required column"):
        parse_nse_bc_csv("SYMBOL,SERIES,PURPOSE\nINFY,EQ,BONUS 1:1\n", trade_date=date(2026, 12, 23))

    # Missing bc*.csv inside PR zip must raise loudly.
    bad_zip = _make_pr_zip("pd231226.csv", "FOO,BAR\n1,2\n")
    with pytest.raises(ValueError, match="bc\\*\\.csv"):
        extract_bc_csv_from_pr_zip(bad_zip)


def test_bundle_date_bhavcopy_matching_and_series_collapse(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    try:
        csv_text = "\n".join(
            [
                "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE",
                "BE,ACME,2026-12-23,2026-12-23,FVSPLT FRM RS 10 TO RS 2",
                "EQ,ACME,2026-12-23,2026-12-23,FVSPLT FRM RS 10 TO RS 2",
                "EQ,DIFF,2026-12-23,2026-12-23,BONUS 1:1",
                "BE,DIFF,2026-12-23,2026-12-23,BONUS 1:1",
            ]
        )
        pr_zip = _make_pr_zip("bc231226.csv", csv_text)
        bhav_rows = [
            BhavcopyRow(date(2026, 12, 23), "ACME", "EQ", "INE111A01011", Decimal("200"), Decimal("1000")),
            BhavcopyRow(date(2026, 12, 23), "ACME", "BE", "INE111A01011", Decimal("200"), Decimal("1000")),
            # Different ISINs on EQ vs BE must NOT be collapsed!
            BhavcopyRow(date(2026, 12, 23), "DIFF", "EQ", "INE222A01011", Decimal("100"), Decimal("200")),
            BhavcopyRow(date(2026, 12, 23), "DIFF", "BE", "INE222A01029", Decimal("100"), Decimal("200")),
        ]
        res = ingest_nse_pr_zip_bytes(
            conn,
            trade_date=date(2026, 12, 23),
            pr_zip_bytes=pr_zip,
            bhavcopy_rows=bhav_rows,
        )
        assert res["rows_upserted"] == 3  # ACME collapsed to EQ; DIFF kept both EQ & BE

        acme_rows = conn.execute(
            "SELECT series, isin, detail_json FROM corporate_action_feed WHERE symbol = 'ACME'"
        ).fetchall()
        assert len(acme_rows) == 1
        assert acme_rows[0]["series"] == "EQ"
        assert acme_rows[0]["isin"] == "INE111A01011"
        assert '"BE"' in acme_rows[0]["detail_json"]

        diff_rows = conn.execute(
            "SELECT series, isin FROM corporate_action_feed WHERE symbol = 'DIFF' ORDER BY series"
        ).fetchall()
        assert [(r["series"], r["isin"]) for r in diff_rows] == [
            ("BE", "INE222A01029"),
            ("EQ", "INE222A01011"),
        ]

        # nse_bhavcopy_isins membership was also recorded.
        mem_count = conn.execute("SELECT COUNT(*) FROM nse_bhavcopy_isins").fetchone()[0]
        assert mem_count == 3
    finally:
        conn.close()


def test_nse_sync_never_marks_current_day_404_as_holiday_and_raises_on_403(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    try:
        pr_22 = _make_pr_zip(
            "bc221226.csv",
            "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE\nEQ,INFY,2026-12-22,2026-12-22,BONUS 1:1\n",
        )
        bhav_22 = _make_bhav_zip(
            "TradDt,TckrSymb,SctySrs,ISIN,ClsPric,PrvsClsgPric\n"
            "2026-12-22,INFY,EQ,INE009A01021,750,1500\n"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "PR231226.zip" in u:
                return httpx.Response(404)
            if "PR221226.zip" in u:
                return httpx.Response(200, content=pr_22)
            if "20261222" in u:
                return httpx.Response(200, content=bhav_22)
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        res = sync_nse_corporate_actions(
            conn, client, as_of=date(2026, 12, 23), gap_fill_days=3
        )
        assert res["data_date"] == "2026-12-22"
        # Unpublished current day 2026-12-23 must NOT be recorded in no_data_days!
        no_data_row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'feed_state_nse_ca_no_data_days'"
        ).fetchone()
        assert no_data_row is None or "2026-12-23" not in str(no_data_row["value"])

        # HTTP 403 must raise loudly.
        client_403 = httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(403))
        )
        with pytest.raises(RuntimeError, match="HTTP 403"):
            sync_nse_corporate_actions(conn, client_403, as_of=date(2026, 12, 23))
    finally:
        conn.close()


def test_backfill_does_not_overwrite_daily_data_date(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    try:
        pr_old = _make_pr_zip(
            "bc011226.csv",
            "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE\nEQ,OLDCO,2026-12-01,2026-12-01,BONUS 1:1\n",
        )
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=pr_old)
                if "PR011226.zip" in str(req.url)
                else httpx.Response(404)
            )
        )
        bf = backfill_nse_corporate_actions(
            conn, date(2026, 12, 1), date(2026, 12, 2), http=client
        )
        assert bf["backfill"] is True
        assert "data_date" not in bf
        assert bf["days_fetched"] == 1
        assert bf["rows_upserted"] == 1
    finally:
        conn.close()


def test_non_ex_date_bhavcopy_prices_not_stored_and_oldest_first_gap_fill_detects_isin_transition(
    tmp_path: Path,
) -> None:
    conn = _db(tmp_path)
    try:
        # Day 1 (ex_date - 1 = 2026-12-21): pre-ex announcement with old ISIN and normal ~1.0x price.
        pr_21 = _make_pr_zip(
            "bc211226.csv",
            "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE\nEQ,SPLITCO,2026-12-22,2026-12-22,FVSPLT FRM RS 10 TO RS 2\n",
        )
        bhav_21 = _make_bhav_zip(
            "TradDt,TckrSymb,SctySrs,ISIN,ClsPric,PrvsClsgPric\n"
            "2026-12-21,SPLITCO,EQ,INE555A01011,1000,995\n"
        )
        # Day 2 (latest_date = ex_date = 2026-12-22): new ISIN with 5:1 split price.
        pr_22 = _make_pr_zip(
            "bc221226.csv",
            "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE\nEQ,SPLITCO,2026-12-22,2026-12-22,FVSPLT FRM RS 10 TO RS 2\n",
        )
        bhav_22 = _make_bhav_zip(
            "TradDt,TckrSymb,SctySrs,ISIN,ClsPric,PrvsClsgPric\n"
            "2026-12-22,SPLITCO,EQ,INE555A01029,200,1000\n"
        )

        # First verify non-ex-date ingestion alone leaves prev_close/close_price NULL!
        ingest_nse_pr_zip_bytes(
            conn,
            trade_date=date(2026, 12, 18),
            pr_zip_bytes=_make_pr_zip(
                "bc181226.csv",
                "SERIES,SYMBOL,RECORD_DT,EX_DT,PURPOSE\nEQ,PREEX,2026-12-22,2026-12-22,FVSPLT FRM RS 10 TO RS 2\n",
            ),
            bhavcopy_rows=[
                BhavcopyRow(date(2026, 12, 18), "PREEX", "EQ", "INE444A01011", Decimal("990"), Decimal("1000"))
            ],
        )
        pre_row = conn.execute(
            "SELECT prev_close, close_price FROM corporate_action_feed WHERE symbol = 'PREEX'"
        ).fetchone()
        assert pre_row["prev_close"] is None and pre_row["close_price"] is None

        # Now run sync_nse_corporate_actions with both 2026-12-21 and 2026-12-22 available:
        # Oldest-first gap-fill ingests 2026-12-21 BEFORE 2026-12-22, so 2026-12-22 detects
        # the ISIN transition INE555A01011 -> INE555A01029 in one sync!
        def handler(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if "PR211226.zip" in u:
                return httpx.Response(200, content=pr_21)
            if "20261221" in u:
                return httpx.Response(200, content=bhav_21)
            if "PR221226.zip" in u:
                return httpx.Response(200, content=pr_22)
            if "20261222" in u:
                return httpx.Response(200, content=bhav_22)
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        res = sync_nse_corporate_actions(conn, client, as_of=date(2026, 12, 22), gap_fill_days=3)
        assert res["data_date"] == "2026-12-22"

        trans_row = conn.execute(
            """
            SELECT isin, new_isin, prev_close, close_price FROM corporate_action_feed
            WHERE symbol = 'SPLITCO' AND new_isin IS NOT NULL
            """
        ).fetchone()
        assert trans_row is not None
        assert trans_row["isin"] == "INE555A01011"
        assert trans_row["new_isin"] == "INE555A01029"
        assert trans_row["prev_close"] == "1000"
        assert trans_row["close_price"] == "200"
    finally:
        conn.close()
