"""Corporate-action data coverage summary (PAN-scopeable for MCP and Settings UI)."""

from __future__ import annotations

import sqlite3
from datetime import date
from typing import Any

from chavanni.core.clock import today_ist
from chavanni.core.feeds.bse_bhavcopy import held_equity_instruments, latest_nse_isin_membership
from chavanni.core.feeds.corporate_actions_sync import latest_nse_ca_ok
from chavanni.core.jobs import latest_feed_data_date


def _fmt_short_date(d: date) -> str:
    return f"{d.day} {d.strftime('%b')}"


def corporate_action_coverage(
    conn: sqlite3.Connection,
    *,
    allowed_pans: set[str] | None = None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Compute live corporate-action coverage across currently held equity/ETF shares."""
    held = held_equity_instruments(conn, as_of=as_of or today_ist(), allowed_pans=allowed_pans)
    nse_isins, nse_membership_date = latest_nse_isin_membership(conn)
    checked_through = latest_feed_data_date(conn, "sync-corporate-actions")

    from chavanni.core.settings import get_app_settings

    settings = get_app_settings(conn)
    sync_enabled = settings.get("sched_sync_corporate_actions_enabled", "false") == "true"
    proposer_enabled = settings.get("builtin_ca_proposer_enabled", "true") == "true"

    nse_official_count = 0
    bse_price_only_count = 0
    uncovered_count = 0

    if nse_isins:
        for h in held:
            if h.group_isins & nse_isins:
                nse_official_count += 1
            else:
                bse_price_only_count += 1
    else:
        uncovered_count = len(held)

    # For PAN-limited callers who hold no BSE-only shares, preserve NSE's successful daily
    # coverage date even if another PAN's conditional BSE sync failed.
    if allowed_pans is not None and bse_price_only_count == 0:
        nse_ok_date, _ = latest_nse_ca_ok(conn)
        if nse_ok_date is not None and (checked_through is None or nse_ok_date > checked_through):
            checked_through = nse_ok_date

    total_shares_checked = nse_official_count + bse_price_only_count if checked_through else 0

    if checked_through is None:
        if sync_enabled:
            summary_text = "Corporate-action data sync is on and has not completed a run yet."
        else:
            summary_text = "Corporate-action data sync is off and has not run yet."
    elif len(held) == 0:
        summary_text = f"Checked 0 shares to {_fmt_short_date(checked_through)}."
    elif not nse_isins:
        summary_text = (
            f"Corporate-action data synced to {_fmt_short_date(checked_through)}. "
            f"{uncovered_count} share{'s' if uncovered_count != 1 else ''} awaiting NSE listing match."
        )
    else:
        base = (
            f"Checked {total_shares_checked} share{'s' if total_shares_checked != 1 else ''} "
            f"to {_fmt_short_date(checked_through)}."
        )
        if bse_price_only_count > 0:
            base += (
                f" {bse_price_only_count} BSE-only "
                f"share{'s were' if bse_price_only_count != 1 else ' was'} checked by price only."
            )
        summary_text = base

    return {
        "total_shares_checked": total_shares_checked,
        "held_equity_count": len(held),
        "nse_official_count": nse_official_count,
        "bse_price_only_count": bse_price_only_count,
        "uncovered_count": uncovered_count,
        "checked_through": checked_through.isoformat() if checked_through else None,
        "nse_membership_date": nse_membership_date,
        "sync_enabled": sync_enabled,
        "proposer_enabled": proposer_enabled,
        "summary_text": summary_text,
    }
