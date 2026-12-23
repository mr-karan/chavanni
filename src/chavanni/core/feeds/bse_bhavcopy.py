"""BSE UDiFF CM Bhavcopy sync — conditional on holding at least one BSE-only equity/ETF.

Makes ZERO HTTP requests to BSE when all held equities/ETFs are covered by NSE (or when NSE
membership is not yet known). Processes observations strictly oldest-first so scrip→ISIN
transitions emit once and never write a successor ISIN's post-split price against the old share.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from chavanni.core.clock import today_ist
from chavanni.core.db.connect import write_tx
from chavanni.core.feeds.ca_ratios import match_price_ratio
from chavanni.core.ledger.engine import load_ledger, replay_lots
from chavanni.core.ledger.isin_history import clean_isin, instrument_group_ids, valid_isin_format
from chavanni.core.ledger.models import ZERO

BSE_BHAVCOPY_URL = (
    "https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{ymd}_F_0000.CSV"
)
BSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,text/plain,*/*;q=0.8",
    "Referer": "https://www.bseindia.com/",
}
MAX_BSE_CSV_BYTES = 50 * 1024 * 1024  # 50 MB cap
DEFAULT_BSE_GAP_FILL_DAYS = 14
BSE_NO_DATA_DAYS_KEY = "feed_state_bse_bhavcopy_no_data_days"


@dataclass(frozen=True, slots=True)
class BseBhavcopyRow:
    trade_date: date
    scrip_code: str
    isin: str
    symbol: str
    name: str
    series: str
    close_price: Decimal
    prev_close: Decimal | None


@dataclass(frozen=True, slots=True)
class HeldEquitySummary:
    instrument_id: int
    isin: str
    symbol: str
    name: str
    group_isins: frozenset[str]


def parse_bse_bhavcopy_csv(text: str) -> list[BseBhavcopyRow]:
    """Parse BSE UDiFF CM Bhavcopy CSV text. Raises `ValueError` if required columns are missing."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("BSE bhavcopy CSV is empty or missing header row.")
    headers = {str(c).strip(): str(c) for c in reader.fieldnames if c is not None}
    required = ("TradDt", "FinInstrmId", "ISIN", "TckrSymb", "SctySrs", "ClsPric", "PrvsClsgPric")
    missing = [col for col in required if col not in headers]
    if missing:
        raise ValueError(
            f"BSE bhavcopy CSV is missing required column(s): {', '.join(missing)}. "
            "BSE may have changed the bhavcopy file layout."
        )

    from chavanni.core.ledger.mutations import parse_event_decimal

    out: list[BseBhavcopyRow] = []
    today = today_ist()
    for raw in reader:
        isin = clean_isin(str(raw.get(headers["ISIN"]) or ""))
        scrip = str(raw.get(headers["FinInstrmId"]) or "").strip()
        symbol = str(raw.get(headers["TckrSymb"]) or "").strip().upper()
        series = str(raw.get(headers["SctySrs"]) or "").strip().upper()
        name = str(raw.get(headers.get("FinInstrmNm", ""), "") or "").strip()
        dt_str = str(raw.get(headers["TradDt"]) or "").strip()
        cls_str = str(raw.get(headers["ClsPric"]) or "").strip()
        prv_str = str(raw.get(headers["PrvsClsgPric"]) or "").strip()
        if not valid_isin_format(isin) or not scrip or not dt_str or not cls_str:
            continue
        try:
            td = date.fromisoformat(dt_str[:10])
        except ValueError:
            continue
        if td > today:
            continue
        try:
            cls = parse_event_decimal("BSE close price", cls_str)
            prv = parse_event_decimal("BSE previous close", prv_str) if prv_str else None
        except (ValueError, InvalidOperation):
            continue
        if cls <= ZERO:
            continue
        if prv is not None and prv <= ZERO:
            prv = None
        out.append(
            BseBhavcopyRow(
                trade_date=td,
                scrip_code=scrip,
                isin=isin,
                symbol=symbol,
                name=name or symbol,
                series=series,
                close_price=cls,
                prev_close=prv,
            )
        )
    return out


def latest_nse_isin_membership(conn: sqlite3.Connection) -> tuple[set[str], str | None]:
    """Return `(isin_set, trade_date_iso)` from the latest successfully parsed NSE bhavcopy."""
    row = conn.execute("SELECT MAX(trade_date) AS d FROM nse_bhavcopy_isins").fetchone()
    if row is None or not row["d"]:
        return set(), None
    latest_d = str(row["d"])
    isins = {
        str(r["isin"]).strip().upper()
        for r in conn.execute(
            "SELECT isin FROM nse_bhavcopy_isins WHERE trade_date = ?", (latest_d,)
        )
    }
    return isins, latest_d


def held_equity_instruments(
    conn: sqlite3.Connection,
    *,
    as_of: date | None = None,
    allowed_pans: set[str] | None = None,
) -> list[HeldEquitySummary]:
    """Replayed positive equity/ETF holdings (including manual holdings with owner_pan=None)."""
    ledger = load_ledger(conn, as_of=as_of or today_ist())
    rep = replay_lots(ledger)
    units_by_inst: dict[int, Decimal] = {}
    for (aid, inst_id), open_u in rep.units_by_acc_inst.items():
        if open_u <= ZERO:
            continue
        if allowed_pans is not None:
            acc = ledger.accounts.get(aid)
            if acc is None or acc.owner_pan is None or acc.owner_pan.upper() not in allowed_pans:
                continue
        units_by_inst[inst_id] = units_by_inst.get(inst_id, ZERO) + open_u

    out: list[HeldEquitySummary] = []
    for inst_id, units in sorted(units_by_inst.items()):
        if units <= ZERO:
            continue
        inst = ledger.instruments.get(inst_id)
        if inst is None or inst.effective_kind not in ("equity", "etf"):
            continue
        if not inst.isin or not valid_isin_format(inst.isin):
            continue
        group_ids = instrument_group_ids(conn, inst_id)
        group_isins = {inst.isin.upper()}
        if group_ids:
            ph = ",".join("?" for _ in group_ids)
            for r in conn.execute(
                f"SELECT isin FROM instruments WHERE id IN ({ph}) AND isin IS NOT NULL",
                tuple(group_ids),
            ):
                c = clean_isin(str(r["isin"]))
                if valid_isin_format(c):
                    group_isins.add(c)
        out.append(
            HeldEquitySummary(
                instrument_id=inst_id,
                isin=inst.isin.upper(),
                symbol=(inst.ticker or "").strip().upper(),
                name=inst.name,
                group_isins=frozenset(group_isins),
            )
        )
    return out


def held_bse_only_instruments(
    conn: sqlite3.Connection,
    *,
    as_of: date | None = None,
    allowed_pans: set[str] | None = None,
) -> tuple[list[HeldEquitySummary], bool]:
    """Return `(bse_only_holdings, nse_membership_known)`.

    Uses replayed positive equity/ETF holdings crossed against the latest successfully parsed NSE
    bhavcopy ISIN membership (never `instruments.exchange='NSE'`). If NSE membership is unknown,
    returns `([], False)` so BSE is not spuriously queried for NSE shares.
    """
    nse_isins, _ = latest_nse_isin_membership(conn)
    if not nse_isins:
        return [], False
    held = held_equity_instruments(conn, as_of=as_of, allowed_pans=allowed_pans)
    bse_only = [h for h in held if not (h.group_isins & nse_isins)]
    return bse_only, True


def _load_bse_no_data_days(conn: sqlite3.Connection) -> set[str]:
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (BSE_NO_DATA_DAYS_KEY,)
    ).fetchone()
    if not row or not row["value"]:
        return set()
    try:
        parsed = json.loads(str(row["value"]))
    except ValueError:
        return set()
    return {str(d) for d in parsed if isinstance(d, str)} if isinstance(parsed, list) else set()


def _save_bse_no_data_days(
    conn: sqlite3.Connection, add_days: set[str], *, prune_before: str | None = None
) -> None:
    if not add_days and prune_before is None:
        return
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        current = _load_bse_no_data_days(conn)
        current.update(add_days)
        if prune_before is not None:
            current = {d for d in current if d >= prune_before}
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (BSE_NO_DATA_DAYS_KEY, json.dumps(sorted(current)), now),
        )


def _latest_registry_by_scrip(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """Map `scrip_code -> (latest_isin, last_seen_date)` from `bse_scrip_registry`."""
    out: dict[str, tuple[str, str]] = {}
    for r in conn.execute(
        """
        SELECT scrip_code, isin, last_seen_date
        FROM bse_scrip_registry
        ORDER BY scrip_code ASC, last_seen_date DESC, first_seen_date DESC, isin ASC
        """
    ):
        scrip = str(r["scrip_code"])
        if scrip not in out:
            out[scrip] = (str(r["isin"]), str(r["last_seen_date"]))
    return out


def process_bse_bhavcopy_day(
    conn: sqlite3.Connection,
    rows: list[BseBhavcopyRow],
    *,
    bse_only_by_isin: dict[str, HeldEquitySummary],
    source_file: str,
    source_url: str,
) -> dict[str, int]:
    """Process one trading day's BSE bhavcopy rows (call strictly oldest-first!).

    - Writes `prices` (`source='bse_bhavcopy'`) ONLY for matching held BSE-only ISINs.
    - Never writes a successor ISIN's post-split price against the old unsplit instrument.
    - Compares each `scrip_code` against its immediately preceding known observation in
      `bse_scrip_registry` so transitions emit once.
    """
    now = datetime.now(UTC).isoformat()
    prices_upserted = 0
    feed_rows_upserted = 0
    seen_isins: set[str] = set()

    with write_tx(conn):
        latest_by_scrip = _latest_registry_by_scrip(conn)

        for r in rows:
            td_iso = r.trade_date.isoformat()
            held = bse_only_by_isin.get(r.isin)
            if held is not None:
                seen_isins.add(r.isin)
                conn.execute(
                    """
                    INSERT INTO prices (instrument_id, as_of, source, price, prev_close, currency)
                    VALUES (?, ?, 'bse_bhavcopy', ?, ?, 'INR')
                    ON CONFLICT(instrument_id, as_of, source) DO UPDATE SET
                        price = excluded.price,
                        prev_close = excluded.prev_close
                    """,
                    (
                        held.instrument_id,
                        td_iso,
                        str(r.close_price),
                        str(r.prev_close) if r.prev_close is not None else None,
                    ),
                )
                prices_upserted += 1

                conn.execute(
                    """
                    INSERT INTO bse_scrip_registry (
                        scrip_code, isin, symbol, name, first_seen_date, last_seen_date
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scrip_code, isin) DO UPDATE SET
                        symbol = excluded.symbol,
                        name = excluded.name,
                        first_seen_date = MIN(bse_scrip_registry.first_seen_date, excluded.first_seen_date),
                        last_seen_date = MAX(bse_scrip_registry.last_seen_date, excluded.last_seen_date)
                    """,
                    (r.scrip_code, r.isin, r.symbol, r.name, td_iso, td_iso),
                )
                latest_by_scrip[r.scrip_code] = (r.isin, td_iso)

                # Same-ISIN clean price ratio check (strictly outside ±20% daily circuit limits).
                ratio = match_price_ratio(
                    r.prev_close, r.close_price, corroborated_new_isin=False
                )
                if ratio is not None:
                    detail = {
                        "ratio_num": ratio.num,
                        "ratio_den": ratio.den,
                        "ratio_label": ratio.label,
                        "relative_error": str(ratio.relative_error),
                        "scrip_code": r.scrip_code,
                    }
                    raw_purpose = f"BSE price ratio {ratio.label} (prev {r.prev_close} -> close {r.close_price})"
                    conn.execute(
                        """
                        INSERT INTO corporate_action_feed (
                            source, exchange, trade_date, ex_date, record_date,
                            symbol, series, scrip_code, isin, new_isin,
                            raw_purpose, event_category, prev_close, close_price,
                            source_file, source_url, fetched_at, detail_json
                        ) VALUES (
                            'bse_bhavcopy', 'BSE', ?, ?, NULL,
                            ?, ?, ?, ?, NULL,
                            ?, 'price_ratio', ?, ?,
                            ?, ?, ?, ?
                        )
                        ON CONFLICT(
                            source, exchange, ex_date, symbol, series,
                            COALESCE(scrip_code, ''), COALESCE(isin, ''), COALESCE(new_isin, ''), raw_purpose
                        ) DO UPDATE SET
                            prev_close = excluded.prev_close,
                            close_price = excluded.close_price,
                            fetched_at = excluded.fetched_at,
                            detail_json = excluded.detail_json
                        """,
                        (
                            td_iso,
                            td_iso,
                            r.symbol,
                            r.series,
                            r.scrip_code,
                            r.isin,
                            raw_purpose,
                            str(r.prev_close) if r.prev_close is not None else None,
                            str(r.close_price),
                            source_file,
                            source_url,
                            now,
                            json.dumps(detail, sort_keys=True),
                        ),
                    )
                    feed_rows_upserted += 1
                continue

            # Not a currently held ISIN: check if this scrip_code switched away from a held BSE-only ISIN.
            prev_entry = latest_by_scrip.get(r.scrip_code)
            if prev_entry is None:
                continue
            prev_isin, prev_last_seen = prev_entry
            if prev_isin == r.isin or prev_isin not in bse_only_by_isin:
                continue
            if td_iso < prev_last_seen:
                # Out-of-order older observation; never reverse a chronological transition.
                continue

            # Update registry to the successor ISIN so future trading days see `r.isin` as current
            # and this transition emits ONCE.
            conn.execute(
                """
                INSERT INTO bse_scrip_registry (
                    scrip_code, isin, symbol, name, first_seen_date, last_seen_date
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scrip_code, isin) DO UPDATE SET
                    symbol = excluded.symbol,
                    name = excluded.name,
                    first_seen_date = MIN(bse_scrip_registry.first_seen_date, excluded.first_seen_date),
                    last_seen_date = MAX(bse_scrip_registry.last_seen_date, excluded.last_seen_date)
                """,
                (r.scrip_code, r.isin, r.symbol, r.name, td_iso, td_iso),
            )
            latest_by_scrip[r.scrip_code] = (r.isin, td_iso)

            ratio = match_price_ratio(r.prev_close, r.close_price, corroborated_new_isin=True)
            detail = {
                "scrip_code": r.scrip_code,
                "previous_isin": prev_isin,
                "previous_last_seen_date": prev_last_seen,
                "new_isin": r.isin,
                "new_name": r.name,
            }
            if ratio is not None:
                detail["ratio_num"] = ratio.num
                detail["ratio_den"] = ratio.den
                detail["ratio_label"] = ratio.label
                detail["relative_error"] = str(ratio.relative_error)
            raw_purpose = f"BSE scrip {r.scrip_code} ISIN change {prev_isin} -> {r.isin}"
            conn.execute(
                """
                INSERT INTO corporate_action_feed (
                    source, exchange, trade_date, ex_date, record_date,
                    symbol, series, scrip_code, isin, new_isin,
                    raw_purpose, event_category, prev_close, close_price,
                    source_file, source_url, fetched_at, detail_json
                ) VALUES (
                    'bse_bhavcopy', 'BSE', ?, ?, NULL,
                    ?, ?, ?, ?, ?,
                    ?, 'isin_change', ?, ?,
                    ?, ?, ?, ?
                )
                ON CONFLICT(
                    source, exchange, ex_date, symbol, series,
                    COALESCE(scrip_code, ''), COALESCE(isin, ''), COALESCE(new_isin, ''), raw_purpose
                ) DO UPDATE SET
                    prev_close = excluded.prev_close,
                    close_price = excluded.close_price,
                    fetched_at = excluded.fetched_at,
                    detail_json = excluded.detail_json
                """,
                (
                    td_iso,
                    td_iso,
                    r.symbol,
                    r.series,
                    r.scrip_code,
                    prev_isin,
                    r.isin,
                    raw_purpose,
                    str(r.prev_close) if r.prev_close is not None else None,
                    str(r.close_price),
                    source_file,
                    source_url,
                    now,
                    json.dumps(detail, sort_keys=True),
                ),
            )
            feed_rows_upserted += 1

    return {
        "prices_upserted": prices_upserted,
        "feed_rows_upserted": feed_rows_upserted,
        "matched_isins": len(seen_isins),
    }


def _fetch_bse_day(client: httpx.Client, d: date) -> httpx.Response:
    url = BSE_BHAVCOPY_URL.format(ymd=d.strftime("%Y%m%d"))
    return client.get(url, headers=BSE_HEADERS)


def sync_bse_bhavcopy(
    conn: sqlite3.Connection,
    http: httpx.Client | None = None,
    *,
    as_of: date | None = None,
    max_lookback_days: int = 7,
    gap_fill_days: int = DEFAULT_BSE_GAP_FILL_DAYS,
) -> dict[str, Any]:
    """Conditionally sync BSE UDiFF CM bhavcopy ONLY when at least one BSE-only equity is held."""
    target_date = as_of or today_ist()
    bse_only, nse_known = held_bse_only_instruments(conn, as_of=target_date)
    if not nse_known:
        return {
            "skipped": True,
            "reason": "nse_membership_unknown",
            "bse_only_count": 0,
            "prices_upserted": 0,
            "feed_rows_upserted": 0,
        }
    if not bse_only:
        return {
            "skipped": True,
            "reason": "no_bse_only_holdings",
            "bse_only_count": 0,
            "prices_upserted": 0,
            "feed_rows_upserted": 0,
        }

    bse_only_by_isin = {h.isin: h for h in bse_only}
    own_client = http is None
    client = http or httpx.Client(timeout=30.0, follow_redirects=True, headers=BSE_HEADERS)

    try:
        latest_date: date | None = None
        latest_rows: list[BseBhavcopyRow] | None = None
        latest_url = ""
        latest_file = ""

        for delta in range(max_lookback_days + 1):
            d = target_date - timedelta(days=delta)
            if d.weekday() >= 5:
                continue
            resp = _fetch_bse_day(client, d)
            if resp.status_code == 404:
                continue
            if resp.status_code != 200:
                raise RuntimeError(
                    f"BSE bhavcopy download failed for {d.isoformat()} (HTTP {resp.status_code})."
                )
            if len(resp.content) > MAX_BSE_CSV_BYTES:
                raise ValueError(
                    f"BSE bhavcopy for {d.isoformat()} exceeds {MAX_BSE_CSV_BYTES // (1024 * 1024)} MB cap."
                )
            rows = parse_bse_bhavcopy_csv(resp.content.decode("utf-8-sig", errors="replace"))
            if not rows:
                raise ValueError(f"BSE bhavcopy for {d.isoformat()} has no usable rows.")
            latest_date = d
            latest_rows = rows
            latest_url = BSE_BHAVCOPY_URL.format(ymd=d.strftime("%Y%m%d"))
            latest_file = f"BhavCopy_BSE_CM_0_0_0_{d.strftime('%Y%m%d')}_F_0000.CSV"
            break

        if latest_date is None or latest_rows is None:
            raise RuntimeError(
                f"Could not download BSE bhavcopy within {max_lookback_days} days of {target_date.isoformat()}."
            )

        # Collect any missing recent weekdays strictly BEFORE latest_date, then process ALL
        # downloaded days in strict chronological order (oldest-first).
        no_data = _load_bse_no_data_days(conn)
        added_no_data: set[str] = set()
        held_ids = [h.instrument_id for h in bse_only]
        window_start = latest_date - timedelta(days=gap_fill_days)
        ph = ",".join("?" for _ in held_ids)
        covered_dates = {
            str(r["as_of"])
            for r in conn.execute(
                f"""
                SELECT as_of FROM prices
                WHERE source = 'bse_bhavcopy' AND as_of >= ? AND as_of < ?
                  AND instrument_id IN ({ph})
                GROUP BY as_of
                HAVING COUNT(DISTINCT instrument_id) = ?
                """,
                [window_start.isoformat(), latest_date.isoformat(), *held_ids, len(held_ids)],
            )
        }

        days_to_process: list[tuple[date, list[BseBhavcopyRow], str, str]] = []
        gap_errors: list[str] = []
        d = window_start
        while d < latest_date:
            day = d
            d += timedelta(days=1)
            key = day.isoformat()
            if day.weekday() >= 5 or key in no_data or key in covered_dates:
                continue
            try:
                resp = _fetch_bse_day(client, day)
            except httpx.HTTPError as exc:
                gap_errors.append(f"{key}: {type(exc).__name__}")
                continue
            if resp.status_code == 404:
                added_no_data.add(key)
                no_data.add(key)
                continue
            if resp.status_code != 200:
                gap_errors.append(f"{key}: HTTP {resp.status_code}")
                continue
            if len(resp.content) > MAX_BSE_CSV_BYTES:
                gap_errors.append(f"{key}: exceeds size limit")
                continue
            try:
                parsed = parse_bse_bhavcopy_csv(resp.content.decode("utf-8-sig", errors="replace"))
            except ValueError as exc:
                gap_errors.append(f"{key}: {exc}")
                continue
            if parsed:
                days_to_process.append(
                    (
                        day,
                        parsed,
                        f"BhavCopy_BSE_CM_0_0_0_{day.strftime('%Y%m%d')}_F_0000.CSV",
                        BSE_BHAVCOPY_URL.format(ymd=day.strftime("%Y%m%d")),
                    )
                )

        # Append latest day last so processing is strictly chronological (oldest-first).
        days_to_process.append((latest_date, latest_rows, latest_file, latest_url))

        total_prices = 0
        total_feed = 0
        days_processed: list[str] = []
        for day, parsed, sfile, surl in days_to_process:
            res = process_bse_bhavcopy_day(
                conn,
                parsed,
                bse_only_by_isin=bse_only_by_isin,
                source_file=sfile,
                source_url=surl,
            )
            total_prices += res["prices_upserted"]
            total_feed += res["feed_rows_upserted"]
            days_processed.append(day.isoformat())

        prune_before = (latest_date - timedelta(days=max(gap_fill_days, 30))).isoformat()
        _save_bse_no_data_days(conn, added_no_data, prune_before=prune_before)

        # Identify any held BSE-only ISIN with no registry observation (insufficient history).
        known_registry_isins = {
            str(r["isin"]) for r in conn.execute("SELECT DISTINCT isin FROM bse_scrip_registry")
        }
        insufficient_history = sorted(
            h.isin for h in bse_only if h.isin not in known_registry_isins
        )

        return {
            "skipped": False,
            "data_date": latest_date.isoformat(),
            "bse_only_count": len(bse_only),
            "days_processed": days_processed,
            "prices_upserted": total_prices,
            "feed_rows_upserted": total_feed,
            "insufficient_history_isins": insufficient_history,
            "gap_errors": gap_errors,
        }
    finally:
        if own_client:
            client.close()
