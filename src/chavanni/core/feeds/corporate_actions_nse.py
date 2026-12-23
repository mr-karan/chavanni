"""NSE PR zip (`bc*.csv`) corporate-action data feed (stores facts; makes no proposal decisions)."""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from chavanni.core.clock import today_ist
from chavanni.core.db.connect import write_tx
from chavanni.core.feeds.nse_bhavcopy import (
    BROWSER_HEADERS,
    MAX_ZIP_UNCOMPRESSED,
    BhavcopyRow,
    _extract_csv_from_zip,
    parse_bhavcopy_csv,
    record_nse_bhavcopy_membership,
)
from chavanni.core.feeds.nse_bhavcopy import _fetch_day as _fetch_nse_bhavcopy_day
from chavanni.core.ledger.isin_history import (
    clean_isin,
    stored_instrument_on_date,
    valid_isin_format,
)

NSE_PR_ZIP_URL = "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{dmy}.zip"
MAX_PR_ZIP_COMPRESSED = 25 * 1024 * 1024  # 25 MB cap
DEFAULT_CA_GAP_FILL_DAYS = 14
MAX_BACKFILL_SPAN_DAYS = 366

NO_DATA_DAYS_KEY = "feed_state_nse_ca_no_data_days"
COVERED_DAYS_KEY = "feed_state_nse_ca_covered_days"
EMPTY_RETRIES_KEY = "feed_state_nse_ca_empty_retries"
EMPTY_MAX_ATTEMPTS = 3

# Equity / ETF / SME series to keep; debt/bond/block series are ignored.
ALLOWED_EQUITY_SERIES = frozenset({"EQ", "BE", "BZ", "SM", "ST"})
_SERIES_PRIORITY: dict[str, int] = {"EQ": 0, "BE": 1, "SM": 2, "ST": 3, "BZ": 4}

_BC_FILENAME_EXACT_RE = re.compile(r"^bc\d{6}\.csv$", re.IGNORECASE)
_BC_FILENAME_FALLBACK_RE = re.compile(r"^bc.*\.csv$", re.IGNORECASE)

# Structural action detectors (case-insensitive).
_SPLIT_RE = re.compile(
    r"\b(?:FV\s*SPLT|FVSPLT|FACE\s+VALUE\s+SPLIT|SUB[-\s]?DIVISION|SPLIT|CONSOLIDATION)\b",
    re.IGNORECASE,
)
_BONUS_RE = re.compile(r"\bBONUS\b", re.IGNORECASE)
_DEMERGER_RE = re.compile(r"\b(?:DEMERGER|DE-MERGER|SPIN[-\s]?OFF|SPINOFF)\b", re.IGNORECASE)
_MERGER_RE = re.compile(r"\b(?:MERGER|AMALGAMATION)\b", re.IGNORECASE)
_RIGHTS_RE = re.compile(r"\b(?:RIGHTS?\s+ISSUE|RIGHTS\b|\bRGTS\b)", re.IGNORECASE)
_CAP_RED_RE = re.compile(
    r"\b(?:CAPITAL\s+REDUCTION|REDUCTION\s+OF\s+CAPITAL|FACE\s+VALUE\s+REDUCTION)\b",
    re.IGNORECASE,
)

# Purely routine clauses that can be skipped ONLY when the entire purpose consists of them.
_ROUTINE_CLAUSE_RE = re.compile(
    r"^(?:"
    r"(?:INTERIM|FINAL|SPECIAL|ANNUAL)?\s*DIVIDEND\b.*"
    r"|DIV\b.*"
    r"|AGM\b.*"
    r"|EGM\b.*"
    r"|ANNUAL\s+GENERAL\s+MEETING\b.*"
    r"|EXTRA[-\s]?ORDINARY\s+GENERAL\s+MEETING\b.*"
    r"|BOOK\s+CLOSURE\b.*"
    r"|INTEREST\s+PAYMENT\b.*"
    r"|INTEREST\b.*"
    r"|E[-\s]?VOTING\b.*"
    r"|REDEMPTION\b.*"
    r"|BUY\s*BACK\b.*"
    r"|BUYBACK\b.*"
    r"|RECORD\s+DATE\s+FOR\s+(?:DIVIDEND|INTEREST)\b.*"
    r")$",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"\s*(?:/|;|,|\band\b|\+)\s*", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class NseBcRow:
    trade_date: date
    symbol: str
    series: str
    ex_date: date
    record_date: date | None
    raw_purpose: str
    event_category: str


def parse_nse_ca_date(raw: str | None) -> date | None:
    """Parse NSE `bc` CSV date supporting DD/MM/YYYY, YYYY-MM-DD, DD-MMM-YYYY, and DD-MM-YYYY."""
    text = (raw or "").strip()
    if not text or text.upper() in ("-", "--", "NIL", "N/A", "NA", "NULL"):
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized NSE corporate-action date format: {raw!r}")


def _is_purely_routine_purpose(purpose: str) -> bool:
    """True only when every clause in `purpose` is a routine dividend/AGM/EGM/interest notice."""
    text = purpose.strip()
    if not text:
        return True
    # Any structural keyword anywhere in the text must NEVER be filtered out.
    if (
        _SPLIT_RE.search(text)
        or _BONUS_RE.search(text)
        or _DEMERGER_RE.search(text)
        or _MERGER_RE.search(text)
        or _RIGHTS_RE.search(text)
        or _CAP_RED_RE.search(text)
    ):
        return False
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    if not clauses:
        return True
    return all(_ROUTINE_CLAUSE_RE.match(c) is not None for c in clauses)


def classify_nse_purpose(purpose: str) -> str:
    """Tag a structural NSE `bc` purpose string without making proposal decisions."""
    has_split = _SPLIT_RE.search(purpose) is not None
    has_bonus = _BONUS_RE.search(purpose) is not None
    if has_split and has_bonus:
        return "split_and_bonus"
    if has_split:
        return "split"
    if has_bonus:
        return "bonus"
    if _DEMERGER_RE.search(purpose) is not None:
        return "demerger"
    if _MERGER_RE.search(purpose) is not None:
        return "merger"
    if _RIGHTS_RE.search(purpose) is not None:
        return "rights"
    if _CAP_RED_RE.search(purpose) is not None:
        return "capital_reduction"
    return "other_unparsed"


def extract_bc_csv_from_pr_zip(zip_bytes: bytes) -> tuple[str, str]:
    """Extract `(csv_filename, csv_text)` for `bc*.csv` from an NSE `PR<DDMMYY>.zip` bundle.

    Raises `ValueError` if the zip is oversized, corrupt, encrypted, or missing `bc*.csv`.
    """
    if len(zip_bytes) > MAX_PR_ZIP_COMPRESSED:
        raise ValueError(
            f"NSE PR zip exceeds {MAX_PR_ZIP_COMPRESSED // (1024 * 1024)} MB safety limit."
        )
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupt NSE PR zip archive: {exc}") from exc

    with zf_ctx as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        exact = [
            info
            for info in infos
            if _BC_FILENAME_EXACT_RE.match(info.filename.rsplit("/", 1)[-1])
        ]
        candidates = exact or [
            info
            for info in infos
            if _BC_FILENAME_FALLBACK_RE.match(info.filename.rsplit("/", 1)[-1])
        ]
        if not candidates:
            raise ValueError(
                "NSE PR zip archive does not contain a bc*.csv corporate-action file."
            )
        target = candidates[0]
        if target.flag_bits & 0x1:
            raise ValueError(f"NSE PR zip entry '{target.filename}' is encrypted.")
        if target.file_size > MAX_ZIP_UNCOMPRESSED:
            raise ValueError(
                f"NSE PR zip entry '{target.filename}' exceeds uncompressed safety limit."
            )
        raw = zf.read(target.filename)
        if len(raw) > MAX_ZIP_UNCOMPRESSED:
            raise ValueError(
                f"NSE PR zip entry '{target.filename}' exceeds uncompressed safety limit."
            )
        return target.filename.rsplit("/", 1)[-1], raw.decode("utf-8-sig", errors="replace")


def parse_nse_bc_csv(text: str, *, trade_date: date) -> list[NseBcRow]:
    """Parse NSE `bc*.csv` text into structural `NseBcRow` entries.

    Raises `ValueError` loudly if required headers are missing or a structural row has an
    unparseable ex-date. Does NOT collapse repeated series before bundle-date ISIN matching.
    """
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("NSE bc CSV is empty or missing header row.")
    header_map: dict[str, str] = {
        str(col).strip().upper(): col for col in reader.fieldnames if col is not None
    }
    symbol_col = header_map.get("SYMBOL")
    series_col = header_map.get("SERIES")
    purpose_col = header_map.get("PURPOSE")
    ex_dt_col = header_map.get("EX_DT") or header_map.get("EX_DATE") or header_map.get("EXDATE")
    rec_dt_col = header_map.get("RECORD_DT") or header_map.get("RECORD_DATE")

    missing = []
    if not symbol_col:
        missing.append("SYMBOL")
    if not series_col:
        missing.append("SERIES")
    if not purpose_col:
        missing.append("PURPOSE")
    if not ex_dt_col:
        missing.append("EX_DT")
    if missing:
        raise ValueError(
            f"NSE bc CSV is missing required column(s): {', '.join(missing)}. "
            "NSE may have changed the PR file layout."
        )

    out: list[NseBcRow] = []
    for raw in reader:
        symbol = str(raw.get(symbol_col) or "").strip().upper()
        series = str(raw.get(series_col) or "").strip().upper()
        purpose = " ".join(str(raw.get(purpose_col) or "").split())
        if not symbol or not purpose:
            continue
        if series not in ALLOWED_EQUITY_SERIES:
            continue
        if _is_purely_routine_purpose(purpose):
            continue
        ex_date = parse_nse_ca_date(raw.get(ex_dt_col))
        if ex_date is None:
            # Structural announcement without an ex-date yet (e.g. board meeting / pending date).
            continue
        record_date = parse_nse_ca_date(raw.get(rec_dt_col)) if rec_dt_col else None
        out.append(
            NseBcRow(
                trade_date=trade_date,
                symbol=symbol,
                series=series,
                ex_date=ex_date,
                record_date=record_date,
                raw_purpose=purpose,
                event_category=classify_nse_purpose(purpose),
            )
        )
    return out


def _fetch_pr_zip_day(client: httpx.Client, d: date) -> httpx.Response:
    url = NSE_PR_ZIP_URL.format(dmy=d.strftime("%d%m%y"))
    return client.get(url, headers=BROWSER_HEADERS)


def _fetch_bundle_bhavcopy(
    client: httpx.Client, d: date
) -> tuple[list[BhavcopyRow], str | None]:
    """Fetch and parse NSE UDiFF bhavcopy for `d` to resolve `(symbol, series) -> ISIN`."""
    try:
        resp = _fetch_nse_bhavcopy_day(client, d)
    except httpx.HTTPError as exc:
        return [], f"{type(exc).__name__}: {exc}"
    if resp.status_code != 200 or len(resp.content) <= 100:
        return [], f"HTTP {resp.status_code}"
    try:
        csv_text = _extract_csv_from_zip(resp.content)
        rows = parse_bhavcopy_csv(csv_text)
        return rows, None
    except (zipfile.BadZipFile, ValueError) as exc:
        return [], str(exc)


def _dated_instrument_isin_for_symbol(
    conn: sqlite3.Connection, symbol: str, on_date: date
) -> str | None:
    """Fallback dated ISIN lookup from `instruments` using `stored_instrument_on_date`."""
    rows = conn.execute(
        """
        SELECT id, isin FROM instruments
        WHERE upper(trim(coalesce(ticker, ''))) = ?
          AND kind IN ('equity', 'etf')
          AND isin IS NOT NULL AND trim(isin) != ''
        ORDER BY id ASC
        """,
        (symbol.upper(),),
    ).fetchall()
    resolved_isins: set[str] = set()
    for r in rows:
        dated_id = stored_instrument_on_date(conn, int(r["id"]), on_date)
        drow = conn.execute("SELECT isin FROM instruments WHERE id = ?", (dated_id,)).fetchone()
        if drow is not None and drow["isin"]:
            cleaned = clean_isin(str(drow["isin"]))
            if valid_isin_format(cleaned):
                resolved_isins.add(cleaned)
    if len(resolved_isins) == 1:
        return next(iter(resolved_isins))
    return None


def _resolve_and_store_bc_rows(
    conn: sqlite3.Connection,
    bc_rows: list[NseBcRow],
    *,
    trade_date: date,
    source_file: str,
    source_url: str,
    bhavcopy_rows: list[BhavcopyRow] | None = None,
    in_tx: bool = False,
) -> dict[str, int]:
    """Resolve `(symbol, series) -> ISIN` using bundle-date bhavcopy, collapse agreed series, and upsert."""
    by_sym_series: dict[tuple[str, str], BhavcopyRow] = {}
    by_sym: dict[str, list[BhavcopyRow]] = {}
    if bhavcopy_rows:
        for br in bhavcopy_rows:
            by_sym_series[(br.symbol, br.series)] = br
            by_sym.setdefault(br.symbol, []).append(br)

    # Step 1: Resolve each bc row BEFORE deduplicating repeated series.
    resolved_entries: list[tuple[NseBcRow, str | None, str | None, BhavcopyRow | None, str]] = []
    for row in bc_rows:
        bhav_match = by_sym_series.get((row.symbol, row.series))
        match_method = "bundle_bhavcopy_exact"
        resolved_isin: str | None = bhav_match.isin if bhav_match is not None else None

        if resolved_isin is None and row.symbol in by_sym:
            eq_candidates = {
                br.isin for br in by_sym[row.symbol] if br.series in ALLOWED_EQUITY_SERIES
            }
            if len(eq_candidates) == 1:
                resolved_isin = next(iter(eq_candidates))
                bhav_match = next(
                    br for br in by_sym[row.symbol] if br.isin == resolved_isin
                )
                match_method = "bundle_bhavcopy_symbol"

        if resolved_isin is None:
            resolved_isin = _dated_instrument_isin_for_symbol(conn, row.symbol, row.ex_date)
            match_method = "instruments_dated" if resolved_isin else "unresolved"

        # Dated ISIN transition check around ex_date:
        # If this observation is on/after ex_date and resolves to `resolved_isin`, check whether
        # an earlier observation for the same (symbol, series) before ex_date (or a held instrument
        # on ex_date - 1) had a different ISIN.
        old_isin = resolved_isin
        new_isin: str | None = None
        if resolved_isin is not None and trade_date >= row.ex_date:
            prior_feed = conn.execute(
                """
                SELECT isin FROM corporate_action_feed
                WHERE source = 'nse_pr_bc'
                  AND symbol = ?
                  AND series = ?
                  AND trade_date < ?
                  AND isin IS NOT NULL
                  AND isin != ?
                ORDER BY trade_date DESC, id DESC
                LIMIT 1
                """,
                (row.symbol, row.series, row.ex_date.isoformat(), resolved_isin),
            ).fetchone()
            if prior_feed is not None and prior_feed["isin"]:
                old_isin = str(prior_feed["isin"])
                new_isin = resolved_isin
            else:
                pre_ex_isin = _dated_instrument_isin_for_symbol(
                    conn, row.symbol, row.ex_date - timedelta(days=1)
                )
                if pre_ex_isin is not None and pre_ex_isin != resolved_isin:
                    old_isin = pre_ex_isin
                    new_isin = resolved_isin

        resolved_entries.append((row, old_isin, new_isin, bhav_match, match_method))

    # Step 2: Collapse repeated series ONLY when resolved identities (isin, new_isin) agree.
    grouped: dict[
        tuple[str, str, str, str, str],
        list[tuple[NseBcRow, str | None, str | None, BhavcopyRow | None, str]],
    ] = {}
    for entry in resolved_entries:
        row, old_isin, new_isin, _br, _method = entry
        norm_purpose = " ".join(row.raw_purpose.upper().split())
        gkey = (
            row.symbol,
            row.ex_date.isoformat(),
            norm_purpose,
            old_isin or "",
            new_isin or "",
        )
        grouped.setdefault(gkey, []).append(entry)

    now = datetime.now(UTC).isoformat()
    upserted = 0
    resolved_count = 0

    def _apply() -> None:
        nonlocal upserted, resolved_count
        if bhavcopy_rows:
            record_nse_bhavcopy_membership(conn, bhavcopy_rows, in_tx=True)
        for entries in grouped.values():
            entries.sort(key=lambda e: (_SERIES_PRIORITY.get(e[0].series, 99), e[0].series))
            primary_row, old_isin, new_isin, bhav_match, match_method = entries[0]
            deduped_series = [e[0].series for e in entries[1:]]
            if old_isin is not None:
                resolved_count += 1
            detail: dict[str, Any] = {
                "isin_match_method": match_method,
                "original_series": [e[0].series for e in entries],
            }
            if deduped_series:
                detail["deduped_series"] = deduped_series
            # Only store bhavcopy prices on the actual ex-date so pre-ex announcement days
            # (~1.0x price ratio) are never mistaken for ex-date price evidence.
            is_ex_day = trade_date == primary_row.ex_date
            prev_close_str = (
                str(bhav_match.prev_close)
                if is_ex_day and bhav_match is not None and bhav_match.prev_close is not None
                else None
            )
            close_price_str = (
                str(bhav_match.close_price) if is_ex_day and bhav_match is not None else None
            )
            conn.execute(
                """
                INSERT INTO corporate_action_feed (
                    source, exchange, trade_date, ex_date, record_date,
                    symbol, series, scrip_code, isin, new_isin,
                    raw_purpose, event_category, prev_close, close_price,
                    source_file, source_url, fetched_at, detail_json
                ) VALUES (
                    'nse_pr_bc', 'NSE', ?, ?, ?,
                    ?, ?, NULL, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                ON CONFLICT(
                    source, exchange, ex_date, symbol, series,
                    COALESCE(scrip_code, ''), COALESCE(isin, ''), COALESCE(new_isin, ''), raw_purpose
                ) DO UPDATE SET
                    trade_date = CASE
                        WHEN corporate_action_feed.trade_date = corporate_action_feed.ex_date
                        THEN corporate_action_feed.trade_date
                        WHEN excluded.trade_date >= corporate_action_feed.trade_date
                        THEN excluded.trade_date ELSE corporate_action_feed.trade_date
                    END,
                    record_date = COALESCE(excluded.record_date, corporate_action_feed.record_date),
                    event_category = excluded.event_category,
                    prev_close = COALESCE(excluded.prev_close, corporate_action_feed.prev_close),
                    close_price = COALESCE(excluded.close_price, corporate_action_feed.close_price),
                    source_file = CASE
                        WHEN (excluded.record_date IS NOT NULL AND excluded.record_date IS NOT corporate_action_feed.record_date)
                          OR (excluded.prev_close IS NOT NULL AND excluded.prev_close IS NOT corporate_action_feed.prev_close)
                          OR (excluded.close_price IS NOT NULL AND excluded.close_price IS NOT corporate_action_feed.close_price)
                        THEN excluded.source_file
                        ELSE corporate_action_feed.source_file
                    END,
                    source_url = CASE
                        WHEN (excluded.record_date IS NOT NULL AND excluded.record_date IS NOT corporate_action_feed.record_date)
                          OR (excluded.prev_close IS NOT NULL AND excluded.prev_close IS NOT corporate_action_feed.prev_close)
                          OR (excluded.close_price IS NOT NULL AND excluded.close_price IS NOT corporate_action_feed.close_price)
                        THEN excluded.source_url
                        ELSE corporate_action_feed.source_url
                    END,
                    fetched_at = excluded.fetched_at,
                    detail_json = excluded.detail_json
                """,
                (
                    trade_date.isoformat(),
                    primary_row.ex_date.isoformat(),
                    primary_row.record_date.isoformat() if primary_row.record_date else None,
                    primary_row.symbol,
                    primary_row.series,
                    old_isin,
                    new_isin,
                    primary_row.raw_purpose,
                    primary_row.event_category,
                    prev_close_str,
                    close_price_str,
                    source_file,
                    source_url,
                    now,
                    json.dumps(detail, sort_keys=True),
                ),
            )
            upserted += 1

    if in_tx:
        _apply()
    else:
        with write_tx(conn):
            _apply()
    return {"rows_upserted": upserted, "rows_resolved": resolved_count}


def _load_date_set(conn: sqlite3.Connection, key: str) -> set[str]:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    if not row or not row["value"]:
        return set()
    try:
        parsed = json.loads(str(row["value"]))
    except ValueError:
        return set()
    return {str(d) for d in parsed if isinstance(d, str)} if isinstance(parsed, list) else set()


def _save_date_set(
    conn: sqlite3.Connection,
    key: str,
    add_days: set[str],
    *,
    prune_before: str | None = None,
) -> None:
    if not add_days and prune_before is None:
        return
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        current = _load_date_set(conn, key)
        current.update(add_days)
        if prune_before is not None:
            current = {d for d in current if d >= prune_before}
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, json.dumps(sorted(current)), now),
        )


def ingest_nse_pr_zip_bytes(
    conn: sqlite3.Connection,
    *,
    trade_date: date,
    pr_zip_bytes: bytes,
    bhavcopy_rows: list[BhavcopyRow] | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Parse an NSE PR zip in memory and store resolved structural rows in `corporate_action_feed`."""
    bc_filename, csv_text = extract_bc_csv_from_pr_zip(pr_zip_bytes)
    bc_rows = parse_nse_bc_csv(csv_text, trade_date=trade_date)
    url = source_url or NSE_PR_ZIP_URL.format(dmy=trade_date.strftime("%d%m%y"))
    source_file = f"PR{trade_date.strftime('%d%m%y')}.zip/{bc_filename}"
    stats = _resolve_and_store_bc_rows(
        conn,
        bc_rows,
        trade_date=trade_date,
        source_file=source_file,
        source_url=url,
        bhavcopy_rows=bhavcopy_rows,
    )
    return {
        "trade_date": trade_date.isoformat(),
        "source_file": source_file,
        "parsed_rows": len(bc_rows),
        **stats,
    }


def sync_nse_corporate_actions(
    conn: sqlite3.Connection,
    http: httpx.Client | None = None,
    *,
    as_of: date | None = None,
    max_lookback_days: int = 7,
    gap_fill_days: int = DEFAULT_CA_GAP_FILL_DAYS,
) -> dict[str, Any]:
    """Download the latest NSE PR zip + bundle-date bhavcopy, store rows, and fill recent gaps.

    Never marks an unpublished current-day 404 as a holiday; raises loudly on HTTP 403/5xx,
    missing `bc*.csv`, or altered headers.
    """
    target_date = as_of or today_ist()
    own_client = http is None
    client = http or httpx.Client(timeout=30.0, follow_redirects=True, headers=BROWSER_HEADERS)

    latest_date: date | None = None
    latest_zip: bytes | None = None
    latest_url: str = ""
    http_errors: list[str] = []

    try:
        for delta in range(max_lookback_days + 1):
            d = target_date - timedelta(days=delta)
            if d.weekday() >= 5:
                continue
            resp = _fetch_pr_zip_day(client, d)
            if resp.status_code == 404:
                continue
            if resp.status_code != 200:
                http_errors.append(f"{d.isoformat()}: HTTP {resp.status_code}")
                raise RuntimeError(
                    f"NSE PR corporate-action download failed for {d.isoformat()} "
                    f"(HTTP {resp.status_code})."
                )
            if len(resp.content) <= 100:
                raise ValueError(
                    f"NSE PR zip for {d.isoformat()} is unexpectedly empty ({len(resp.content)} bytes)."
                )
            latest_date = d
            latest_zip = resp.content
            latest_url = NSE_PR_ZIP_URL.format(dmy=d.strftime("%d%m%y"))
            break

        if latest_date is None or latest_zip is None:
            raise RuntimeError(
                f"Could not download NSE PR corporate-action archive within {max_lookback_days} "
                f"days of {target_date.isoformat()}."
            )

        # Gap-fill recent weekdays strictly BEFORE latest_date FIRST (strictly oldest-first),
        # then ingest latest_date LAST so prior_feed ISIN-transition detection on ex_date sees
        # ex_date - 1 before ex_date!
        no_data = _load_date_set(conn, NO_DATA_DAYS_KEY)
        covered = _load_date_set(conn, COVERED_DAYS_KEY)
        added_no_data: set[str] = set()
        added_covered: set[str] = {latest_date.isoformat()}
        gaps_filled: list[str] = []
        gap_errors: list[str] = []
        total_rows_upserted = 0

        window_start = latest_date - timedelta(days=gap_fill_days)
        d = window_start
        while d < latest_date:
            day = d
            d += timedelta(days=1)
            key = day.isoformat()
            if day.weekday() >= 5 or key in no_data or key in covered:
                continue
            try:
                resp = _fetch_pr_zip_day(client, day)
            except httpx.HTTPError as exc:
                gap_errors.append(f"{key}: {type(exc).__name__}")
                continue
            if resp.status_code == 404:
                # Strictly before latest_date: safe to record as a market holiday.
                added_no_data.add(key)
                no_data.add(key)
                continue
            if resp.status_code != 200:
                gap_errors.append(f"{key}: HTTP {resp.status_code}")
                continue
            try:
                day_bhav, _ = _fetch_bundle_bhavcopy(client, day)
                day_res = ingest_nse_pr_zip_bytes(
                    conn,
                    trade_date=day,
                    pr_zip_bytes=resp.content,
                    bhavcopy_rows=day_bhav,
                )
                total_rows_upserted += int(day_res["rows_upserted"])
                added_covered.add(key)
                gaps_filled.append(key)
            except ValueError as exc:
                gap_errors.append(f"{key}: {exc}")

        # Ingest latest_date last (after all prior gap days) so ISIN transitions resolve cleanly.
        latest_bhav, bhav_err = _fetch_bundle_bhavcopy(client, latest_date)
        latest_res = ingest_nse_pr_zip_bytes(
            conn,
            trade_date=latest_date,
            pr_zip_bytes=latest_zip,
            bhavcopy_rows=latest_bhav,
            source_url=latest_url,
        )
        total_rows_upserted += int(latest_res["rows_upserted"])

        prune_before = (latest_date - timedelta(days=max(gap_fill_days, 366))).isoformat()
        _save_date_set(conn, NO_DATA_DAYS_KEY, added_no_data, prune_before=prune_before)
        _save_date_set(conn, COVERED_DAYS_KEY, added_covered, prune_before=prune_before)

        return {
            "data_date": latest_date.isoformat(),
            "trade_date": latest_date.isoformat(),
            "source_file": latest_res["source_file"],
            "parsed_rows": latest_res["parsed_rows"],
            "rows_upserted": total_rows_upserted,
            "rows_resolved": latest_res["rows_resolved"],
            "bhavcopy_matched": bool(latest_bhav),
            "bhavcopy_warning": bhav_err,
            "gaps_filled": gaps_filled,
            "gap_errors": gap_errors,
        }
    finally:
        if own_client:
            client.close()


def backfill_nse_corporate_actions(
    conn: sqlite3.Connection,
    start_date: date,
    end_date: date,
    http: httpx.Client | None = None,
    *,
    delay_seconds: float = 0.0,
    max_span_days: int | None = MAX_BACKFILL_SPAN_DAYS,
) -> dict[str, Any]:
    """Owner-started historical backfill of NSE PR `bc*.csv` archives (oldest-first).

    Does NOT set a daily coverage `data_date` so historical backfills never overwrite current
    daily sync coverage.
    """
    if start_date > end_date:
        raise ValueError("start_date must be on or before end_date.")
    today = today_ist()
    if end_date > today:
        end_date = today
    if max_span_days is not None and (end_date - start_date).days > max_span_days:
        raise ValueError(
            f"Backfill span exceeds {max_span_days} days; split into smaller date ranges."
        )

    no_data = _load_date_set(conn, NO_DATA_DAYS_KEY)
    covered = _load_date_set(conn, COVERED_DAYS_KEY)
    added_no_data: set[str] = set()
    added_covered: set[str] = set()

    days_fetched = 0
    days_skipped = 0
    rows_upserted = 0
    errors: list[str] = []

    own_client = http is None
    client = http or httpx.Client(timeout=30.0, follow_redirects=True, headers=BROWSER_HEADERS)
    try:
        d = start_date
        while d <= end_date:
            day = d
            d += timedelta(days=1)
            key = day.isoformat()
            if day.weekday() >= 5 or key in no_data or key in covered:
                days_skipped += 1
                continue
            try:
                resp = _fetch_pr_zip_day(client, day)
            except httpx.HTTPError as exc:
                errors.append(f"{key}: {type(exc).__name__}")
                continue
            if resp.status_code == 404:
                if day < today:
                    added_no_data.add(key)
                    no_data.add(key)
                continue
            if resp.status_code != 200:
                errors.append(f"{key}: HTTP {resp.status_code}")
                continue
            try:
                day_bhav, _ = _fetch_bundle_bhavcopy(client, day)
                res = ingest_nse_pr_zip_bytes(
                    conn,
                    trade_date=day,
                    pr_zip_bytes=resp.content,
                    bhavcopy_rows=day_bhav,
                )
                days_fetched += 1
                rows_upserted += int(res["rows_upserted"])
                added_covered.add(key)
            except ValueError as exc:
                errors.append(f"{key}: {exc}")
            if delay_seconds > 0:
                time.sleep(delay_seconds)
    finally:
        if own_client:
            client.close()

    _save_date_set(conn, NO_DATA_DAYS_KEY, added_no_data)
    _save_date_set(conn, COVERED_DAYS_KEY, added_covered)

    return {
        "backfill": True,
        "from_date": start_date.isoformat(),
        "to_date": end_date.isoformat(),
        "days_fetched": days_fetched,
        "days_skipped": days_skipped,
        "rows_upserted": rows_upserted,
        "errors": errors,
    }
