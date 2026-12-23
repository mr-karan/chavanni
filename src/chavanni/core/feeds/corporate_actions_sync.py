"""Combined core corporate-action data sync job with independent exchange outcomes."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from typing import Any

import httpx

from chavanni.core.db.connect import write_tx
from chavanni.core.feeds.bse_bhavcopy import sync_bse_bhavcopy
from chavanni.core.feeds.corporate_actions_nse import (
    MAX_BACKFILL_SPAN_DAYS,
    backfill_nse_corporate_actions,
    sync_nse_corporate_actions,
)

SYNC_CORPORATE_ACTIONS_ENABLED_KEY = "sched_sync_corporate_actions_enabled"
BUILTIN_CA_PROPOSER_ENABLED_KEY = "builtin_ca_proposer_enabled"
NSE_CA_LAST_OK_KEY = "feed_state_nse_ca_last_ok"


class CorporateActionsPartialFailure(RuntimeError):
    """Raised when one exchange or the proposer fails while preserving structured partial summary."""

    def __init__(self, message: str, *, partial_summary: dict[str, Any]) -> None:
        super().__init__(message)
        self.partial_summary = partial_summary


def _record_nse_last_ok(conn: sqlite3.Connection, data_date: str) -> None:
    now = datetime.now(UTC).isoformat()
    payload = json.dumps({"data_date": data_date, "checked_at": now})
    with write_tx(conn):
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (NSE_CA_LAST_OK_KEY, payload, now),
        )


def latest_nse_ca_ok(conn: sqlite3.Connection) -> tuple[date | None, str | None]:
    """Return `(data_date, checked_at)` of the latest successful NSE corporate-action sync."""
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (NSE_CA_LAST_OK_KEY,)
    ).fetchone()
    if row is None or not row["value"]:
        return None, None
    try:
        parsed = json.loads(str(row["value"]))
    except ValueError:
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    raw_d = parsed.get("data_date")
    d: date | None = None
    if isinstance(raw_d, str) and raw_d:
        try:
            d = date.fromisoformat(raw_d[:10])
        except ValueError:
            d = None
    checked_at = str(parsed["checked_at"]) if parsed.get("checked_at") else None
    return d, checked_at


def corporate_actions_sync_enabled(conn: sqlite3.Connection) -> bool:
    from chavanni.core.settings import get_app_settings

    return get_app_settings(conn).get(SYNC_CORPORATE_ACTIONS_ENABLED_KEY, "false") == "true"


def sync_corporate_actions_data(
    conn: sqlite3.Connection,
    http: httpx.Client | None = None,
    *,
    as_of: date | None = None,
    require_consent: bool = True,
) -> dict[str, Any]:
    """Run NSE PR + conditional BSE bhavcopy sync, then built-in proposer if enabled.

    - Enforces opt-in consent (`sched_sync_corporate_actions_enabled == 'true'`) unless bypassed
      explicitly in tests.
    - Keeps NSE and BSE outcomes independent: if BSE fails after NSE succeeds, NSE rows stay
      committed and the proposer still runs over NSE observations before raising a clear error so
      Data Health surfaces `feed_error`.
    - Keeps download failures distinguishable from proposer failures.
    """
    if require_consent and not corporate_actions_sync_enabled(conn):
        return {
            "skipped": True,
            "reason": (
                "Corporate-action data sync is off; enable it in Settings -> Sync & Backups "
                "before downloading NSE/BSE files."
            ),
            "data_date": None,
        }

    nse_result: dict[str, Any] | None = None
    nse_error: str | None = None
    try:
        nse_result = sync_nse_corporate_actions(conn, http=http, as_of=as_of)
        if nse_result and nse_result.get("data_date"):
            _record_nse_last_ok(conn, str(nse_result["data_date"]))
    except Exception as exc:
        nse_error = f"{type(exc).__name__}: {exc}"

    bse_result: dict[str, Any] | None = None
    bse_error: str | None = None
    try:
        bse_result = sync_bse_bhavcopy(conn, http=http, as_of=as_of)
    except Exception as exc:
        bse_error = f"{type(exc).__name__}: {exc}"

    proposer_result: dict[str, Any] | None = None
    proposer_error: str | None = None
    from chavanni.core.settings import get_app_settings

    proposer_on = get_app_settings(conn).get(BUILTIN_CA_PROPOSER_ENABLED_KEY, "true") == "true"
    if proposer_on and (nse_result is not None or (bse_result is not None and not bse_result.get("skipped"))):
        try:
            from chavanni.core.extensions.corporate_action_proposer import (
                run_corporate_action_proposer,
            )

            proposer_result = run_corporate_action_proposer(conn, as_of=as_of)
        except Exception as exc:
            proposer_error = f"{type(exc).__name__}: {exc}"
    elif not proposer_on:
        proposer_result = {
            "skipped": True,
            "reason": "Built-in corporate-action proposer is off in Settings -> Extensions.",
        }

    nse_data_date = str(nse_result["data_date"]) if nse_result and nse_result.get("data_date") else None
    data_date: str | None = nse_data_date
    if data_date is None and bse_result and bse_result.get("data_date"):
        data_date = str(bse_result["data_date"])

    errors: list[str] = []
    if nse_error:
        errors.append(f"NSE download failed: {nse_error}")
    if bse_error:
        errors.append(f"BSE download failed: {bse_error}")
    if proposer_error:
        errors.append(f"Built-in proposer failed: {proposer_error}")

    summary_payload: dict[str, Any] = {
        "skipped": False,
        "data_date": data_date,
        "nse_ok": nse_error is None,
        "nse_data_date": nse_data_date,
        "nse_error": nse_error,
        "bse_error": bse_error,
        "proposer_error": proposer_error,
        "nse": nse_result,
        "bse": bse_result,
        "proposer": proposer_result,
    }

    if errors:
        raise CorporateActionsPartialFailure("; ".join(errors), partial_summary=summary_payload)

    return summary_payload


def run_corporate_actions_backfill(
    conn: sqlite3.Connection,
    start_date: date,
    end_date: date,
    http: httpx.Client | None = None,
    *,
    delay_seconds: float = 0.0,
    max_span_days: int | None = MAX_BACKFILL_SPAN_DAYS,
    require_consent: bool = True,
) -> dict[str, Any]:
    """Owner-started historical NSE PR backfill + optional built-in proposer run.

    Enforces `sched_sync_corporate_actions_enabled == 'true'` and never overwrites daily `data_date`.
    """
    if require_consent and not corporate_actions_sync_enabled(conn):
        raise RuntimeError(
            "Corporate-action data sync is off; enable it in Settings -> Sync & Backups "
            "before backfilling exchange history."
        )
    res = backfill_nse_corporate_actions(
        conn,
        start_date,
        end_date,
        http=http,
        delay_seconds=delay_seconds,
        max_span_days=max_span_days,
    )
    from chavanni.core.settings import get_app_settings

    if get_app_settings(conn).get(BUILTIN_CA_PROPOSER_ENABLED_KEY, "true") == "true":
        from chavanni.core.extensions.corporate_action_proposer import (
            run_corporate_action_proposer,
        )

        res["proposer"] = run_corporate_action_proposer(conn)
    return res
