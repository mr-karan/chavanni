"""Historical NSE/BSE equity, ETF, and SGB EOD price backfill via Yahoo Finance chart API."""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx

from chavanni.core.clock import IST, today_ist
from chavanni.core.db.connect import write_tx
from chavanni.core.feeds.lookups import PER_HOLDING_LOOKUPS_KEY, per_holding_lookups_enabled
from chavanni.core.ledger.scope import instruments_that_matter

YAHOO_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    "?period1={period1}&period2={period2}&interval=1d&events=split"
)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}


def _parse_yahoo_chart_prices(payload: dict) -> list[tuple[str, Decimal]]:
    """Parse Yahoo Finance chart JSON and unadjust split-adjusted closes back to actual traded prices."""
    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        return []
    entry = result[0]
    timestamps = entry.get("timestamp") or []
    closes = ((entry.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []

    splits: list[tuple[date, float]] = []
    raw_splits = ((entry.get("events") or {}).get("splits") or {})
    if isinstance(raw_splits, dict):
        for sdata in raw_splits.values():
            if not isinstance(sdata, dict):
                continue
            ts = sdata.get("date")
            num = sdata.get("numerator")
            den = sdata.get("denominator")
            if ts is None or num is None or den is None:
                continue
            try:
                num_f = float(num)
                den_f = float(den)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(num_f) and math.isfinite(den_f) and num_f > 0 and den_f > 0):
                continue
            ex_d = datetime.fromtimestamp(int(ts), tz=IST).date()
            splits.append((ex_d, num_f / den_f))

    out_by_date: dict[str, Decimal] = {}
    for ts, close in zip(timestamps, closes, strict=False):
        if ts is None or close is None:
            continue
        try:
            close_f = float(close)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(close_f) or close_f <= 0:
            continue
        d = datetime.fromtimestamp(int(ts), tz=IST).date()
        # Reverse Yahoo's backward split adjustment so prices match pre-split units in FIFO replay
        unadj = close_f
        for ex_d, factor in splits:
            if d < ex_d:
                unadj *= factor
        if math.isfinite(unadj) and unadj > 0:
            out_by_date[d.isoformat()] = Decimal(str(round(unadj, 2)))

    return sorted(out_by_date.items())


def sync_historical_equity_prices(
    conn: sqlite3.Connection,
    http: httpx.Client | None = None,
    *,
    min_existing_points: int = 0,
    as_of: date | None = None,
    instrument_ids: set[int] | list[int] | tuple[int, ...] | None = None,
) -> dict[str, object]:
    """Backfill historical daily closes for held equities, ETFs, and SGBs.

    Yahoo Finance is asked about one ticker at a time, so it learns what is held. Nothing is sent
    when the `per_holding_lookups_enabled` setting is off.
    """
    today = as_of or today_ist()
    matter = instruments_that_matter(conn).priced
    allowed = {int(i) for i in instrument_ids} if instrument_ids is not None else None
    held = [
        r
        for r in conn.execute(
            """
            SELECT i.id, i.ticker, i.exchange, MIN(le.trade_date) AS first_trade,
                   (SELECT count(*) FROM prices p WHERE p.instrument_id = i.id) AS price_cnt
            FROM instruments i
            JOIN ledger_events le ON le.instrument_id = i.id
            WHERE i.kind IN ('equity', 'etf', 'sgb')
              AND i.ticker IS NOT NULL AND trim(i.ticker) != ''
            GROUP BY i.id, i.ticker, i.exchange
            """
        )
        if int(r["id"]) in matter and (allowed is None or int(r["id"]) in allowed)
    ]

    if not held:
        return {
            "held_instruments": 0,
            "synced_instruments": 0,
            "prices_upserted": 0,
            "failed_tickers": [],
        }

    if not per_holding_lookups_enabled(conn):
        return {
            "held_instruments": len(held),
            "synced_instruments": 0,
            "prices_upserted": 0,
            "failed_tickers": [],
            "skipped": f"Per-holding lookups are off ({PER_HOLDING_LOOKUPS_KEY} = false); "
            "Yahoo Finance was not asked about any ticker.",
        }

    held_ids = [int(r["id"]) for r in held]
    existing_bhav_dates = {
        (int(r["instrument_id"]), str(r["as_of"]))
        for r in conn.execute(
            f"SELECT instrument_id, as_of FROM prices WHERE source IN ('nse_bhavcopy', 'bse_bhavcopy') "
            f"AND instrument_id IN ({','.join('?' for _ in held_ids)})",
            tuple(held_ids),
        ).fetchall()
    }

    own_client = http is None
    client = http or httpx.Client(timeout=20.0, follow_redirects=True, headers=HEADERS)
    synced_instruments = 0
    prices_upserted = 0
    failed_tickers: list[str] = []
    errored_instruments: list[int] = []

    period2 = int(datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=UTC).timestamp())

    try:
        for r in held:
            inst_id = int(r["id"])
            ticker = str(r["ticker"]).strip().upper()
            if min_existing_points > 0 and int(r["price_cnt"]) >= min_existing_points:
                continue

            try:
                start_d = date.fromisoformat(str(r["first_trade"])[:10]) - timedelta(days=7)
            except ValueError:
                start_d = today - timedelta(days=365 * 5)
            period1 = int(datetime.combine(start_d, datetime.min.time(), tzinfo=UTC).timestamp())

            exch = str(r["exchange"] or "NSE").strip().upper()
            suffixes = (".BO", ".NS") if exch == "BSE" else (".NS", ".BO")

            parsed: list[tuple[str, Decimal]] = []
            had_network_error = False
            for suf in suffixes:
                sym = ticker if ("." in ticker) else f"{ticker}{suf}"
                url = YAHOO_CHART_URL.format(symbol=sym, period1=period1, period2=period2)
                try:
                    resp = client.get(url)
                    if resp.status_code != 200:
                        if resp.status_code == 429 or 500 <= resp.status_code < 600:
                            had_network_error = True
                        continue
                    parsed = _parse_yahoo_chart_prices(resp.json())
                    if parsed:
                        break
                except Exception:
                    had_network_error = True
                    continue

            if not parsed:
                failed_tickers.append(ticker)
                if had_network_error:
                    errored_instruments.append(inst_id)
                continue

            batch = [
                (inst_id, d_iso, str(px))
                for d_iso, px in parsed
                if (inst_id, d_iso) not in existing_bhav_dates
            ]
            if batch:
                with write_tx(conn):
                    conn.executemany(
                        """
                        INSERT INTO prices (instrument_id, as_of, source, price, currency)
                        VALUES (?, ?, 'yahoo_historical', ?, 'INR')
                        ON CONFLICT(instrument_id, as_of, source) DO NOTHING
                        """,
                        batch,
                    )
                prices_upserted += len(batch)
            synced_instruments += 1
    finally:
        if own_client:
            client.close()

    return {
        "held_instruments": len(held),
        "synced_instruments": synced_instruments,
        "prices_upserted": prices_upserted,
        "failed_tickers": failed_tickers,
        "errored_instruments": errored_instruments,
    }
