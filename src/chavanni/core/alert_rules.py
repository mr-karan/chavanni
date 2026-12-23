"""Fixed registry of 5 typed built-in alert rules (issue #214).

Zero expression parsing or dynamic code execution. All 5 rules run against one consistent
read-only ledger snapshot, then commit results in a short write transaction.
"""

from __future__ import annotations

import calendar
import fcntl
import json
import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from chavanni.core.alerts import (
    BUILTIN_SOURCE,
    SEVERITIES,
    AlertInput,
    AlertValidationError,
    ingest_alerts,
    mask_account_external_id,
    resolve_missing_builtin_alerts,
)
from chavanni.core.analytics.data_health import (
    _feed_stale_limit,
    _source_label,
    statement_source_limit_days,
)
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_ro, write_tx
from chavanni.core.feeds.nps import NPS_NAV_SOURCE
from chavanni.core.jobs import latest_feed_data_date, latest_feed_run
from chavanni.core.ledger.engine import (
    compute_holdings,
    fy_bounds,
    has_scope_events,
    indian_fy,
    load_ledger,
    replay_lots,
)
from chavanni.core.ledger.models import ImportCoverage, Ledger
from chavanni.core.ledger.quality import gains_report_quality
from chavanni.core.log_redaction import redact_text
from chavanni.core.permissions import ensure_private_dir, open_private_lock_file
from chavanni.core.secrets import mask_pan
from chavanni.core.settings import effective_staleness_days, get_app_settings
from chavanni.core.tax.gains import gains_unknown_figures, realized_gains

log = logging.getLogger(__name__)

RULE_IDS: tuple[str, ...] = (
    "ltcg_112a_headroom",
    "statement_stale",
    "price_feed_stale",
    "holding_concentration",
    "corporate_action_review",
)

SUPPORTED_PRICE_FEEDS: tuple[str, ...] = (
    "sync-nav",
    "sync-bhavcopy",
    "sync-benchmark",
)

_FEED_LABELS: dict[str, str] = {
    "sync-nav": "AMFI / NPS daily NAVs",
    "sync-bhavcopy": "NSE equity prices (bhavcopy)",
    "sync-benchmark": "Nifty 50 benchmark",
}

_RULE_METADATA: dict[str, dict[str, str]] = {
    "ltcg_112a_headroom": {
        "name": "112A headroom left",
        "description": "Alert when unused Section 112A LTCG tax-free headroom is above your threshold (e.g. from 1 March).",
    },
    "statement_stale": {
        "name": "Statement older than limit",
        "description": "Alert when an account's latest statement import age exceeds its staleness limit.",
    },
    "price_feed_stale": {
        "name": "Price feed stale",
        "description": "Alert when a market price or NAV feed's data date is older than its limit.",
    },
    "holding_concentration": {
        "name": "Holding concentration",
        "description": "Alert when a single holding exceeds your percentage limit of the portfolio.",
    },
    "corporate_action_review": {
        "name": "Corporate action waiting for review",
        "description": "Alert when a corporate action proposal or notice is waiting in Inbox → To review.",
    },
}

_MMDD_RE = re.compile(r"^(\d{2})-(\d{2})$")
_CORP_ACTION_OPS = frozenset({"corporate_action", "corporate_action_notice"})


def _fmt_inr(amount: Decimal) -> str:
    """Format a Decimal rupee amount in Indian comma grouping (whole rupees for concise alert copy)."""
    rounded = amount.quantize(Decimal("1"))
    neg = rounded < 0
    s = str(abs(int(rounded)))
    if len(s) <= 3:
        grouped = s
    else:
        last3 = s[-3:]
        rest = s[:-3]
        parts: list[str] = []
        while len(rest) > 2:
            parts.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            parts.append(rest)
        grouped = ",".join(reversed(parts)) + "," + last3
    return f"-{grouped}" if neg else grouped


def _person_label(ledger: Ledger, pan: str) -> str:
    info = ledger.pans.get(pan)
    if info and info.label and info.label.strip():
        return redact_text(info.label.strip())
    return mask_pan(pan)


def _safe_account_label(institution: str | None, external_id: str | None) -> str:
    inst = redact_text((institution or "").strip()) or "Account"
    masked = mask_account_external_id(external_id)
    return f"{inst} · {masked}" if masked else inst


def _mmdd_to_fy_date(mmdd: str, fy_start: date, fy_end: date) -> date:
    m = _MMDD_RE.fullmatch(mmdd.strip())
    if not m:
        raise AlertValidationError(f"Date '{mmdd}' must be in MM-DD format (e.g. '03-01').")
    month = int(m.group(1))
    day = int(m.group(2))
    if not (1 <= month <= 12):
        raise AlertValidationError(f"Invalid month in '{mmdd}'.")
    year = fy_start.year if month >= 4 else fy_end.year
    max_day = calendar.monthrange(year, month)[1]
    if month == 2 and day == 29 and max_day == 28:
        day = 28
    elif not (1 <= day <= max_day):
        raise AlertValidationError(f"Invalid day in '{mmdd}'.")
    return date(year, month, day)


def _validate_mmdd(raw: Any, field_name: str) -> str | None:
    if raw is None or str(raw).strip() == "":
        return None
    s = str(raw).strip()
    m = _MMDD_RE.fullmatch(s)
    if not m:
        raise AlertValidationError(f"{field_name} must be in MM-DD format (e.g. '03-01').")
    month = int(m.group(1))
    day = int(m.group(2))
    if not (1 <= month <= 12):
        raise AlertValidationError(f"Invalid month in {field_name}.")
    # Allow 02-29 in config; clamped to 02-28 on non-leap FYs.
    max_day = 29 if month == 2 else calendar.monthrange(2024, month)[1]
    if not (1 <= day <= max_day):
        raise AlertValidationError(f"Invalid day in {field_name}.")
    return f"{month:02d}-{day:02d}"


def validate_rule_config(rule_id: str, raw_config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize typed config for one of the 5 fixed built-in rules."""
    if rule_id not in RULE_IDS:
        raise AlertValidationError(f"Unknown alert rule '{rule_id}'.")

    if rule_id == "ltcg_112a_headroom":
        raw_min = raw_config.get("min_headroom_inr", "50000")
        try:
            min_val = Decimal(str(raw_min))
        except (InvalidOperation, ValueError) as exc:
            raise AlertValidationError("min_headroom_inr must be a valid number.") from exc
        if not min_val.is_finite() or min_val < Decimal("1") or min_val > Decimal("10000000"):
            raise AlertValidationError("min_headroom_inr must be between 1 and 10,000,000.")
        start_mmdd = _validate_mmdd(raw_config.get("window_start_mmdd"), "window_start_mmdd")
        end_mmdd = _validate_mmdd(raw_config.get("window_end_mmdd"), "window_end_mmdd")
        if end_mmdd is not None and start_mmdd is None:
            raise AlertValidationError("window_end_mmdd cannot be set without window_start_mmdd.")
        if start_mmdd is not None and end_mmdd is None:
            end_mmdd = "03-31"
        if start_mmdd is not None and end_mmdd is not None:
            fy_s, fy_e = fy_bounds("2025-26")
            d_start = _mmdd_to_fy_date(start_mmdd, fy_s, fy_e)
            d_end = _mmdd_to_fy_date(end_mmdd, fy_s, fy_e)
            if d_start > d_end:
                raise AlertValidationError(
                    "Date window start must be on or before end within the Indian financial year (Apr–Mar)."
                )
        return {
            "min_headroom_inr": str(min_val.normalize()),
            "window_start_mmdd": start_mmdd,
            "window_end_mmdd": end_mmdd,
        }

    if rule_id == "statement_stale":
        raw_days = raw_config.get("max_age_days")
        if raw_days is None or raw_days == "":
            days = None
        else:
            try:
                days = int(raw_days)
            except (TypeError, ValueError) as exc:
                raise AlertValidationError("max_age_days must be an integer or null.") from exc
            if not (1 <= days <= 3650):
                raise AlertValidationError("max_age_days must be between 1 and 3650.")
        return {"max_age_days": days}

    if rule_id == "price_feed_stale":
        raw_days = raw_config.get("max_age_days")
        if raw_days is None or raw_days == "":
            days = None
        else:
            try:
                days = int(raw_days)
            except (TypeError, ValueError) as exc:
                raise AlertValidationError("max_age_days must be an integer or null.") from exc
            if not (1 <= days <= 365):
                raise AlertValidationError("max_age_days must be between 1 and 365.")
        raw_feeds = raw_config.get("feeds", list(SUPPORTED_PRICE_FEEDS))
        if not isinstance(raw_feeds, list) or not raw_feeds:
            raise AlertValidationError("Select at least one price feed.")
        feeds: list[str] = []
        for f in raw_feeds:
            fs = str(f).strip()
            if fs not in SUPPORTED_PRICE_FEEDS:
                raise AlertValidationError(f"Unsupported price feed '{fs}'.")
            if fs not in feeds:
                feeds.append(fs)
        return {"max_age_days": days, "feeds": feeds}

    if rule_id == "holding_concentration":
        raw_pct = raw_config.get("max_pct", "25")
        try:
            pct = Decimal(str(raw_pct))
        except (InvalidOperation, ValueError) as exc:
            raise AlertValidationError("max_pct must be a valid number.") from exc
        if not pct.is_finite() or pct < Decimal("1") or pct > Decimal("99.9"):
            raise AlertValidationError("max_pct must be between 1 and 99.9.")
        scope = str(raw_config.get("scope", "family")).strip()
        if scope not in ("family", "per_pan"):
            raise AlertValidationError("scope must be 'family' or 'per_pan'.")
        return {"max_pct": str(pct.normalize()), "scope": scope}

    if rule_id == "corporate_action_review":
        return {}

    raise AlertValidationError(f"Unknown alert rule '{rule_id}'.")


def list_alert_rules(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM alert_rules").fetchall()
    by_id = {str(r["rule_id"]): r for r in rows}
    out: list[dict[str, Any]] = []
    for rid in RULE_IDS:
        r = by_id.get(rid)
        meta = _RULE_METADATA[rid]
        if r is None:
            continue
        try:
            cfg = json.loads(str(r["config_json"] or "{}"))
            if not isinstance(cfg, dict):
                cfg = {}
        except ValueError:
            cfg = {}
        out.append(
            {
                "rule_id": rid,
                "name": meta["name"],
                "description": meta["description"],
                "enabled": bool(r["enabled"]),
                "severity": str(r["severity"]),
                "config": cfg,
                "updated_at": str(r["updated_at"]),
            }
        )
    return out


def update_alert_rule(
    conn: sqlite3.Connection,
    rule_id: str,
    *,
    enabled: bool,
    severity: str,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    if rule_id not in RULE_IDS:
        raise KeyError(rule_id)
    if severity not in SEVERITIES:
        raise AlertValidationError(f"Invalid severity '{severity}'.")
    normalized = validate_rule_config(rule_id, config)
    now_iso = datetime.now(UTC).isoformat()
    with write_tx(conn):
        cur = conn.execute(
            """
            UPDATE alert_rules
            SET enabled = ?, severity = ?, config_json = ?, updated_at = ?
            WHERE rule_id = ?
            """,
            (1 if enabled else 0, severity, json.dumps(normalized, sort_keys=True), now_iso, rule_id),
        )
        if cur.rowcount == 0:
            raise KeyError(rule_id)
    for r in list_alert_rules(conn):
        if r["rule_id"] == rule_id:
            return r
    raise KeyError(rule_id)


# ---------------------------------------------------------------------------
# Individual Rule Evaluators (operating on one consistent read snapshot)
# ---------------------------------------------------------------------------


def _eval_ltcg_112a_headroom(
    ledger: Ledger,
    rep: Any,
    *,
    today: date,
    severity: str,
    cfg: Mapping[str, Any],
) -> list[AlertInput]:
    min_headroom = Decimal(str(cfg.get("min_headroom_inr", "50000")))
    current_fy = indian_fy(today)
    fy_start, fy_end = fy_bounds(current_fy)

    start_mmdd = cfg.get("window_start_mmdd")
    end_mmdd = cfg.get("window_end_mmdd")
    if start_mmdd:
        win_start = _mmdd_to_fy_date(str(start_mmdd), fy_start, fy_end)
        win_end = _mmdd_to_fy_date(str(end_mmdd or "03-31"), fy_start, fy_end)
        if not (win_start <= today <= win_end):
            return []

    out: list[AlertInput] = []
    for pan, pan_info in sorted(ledger.pans.items()):
        if not has_scope_events(ledger, pan=pan):
            continue
        pan_id = pan_info.pan_id
        if not pan_id:
            continue
        person = _person_label(ledger, pan)
        report = realized_gains(ledger, current_fy, pan, replay=rep)
        gains_q = gains_report_quality(ledger, report, pan_id=pan_id, tax=False)
        tax_q = gains_report_quality(ledger, report, pan_id=pan_id, tax=True)
        unknown = gains_unknown_figures(
            report,
            gains_quality_state=gains_q.state,
            tax_quality_state=tax_q.state,
        )
        dedup_key = f"ltcg_112a_headroom:{current_fy}:{pan_id}"
        link = f"/tax?pan_id={pan_id}"

        if (not report.totals_complete) or ("ltcg_112a_headroom" in unknown):
            if report.excluded_sales_count > 0:
                reason = (
                    f"{report.excluded_sales_count} sale(s) are missing cost, purchase date, "
                    "sale price, or an earlier purchase"
                )
            elif tax_q.state == "unknown":
                reason = "tax calculation quality is incomplete for this financial year"
            elif gains_q.state == "unknown":
                reason = "capital gains quality is incomplete for this financial year"
            else:
                reason = "required tax figures are incomplete"
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=dedup_key,
                    rule_id="ltcg_112a_headroom",
                    severity=severity,
                    title=f"112A headroom unknown for {person} (FY {current_fy})",
                    body=(
                        f"Section 112A LTCG headroom for {person} in FY {current_fy} cannot be "
                        f"calculated because {reason}. Open Tax to resolve missing details."
                    ),
                    link=link,
                    figure_unknown=True,
                )
            )
            continue

        if report.ltcg_112a_headroom > min_headroom:
            note_suffix = ""
            if report.estimate_note:
                note_suffix = " (Estimate; see Tax for details.)"
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=dedup_key,
                    rule_id="ltcg_112a_headroom",
                    severity=severity,
                    title=f"112A headroom left for {person} (FY {current_fy})",
                    body=(
                        f"{person} can realize up to ₹{_fmt_inr(report.ltcg_112a_headroom)} more "
                        f"Section 112A LTCG in FY {current_fy} without increasing estimated tax "
                        f"(above your ₹{_fmt_inr(min_headroom)} threshold).{note_suffix}"
                    ),
                    link=link,
                    figure_unknown=False,
                )
            )
    return out


def _eval_statement_stale(
    ledger: Ledger,
    *,
    limits: Mapping[str, int],
    today: date,
    severity: str,
    cfg: Mapping[str, Any],
) -> list[AlertInput]:
    override_days = cfg.get("max_age_days")
    grouped: dict[tuple[str, int], list[ImportCoverage]] = defaultdict(list)
    for cov in ledger.import_coverage:
        acc = ledger.accounts.get(cov.account_id)
        if acc is None:
            continue
        if acc.status == "superseded" or acc.superseded_by is not None:
            continue
        grouped[(cov.source_kind, cov.account_id)].append(cov)

    if not grouped:
        return []

    out: list[AlertInput] = []
    for (kind, account_id), covs in sorted(
        grouped.items(), key=lambda kv: (_source_label(kv[0][0]), kv[0][1])
    ):
        source_limit = statement_source_limit_days(kind, limits)
        if source_limit is None:
            continue
        limit = int(override_days) if override_days is not None else source_limit
        acc = ledger.accounts.get(account_id)
        if acc is None:
            continue
        source_label = _source_label(kind)
        acc_label = _safe_account_label(acc.institution, acc.external_id)

        # Strictly account-specific import dates (no cross-account fallback).
        import_dates = [c.import_date for c in covs if c.import_date is not None]
        last_import = max(import_dates) if import_dates else None

        if last_import is None:
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=f"statement_stale:{kind}:{account_id}",
                    rule_id="statement_stale",
                    severity=severity,
                    title=f"Statement import age unknown: {source_label}",
                    body=(
                        f"Could not determine statement import age for {source_label} "
                        f"({acc_label}) because no import date is recorded. Import a fresh "
                        "statement in Inbox."
                    ),
                    link="/inbox?tab=upload",
                    figure_unknown=True,
                )
            )
            continue

        age_days = (today - last_import).days
        if age_days > limit:
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=f"statement_stale:{kind}:{account_id}:{last_import.isoformat()}",
                    rule_id="statement_stale",
                    severity=severity,
                    title=f"Statement older than {limit} days: {source_label}",
                    body=(
                        f"{source_label} ({acc_label}) was last imported on "
                        f"{last_import.isoformat()} (import age {age_days} days, past the "
                        f"{limit}-day limit). Import a newer statement in Inbox."
                    ),
                    link="/inbox?tab=upload",
                    figure_unknown=False,
                )
            )
    return out


@dataclass(frozen=True, slots=True)
class _FeedSnapshot:
    data_dates: dict[str, date | None]
    amfi_data_date: date | None
    nps_data_date: date | None
    failed_jobs: set[str]
    nps_feed_enabled: bool


def _capture_feed_snapshot(conn: sqlite3.Connection, settings: Mapping[str, str]) -> _FeedSnapshot:
    data_dates: dict[str, date | None] = {}
    failed_jobs: set[str] = set()
    for job_name in SUPPORTED_PRICE_FEEDS:
        data_dates[job_name] = latest_feed_data_date(conn, job_name)
        run = latest_feed_run(conn, job_name)
        if run.status == "failed":
            failed_jobs.add(job_name)

    nps_run = latest_feed_run(conn, "sync-nps-nav")
    if nps_run.status == "failed":
        failed_jobs.add("sync-nps-nav")

    amfi_row = conn.execute(
        """
        SELECT MAX(p.as_of) AS d FROM prices p
        JOIN instruments i ON i.id = p.instrument_id
        WHERE i.kind = 'mutual_fund' AND p.source = 'amfi_nav'
        """
    ).fetchone()
    nps_row = conn.execute(
        """
        SELECT MAX(p.as_of) AS d FROM prices p
        JOIN instruments i ON i.id = p.instrument_id
        WHERE i.kind = 'nps' AND p.source = ?
        """,
        (NPS_NAV_SOURCE,),
    ).fetchone()
    nps_job_row = conn.execute(
        """
        SELECT summary FROM job_runs
        WHERE job_name = 'sync-nps-nav' AND status = 'ok'
        ORDER BY id DESC LIMIT 1
        """
    ).fetchone()

    def _parse_d(val: Any) -> date | None:
        if not val:
            return None
        try:
            return date.fromisoformat(str(val)[:10])
        except ValueError:
            return None

    nps_job_d: date | None = None
    if nps_job_row and nps_job_row["summary"]:
        try:
            nps_sum = json.loads(str(nps_job_row["summary"]))
            if isinstance(nps_sum, dict):
                nps_job_d = _parse_d(nps_sum.get("data_date"))
        except ValueError:
            nps_job_d = None

    nps_price_d = _parse_d(nps_row["d"] if nps_row else None)
    nps_candidates = [d for d in (nps_price_d, nps_job_d) if d is not None]
    nps_effective_d = max(nps_candidates) if nps_candidates else None

    return _FeedSnapshot(
        data_dates=data_dates,
        amfi_data_date=_parse_d(amfi_row["d"] if amfi_row else None),
        nps_data_date=nps_effective_d,
        failed_jobs=failed_jobs,
        nps_feed_enabled=settings.get("nps_nav_feed_enabled", "false") == "true",
    )


def _eval_price_feed_stale(
    holdings: list[Any],
    feed_snap: _FeedSnapshot,
    *,
    limits: Mapping[str, int],
    today: date,
    severity: str,
    cfg: Mapping[str, Any],
) -> list[AlertInput]:
    if not holdings:
        return []
    held_kinds = {h.kind for h in holdings}
    override_days = cfg.get("max_age_days")
    selected_feeds = [str(f) for f in cfg.get("feeds", list(SUPPORTED_PRICE_FEEDS))]

    out: list[AlertInput] = []

    def _check_one(
        *,
        job_name: str,
        sub_key: str,
        label: str,
        data_date: date | None,
    ) -> None:
        limit = int(override_days) if override_days is not None else _feed_stale_limit(job_name, limits)
        link = f"/inbox?tab=jobs&job={job_name}"
        failed_note = (
            " The latest sync attempt failed; open Settings → System to inspect diagnostics."
            if job_name in feed_snap.failed_jobs
            else ""
        )
        if data_date is None:
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=f"price_feed_stale:{sub_key}:none",
                    rule_id="price_feed_stale",
                    severity=severity,
                    title=f"Price feed data date unknown: {label}",
                    body=(
                        f"{label} has no recorded market data date yet, so staleness cannot be "
                        f"measured.{failed_note}"
                    ),
                    link=link,
                    figure_unknown=True,
                )
            )
            return
        age_days = (today - data_date).days
        if age_days > limit:
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=f"price_feed_stale:{sub_key}:{data_date.isoformat()}",
                    rule_id="price_feed_stale",
                    severity=severity,
                    title=f"Price feed stale: {label}",
                    body=(
                        f"{label} data is from {data_date.isoformat()} ({age_days} days old, "
                        f"past the {limit}-day limit).{failed_note}"
                    ),
                    link=link,
                    figure_unknown=False,
                )
            )

    for job_name in selected_feeds:
        if job_name == "sync-nav":
            has_mf = "mutual_fund" in held_kinds
            has_nps = "nps" in held_kinds and feed_snap.nps_feed_enabled
            if not has_mf and not has_nps:
                continue
            if has_mf and has_nps:
                # Check AMFI and NPS strictly independently (never fall back AMFI to merged sync-nav).
                _check_one(
                    job_name="sync-nav",
                    sub_key="sync-nav:amfi",
                    label="AMFI daily NAVs",
                    data_date=feed_snap.amfi_data_date,
                )
                nps_job = "sync-nps-nav" if "sync-nps-nav" in feed_snap.failed_jobs else "sync-nav"
                _check_one(
                    job_name=nps_job,
                    sub_key="sync-nav:nps",
                    label="NPS daily NAVs",
                    data_date=feed_snap.nps_data_date,
                )
            elif has_mf:
                _check_one(
                    job_name="sync-nav",
                    sub_key="sync-nav",
                    label="AMFI daily NAVs",
                    data_date=feed_snap.amfi_data_date or feed_snap.data_dates.get("sync-nav"),
                )
            else:
                nps_job = "sync-nps-nav" if "sync-nps-nav" in feed_snap.failed_jobs else "sync-nav"
                _check_one(
                    job_name=nps_job,
                    sub_key="sync-nav:nps",
                    label="NPS daily NAVs",
                    data_date=feed_snap.nps_data_date,
                )
        elif job_name == "sync-bhavcopy":
            if not (held_kinds & {"equity", "etf", "sgb"}):
                continue
            _check_one(
                job_name="sync-bhavcopy",
                sub_key="sync-bhavcopy",
                label=_FEED_LABELS["sync-bhavcopy"],
                data_date=feed_snap.data_dates.get("sync-bhavcopy"),
            )
        elif job_name == "sync-benchmark":
            _check_one(
                job_name="sync-benchmark",
                sub_key="sync-benchmark",
                label=_FEED_LABELS["sync-benchmark"],
                data_date=feed_snap.data_dates.get("sync-benchmark"),
            )
    return out


def _holding_valuation_incomplete(h: Any) -> bool:
    if h.market_value is None:
        return True
    note = str(h.quality_note or "").lower()
    if "balance may be incomplete" in note:
        return True
    return False


def _eval_holding_concentration(
    ledger: Ledger,
    rep: Any,
    family_holdings: list[Any],
    *,
    severity: str,
    cfg: Mapping[str, Any],
) -> list[AlertInput]:
    max_pct = Decimal(str(cfg.get("max_pct", "25")))
    scope = str(cfg.get("scope", "family"))

    scopes: list[tuple[str, str, str | None, list[Any]]] = []
    if scope == "per_pan":
        for pan, info in sorted(ledger.pans.items()):
            if not info.pan_id:
                continue
            h_list = compute_holdings(ledger, replay=rep, pan=pan)
            if h_list:
                scopes.append((info.pan_id, _person_label(ledger, pan), info.pan_id, h_list))
    else:
        if family_holdings:
            scopes.append(("family", "your portfolio", None, family_holdings))

    out: list[AlertInput] = []
    for scope_key, scope_label, pan_id, h_list in scopes:
        incomplete = [h for h in h_list if _holding_valuation_incomplete(h)]
        if incomplete:
            names = ", ".join(redact_text(str(h.name)) for h in incomplete[:3])
            more = f" and {len(incomplete) - 3} more" if len(incomplete) > 3 else ""
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=f"holding_concentration:{scope_key}:valuation_incomplete",
                    rule_id="holding_concentration",
                    severity=severity,
                    title=f"Holding concentration unknown ({scope_label})",
                    body=(
                        f"Portfolio weights for {scope_label} cannot be calculated because "
                        f"{len(incomplete)} holding(s) ({names}{more}) have no current price or "
                        "an incomplete balance. Sync prices or complete valuations in Data Health."
                    ),
                    link="/health",
                    figure_unknown=True,
                )
            )
            continue

        total_value = sum((h.market_value for h in h_list if h.market_value is not None), Decimal("0"))
        if total_value <= 0:
            out.append(
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key=f"holding_concentration:{scope_key}:valuation_incomplete",
                    rule_id="holding_concentration",
                    severity=severity,
                    title=f"Holding concentration unknown ({scope_label})",
                    body=(
                        f"Portfolio weights for {scope_label} cannot be calculated because total "
                        "portfolio value is zero or negative."
                    ),
                    link="/health",
                    figure_unknown=True,
                )
            )
            continue

        for h in h_list:
            mv = h.market_value
            if mv is None or mv <= 0:
                continue
            pct = (mv * Decimal("100")) / total_value
            if pct > max_pct:
                link = f"/holdings?instrument={h.instrument_id}"
                if pan_id:
                    link += f"&pan_id={pan_id}"
                h_name = redact_text(str(h.name))
                out.append(
                    AlertInput(
                        source=BUILTIN_SOURCE,
                        dedup_key=f"holding_concentration:{scope_key}:inst:{h.instrument_id}:gt{max_pct}",
                        rule_id="holding_concentration",
                        severity=severity,
                        title=f"Holding above {max_pct}% limit: {h_name}",
                        body=(
                            f"{h_name} is {pct:.1f}% of {scope_label} "
                            f"(₹{_fmt_inr(mv)} of ₹{_fmt_inr(total_value)}), above your "
                            f"{max_pct}% threshold."
                        ),
                        link=link,
                        figure_unknown=False,
                    )
                )
    return out


def _extract_review_ops(payload_json: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(payload_json or "{}")
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    ops: list[dict[str, Any]] = []
    top_ops = payload.get("operations")
    if isinstance(top_ops, list):
        ops.extend(op for op in top_ops if isinstance(op, dict))
    for key in ("choices", "options"):
        items = payload.get(key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict) and isinstance(entry.get("operations"), list):
                    ops.extend(op for op in entry["operations"] if isinstance(op, dict))
    return ops


def _eval_corporate_action_review(
    pending_review_rows: list[dict[str, Any]],
    *,
    severity: str,
) -> list[AlertInput]:
    out: list[AlertInput] = []
    for row in pending_review_rows:
        if row["kind"] != "change_set":
            continue
        ops = _extract_review_ops(row["payload_json"])
        op_kinds = {str(op.get("op") or "").lower() for op in ops}
        if not (op_kinds & _CORP_ACTION_OPS):
            continue

        item_id = int(row["id"])
        title_text = redact_text(str(row["title"] or "Corporate action"))
        summary_text = redact_text(str(row["summary"] or "").strip())
        producer_label = redact_text(str(row["producer_label"] or "Review queue"))
        created_date = str(row["created_at"] or "")[:10] or "recently"
        summary_part = f" ({summary_text})" if summary_text else ""

        is_notice_only = op_kinds == {"corporate_action_notice"}
        if is_notice_only:
            title = f"Corporate action needs details: {title_text}"
            body = (
                f"{producer_label} flagged {title_text}{summary_part} on {created_date}. "
                "Open Inbox → To review to inspect the notice and enter the details manually."
            )
        else:
            title = f"Corporate action waiting for review: {title_text}"
            body = (
                f"{producer_label} queued {title_text}{summary_part} on {created_date}. "
                "Open Inbox → To review to preview and approve or reject."
            )

        out.append(
            AlertInput(
                source=BUILTIN_SOURCE,
                dedup_key=f"corporate_action_review:item:{item_id}",
                rule_id="corporate_action_review",
                severity=severity,
                title=title,
                body=body,
                link="/inbox?tab=review",
                figure_unknown=False,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Snapshot-Isolated Rule Evaluation Runner
# ---------------------------------------------------------------------------


def evaluate_alert_rules(
    conn: sqlite3.Connection,
    config: Config,
    *,
    today: date | None = None,
    already_locked: bool = False,
) -> dict[str, int]:
    """Evaluate all enabled built-in alert rules against one consistent read snapshot.

    Serializes under `evaluate-alerts.lock` (unless `already_locked=True` from `jobs.py`),
    captures a consistent read-only snapshot, computes outside any DB transaction, and commits
    changes in short write transactions.
    """
    lock_fh = None
    if not already_locked:
        ensure_private_dir(config.locks_dir)
        lock_fh = open_private_lock_file(config.locks_dir / "evaluate-alerts.lock", "w")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

    try:
        eval_today = today or today_ist()

        # 1. Capture one consistent read snapshot (following ledger/cache.py pattern).
        ro = connect_ro(config.db_path)
        try:
            ro.execute("BEGIN")
            try:
                rules_rows = [dict(r) for r in ro.execute("SELECT * FROM alert_rules").fetchall()]
                settings = get_app_settings(ro)
                limits = effective_staleness_days(ro, config)
                ledger = load_ledger(ro, as_of=eval_today)
                feed_snap = _capture_feed_snapshot(ro, settings)
                pending_review_rows = [
                    dict(r)
                    for r in ro.execute(
                        """
                        SELECT id, kind, producer_label, title, summary, payload_json, created_at
                        FROM review_items
                        WHERE state = 'pending'
                        ORDER BY id ASC
                        """
                    ).fetchall()
                ]
            finally:
                ro.execute("COMMIT")
        finally:
            ro.close()

        # 2. Compute all rules completely outside SQLite transactions.
        rep = replay_lots(ledger)
        family_holdings = compute_holdings(ledger, replay=rep)

        all_items: list[AlertInput] = []
        evaluated_rule_ids: list[str] = []
        active_keys_by_rule: dict[str, set[str]] = {rid: set() for rid in RULE_IDS}
        failed_rules = 0

        rules_by_id = {str(r["rule_id"]): r for r in rules_rows}
        for rid in RULE_IDS:
            r = rules_by_id.get(rid)
            if r is None:
                continue
            if not int(r["enabled"]):
                # Disabled rule: mark as evaluated with empty active keys so old active alerts resolve.
                evaluated_rule_ids.append(rid)
                continue
            severity = str(r["severity"])
            try:
                cfg = json.loads(str(r["config_json"] or "{}"))
                if not isinstance(cfg, dict):
                    cfg = {}
            except ValueError:
                cfg = {}

            try:
                if rid == "ltcg_112a_headroom":
                    emitted = _eval_ltcg_112a_headroom(
                        ledger, rep, today=eval_today, severity=severity, cfg=cfg
                    )
                elif rid == "statement_stale":
                    emitted = _eval_statement_stale(
                        ledger, limits=limits, today=eval_today, severity=severity, cfg=cfg
                    )
                elif rid == "price_feed_stale":
                    emitted = _eval_price_feed_stale(
                        family_holdings,
                        feed_snap,
                        limits=limits,
                        today=eval_today,
                        severity=severity,
                        cfg=cfg,
                    )
                elif rid == "holding_concentration":
                    emitted = _eval_holding_concentration(
                        ledger, rep, family_holdings, severity=severity, cfg=cfg
                    )
                elif rid == "corporate_action_review":
                    emitted = _eval_corporate_action_review(
                        pending_review_rows, severity=severity
                    )
                else:
                    emitted = []
            except Exception:
                log.warning("Alert rule '%s' failed during evaluation.", rid, exc_info=True)
                failed_rules += 1
                continue

            evaluated_rule_ids.append(rid)
            all_items.extend(emitted)
            active_keys_by_rule[rid] = {item.dedup_key for item in emitted}

        # 3. Persist alerts and resolve cleared conditions in short write transactions.
        now_utc = datetime.now(UTC)
        ingest_res = ingest_alerts(conn, config, all_items, now=now_utc)
        resolved = resolve_missing_builtin_alerts(
            conn,
            evaluated_rule_ids=evaluated_rule_ids,
            active_dedup_keys_by_rule=active_keys_by_rule,
            now=now_utc,
        )
        return {
            "evaluated_rules": len(evaluated_rule_ids),
            "failed_rules": failed_rules,
            "created": ingest_res.created,
            "updated": ingest_res.updated,
            "reopened": ingest_res.reopened,
            "resolved": resolved,
            "enqueued_deliveries": ingest_res.enqueued_deliveries,
        }
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fh.close()
