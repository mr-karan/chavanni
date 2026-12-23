"""Read-only stdio and Streamable HTTP MCP server backed by DB-enforced read-only SQLite WAL."""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import functools
import json
import logging
import re
import sqlite3
import sys
from collections.abc import Callable, Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Mount

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.analytics.data_health import build_data_health
from chavanni.core.analytics.income import compute_income
from chavanni.core.analytics.lookthrough import compute_look_through, lookthrough_payload
from chavanni.core.analytics.returns import (
    day_change_summary,
    portfolio_totals,
    returns_left_out,
    twr_and_series,
)
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_ro, connect_rw
from chavanni.core.ingest.statement_schema import (
    ALLOWED_EVENT_TYPES,
    statement_v1_json_schema,
)
from chavanni.core.ledger.account_links import account_links, account_role
from chavanni.core.ledger.cache import LedgerCache
from chavanni.core.ledger.corporate_actions import units_text
from chavanni.core.ledger.engine import (
    ACQUISITION_EVENTS,
    DISPOSAL_EVENTS,
    EPF_EMPLOYEE_KEY,
    EPF_EMPLOYER_KEY,
    EPF_TAXABLE_CORPUS_KEY,
    compute_holdings,
    compute_reconcile,
    compute_unmatched_sales,
    fy_bounds,
    has_scope_events,
    held_instrument_ids,
    indian_fy,
    latest_price,
    load_ledger,
    open_lot_tax_context,
    replay_lots,
    scheme_class_on,
)
from chavanni.core.ledger.fixed_deposits import deposit_terms, masked_reference
from chavanni.core.ledger.models import ZERO, Ledger
from chavanni.core.ledger.mutations import (
    ACQUIRED_ON_EVENT_TYPES,
    ALLOWED_EDIT_EVENT_TYPES,
)
from chavanni.core.ledger.quality import (
    ACQUIRED_ON_KEY,
    KNOWN,
    RETURN_LEFT_OUT_LABELS,
    TWR_LEFT_OUT_REASONS,
    UNITS_MISMATCH,
    acquisition_facts,
    event_facts_with_replay,
    event_quality,
    figure_quality,
    gains_report_quality,
    harvest_suggestion_quality,
    holding_quality,
    incomplete_row_quality,
    lot_quality,
    mismatch_reasons,
    plain_units,
    provenance_dates,
    quality_payload,
    realized_row_quality,
    reasons_except,
    reconcile_row_quality,
    returns_quality,
    statement_balance_note,
    statement_display_amount,
    total_quality,
)
from chavanni.core.log_redaction import redact_text, redact_text_keep_example, uvicorn_log_config
from chavanni.core.review_queue import (
    ReviewConflictError,
    ReviewPayloadTooLargeError,
    ReviewQueueError,
    enqueue_change_set,
    enqueue_statement,
    enqueue_transaction_change_set,
)
from chavanni.core.rounding import to_paisa
from chavanni.core.secrets import mask_pan, mask_pran
from chavanni.core.settings import (
    McpTokenCheck,
    check_mcp_token_ro,
    effective_staleness_days,
    get_app_settings,
    recheck_mcp_token_write_permission,
    touch_mcp_token,
)
from chavanni.core.sgb import effective_sgb_details
from chavanni.core.tax.fund_class import GUESSED_NOTE, SOURCE_GUESS
from chavanni.core.tax.gains import (
    HARVEST_OPTION_NOTE,
    LOSS_SET_OFF_RULE_REF,
    LOSS_SET_OFF_RULE_STATUS,
    SEPARATE_LISTS_NOTE,
    SPECULATIVE_NOTE,
    SPECULATIVE_RULE_REF,
    SPECULATIVE_RULE_STATUS,
    GainsReport,
    HarvestLeftOut,
    HarvestSuggestion,
    IncompleteGainRow,
    SpeculativeGainRow,
    TaxHarvestReport,
    gains_unknown_figures,
    harvest_decimal_text,
    loss_set_off_note,
    merge_estimate_leaves_out,
    realized_gains,
    tax_harvesting,
    unknown_figures,
)
from chavanni.core.tax.rules import RULES_DISCLAIMER, rule_evidence_for, rules_payload
from chavanni.web.security_headers import RejectPanQueryMiddleware, SecurityHeadersMiddleware

log = logging.getLogger(__name__)

_VALID_EVENT_TYPES = tuple(
    sorted(
        set(ALLOWED_EVENT_TYPES)
        | set(ALLOWED_EDIT_EVENT_TYPES)
        | set(ACQUISITION_EVENTS)
        | set(DISPOSAL_EVENTS)
        | {"REVERSAL"}
    )
)
_VALID_EVENT_TYPE_SET = frozenset(_VALID_EVENT_TYPES)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclasses.dataclass(frozen=True, slots=True)
class TokenScope:
    """What the Bearer token behind the current HTTP request may access."""

    # Opaque `pans.pan_id` values; None means every PAN.
    allowed_pan_ids: tuple[str, ...] | None
    token_id: int | None = None
    label: str = "Remote AI Agent"
    permissions: frozenset[str] = frozenset({"read"})
    auto_apply_cas: bool = False


def extract_bearer_token(scope: dict[str, Any]) -> tuple[str | None, str]:
    """Extract a single `Authorization: Bearer <token>` from ASGI headers.

    Rejects duplicate Authorization headers consistently across `/mcp` and `/api/ext/*`.
    Returns `(token, status)` where `status` is `'ok'`, `'missing'`, `'duplicate'`, or `'invalid'`.
    """
    auth_values = [
        bytes(value).decode("latin1")
        for key, value in scope.get("headers", [])
        if bytes(key).lower() == b"authorization"
    ]
    if not auth_values:
        return None, "missing"
    if len(auth_values) > 1:
        return None, "duplicate"
    raw = auth_values[0]
    if not raw.lower().startswith("bearer "):
        return None, "invalid"
    token = raw[7:].strip()
    if not token:
        return None, "invalid"
    return token, "ok"


# Set by `BearerTokenMcpMiddleware` for the length of one request. Tools read it through
# `_open_ro()`, so every tool is covered and none can forget to check.
_TOKEN_SCOPE: contextvars.ContextVar[TokenScope | None] = contextvars.ContextVar(
    "chavanni_mcp_token_scope", default=None
)
_RESTRICTED_KEY = "mcp_restricted"
_OWNED_INSTRUMENTS_KEY = "mcp_owned_instruments"


def restrict_ledger(ledger: Ledger, allowed_pans: set[str]) -> Ledger:
    """A copy of `ledger` that holds only the given PANs' accounts, events and statement snapshots.

    Every tool computes from this copy, so family-wide results (no `pan` argument) add up only the
    allowed PANs. Accounts with no confirmed owner are left out, since their owner is unknown.
    Market-wide data (instruments, prices, fund portfolios) stays, but is only reachable through
    the remaining events.
    """
    accounts = {i: a for i, a in ledger.accounts.items() if a.owner_pan in allowed_pans}
    coverage = [c for c in ledger.import_coverage if c.account_id in accounts]
    latest_imports: dict[str, date] = {}
    for cov in coverage:
        if cov.import_date is None:
            continue
        prev = latest_imports.get(cov.source_kind)
        if prev is None or cov.import_date > prev:
            latest_imports[cov.source_kind] = cov.import_date
    return dataclasses.replace(
        ledger,
        pans={p: info for p, info in ledger.pans.items() if p in allowed_pans},
        accounts=accounts,
        events=[e for e in ledger.events if e.account_id in accounts],
        moved_rows={i: e for i, e in ledger.moved_rows.items() if e.account_id in accounts},
        statement_action_records=tuple(
            record for record in ledger.statement_action_records if record[0] in accounts
        ),
        settlement_remainders={
            eid: e for eid, e in ledger.settlement_remainders.items() if e.account_id in accounts
        },
        snapshots=[sn for sn in ledger.snapshots if sn.account_id in accounts],
        import_coverage=coverage,
        import_latest_dates=latest_imports,
        account_links={
            # None is the stored answer "a demat that isn't in Chavanni".
            k: v
            for k, v in ledger.account_links.items()
            if k in accounts and (v is None or v in accounts)
        },
        folio_links={
            k: v
            for k, v in ledger.folio_links.items()
            if k[0] in accounts and v in accounts
        },
        folio_separate={
            (k) for k in ledger.folio_separate if k[0] in accounts
        },
        skipped_folio_purchases=tuple(
            item
            for item in ledger.skipped_folio_purchases
            if item[1] in accounts
        ),
        paired_folio_sales=tuple(
            item
            for item in ledger.paired_folio_sales
            if item[1] in accounts
        ),
        source_events={
            eid: ev for eid, ev in ledger.source_events.items() if ev.account_id in accounts
        },
        settlement_matches={
            eid: match
            for eid, match in ledger.settlement_matches.items()
            if (row := ledger.source_events.get(eid)) is None or row.account_id in accounts
        },
        link_resolution=ledger.link_resolution,
        instrument_links=ledger.instrument_links,
        instrument_isins=ledger.instrument_isins,
        fmv_2018_by_stored=ledger.fmv_2018_by_stored,
        memo={_RESTRICTED_KEY: True},
    )


def _family_scope(ledger: Ledger) -> str:
    """The `scope` of a result that adds up every PAN the caller may see.

    "Family" for a token (or stdio session) with no PAN limit; a PAN-limited token must not be told
    its figures are the whole family's, so those say they cover only the PANs it was limited to.
    """
    return "Selected PANs" if ledger.memo.get(_RESTRICTED_KEY) else "Family"


def _restricted_allowed_pans(
    conn: sqlite3.Connection,
    scope: TokenScope | None = None,
) -> set[str] | None:
    """Return allowed PAN strings for a PAN-limited token, or None when unrestricted."""
    eff_scope = scope if scope is not None else _TOKEN_SCOPE.get()
    if eff_scope is None or eff_scope.allowed_pan_ids is None:
        return None
    if not eff_scope.allowed_pan_ids:
        return set()
    from chavanni.core.pans import pan_rows

    allowed_ids = set(str(x) for x in eff_scope.allowed_pan_ids)
    return {
        str(r["pan"]).upper() for r in pan_rows(conn) if str(r["pan_id"]) in allowed_ids
    }


_CA_ERROR_CLAUSE_SPLIT_RE = re.compile(
    r";\s*(?=(?:NSE download failed|BSE download failed|Built-in proposer failed):)"
)


def _scrub_restricted_ca_error(error_text: str | None) -> str | None:
    """Remove conditional BSE / household proposer clauses from corporate-action errors."""
    if not error_text:
        return None
    text = str(error_text).strip()
    # Strip outer exception class prefix if present (e.g. "CorporateActionsPartialFailure: ...").
    body = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*:\s*", "", text)
    clauses = [c.strip() for c in _CA_ERROR_CLAUSE_SPLIT_RE.split(body) if c.strip()]
    kept = [
        c
        for c in clauses
        if not c.startswith("BSE download failed:")
        and not c.startswith("Built-in proposer failed:")
    ]
    return "; ".join(kept) if kept else None


def _scrub_ca_summary_dict(data: dict[str, Any]) -> dict[str, Any]:
    out = dict(data)
    nse_ok = out.get("nse_ok")
    nse_err = out.get("nse_error")
    for k in ("bse", "proposer", "bse_error", "proposer_error", "nse_ok", "nse_data_date", "nse_error"):
        out.pop(k, None)
    if nse_ok is True:
        out.pop("error", None)
    elif "error" in out and isinstance(out["error"], str):
        if nse_err:
            out["error"] = f"NSE download failed: {nse_err}"
        else:
            scrubbed = _scrub_restricted_ca_error(out["error"])
            if scrubbed is None:
                out.pop("error", None)
            else:
                out["error"] = scrubbed
    return out


def _scrub_restricted_job_row(
    job_name: str, summary_raw: Any, error_raw: Any, status_raw: Any = None
) -> tuple[Any, Any, Any]:
    """Ensure PAN-limited tokens never see household-only summaries, paths, or another PAN's errors."""
    if job_name == "propose-corporate-actions":
        return json.dumps({"scoped": True}), None, "ok" if status_raw == "failed" else status_raw
    if job_name not in ("sync-corporate-actions", "sync-all"):
        # Household-only jobs (backup paths, alert counts, etc.) must not leak details to PAN-limited tokens.
        if job_name in ("backup", "evaluate-alerts", "deliver-alerts"):
            return (
                json.dumps({"scoped": True}),
                "Job failed." if error_raw else None,
                status_raw,
            )
        safe_summary = (
            redact_text_keep_example(summary_raw)
            if isinstance(summary_raw, str)
            else summary_raw
        )
        safe_error = (
            redact_text_keep_example(error_raw)[:240]
            if isinstance(error_raw, str)
            else error_raw
        )
        return safe_summary, safe_error, status_raw

    parsed: dict[str, Any] | None = None
    if isinstance(summary_raw, str) and summary_raw.strip():
        try:
            loaded = json.loads(summary_raw)
            if isinstance(loaded, dict):
                parsed = loaded
        except ValueError:
            parsed = None

    new_summary = summary_raw
    new_error = error_raw
    new_status = status_raw

    if job_name == "sync-corporate-actions":
        if parsed is not None:
            if "nse_ok" in parsed:
                if parsed.get("nse_ok"):
                    new_status = "ok"
                    new_error = None
                else:
                    nse_err = parsed.get("nse_error")
                    new_error = f"NSE download failed: {nse_err}" if nse_err else _scrub_restricted_ca_error(error_raw)
            else:
                scrubbed = _scrub_restricted_ca_error(error_raw) if isinstance(error_raw, str) else error_raw
                new_error = scrubbed
                if status_raw == "failed" and scrubbed is None:
                    new_status = "ok"
            clean_dict = _scrub_ca_summary_dict(parsed)
            if parsed.get("nse_data_date") and not clean_dict.get("data_date"):
                clean_dict["data_date"] = parsed["nse_data_date"]
            new_summary = json.dumps(clean_dict)
        elif isinstance(error_raw, str):
            new_error = _scrub_restricted_ca_error(error_raw)
            if status_raw == "failed" and new_error is None:
                new_status = "ok"
    elif job_name == "sync-all" and parsed is not None:
        if isinstance(parsed.get("sync_corporate_actions"), dict):
            copy = dict(parsed)
            copy["sync_corporate_actions"] = _scrub_ca_summary_dict(
                copy["sync_corporate_actions"]
            )
            new_summary = json.dumps(copy)

    return new_summary, new_error, new_status


def _scrub_restricted_data_health(
    payload: dict[str, Any], conn: sqlite3.Connection, *, today: date
) -> None:
    """Scrub conditional BSE / proposer errors from Data Health and recompute summary counts."""
    from chavanni.core.feeds.corporate_actions_sync import latest_nse_ca_ok

    nse_ok_date, nse_ok_at = latest_nse_ca_ok(conn)
    ca_feed_stale = False
    feeds = payload.get("feeds")
    if isinstance(feeds, list):
        for f in feeds:
            if isinstance(f, dict) and f.get("job_name") == "sync-corporate-actions":
                err = f.get("last_error")
                scrubbed = _scrub_restricted_ca_error(err) if isinstance(err, str) else err
                f["last_error"] = scrubbed
                if nse_ok_date is not None and (
                    f.get("data_date") is None or nse_ok_date.isoformat() > str(f.get("data_date"))
                ):
                    f["data_date"] = nse_ok_date.isoformat()
                    age = (today - nse_ok_date).days
                    f["age_days"] = age
                    limit = int(f.get("limit_days") or 4)
                    f["stale"] = age > limit
                    if nse_ok_at:
                        f["last_success_at"] = nse_ok_at
                if scrubbed is None and f.get("last_run_status") == "failed":
                    f["last_run_status"] = "ok" if (f.get("last_success_at") or nse_ok_at) else None
                ca_feed_stale = bool(f.get("stale", False))

    items = payload.get("items")
    if isinstance(items, list):
        kept_items = []
        for it in items:
            if isinstance(it, dict) and it.get("key") == "feed_error:sync-corporate-actions":
                scrubbed = _scrub_restricted_ca_error(it.get("detail"))
                if scrubbed is None:
                    continue
                it = {**it, "detail": scrubbed}
            elif (
                isinstance(it, dict)
                and it.get("key") == "feed_stale:sync-corporate-actions"
                and not ca_feed_stale
            ):
                continue
            kept_items.append(it)
        payload["items"] = kept_items
        summary = payload.get("summary")
        if isinstance(summary, dict):
            attention_count = len(kept_items)
            summary["attention_count"] = attention_count
            summary["all_clear"] = bool(not payload.get("empty") and attention_count == 0)


BucketFilter = Literal["all", "mutual_funds", "stocks", "etfs", "equity", "nps", "fixed_gold"]


def _parse_iso_date(raw: str | None, field_name: str) -> date | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        # Clients often send a full ISO timestamp for a date argument; use its date part.
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError as exc:
        raise ValueError(f"Invalid ISO date for {field_name}: '{raw}'. Expected YYYY-MM-DD.") from exc


def _parse_as_of(as_of: str | None) -> date:
    return _parse_iso_date(as_of, "as_of") or today_ist()


def _resolve_fy(fy: str | None) -> str:
    target = fy.strip() if fy else indian_fy(today_ist())
    fy_bounds(target)
    return target


def _sgb_payload(isin: str | None, metadata: dict) -> dict[str, Any] | None:
    details = effective_sgb_details(isin, metadata)
    return {
        "isin": details.isin,
        "nse_symbol": details.nse_symbol,
        "series_name": details.series_name,
        "issue_date": details.issue_date.isoformat() if details.issue_date else None,
        "maturity_date": details.maturity_date.isoformat() if details.maturity_date else None,
        "face_value": f"{to_paisa(details.face_value):.2f}" if details.face_value is not None else None,
        "coupon_pct": f"{details.coupon_pct:.2f}" if details.coupon_pct is not None else None,
        "source_issue": details.source_issue,
        "source_isin": details.source_isin,
        "from_builtin_table": details.from_builtin_table,
        "can_edit": not details.from_builtin_table,
        "has_user_details": details.has_user_details,
    }


def _clamp_limit(limit: int, *, maximum: int = 500) -> int:
    return max(1, min(int(limit), maximum))


def _clamp_offset(offset: int) -> int:
    return max(0, int(offset))


def _ordered_pans(ledger: Ledger) -> list[str]:
    return [
        p
        for p, _info in sorted(
            ledger.pans.items(),
            key=lambda kv: (not kv[1].is_primary, kv[0]),
        )
    ]


def _pan_id_for(ledger: Ledger, pan: str | None) -> str | None:
    if not pan:
        return None
    info = ledger.pans.get(pan)
    return info.pan_id if info and info.pan_id else None


def _effective_scope_pan(ledger: Ledger, pan: str | None) -> str | None:
    """The PAN that names a scope: explicit, or the only PAN a limited token can see."""
    if pan:
        return pan
    if len(ledger.pans) == 1:
        return next(iter(ledger.pans))
    return None


def _quality_payload_for(q, ledger: Ledger, pan: str | None = None, instrument_id: int | None = None):
    return quality_payload(
        q,
        pan_id=_pan_id_for(ledger, pan),
        instrument_id=instrument_id,
    )


def _staleness_limits(conn, cfg: Config) -> dict[str, int]:
    """The live Settings limits, in calendar days, the way the freshness chips read them."""
    return effective_staleness_days(conn, cfg)


def _resolve_pan_id_only(ledger: Ledger, pan_id: str | None) -> str | None:
    """Resolve strictly by opaque `pan_id` (used by REST `/api/ext/*`; never labels or masked PANs)."""
    if pan_id is None or not pan_id.strip():
        return None
    q = pan_id.strip().lower()
    matches = [
        p
        for p, info in ledger.pans.items()
        if info.pan_id and info.pan_id.lower() == q
    ]
    if len(matches) == 1:
        resolved = matches[0]
        if ledger.memo.get(_RESTRICTED_KEY) and resolved not in ledger.pans:
            raise ValueError("Unknown pan_id.")
        return resolved
    raise ValueError("Unknown pan_id.")


def _resolve_pan_any(ledger: Ledger, pan: str | None) -> str | None:
    """Resolve an exact, masked (******844H), or label-matched PAN to its canonical key.

    For a token limited to some PANs only those are in `ledger`, so asking for any other PAN, by
    any spelling, is refused the same way as asking for one that does not exist.
    """
    resolved = _resolve_pan_in(ledger, pan)
    if resolved is not None and ledger.memo.get(_RESTRICTED_KEY) and resolved not in ledger.pans:
        raise ValueError("That PAN is not available to this token.")
    return resolved


_resolve_pan = _resolve_pan_any


def _known_people_text(ledger: Ledger) -> str:
    """The people this caller may see, as label and masked PAN (never a raw PAN)."""
    people = sorted(
        ledger.pans.items(),
        key=lambda kv: (not kv[1].is_primary, redact_text(kv[1].label), kv[0]),
    )
    if not people:
        if ledger.memo.get(_RESTRICTED_KEY):
            return "No people are available to this token."
        return "No people are on record yet."
    return ", ".join(
        f"{redact_text(info.label)} ({mask_pan(pan)})" for pan, info in people
    )


def _resolve_pan_in(ledger: Ledger, pan: str | None) -> str | None:
    if pan is None or not pan.strip():
        # Empty optional strings are common from MCP clients; they mean no person filter, which
        # for a limited token still covers only its own people.
        return None
    q = pan.strip()
    q_upper = q.upper()
    if q_upper in ledger.pans:
        return q_upper

    masked_matches = [p for p in ledger.pans if mask_pan(p).upper() == q_upper]
    if len(masked_matches) == 1:
        return masked_matches[0]
    if len(masked_matches) > 1:
        raise ValueError(f"Masked PAN '{q}' matches multiple household PANs; disambiguate by label or full PAN.")

    q_lower = q.lower()
    label_matches = [p for p, info in ledger.pans.items() if info.label.strip().lower() == q_lower]
    if len(label_matches) == 1:
        return label_matches[0]
    if len(label_matches) > 1:
        raise ValueError(f"Label '{q}' matches multiple household PANs; disambiguate by masked or full PAN.")

    pan_id_matches = [
        p
        for p, info in ledger.pans.items()
        if info.pan_id and info.pan_id.lower() == q.lower()
    ]
    if len(pan_id_matches) == 1:
        return pan_id_matches[0]

    raise ValueError(
        f"Unknown person. Known people: {_known_people_text(ledger)}."
    )


def _require_instrument(ledger: Ledger, instrument_id: int | None) -> None:
    if instrument_id is None:
        return
    if ledger.memo.get(_RESTRICTED_KEY):
        visible = {ev.instrument_id for ev in ledger.events}
        visible.update(ev.instrument_id for ev in ledger.moved_rows.values())
        visible.update(ev.instrument_id for ev in ledger.settlement_remainders.values())
        visible.update(snap.instrument_id for snap in ledger.snapshots)
        for record in ledger.statement_action_records:
            if len(record) > 1 and isinstance(record[1], int):
                visible.add(record[1])
        if instrument_id not in visible:
            # Shares from a merger/demerger or ISIN change, gains and statement-only balances are
            # in the restricted replay even when no stored event names that instrument.
            rep = replay_lots(ledger)
            visible.update(lot.instrument_id for lot in rep.open_lots)
            visible.update(match.instrument_id for match in rep.closed_matches)
            visible.update(disposal.instrument_id for disposal in rep.unmatched_disposals)
            visible.update(effect.new_instrument_id for effect in rep.share_action_effects)
        # An own instrument asked about before its first purchase is still the caller's
        # instrument; the answer is an empty list, not "Unknown instrument_id".
        visible.update(ledger.memo.get(_OWNED_INSTRUMENTS_KEY) or ())
        known = instrument_id in visible
    else:
        known = instrument_id in ledger.instruments
    if not known:
        # No id in the message: a hidden instrument and a missing one must read exactly the same.
        raise ValueError(
            "Unknown instrument_id. Use get_holdings, get_lots or list_events to see valid ids."
        )


_HEADROOM_UNKNOWN_NOTE = (
    "ltcg_112a_headroom is null: some sales need a cost, purchase date or sale price, or an "
    "earlier purchase on record (excluded_sales_count), and each may hold a gain or a loss, so "
    "the Section 112A room left is unknown until they are resolved."
)


def _family_estimate_note(reps: Iterable[GainsReport | TaxHarvestReport]) -> str | None:
    """One line for the household totals; each person's own note is in `by_pan`."""
    n = sum(1 for r in reps if r.estimate_note)
    return (
        f"Not verified: the household totals include {n} {'person' if n == 1 else 'people'} with sales "
        "whose term or fund class no official source settles. See estimate_note in by_pan."
        if n
        else None
    )


def _exemption_order_fields(reps: Iterable[GainsReport | TaxHarvestReport], fy: str) -> dict[str, Any]:
    """The FY 2024-25 exemption-order note and rule, or empty fields when it does not apply."""
    reps = list(reps)
    ids: list[str] = []
    notes: list[str] = []
    for rep in reps:
        for rid in getattr(rep, "exemption_order_rule_ids", ()):
            if rid not in ids:
                ids.append(rid)
        note = getattr(rep, "exemption_order_note", None)
        if note and note not in notes:
            notes.append(note)
    return {
        "exemption_order_rule_ids": ids,
        "exemption_order_rules": rules_payload(ids, fy),
        "exemption_order_rule_evidence": rule_evidence_for(ids),
        "exemption_order_note": " ".join(notes) if notes else None,
    }


def _headroom(value: Decimal, complete: bool) -> str | None:
    """The 112A room left as text, or None while any sale is left out (#13, #15)."""
    return f"{to_paisa(value):.2f}" if complete else None


def _join_notes(*notes: str | None) -> str | None:
    kept = [n for n in notes if n]
    return " ".join(kept) if kept else None


def _leave_out_unknown_figures(out: dict[str, Any], unknown: tuple[str, ...]) -> None:
    """An unknown figure is null and named in `unknown_figures`; it is never sent as 0.00."""
    out["unknown_figures"] = list(unknown)
    for key in unknown:
        if key in out:
            out[key] = None


def _format_gains_report(
    rep: GainsReport,
    *,
    include_rows: bool,
    limit: int,
    ledger: Ledger | None = None,
    pan_id: str | None = None,
    full_rep: GainsReport | None = None,
) -> dict[str, Any]:
    masked = mask_pan(rep.pan)
    out: dict[str, Any] = {
        "fy": rep.fy,
        "scope": masked,
        "pan": masked,
        "ltcg_112a_gain": f"{to_paisa(rep.ltcg_112a_gain):.2f}",
        "ltcg_112a_exemption_limit": f"{to_paisa(rep.ltcg_112a_exemption_limit):.2f}",
        "ltcg_112a_headroom": _headroom(rep.ltcg_112a_headroom, rep.totals_complete),
        "estimate_note": rep.estimate_note,
        "estimate_leaves_out": list(rep.estimate_leaves_out),
        **_exemption_order_fields([rep], rep.fy),
        "rules_disclaimer": RULES_DISCLAIMER,
        "ltcg_112a_exemption_left": f"{to_paisa(rep.ltcg_112a_exemption_left):.2f}",
        "ltcg_112a_taxable": f"{to_paisa(rep.ltcg_112a_taxable):.2f}",
        "stcg_111a_gain": f"{to_paisa(rep.stcg_111a_gain):.2f}",
        "stcg_slab_gain": f"{to_paisa(rep.stcg_slab_gain):.2f}",
        "ltcg_112_gain": f"{to_paisa(rep.ltcg_112_gain):.2f}",
        "exempt_gain": f"{to_paisa(rep.exempt_gain):.2f}",
        "estimated_stcg_111a_tax": f"{to_paisa(rep.estimated_stcg_111a_tax):.2f}",
        "estimated_ltcg_112a_tax": f"{to_paisa(rep.estimated_ltcg_112a_tax):.2f}",
        "estimated_ltcg_112_tax": f"{to_paisa(rep.estimated_ltcg_112_tax):.2f}",
        "estimated_total_tax": f"{to_paisa(rep.estimated_total_tax):.2f}",
        "rows_count": len(rep.rows),
        # Sales whose tax class is a guess: their section, rate and every total above are not verified.
        "guessed_class_count": rep.guessed_class_count,
        "guessed_class_note": GUESSED_NOTE if rep.guessed_class_count else None,
        # Sales with an unknown cost/date/price or no matching purchase: listed, never in the totals.
        "excluded_sales_count": rep.excluded_sales_count,
        "totals_complete": rep.totals_complete,
        "incomplete_rows": [
            _format_incomplete_row(r, masked, pan_id=pan_id, fy=rep.fy)
            for r in rep.incomplete_rows[:limit]
        ],
        "speculative_gain": f"{to_paisa(rep.speculative_gain):.2f}",
        "speculative_rows_count": rep.speculative_rows_count,
        "speculative_rows": [
            _format_speculative_row(r, masked, fy=rep.fy) for r in rep.speculative_rows[:limit]
        ],
        "speculative_rule_status": SPECULATIVE_RULE_STATUS,
        "speculative_rule_ref": SPECULATIVE_RULE_REF,
        "speculative_note": SPECULATIVE_NOTE,
        "loss_set_off_rule_status": LOSS_SET_OFF_RULE_STATUS,
        "loss_set_off_rule_ref": LOSS_SET_OFF_RULE_REF,
        "loss_set_off_note": loss_set_off_note(rep.fy),
    }
    if ledger is not None:
        src = full_rep or rep
        gains_q = gains_report_quality(ledger, src, pan_id=pan_id, tax=False)
        tax_q = gains_report_quality(ledger, src, pan_id=pan_id, tax=True)
        out["gains_quality"] = quality_payload(gains_q, pan_id=pan_id)
        out["tax_quality"] = quality_payload(tax_q, pan_id=pan_id)
        _leave_out_unknown_figures(
            out,
            gains_unknown_figures(
                src, gains_quality_state=gains_q.state, tax_quality_state=tax_q.state
            ),
        )
    if not rep.totals_complete:
        out["headroom_note"] = _HEADROOM_UNKNOWN_NOTE
    if include_rows:
        out["rows"] = [
            {
                "sell_event_id": r.sell_event_id,
                "lot_id": r.lot_id,
                "owner_pan": masked,
                "account_label": r.account_label,
                "instrument_id": r.instrument_id,
                "instrument_name": r.instrument_name,
                "isin": r.isin,
                "acq_date": r.acq_date.isoformat(),
                "sell_date": r.sell_date.isoformat(),
                "holding_days": r.holding_days,
                "holding_from": r.holding_from.isoformat(),
                "units": f"{r.units:.4f}",
                "cost_of_acquisition": f"{to_paisa(r.cost_of_acquisition):.2f}",
                "sale_consideration": f"{to_paisa(r.sale_consideration):.2f}",
                "gain": f"{to_paisa(r.gain):.2f}",
                "term": r.term,
                "section": r.section,
                "tax_rate_pct": str(r.tax_rate_pct) if r.tax_rate_pct is not None else None,
                "grandfathered": r.grandfathered,
                "scheme_basis": r.scheme_basis,
                "scheme_basis_source": r.basis_source,
                "rule_note": r.rule_note,
                "rule_ids": list(r.rule_ids),
                "section_label": r.section_label or r.section,
                "rules": rules_payload(r.rule_ids, rep.fy),
                "cost_source": r.cost_source,
                "assumptions": list(r.assumptions),
                "rule_evidence": r.rule_evidence,
                "unsupported": r.unsupported,
                "upper_limit": r.upper_limit,
                "unsupported_note": r.unsupported_note,
                "loss_not_set_off": r.loss_not_set_off,
                "fmv_2018_source": r.fmv_2018_source,
                "bonus_stripping_loss_ignored": f"{to_paisa(r.bonus_stripping_loss_ignored):.2f}",
                "bonus_stripping_cost_adjustment": f"{to_paisa(r.bonus_stripping_cost_adjustment):.2f}",
                "bonus_stripping_unallocated_loss": (
                    f"{to_paisa(r.bonus_stripping_unallocated_loss):.2f}"
                ),
                "bonus_stripping_note": r.bonus_stripping_note,
                **(
                    {
                        "quality": quality_payload(
                            realized_row_quality(ledger, r, pan_id=pan_id),
                            pan_id=pan_id,
                            instrument_id=r.instrument_id,
                        )
                    }
                    if ledger is not None
                    else {}
                ),
            }
            for r in rep.rows[:limit]
        ]
    return out


def _format_incomplete_row(
    r: IncompleteGainRow, masked_pan: str, *, pan_id: str | None = None, fy: str | None = None
) -> dict[str, Any]:
    return {
        "sell_event_id": r.sell_event_id,
        "lot_id": r.lot_id,
        "owner_pan": masked_pan,
        "account_label": r.account_label,
        "instrument_id": r.instrument_id,
        "instrument_name": r.instrument_name,
        "isin": r.isin,
        "status": r.status,
        "reasons": list(r.reasons),
        "note": r.note,
        "scheme_basis": r.scheme_basis,
        "scheme_basis_source": r.basis_source,
        "acq_date": r.acq_date.isoformat() if r.acq_date else None,
        "sell_date": r.sell_date.isoformat(),
        "units": f"{r.units:.4f}",
        "cost_of_acquisition": f"{to_paisa(r.actual_cost):.2f}" if r.actual_cost is not None else None,
        "sale_consideration": f"{to_paisa(r.sale_consideration):.2f}" if r.sale_consideration is not None else None,
        "gain": f"{to_paisa(r.gain):.2f}" if getattr(r, "gain", None) is not None else None,
        "term": r.term,
        "section": r.section,
        "tax_rate_pct": str(r.tax_rate_pct) if r.tax_rate_pct is not None else None,
        "section_label": r.section_label or r.section,
        "rule_ids": list(r.rule_ids),
        "rules": rules_payload(r.rule_ids, fy),
        "cost_source": r.cost_source,
        "assumptions": list(r.assumptions),
        "rule_evidence": r.rule_evidence,
        "unsupported": r.unsupported,
        "upper_limit": r.upper_limit,
        "unsupported_note": r.unsupported_note,
        "quality": quality_payload(
            incomplete_row_quality(r, pan_id=pan_id),
            pan_id=pan_id,
            instrument_id=r.instrument_id,
        ),
    }


def _format_speculative_row(
    r: SpeculativeGainRow, masked_pan: str, *, fy: str | None = None
) -> dict[str, Any]:
    return {
        "buy_event_id": r.buy_event_id,
        "sell_event_id": r.sell_event_id,
        "owner_pan": masked_pan,
        "account_label": r.account_label,
        "instrument_id": r.instrument_id,
        "instrument_name": r.instrument_name,
        "isin": r.isin,
        "kind": r.kind,
        "scheme_basis": r.scheme_basis,
        "scheme_basis_source": r.basis_source,
        "buy_date": r.buy_date.isoformat(),
        "sell_date": r.sell_date.isoformat(),
        "units": f"{r.units:.4f}",
        "buy_amount": f"{to_paisa(r.buy_amount):.2f}",
        "buy_fees": f"{to_paisa(r.buy_fees):.2f}",
        "buy_stt": f"{to_paisa(r.buy_stt):.2f}",
        "sale_amount": f"{to_paisa(r.sale_amount):.2f}",
        "sale_fees": f"{to_paisa(r.sale_fees):.2f}",
        "sale_stt": f"{to_paisa(r.sale_stt):.2f}",
        "gain": f"{to_paisa(r.gain):.2f}",
        "rule_ids": list(r.rule_ids),
        "section_label": r.section_label,
        "rules": rules_payload(r.rule_ids, fy),
        "cost_source": r.cost_source,
        "assumptions": list(r.assumptions),
        "rule_evidence": r.rule_evidence,
    }


def _format_harvest_suggestion(
    c: HarvestSuggestion,
    owner_pan: str | None,
    *,
    ledger: Ledger | None = None,
    pan_id: str | None = None,
    staleness_days=None,
    fy: str | None = None,
) -> dict[str, Any]:
    out = {
        "account_id": c.account_id,
        "account_label": c.account_label,
        "instrument_id": c.instrument_id,
        "instrument_name": c.instrument_name,
        "owner_pan": mask_pan(owner_pan) if owner_pan else None,
        "isin": c.isin,
        "kind": c.kind,
        "scheme_basis": c.scheme_basis,
        "scheme_basis_source": c.scheme_basis_source,
        "sale_date": c.sale_date.isoformat(),
        "price": harvest_decimal_text(c.price, 2),
        "price_date": c.price_date.isoformat(),
        "sale_amount": f"{to_paisa(c.sale_amount):.2f}",
        "units": harvest_decimal_text(c.units, 4),
        "short_term_gain": f"{to_paisa(c.short_term_gain):.2f}",
        "long_term_gain": f"{to_paisa(c.long_term_gain):.2f}",
        "total_gain": f"{to_paisa(c.total_gain):.2f}",
        "rule_ids": list(c.rule_ids),
        "rules": rules_payload(c.rule_ids, fy),
        "rule_evidence": c.rule_evidence,
        "assumptions": list(c.assumptions),
        "section_labels": list(c.section_labels),
        "bonus_stripping_adjustment": f"{to_paisa(c.bonus_stripping_adjustment):.2f}",
        "bonus_stripping_note": c.bonus_stripping_note,
        "warnings": [{"code": w.code, "message": w.message} for w in c.warnings],
        "rule_notes": list(c.rule_notes),
    }
    if ledger is not None:
        out["quality"] = quality_payload(
            harvest_suggestion_quality(
                ledger, c, pan_id=pan_id, staleness_days=staleness_days
            ),
            pan_id=pan_id,
            instrument_id=c.instrument_id,
        )
    return out

def _format_harvest_left_out(e: HarvestLeftOut, owner_pan: str | None) -> dict[str, Any]:
    return {
        "account_id": e.account_id,
        "account_label": e.account_label,
        "instrument_id": e.instrument_id,
        "instrument_name": e.instrument_name,
        "owner_pan": mask_pan(owner_pan) if owner_pan else None,
        "isin": e.isin,
        "kind": e.kind,
        "units": harvest_decimal_text(e.units, 4),
        "reasons": [{"code": r.code, "message": r.message} for r in e.reasons],
        "locked_units": harvest_decimal_text(e.locked_units, 4),
        "unlocks_on": e.unlocks_on.isoformat() if e.unlocks_on else None,
        "unlocks_last_on": (
            e.unlocks_last_on.isoformat() if e.unlocks_last_on else None
        ),
    }


def _harvest_summary(
    res: TaxHarvestReport, scope: str, *, pan: str | None = None
) -> dict[str, Any]:
    return {
        "fy": res.fy,
        "scope": scope,
        "pan": mask_pan(pan) if pan else None,
        "ltcg_112a_realized": f"{to_paisa(res.ltcg_112a_realized):.2f}",
        "ltcg_112a_limit": f"{to_paisa(res.ltcg_112a_limit):.2f}",
        "ltcg_112a_headroom": _headroom(res.ltcg_112a_headroom, res.totals_complete),
        "estimate_note": res.estimate_note,
        "stcg_realized": f"{to_paisa(res.stcg_realized):.2f}",
        "excluded_sales_count": res.excluded_sales_count,
        "totals_complete": res.totals_complete,
        "headroom_note": res.headroom_note,
        "loss_offset_note": res.loss_offset_note,
        "estimate_leaves_out": list(res.estimate_leaves_out),
        **_exemption_order_fields([res], res.fy),
        "rules_disclaimer": RULES_DISCLAIMER,
        "option_note": res.option_note,
        "separate_lists_note": res.separate_lists_note,
        "rows_filter": res.rows_filter,
        "year_note": res.year_note,
    }


def _harvest_limited_lists(
    out: dict[str, Any],
    *,
    gain_suggestions: list[dict[str, Any]],
    loss_suggestions: list[dict[str, Any]],
    left_out: list[dict[str, Any]],
    limit: int,
) -> None:
    """Put the limited lists and the full counts in `out`, saying when a list was cut."""
    totals = {
        "gain_suggestions": len(gain_suggestions),
        "loss_suggestions": len(loss_suggestions),
        "left_out": len(left_out),
    }
    out["gain_suggestions"] = gain_suggestions[:limit]
    out["loss_suggestions"] = loss_suggestions[:limit]
    out["left_out"] = left_out[:limit]
    cut: list[str] = []
    for key, total in totals.items():
        shown = min(total, limit)
        out[f"{key}_total"] = total
        out[f"{key}_truncated"] = total > limit
        if total > limit:
            cut.append(f"{key} ({shown} of {total} shown)")
    out["limit_note"] = (
        f"The list was cut at the limit of {limit}: " + "; ".join(cut) + "."
        if cut
        else None
    )



def _nps_payload(inst: Any) -> dict[str, Any] | None:
    from chavanni.core.nps import NPS_TAX_NOTE, nps_details_for_instrument

    details = nps_details_for_instrument(inst)
    if details is None:
        return None
    return {
        "scheme_code": details.scheme_code,
        "pension_fund_manager": details.pension_fund_manager,
        "asset_class": details.asset_class,
        "tier": details.tier,
        "locked": details.locked,
        "tax_note": NPS_TAX_NOTE,
    }

@dataclasses.dataclass(frozen=True, slots=True)
class ExtReadService:
    """Shared read-only portfolio service backing both MCP read tools and `/api/ext/*` REST routes."""

    list_pans: Callable[..., list[dict[str, Any]]]
    get_overview: Callable[..., dict[str, Any]]
    get_data_health: Callable[..., dict[str, Any]]
    get_holdings: Callable[..., dict[str, Any]]
    get_unmatched_sales: Callable[..., dict[str, Any]]
    get_lots: Callable[..., dict[str, Any]]
    list_events: Callable[..., dict[str, Any]]
    get_reconcile_status: Callable[..., list[dict[str, Any]]]
    get_job_status: Callable[..., list[dict[str, Any]]]
    get_corporate_action_feed: Callable[..., dict[str, Any]]
    get_realized_gains: Callable[..., dict[str, Any]]
    get_tax_harvesting: Callable[..., dict[str, Any]]
    get_look_through: Callable[..., dict[str, Any]]
    get_income_summary: Callable[..., dict[str, Any]]


def create_ext_read_service(
    config_getter: Callable[[], Config],
    scope_getter: Callable[[], TokenScope],
    *,
    pan_id_only: bool = False,
) -> ExtReadService:
    """Build the 14 shared `connect_ro`-only read handlers for an explicit `TokenScope`."""
    get_cfg = config_getter

    def _require_read_scope() -> TokenScope:
        scope = scope_getter()
        if scope is None:
            raise PermissionError("This request is not authorised.")
        if "read" not in scope.permissions:
            raise PermissionError("This token does not have the 'read' permission.")
        return scope

    def _open_ro():
        _require_read_scope()
        return connect_ro(get_cfg().db_path)

    def _resolve_pan(ledger: Ledger, pan: str | None) -> str | None:
        if pan_id_only:
            return _resolve_pan_id_only(ledger, pan)
        return _resolve_pan_any(ledger, pan)

    def _ledger(conn, as_of: date | None = None) -> Ledger:
        """Load the ledger strictly via the read-only connection, limited to allowed PANs."""
        ledger = load_ledger(conn, as_of=as_of) if as_of is not None else load_ledger(conn)
        scope = _require_read_scope()
        if scope.allowed_pan_ids is None:
            return ledger
        wanted = set(scope.allowed_pan_ids)
        from chavanni.core.pans import pan_rows

        allowed = {
            str(r["pan"]) for r in pan_rows(conn) if str(r["pan_id"]) in wanted
        }
        restricted = restrict_ledger(ledger, allowed)
        owned: set[int] = set()
        if allowed:
            from chavanni.core.pans import pan_db_value

            marks = ",".join("?" * len(allowed))
            params = sorted(pan_db_value(conn, p) for p in allowed)
            for row in conn.execute(
                f"""
                SELECT DISTINCT le.instrument_id FROM ledger_events le
                JOIN accounts a ON a.id = le.account_id
                WHERE a.owner_pan IN ({marks})
                UNION
                SELECT DISTINCT s.instrument_id FROM statement_snapshots s
                JOIN accounts a ON a.id = s.account_id
                WHERE a.owner_pan IN ({marks})
                """,
                (*params, *params),
            ):
                if row[0] is not None:
                    owned.add(int(row[0]))
        return dataclasses.replace(
            restricted,
            memo={**restricted.memo, _OWNED_INSTRUMENTS_KEY: owned},
        )

    def list_pans() -> list[dict[str, Any]]:
        """List household PANs (masked) with labels and active accounts."""
        conn = _open_ro()
        try:
            ledger = _ledger(conn)
        finally:
            conn.close()
        links = account_links(ledger)
        out = []
        for p in _ordered_pans(ledger):
            info = ledger.pans[p]
            accs = sorted(
                (
                    a
                    for a in ledger.accounts.values()
                    if a.owner_pan == p and a.status != "superseded" and a.superseded_by is None
                ),
                key=lambda a: a.id,
            )
            out.append(
                {
                    "pan_id": info.pan_id,
                    "masked_pan": mask_pan(p),
                    # Mask any PAN-shaped label before returning it.
                    "label": redact_text(info.label),
                    "is_primary": info.is_primary,
                    "accounts_count": len(accs),
                    "accounts": [
                        {
                            "id": a.id,
                            "kind": a.kind,
                            "institution": a.institution,
                            "external_id": (
                                mask_pran(a.external_id) if a.kind == "nps" else a.external_id
                            ),
                            **(
                                {
                                    "settles_into_account_id": links.info(a.id).demat_id,
                                    "settles_into_label": (
                                        "A demat that isn't in Chavanni"
                                        if links.info(a.id).source == "outside"
                                        else links.label(links.info(a.id).demat_id)
                                        if links.info(a.id).demat_id is not None
                                        else None
                                    ),
                                    "settles_into_source": links.info(a.id).source,
                                    "demat_choices": [
                                        {"account_id": cid, "label": links.label(cid)}
                                        for cid in links.holder_demats(a.id)
                                    ],
                                    "stored_link_account_id": ledger.account_links.get(a.id),
                                    "stored_link_outside_demat": bool(
                                        a.id in ledger.account_links
                                        and ledger.account_links[a.id] is None
                                    ),
                                    "proven_link_account_id": links.proven_demat(a.id),
                                    "proven_link_label": (
                                        links.label(proven)
                                        if (proven := links.proven_demat(a.id)) is not None
                                        else None
                                    ),
                                    "folio_links": [
                                        {
                                            "instrument_id": iid,
                                            "instrument_name": (
                                                ledger.instruments[iid].name
                                                if iid in ledger.instruments
                                                else str(iid)
                                            ),
                                            "folio_choices": [
                                                {"account_id": fid, "label": links.label(fid)}
                                                for fid in folio_ids
                                            ],
                                            "settles_into_folio_account_id": links.folio_of(
                                                a.id, iid
                                            ),
                                            "settles_into_folio_label": (
                                                links.label(active)
                                                if (
                                                    active := links.folio_of(a.id, iid)
                                                )
                                                is not None
                                                else None
                                            ),
                                            "stored_folio_account_id": links.stored_folio(
                                                a.id, iid
                                            ),
                                            "separate_units": links.folio_separate(a.id, iid),
                                            "blocked": links.folio_choice_blocked(a.id, iid),
                                            "blocked_reason": links.folio_choice_block_reason(
                                                a.id, iid
                                            ),
                                        }
                                        for iid, folio_ids in links.folio_pairs(a.id)
                                    ],
                                }
                                if account_role(a) == "broker"
                                else {}
                            ),
                        }
                        for a in accs
                    ],
                }
            )
        return out

    def get_overview(
        pan: str | None = None,
        bucket: BucketFilter = "all",
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Return portfolio net worth, cost basis, TWR, XIRR, and provenance as of date."""
        eff_date = _parse_as_of(as_of)
        conn = _open_ro()
        try:
            ledger = _ledger(conn, eff_date)
            staleness = _staleness_limits(conn, get_cfg())
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        rep = replay_lots(ledger)
        hs = compute_holdings(ledger, rep, pan=eff_pan, bucket=bucket)
        totals = portfolio_totals(ledger, hs, pan=eff_pan, bucket=bucket, replay=rep)
        valued = [h for h in hs if h.market_value is not None]
        net_worth = totals.net_worth
        day_summary = day_change_summary(hs)
        twr_start = date(2000, 1, 1)
        twr_res = twr_and_series(
            ledger,
            twr_start,
            eff_date,
            pan=eff_pan,
            bucket=bucket,
            replay=rep,
        )
        xirr_res = totals.xirr
        invested = totals.invested
        gain = totals.gain
        rec_rows = compute_reconcile(ledger, pan=eff_pan, bucket=bucket)
        eff_scope_pan = _effective_scope_pan(ledger, eff_pan)
        ov_pid = _pan_id_for(ledger, eff_scope_pan)
        hq = {
            h.instrument_id: holding_quality(
                ledger,
                h,
                replay=rep,
                reconcile_rows=rec_rows,
                pan=eff_pan,
                bucket=bucket,
                pan_id=ov_pid or (_pan_id_for(ledger, h.owner_pans[0]) if len(h.owner_pans) == 1 else None),
                staleness_days=staleness,
            )
            for h in hs
        }
        has_events = has_scope_events(ledger, pan=eff_pan, bucket=bucket)
        scope_mismatches = mismatch_reasons(ledger, rec_rows, pan=eff_pan)
        is_empty = not hs and not has_events and not scope_mismatches
        total_parts = reasons_except(hq.values(), {UNITS_MISMATCH}) + scope_mismatches
        net_quality = figure_quality(
            "net_worth",
            total_parts,
            figure_known=net_worth is not None,
            empty=is_empty,
            pan_id=ov_pid,
        )
        day_quality = figure_quality(
            "day_change",
            total_parts,
            figure_known=day_summary.change is not None,
            empty=is_empty,
            pan_id=ov_pid,
        )
        invested_quality = figure_quality(
            "invested",
            hq.values(),
            figure_known=invested is not None,
            empty=is_empty,
            pan_id=ov_pid,
        )
        gain_quality = figure_quality(
            "unrealized_gain",
            total_parts,
            figure_known=gain is not None,
            empty=is_empty,
            pan_id=ov_pid,
        )
        mcp_left_out = returns_left_out(ledger, rep, pan=eff_pan, bucket=bucket)
        xirr_quality = returns_quality(
            mcp_left_out,
            hs,
            hq,
            ledger=ledger,
            reconcile_rows=rec_rows,
            pan=eff_pan,
            mode="xirr",
            figure_known=xirr_res.rate_pct is not None,
            empty=is_empty,
            pan_id=ov_pid,
            has_events=has_events,
        )
        twr_quality = returns_quality(
            mcp_left_out,
            hs,
            hq,
            ledger=ledger,
            reconcile_rows=rec_rows,
            pan=eff_pan,
            mode="twr",
            figure_known=twr_res.twr_pct is not None,
            empty=is_empty,
            pan_id=ov_pid,
            has_events=has_events,
        )
        prov = provenance_dates(ledger, hs, pan=eff_pan)
        return {
            "as_of": eff_date.isoformat(),
            "scope": mask_pan(eff_pan) if eff_pan else _family_scope(ledger),
            "bucket": bucket,
            "holdings_count": len(hs),
            "priced_holdings_count": len(valued),
            "total_invested": f"{to_paisa(invested):.2f}" if invested is not None else None,
            "net_worth": f"{to_paisa(net_worth):.2f}" if net_worth is not None else None,
            "unrealized_gain": f"{to_paisa(gain):.2f}" if gain is not None else None,
            "unrealized_gain_pct": (
                f"{totals.gain_pct:.1f}" if totals.gain_pct is not None else None
            ),
            "bonus_stripping_adjustment": f"{to_paisa(totals.bonus_stripping_adjustment):.2f}",
            # Invested and gain leave out holdings with an unknown cost (priced only) and holdings
            # with no price (counted only as unpriced, whatever their cost). XIRR leaves out ones
            # with an unknown cost or purchase date (net worth includes the priced ones).
            "cost_unknown_count": totals.cost_unknown_count,
            "cost_unknown_value": f"{to_paisa(totals.cost_unknown_value):.2f}" if totals.cost_unknown_count else None,
            "unpriced_count": totals.unpriced_count,
            "xirr_excluded_count": totals.xirr_excluded_count,
            # XIRR also leaves out instruments with a sale that has no known price, a transfer out
            # with no value, or a sale with no matching earlier purchase; TWR leaves those out too.
            "twr_excluded_count": totals.twr_excluded_count,
            "returns_left_out": [
                {
                    "code": code,
                    "label": RETURN_LEFT_OUT_LABELS[code],
                    "count": n,
                    "twr": code in TWR_LEFT_OUT_REASONS,
                }
                for code, n in totals.left_out_counts
            ],
            "day_change": f"{to_paisa(day_summary.change):.2f}" if day_summary.change is not None else None,
            "day_change_pct": f"{day_summary.change_pct:.1f}" if day_summary.change_pct is not None else None,
            "day_change_holdings_count": day_summary.holdings_count,
            "day_change_dates": [d.isoformat() for d in day_summary.dates],
            "twr_pct": f"{twr_res.twr_pct:.1f}" if twr_res.twr_pct is not None else None,
            "twr_annualised": twr_res.annualised,
            "twr_period_start": twr_start.isoformat(),
            "twr_period_end": eff_date.isoformat(),
            "twr_period_note": "TWR covers the whole history up to as_of, matching /api/overview without a period.",
            "xirr_pct": str(xirr_res.rate_pct) if xirr_res.rate_pct is not None else None,
            "xirr_annualised": xirr_res.annualised,
            "net_worth_quality": quality_payload(net_quality, pan_id=ov_pid),
            "day_change_quality": quality_payload(day_quality, pan_id=ov_pid),
            "invested_quality": quality_payload(invested_quality, pan_id=ov_pid),
            "gain_quality": quality_payload(gain_quality, pan_id=ov_pid),
            "xirr_quality": quality_payload(xirr_quality, pan_id=ov_pid),
            "twr_quality": quality_payload(twr_quality, pan_id=ov_pid),
            "price_dates": prov["price_dates"],
            "statement_dates": prov["statement_dates"],
            "import_dates": prov["import_dates"],
            "look_through_dates": prov["look_through_dates"],
            "pending_bonus_note": (
                " ".join(h.pending_bonus_note for h in hs if h.pending_bonus_note) or None
            ),
        }

    def get_data_health(
        pan: str | None = None,
        bucket: BucketFilter = "all",
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Return Data Health: completeness, to-do items, statement sources, feeds and last backup."""
        eff_date = _parse_as_of(as_of)
        conn = _open_ro()
        try:
            ledger = _ledger(conn, eff_date)
            eff_pan = _resolve_pan(ledger, pan)
            # A token limited to one PAN sees that PAN's content for a family call too, so its
            # result matches the same token asking for its own PAN; the displayed scope stays
            # "Selected PANs" like every other MCP tool.
            scope_pan = eff_pan
            if scope_pan is None and ledger.memo.get(_RESTRICTED_KEY):
                scope_pan = _effective_scope_pan(ledger, None)
            payload = build_data_health(
                ledger,
                conn,
                get_cfg(),
                pan=scope_pan,
                pan_id=_pan_id_for(ledger, scope_pan),
                bucket=bucket,
                family_scope=_family_scope(ledger),
                today=eff_date,
            )
            if eff_pan is None and ledger.memo.get(_RESTRICTED_KEY):
                payload["scope"] = _family_scope(ledger)
            if ledger.memo.get(_RESTRICTED_KEY):
                _scrub_restricted_data_health(payload, conn, today=eff_date)
            return payload
        finally:
            conn.close()

    def get_holdings(
        pan: str | None = None,
        bucket: BucketFilter = "all",
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """List valued holdings with units, cost basis, price provenance, metadata, and XIRR."""
        eff_date = _parse_as_of(as_of)
        conn = _open_ro()
        try:
            ledger = _ledger(conn, eff_date)
            staleness = _staleness_limits(conn, get_cfg())
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        rep = replay_lots(ledger)
        hs = compute_holdings(ledger, rep, pan=eff_pan, bucket=bucket)
        rec_rows = compute_reconcile(ledger, pan=eff_pan, bucket=bucket)
        scope_left = returns_left_out(
            ledger, rep, pan=eff_pan, bucket=bucket
        ).reasons
        def _xirr_fields(h):
            from chavanni.core.ledger.quality import CORPORATE_ACTION_SIDE, left_out_note

            reasons = list(h.xirr_left_out_reasons)
            if (
                CORPORATE_ACTION_SIDE in reasons
                and CORPORATE_ACTION_SIDE not in scope_left.get(h.instrument_id, ())
            ):
                reasons = [code for code in reasons if code != CORPORATE_ACTION_SIDE]
            return reasons, left_out_note(reasons)

        def _fd_fields(h) -> dict[str, str | None]:
            inst = ledger.instruments.get(h.instrument_id)
            if inst is None or inst.kind != "fixed_deposit":
                return {}
            identity = deposit_terms(inst.metadata)
            summary_fields = {}
            terms = identity
            if h.balance_only:
                latest = max(
                    (rep.cash_balances[(aid, h.instrument_id)] for aid in h.account_ids),
                    key=lambda state: state.valuation_date or date.min,
                )
                terms = latest.fd_summary_terms
                summary_fields = {
                    "fd_tracking": "summary",
                    "fd_as_of": latest.valuation_date.isoformat() if latest.valuation_date else None,
                    "fd_opening_date": terms.get("opening_date"),
                    "fd_reported_principal": terms.get("principal"),
                    "fd_projected_maturity_value": terms.get("projected_maturity_value"),
                }
            return {
                "fd_reference_masked": masked_reference(identity.get("reference", "")),
                "fd_rate_pct": terms.get("rate_pct"),
                "fd_maturity_date": terms.get("maturity_date"),
                **summary_fields,
            }

        return [
            {
                "instrument_id": h.instrument_id,
                "name": h.name,
                "isin": h.isin,
                "kind": h.kind,
                "bucket": h.bucket,
                **_fd_fields(h),
                "amc": h.amc,
                "category": h.category,
                "sub_category": h.sub_category,
                "plan_type": h.plan_type,
                "sector": h.sector,
                "market_cap": h.market_cap,
                "ter": str(h.ter) if h.ter is not None else None,
                "units": f"{h.units:.4f}",
                "avg_cost": f"{h.avg_cost:.4f}" if h.avg_cost is not None else None,
                "cost_basis": f"{to_paisa(h.cost_basis):.2f}" if h.cost_basis is not None else None,
                "latest_price": f"{to_paisa(h.latest_price):.2f}" if h.latest_price is not None else None,
                "price_date": h.price_date.isoformat() if h.price_date else None,
                "price_source": h.price_source,
                "market_value": f"{to_paisa(h.market_value):.2f}" if h.market_value is not None else None,
                "unrealized_gain": f"{to_paisa(h.unrealized_gain):.2f}" if h.unrealized_gain is not None else None,
                "unrealized_gain_pct": (
                    f"{h.unrealized_gain_pct:.1f}" if h.unrealized_gain_pct is not None else None
                ),
                "day_change": f"{to_paisa(h.day_change):.2f}" if h.day_change is not None else None,
                "day_change_pct": str(h.day_change_pct) if h.day_change_pct is not None else None,
                "xirr_pct": str(h.xirr_pct) if h.xirr_pct is not None else None,
                "xirr_annualised": h.xirr_annualised,
                "xirr_left_out_reasons": _xirr_fields(h)[0],
                "xirr_note": _xirr_fields(h)[1],
                "scheme_basis": h.scheme_basis,
                "scheme_basis_source": h.scheme_basis_source,
                "scheme_basis_note": GUESSED_NOTE if h.scheme_basis_source == SOURCE_GUESS else None,
                "owner_pans": [mask_pan(p) for p in h.owner_pans],
                "cost_known": h.cost_known,
                "acquired_known": h.acquired_known,
                "quality_reasons": list(h.quality_reasons),
                "quality_note": h.quality_note,
                "quality": quality_payload(
                    holding_quality(
                        ledger,
                        h,
                        replay=rep,
                        reconcile_rows=rec_rows,
                        pan=eff_pan,
                        bucket=bucket,
                        pan_id=_pan_id_for(ledger, eff_pan)
                        or (_pan_id_for(ledger, h.owner_pans[0]) if len(h.owner_pans) == 1 else None),
                        staleness_days=staleness,
                    ),
                    pan_id=_pan_id_for(ledger, eff_pan)
                    or (_pan_id_for(ledger, h.owner_pans[0]) if len(h.owner_pans) == 1 else None),
                    instrument_id=h.instrument_id,
                ),
                "pending_bonus_units": units_text(h.pending_bonus_units),
                "pending_bonus_due_on": (
                    h.pending_bonus_due_on.isoformat() if h.pending_bonus_due_on else None
                ),
                "pending_bonus_note": h.pending_bonus_note,
                "sgb_details": (
                    _sgb_payload(
                        ledger.instruments[h.instrument_id].isin,
                        ledger.instruments[h.instrument_id].metadata
                        if isinstance(ledger.instruments[h.instrument_id].metadata, dict)
                        else {},
                    )
                    if h.kind == "sgb" and h.instrument_id in ledger.instruments
                    else None
                ),
                "nps_details": (
                    _nps_payload(ledger.instruments[h.instrument_id])
                    if h.kind == "nps" and h.instrument_id in ledger.instruments
                    else None
                ),
                "bonus_stripping_adjustment": f"{to_paisa(h.bonus_stripping_adjustment):.2f}",
                "tax_cost_basis": f"{to_paisa(h.tax_cost_basis):.2f}" if h.tax_cost_basis is not None else None,
                "paid_avg_cost": f"{h.paid_avg_cost:.4f}" if h.paid_avg_cost is not None else None,
                "paid_unrealized_gain": (
                    f"{to_paisa(h.paid_unrealized_gain):.2f}" if h.paid_unrealized_gain is not None else None
                ),
                "paid_unrealized_gain_pct": (
                    f"{h.paid_unrealized_gain_pct:.1f}"
                    if h.paid_unrealized_gain_pct is not None
                    else None
                ),
                "bonus_stripping_note": h.bonus_stripping_note,
                "unmatched_sales": [
                    {
                        "event_id": s.event_id,
                        "instrument_id": s.instrument_id,
                        "instrument_name": s.instrument_name,
                        "isin": s.instrument_isin,
                        "kind": s.instrument_kind,
                        "account_id": s.account_id,
                        "account_label": s.account_label,
                        "sell_date": s.sell_date.isoformat(),
                        "units": f"{s.units:.4f}",
                        "event_type": s.event_type,
                        "cause": s.cause,
                        "still_held": s.still_held,
                    }
                    for s in h.unmatched_sales
                ],
            }
            for h in hs
        ]

    def get_unmatched_sales(
        pan: str | None = None,
        bucket: BucketFilter = "all",
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """List every sale/disposal with no matching purchase in scope, held or sold out."""
        eff_date = _parse_as_of(as_of)
        conn = _open_ro()
        try:
            ledger = _ledger(conn, eff_date)
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        return [
            {
                "event_id": s.event_id,
                "instrument_id": s.instrument_id,
                "instrument_name": s.instrument_name,
                "isin": s.instrument_isin,
                "kind": s.instrument_kind,
                "account_id": s.account_id,
                "account_label": s.account_label,
                "sell_date": s.sell_date.isoformat(),
                "units": f"{s.units:.4f}",
                "event_type": s.event_type,
                "cause": s.cause,
                "still_held": s.still_held,
            }
            for s in compute_unmatched_sales(ledger, pan=eff_pan, bucket=bucket)
        ]

    def get_lots(
        pan: str | None = None,
        instrument_id: int | None = None,
        bucket: BucketFilter = "all",
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """List open FIFO lots with acquisition dates, valuation, and tax classification."""
        eff_date = _parse_as_of(as_of)
        conn = _open_ro()
        try:
            ledger = _ledger(conn, eff_date)
            staleness = _staleness_limits(conn, get_cfg())
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        _require_instrument(ledger, instrument_id)
        rep = replay_lots(ledger)
        held_ids = held_instrument_ids(rep, pan=eff_pan)
        out = []
        for lot in rep.open_lots:
            if eff_pan and lot.owner_pan != eff_pan:
                continue
            if lot.instrument_id not in held_ids:
                continue
            if instrument_id is not None and lot.instrument_id != instrument_id:
                continue
            if lot.remaining_units <= ZERO:
                continue
            inst = ledger.instruments[lot.instrument_id]
            if not inst.matches_bucket(bucket):
                continue
            acc = ledger.accounts[lot.account_id]
            px = latest_price(
                ledger,
                lot.instrument_id,
                max_step_back_days=None,
                pan=eff_pan,
                account_id=lot.account_id,
            )
            mv = (lot.remaining_units * px.price) if px is not None else None
            basis_now = scheme_class_on(ledger, lot.instrument_id, eff_date)
            basis = basis_now.basis
            # An unknown purchase date has no term; an unknown cost no cost or gain. A split lot's
            # term depends on whether it is at a gain, so with no price or cost it has none. Never a
            # guess. One helper is shared with Holdings, tax harvesting and the quality model.
            decision, lot_rule_note, _basis_ctx = open_lot_tax_context(
                ledger, lot, price=px.price if px is not None else None, on_date=eff_date
            )
            if decision is None:
                days_to_ltcg: int | None = None
            elif decision.term in ("LTCG", "EXEMPT"):
                days_to_ltcg = 0
            elif decision.ltcg_threshold_days >= 999999:
                days_to_ltcg = None
            else:
                days_to_ltcg = max(0, decision.ltcg_threshold_days + 1 - decision.holding_days)
            out.append(
                {
                    "lot_id": lot.lot_id,
                    "instrument_id": lot.instrument_id,
                    "instrument_name": inst.name,
                    "isin": inst.isin,
                    "kind": inst.effective_kind,
                    "owner_pan": mask_pan(lot.owner_pan) if lot.owner_pan else None,
                    "account_label": format_account_label(acc.institution, acc.external_id, acc.kind),
                    "acq_date": lot.acq_date.isoformat() if lot.acquired_known else None,
                    "recorded_on": lot.recorded_on.isoformat() if lot.recorded_on else None,
                    "remaining_units": f"{lot.remaining_units:.4f}",
                    "unit_cost": f"{lot.unit_cost:.4f}" if lot.cost_known else None,
                    "remaining_cost": f"{to_paisa(lot.remaining_cost):.2f}" if lot.cost_known else None,
                    "paid_unit_cost": f"{lot.paid_unit_cost:.4f}" if lot.cost_known else None,
                    "paid_remaining_cost": (
                        f"{to_paisa(lot.paid_remaining_cost):.2f}" if lot.cost_known else None
                    ),
                    "bonus_stripping_adjustment": f"{to_paisa(lot.bonus_stripping_adjustment):.2f}",
                    "bonus_stripping_note": lot.bonus_stripping_note,
                    "paid_unrealized_gain": (
                        f"{to_paisa(pug):.2f}"
                        if (pug := lot.paid_unrealized_gain(mv)) is not None
                        else None
                    ),
                    "latest_price": f"{to_paisa(px.price):.2f}" if px is not None else None,
                    "market_value": f"{to_paisa(mv):.2f}" if mv is not None else None,
                    "unrealized_gain": f"{to_paisa(ug):.2f}" if (ug := lot.unrealized_gain(mv)) is not None else None,
                    "holding_days": decision.holding_days if decision else None,
                    "holding_from": decision.holding_from.isoformat() if decision else None,
                    "rule_note": _join_notes(lot_rule_note, lot.bonus_stripping_note),
                    "tax_term": decision.term if decision else None,
                    "tax_section": decision.section if decision else None,
                    "tax_rate_pct": str(decision.rate_pct) if decision and decision.rate_pct is not None else None,
                    "scheme_basis": basis,
                    "scheme_basis_source": basis_now.source,
                    "scheme_basis_note": GUESSED_NOTE if basis_now.guessed else None,
                    "days_to_ltcg": days_to_ltcg,
                    "cost_known": lot.cost_known,
                    "acquired_known": lot.acquired_known,
                    "quality_reasons": list(lot.quality_reasons),
                    "quality_note": lot.quality_note,
                    "quality": quality_payload(
                        lot_quality(
                            ledger,
                            lot,
                            price=px.price if px is not None else None,
                            price_date=px.as_of if px is not None else None,
                            kind=inst.effective_kind,
                            price_source=px.source if px is not None else None,
                            scheme_basis=basis,
                            pan_id=_pan_id_for(ledger, lot.owner_pan),
                            classification_guessed=basis_now.guessed,
                            rule_note=lot_rule_note,
                            staleness_days=staleness,
                        ),
                        pan_id=_pan_id_for(ledger, lot.owner_pan),
                        instrument_id=lot.instrument_id,
                    ),
                }
            )
        out.sort(key=lambda r: (r["acq_date"] or r["recorded_on"] or "", r["instrument_name"]))
        return out

    def list_events(
        pan: str | None = None,
        instrument_id: int | None = None,
        event_type: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List append-only ledger events with optional filters and offset pagination."""
        d_from = _parse_iso_date(from_date, "from_date")
        d_to = _parse_iso_date(to_date, "to_date")
        safe_limit = _clamp_limit(limit)
        safe_offset = _clamp_offset(offset)
        ev_type_filter = event_type.strip().upper() if event_type and event_type.strip() else None
        if ev_type_filter and ev_type_filter not in _VALID_EVENT_TYPE_SET:
            raise ValueError(
                f"Unknown event_type '{event_type}'. Valid event types: {', '.join(_VALID_EVENT_TYPES)}."
            )

        conn = _open_ro()
        try:
            ledger = _ledger(conn)
            eff_pan = _resolve_pan(ledger, pan)
            _require_instrument(ledger, instrument_id)
            selected_events = []
            skipped = 0
            for ev in reversed(ledger.listed_events):
                acc = ledger.accounts[ev.account_id]
                if eff_pan and acc.owner_pan != eff_pan:
                    continue
                if instrument_id is not None and ev.instrument_id != instrument_id:
                    continue
                if ev_type_filter and ev.event_type.upper() != ev_type_filter:
                    continue
                if d_from and ev.trade_date < d_from:
                    continue
                if d_to and ev.trade_date > d_to:
                    continue
                if skipped < safe_offset:
                    skipped += 1
                    continue
                selected_events.append(ev)
                if len(selected_events) >= safe_limit:
                    break

            raw_rows_by_id: dict[int, Any] = {}
            if selected_events:
                ev_ids = [ev.id for ev in selected_events]
                marks = ",".join("?" for _ in ev_ids)
                for r in conn.execute(
                    f"SELECT id, event_type, quantity, price, amount, fees, detail "
                    f"FROM ledger_events WHERE id IN ({marks})",
                    tuple(ev_ids),
                ):
                    raw_rows_by_id[int(r["id"])] = r
        finally:
            conn.close()

        def _exact_detail_amount(det: dict[str, Any], key: str) -> str | None:
            raw_v = det.get(key)
            if raw_v is None or raw_v == "":
                return None
            try:
                return plain_units(Decimal(str(raw_v)))
            except Exception:  # noqa: BLE001
                return str(raw_v)

        out = []
        for ev in selected_events:
            acc = ledger.accounts[ev.account_id]
            inst = ledger.instruments[ev.instrument_id]
            raw_row = raw_rows_by_id.get(ev.id)
            if raw_row is not None:
                raw_qty = Decimal(str(raw_row["quantity"]))
                raw_px = Decimal(str(raw_row["price"]))
                raw_amt = Decimal(str(raw_row["amount"]))
                raw_fees = Decimal(str(raw_row["fees"]))
                try:
                    raw_detail = json.loads(str(raw_row["detail"] or "{}"))
                    if not isinstance(raw_detail, dict):
                        raw_detail = {}
                except json.JSONDecodeError:
                    raw_detail = {}
                raw_ev_type = str(raw_row["event_type"])
            else:
                raw_qty = ev.quantity
                raw_px = ev.price
                raw_amt = ev.amount
                raw_fees = ev.fees
                raw_detail = ev.detail if isinstance(ev.detail, dict) else {}
                raw_ev_type = ev.event_type

            stored_facts = (
                acquisition_facts(raw_ev_type, raw_detail, raw_amt, raw_fees)
                if raw_ev_type in ACQUISITION_EVENTS
                else KNOWN
            )
            acq_on_raw = (
                raw_detail.get(ACQUIRED_ON_KEY)
                if raw_ev_type in ACQUIRED_ON_EVENT_TYPES
                else None
            )
            nps_sc = bool(raw_detail.get("nps_scheme_change"))
            out.append(
                {
                    "id": ev.id,
                    "trade_date": ev.trade_date.isoformat(),
                    "event_type": ev.event_type,
                    "instrument_id": ev.instrument_id,
                    "instrument_name": inst.name,
                    "instrument_kind": inst.kind,
                    "account_label": format_account_label(acc.institution, acc.external_id, acc.kind),
                    "owner_pan": mask_pan(acc.owner_pan) if acc.owner_pan else None,
                    "quantity": f"{ev.quantity:.4f}",
                    "price": f"{to_paisa(ev.price):.2f}",
                    "amount": (
                        f"{to_paisa(
                            ev.amount
                            if (
                                isinstance(ev.detail, dict)
                                and ev.detail.get('entered_for_units') is not None
                            )
                            or ev.source_kind == 'manual_edit'
                            else statement_display_amount(
                                ev.statement_units, abs(ev.quantity), ev.amount
                            )
                        ):.2f}"
                        if ev.event_type == "OPENING_LOT" and ev.statement_units is not None
                        else f"{to_paisa(ev.amount):.2f}"
                    ),
                    "fees": f"{to_paisa(ev.fees):.2f}",
                    "exact_quantity": plain_units(raw_qty),
                    "exact_price": plain_units(raw_px),
                    "exact_amount": plain_units(raw_amt),
                    "exact_fees": plain_units(raw_fees),
                    "cost_known": stored_facts.cost_known,
                    "acquired_known": stored_facts.acquired_known,
                    "acquired_on": str(acq_on_raw) if acq_on_raw else None,
                    "employee_amount": _exact_detail_amount(raw_detail, EPF_EMPLOYEE_KEY),
                    "employer_amount": _exact_detail_amount(raw_detail, EPF_EMPLOYER_KEY),
                    "voluntary_amount": _exact_detail_amount(raw_detail, "voluntary_amount"),
                    "taxable_corpus": _exact_detail_amount(raw_detail, EPF_TAXABLE_CORPUS_KEY),
                    "nps_charge": bool(raw_detail.get("nps_charge")),
                    "nps_scheme_change": nps_sc,
                    "nps_change_id": (
                        str(raw_detail.get("change_id"))
                        if nps_sc and raw_detail.get("change_id")
                        else None
                    ),
                    "source_kind": ev.source_kind,
                    "quality_reasons": (
                        []
                        if (ev.detail if isinstance(ev.detail, dict) else {}).get("nps_scheme_change")
                        else list(event_facts_with_replay(ledger, ev).reasons)
                    ),
                    "quality": quality_payload(
                        event_quality(ledger, ev, pan_id=_pan_id_for(ledger, acc.owner_pan)),
                        pan_id=_pan_id_for(ledger, acc.owner_pan),
                        instrument_id=ev.instrument_id,
                    ),
                    "statement_units": (
                        plain_units(ev.statement_units) if ev.statement_units is not None else None
                    ),
                    "statement_explained": (
                        plain_units(ev.statement_explained)
                        if ev.statement_explained is not None
                        else None
                    ),
                    "statement_note": (
                        statement_balance_note(ev.statement_units, ev.statement_explained)
                        if ev.statement_units is not None and ev.statement_explained is not None
                        else None
                    ),
                }
            )
        return out

    def get_reconcile_status(pan: str | None = None, bucket: BucketFilter = "all") -> list[dict[str, Any]]:
        """Compare statement closing balances against computed FIFO holdings."""
        conn = _open_ro()
        try:
            ledger = _ledger(conn)
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        return [
            {
                "account_label": r.account_label,
                "owner_pan": mask_pan(r.owner_pan) if r.owner_pan else None,
                "instrument_name": r.instrument_name,
                "as_of": r.as_of.isoformat(),
                "source_kind": r.source_kind,
                "reported_units": f"{r.reported_units:.4f}",
                "computed_units": f"{r.computed_units:.4f}",
                "diff_units": f"{r.diff_units:.4f}",
                "status": r.status,
                "scope": r.scope,
                "quality": quality_payload(
                    reconcile_row_quality(
                        r, ledger=ledger, pan_id=_pan_id_for(ledger, r.owner_pan)
                    ),
                    pan_id=_pan_id_for(ledger, r.owner_pan),
                ),
                "breakdown": [
                    {
                        "account_label": pt.account_label,
                        "computed_units": f"{pt.computed_units:.4f}",
                        "reported_units": f"{pt.reported_units:.4f}" if pt.reported_units is not None else None,
                        "as_of": pt.as_of.isoformat() if pt.as_of is not None else None,
                    }
                    for pt in r.breakdown
                ],
                "note": r.note,
                "corporate_action_hint": r.corporate_action_hint,
            }
            for r in compute_reconcile(ledger, pan=eff_pan, bucket=bucket)
        ]

    def get_job_status(limit: int = 10) -> list[dict[str, Any]]:
        """Return recent sync and backup job runs."""
        safe_limit = _clamp_limit(limit, maximum=200)
        scope = _require_read_scope()
        conn = _open_ro()
        try:
            restricted = _restricted_allowed_pans(conn, scope) is not None
            rows = conn.execute(
                "SELECT job_name, status, started_at, finished_at, summary, error FROM job_runs ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        finally:
            conn.close()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            if restricted:
                item["summary"], item["error"], item["status"] = _scrub_restricted_job_row(
                    str(item.get("job_name") or ""),
                    item.get("summary"),
                    item.get("error"),
                    item.get("status"),
                )
                if isinstance(item.get("error"), str):
                    item["error"] = redact_text_keep_example(item["error"])[:240]
            out.append(item)
        return out

    def get_corporate_action_feed(
        isin: str | None = None,
        symbol: str | None = None,
        exchange: Literal["NSE", "BSE"] | None = None,
        category: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        held_only: bool = True,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Read stored NSE/BSE corporate-action feed observations and coverage (read-only)."""
        from chavanni.core.feeds.bse_bhavcopy import held_equity_instruments
        from chavanni.core.feeds.corporate_actions_coverage import corporate_action_coverage
        from chavanni.core.jobs import latest_feed_check, latest_feed_run

        safe_limit = _clamp_limit(limit, maximum=500)
        scope = _require_read_scope()
        conn = _open_ro()
        try:
            allowed_pans = _restricted_allowed_pans(conn, scope)
            restricted = allowed_pans is not None
            held = held_equity_instruments(conn, allowed_pans=allowed_pans)
            held_isins: set[str] = set()
            for h in held:
                held_isins.update(h.group_isins)

            all_rows = conn.execute(
                """
                SELECT id, source, exchange, trade_date, ex_date, record_date, symbol, series,
                       scrip_code, isin, new_isin, raw_purpose, event_category, prev_close,
                       close_price, source_file, source_url, fetched_at
                FROM corporate_action_feed
                ORDER BY ex_date DESC, id DESC
                """
            ).fetchall()

            # Apply PAN & held_only visibility restriction BEFORE filtering, counting, and pagination.
            # Conditional BSE rows exist only because a share is held, so for restricted tokens
            # they are restricted to that token's own held ISINs even when held_only=False.
            visible: list[dict[str, Any]] = []
            norm_isin = isin.strip().upper() if isin else None
            norm_symbol = symbol.strip().upper() if symbol else None
            norm_exch = exchange.strip().upper() if exchange else None
            norm_cat = category.strip().lower() if category else None
            norm_from = from_date.strip()[:10] if from_date else None
            norm_to = to_date.strip()[:10] if to_date else None

            for r in all_rows:
                r_isin = str(r["isin"] or "").upper()
                r_new_isin = str(r["new_isin"] or "").upper()
                in_held = (bool(r_isin) and r_isin in held_isins) or (
                    bool(r_new_isin) and r_new_isin in held_isins
                )
                if restricted and str(r["source"]) == "bse_bhavcopy" and not in_held:
                    continue
                if held_only and not in_held:
                    continue
                if norm_isin and r_isin != norm_isin and r_new_isin != norm_isin:
                    continue
                if norm_symbol and str(r["symbol"] or "").upper() != norm_symbol:
                    continue
                if norm_exch and str(r["exchange"] or "").upper() != norm_exch:
                    continue
                if norm_cat and str(r["event_category"] or "").lower() != norm_cat:
                    continue
                r_ex = str(r["ex_date"] or "")
                if norm_from and r_ex < norm_from:
                    continue
                if norm_to and r_ex > norm_to:
                    continue
                visible.append(dict(r))

            coverage = corporate_action_coverage(conn, allowed_pans=allowed_pans)
            run = latest_feed_run(conn, "sync-corporate-actions")
            check = latest_feed_check(conn, "sync-corporate-actions")
            err_text = run.error
            status_text = run.status
            data_date_str = check.data_date.isoformat() if check.data_date else None
            last_success_at = check.last_checked_at
            if restricted:
                from chavanni.core.feeds.corporate_actions_sync import latest_nse_ca_ok

                nse_ok_date, nse_ok_at = latest_nse_ca_ok(conn)
                if nse_ok_date is not None and (
                    data_date_str is None or nse_ok_date.isoformat() > data_date_str
                ):
                    data_date_str = nse_ok_date.isoformat()
                    if nse_ok_at:
                        last_success_at = nse_ok_at
                if err_text:
                    scrubbed_err = _scrub_restricted_ca_error(err_text)
                    if scrubbed_err is None:
                        status_text = "ok" if (last_success_at or nse_ok_at) else None
                    err_text = scrubbed_err
            return {
                "rows": visible[:safe_limit],
                "total_count": len(visible),
                "truncated": len(visible) > safe_limit,
                "coverage": coverage,
                "feed_status": {
                    "last_run_at": run.last_run_at,
                    "status": status_text,
                    "error": err_text,
                    "last_success_at": last_success_at,
                    "data_date": data_date_str,
                },
            }
        finally:
            conn.close()

    def get_realized_gains(
        pan: str | None = None,
        fy: str | None = None,
        include_rows: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Compute per-PAN or household-wide realized FIFO capital gains for a financial year."""
        target_fy = _resolve_fy(fy)
        safe_limit = _clamp_limit(limit)
        conn = _open_ro()
        try:
            ledger = _ledger(conn)
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        rep_replay = replay_lots(ledger)

        if eff_pan is not None:
            rep = realized_gains(ledger, target_fy, eff_pan, rep_replay)
            pan_id = _pan_id_for(ledger, eff_pan)
            return _format_gains_report(
                rep,
                include_rows=include_rows,
                limit=safe_limit,
                ledger=ledger,
                pan_id=pan_id,
                full_rep=rep,
            )

        reps = [realized_gains(ledger, target_fy, p, rep_replay) for p in _ordered_pans(ledger)]
        rep_pan_ids = {r.pan: _pan_id_for(ledger, r.pan) for r in reps}
        rep_gains_q = {
            r.pan: gains_report_quality(ledger, r, pan_id=rep_pan_ids.get(r.pan), tax=False)
            for r in reps
        }
        rep_tax_q = {
            r.pan: gains_report_quality(ledger, r, pan_id=rep_pan_ids.get(r.pan), tax=True)
            for r in reps
        }
        fam_figure_known = any(r.rows for r in reps) or not any(r.incomplete_rows for r in reps)
        fam_pan_id = _pan_id_for(ledger, _effective_scope_pan(ledger, eff_pan))
        fam_gains_q = total_quality(
            rep_gains_q.values(),
            figure="realized_gains",
            figure_known=fam_figure_known,
            empty=not reps,
            pan_id=fam_pan_id,
        )
        fam_tax_q = total_quality(
            rep_tax_q.values(),
            figure="tax_totals",
            figure_known=fam_figure_known,
            empty=not reps,
            pan_id=fam_pan_id,
        )
        out: dict[str, Any] = {
            "fy": target_fy,
            "scope": _family_scope(ledger),
            "pan": None,
            "ltcg_112a_gain": f"{to_paisa(sum((r.ltcg_112a_gain for r in reps), ZERO)):.2f}",
            "ltcg_112a_exemption_limit": f"{to_paisa(sum((r.ltcg_112a_exemption_limit for r in reps), ZERO)):.2f}",
            "ltcg_112a_headroom": _headroom(
                sum((r.ltcg_112a_headroom for r in reps), ZERO), all(r.totals_complete for r in reps)
            ),
            "estimate_note": _family_estimate_note(reps),
            "estimate_leaves_out": list(merge_estimate_leaves_out(reps)),
            **_exemption_order_fields(reps, target_fy),
            "rules_disclaimer": RULES_DISCLAIMER,
            "ltcg_112a_exemption_left": f"{to_paisa(sum((r.ltcg_112a_exemption_left for r in reps), ZERO)):.2f}",
            "ltcg_112a_taxable": f"{to_paisa(sum((r.ltcg_112a_taxable for r in reps), ZERO)):.2f}",
            "stcg_111a_gain": f"{to_paisa(sum((r.stcg_111a_gain for r in reps), ZERO)):.2f}",
            "stcg_slab_gain": f"{to_paisa(sum((r.stcg_slab_gain for r in reps), ZERO)):.2f}",
            "ltcg_112_gain": f"{to_paisa(sum((r.ltcg_112_gain for r in reps), ZERO)):.2f}",
            "exempt_gain": f"{to_paisa(sum((r.exempt_gain for r in reps), ZERO)):.2f}",
            "estimated_stcg_111a_tax": f"{to_paisa(sum((r.estimated_stcg_111a_tax for r in reps), ZERO)):.2f}",
            "estimated_ltcg_112a_tax": f"{to_paisa(sum((r.estimated_ltcg_112a_tax for r in reps), ZERO)):.2f}",
            "estimated_ltcg_112_tax": f"{to_paisa(sum((r.estimated_ltcg_112_tax for r in reps), ZERO)):.2f}",
            "estimated_total_tax": f"{to_paisa(sum((r.estimated_total_tax for r in reps), ZERO)):.2f}",
            "rows_count": sum(len(r.rows) for r in reps),
            "guessed_class_count": sum(r.guessed_class_count for r in reps),
            "guessed_class_note": GUESSED_NOTE if any(r.guessed_class_count for r in reps) else None,
            "excluded_sales_count": sum(r.excluded_sales_count for r in reps),
            "totals_complete": all(r.totals_complete for r in reps),
            "incomplete_rows": sorted(
                (
                    _format_incomplete_row(
                        ir, mask_pan(r.pan), pan_id=rep_pan_ids.get(r.pan), fy=r.fy
                    )
                    for r in reps
                    for ir in r.incomplete_rows
                ),
                key=lambda x: (
                    x["sell_date"],
                    x["sell_event_id"],
                    x["lot_id"] is None,
                    x["lot_id"] or 0,
                ),
            )[:safe_limit],
            "speculative_gain": f"{to_paisa(sum((r.speculative_gain for r in reps), ZERO)):.2f}",
            "speculative_rows_count": sum(r.speculative_rows_count for r in reps),
            "speculative_rows": sorted(
                (
                    _format_speculative_row(sr, mask_pan(r.pan), fy=r.fy)
                    for r in reps
                    for sr in r.speculative_rows
                ),
                key=lambda x: (
                    x["sell_date"],
                    x["sell_event_id"],
                    x["buy_event_id"],
                    x["instrument_id"],
                ),
            )[:safe_limit],
            "speculative_rule_status": SPECULATIVE_RULE_STATUS,
            "speculative_rule_ref": SPECULATIVE_RULE_REF,
            "speculative_note": SPECULATIVE_NOTE,
            "loss_set_off_rule_status": LOSS_SET_OFF_RULE_STATUS,
            "loss_set_off_rule_ref": LOSS_SET_OFF_RULE_REF,
            "loss_set_off_note": loss_set_off_note(target_fy),
            "gains_quality": quality_payload(fam_gains_q, pan_id=fam_pan_id),
            "tax_quality": quality_payload(fam_tax_q, pan_id=fam_pan_id),
            "by_pan": [
                _format_gains_report(
                    r,
                    include_rows=False,
                    limit=safe_limit,
                    ledger=ledger,
                    pan_id=rep_pan_ids.get(r.pan),
                    full_rep=r,
                )
                for r in reps
            ],
        }
        _leave_out_unknown_figures(
            out,
            unknown_figures(
                gains_quality_state=fam_gains_q.state,
                tax_quality_state=fam_tax_q.state,
                headroom_known=all(r.totals_complete for r in reps),
            ),
        )
        if any(q.state == "unknown" for q in rep_tax_q.values()):
            # One person's unused exemption isn't known, so the family's isn't either.
            out["ltcg_112a_exemption_left"] = None
            if "ltcg_112a_exemption_left" not in out["unknown_figures"]:
                out["unknown_figures"].append("ltcg_112a_exemption_left")
        if not out["totals_complete"]:
            out["headroom_note"] = _HEADROOM_UNKNOWN_NOTE
        if include_rows:
            merged_rows = sorted(
                (
                    {
                        **row_dict,
                    }
                    for r in reps
                    for row_dict in _format_gains_report(
                        r,
                        include_rows=True,
                        limit=len(r.rows),
                        ledger=ledger,
                        pan_id=rep_pan_ids.get(r.pan),
                        full_rep=r,
                    )["rows"]
                ),
                key=lambda x: (
                    x["sell_date"],
                    x["sell_event_id"],
                    x["lot_id"] is None,
                    x["lot_id"] or 0,
                ),
            )
            out["rows"] = merged_rows[:safe_limit]
        return out

    def get_tax_harvesting(
        pan: str | None = None,
        fy: str | None = None,
        bucket: BucketFilter = "all",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Return tax-harvesting options to discuss for a PAN or the household (not advice)."""
        target_fy = _resolve_fy(fy)
        safe_limit = _clamp_limit(limit, maximum=100)
        conn = _open_ro()
        try:
            ledger = _ledger(conn)
            staleness = _staleness_limits(conn, get_cfg())
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        rep_replay = replay_lots(ledger)

        if eff_pan is not None:
            res = tax_harvesting(ledger, target_fy, eff_pan, rep_replay, bucket=bucket)
            h_pid = _pan_id_for(ledger, eff_pan)
            h_gains = realized_gains(ledger, target_fy, eff_pan, rep_replay)
            one = _harvest_summary(res, mask_pan(eff_pan), pan=eff_pan)
            _harvest_limited_lists(
                one,
                gain_suggestions=[
                    _format_harvest_suggestion(
                        c,
                        eff_pan,
                        ledger=ledger,
                        pan_id=h_pid,
                        staleness_days=staleness,
                        fy=res.fy,
                    )
                    for c in res.gain_suggestions
                ],
                loss_suggestions=[
                    _format_harvest_suggestion(
                        c,
                        eff_pan,
                        ledger=ledger,
                        pan_id=h_pid,
                        staleness_days=staleness,
                        fy=res.fy,
                    )
                    for c in res.loss_suggestions
                ],
                left_out=[
                    _format_harvest_left_out(e, eff_pan) for e in res.left_out
                ],
                limit=safe_limit,
            )
            one["quality"] = quality_payload(
                gains_report_quality(
                    ledger, h_gains, pan_id=h_pid, tax=True, figure="harvesting"
                ),
                pan_id=h_pid,
            )
            return one

        ordered_pans = _ordered_pans(ledger)
        results = [
            (p, tax_harvesting(ledger, target_fy, p, rep_replay, bucket=bucket))
            for p in ordered_pans
        ]
        fam_gains_reps = [
            (p, realized_gains(ledger, target_fy, p, rep_replay))
            for p in ordered_pans
        ]
        fam_h_figure = any(r.rows for _, r in fam_gains_reps) or not any(
            r.incomplete_rows for _, r in fam_gains_reps
        )
        fam_h_pid = _pan_id_for(ledger, _effective_scope_pan(ledger, eff_pan))
        fam_h_quality = total_quality(
            (
                gains_report_quality(
                    ledger,
                    r,
                    pan_id=_pan_id_for(ledger, p),
                    tax=True,
                    figure="harvesting",
                )
                for p, r in fam_gains_reps
            ),
            figure="harvesting",
            figure_known=fam_h_figure,
            empty=not fam_gains_reps,
            pan_id=fam_h_pid,
        )
        # Keep each PAN's processing order so every option is still worked out on top of
        # the options before it in the household list.
        gain_pairs = [
            (p, c) for p, res in results for c in res.gain_suggestions
        ]
        loss_pairs = [
            (p, c) for p, res in results for c in res.loss_suggestions
        ]
        left_pairs = [(p, e) for p, res in results for e in res.left_out]
        all_complete = all(res.totals_complete for _, res in results)
        fam: dict[str, Any] = {
            "fy": target_fy,
            "scope": _family_scope(ledger),
            "ltcg_112a_realized": f"{to_paisa(sum((res.ltcg_112a_realized for _, res in results), ZERO)):.2f}",
            "ltcg_112a_limit": f"{to_paisa(sum((res.ltcg_112a_limit for _, res in results), ZERO)):.2f}",
            "ltcg_112a_headroom": _headroom(
                sum((res.ltcg_112a_headroom for _, res in results), ZERO), all_complete
            ),
            "estimate_note": _family_estimate_note(res for _, res in results),
            "estimate_leaves_out": list(merge_estimate_leaves_out(res for _, res in results)),
            **_exemption_order_fields((res for _, res in results), target_fy),
            "rules_disclaimer": RULES_DISCLAIMER,
            "stcg_realized": f"{to_paisa(sum((res.stcg_realized for _, res in results), ZERO)):.2f}",
            "excluded_sales_count": sum(res.excluded_sales_count for _, res in results),
            "totals_complete": all_complete,
            "headroom_note": None if all_complete else _HEADROOM_UNKNOWN_NOTE,
            "option_note": results[0][1].option_note if results else HARVEST_OPTION_NOTE,
            "separate_lists_note": (
                results[0][1].separate_lists_note if results else SEPARATE_LISTS_NOTE
            ),
            "year_note": results[0][1].year_note if results else None,
            "rows_filter": bucket or "all",
            "by_pan": [
                _harvest_summary(res, mask_pan(p), pan=p) for p, res in results
            ],
            "quality": quality_payload(fam_h_quality, pan_id=fam_h_pid),
        }
        if len(results) == 1:
            fam["loss_offset_note"] = results[0][1].loss_offset_note
        _harvest_limited_lists(
            fam,
            gain_suggestions=[
                _format_harvest_suggestion(
                    c,
                    p,
                    ledger=ledger,
                    pan_id=_pan_id_for(ledger, p),
                    staleness_days=staleness,
                    fy=target_fy,
                )
                for p, c in gain_pairs
            ],
            loss_suggestions=[
                _format_harvest_suggestion(
                    c,
                    p,
                    ledger=ledger,
                    pan_id=_pan_id_for(ledger, p),
                    staleness_days=staleness,
                    fy=target_fy,
                )
                for p, c in loss_pairs
            ],
            left_out=[_format_harvest_left_out(e, p) for p, e in left_pairs],
            limit=safe_limit,
        )
        return fam

    def get_look_through(
        pan: str | None = None,
        bucket: BucketFilter = "all",
        as_of: str | None = None,
        top_n: int = 25,
        min_overlap_pct: float = 25.0,
    ) -> dict[str, Any]:
        """Compute look-through coverage, exposures, SEBI Feb-2026 overlap, allocations and plan audit."""
        eff_date = _parse_as_of(as_of)
        safe_top = _clamp_limit(top_n, maximum=100)
        try:
            min_ov = Decimal(str(min_overlap_pct))
        except Exception as exc:  # noqa: BLE001
            raise ValueError("min_overlap_pct must be a number from 0 to 100.") from exc
        if not min_ov.is_finite() or min_ov < 0 or min_ov > 100:
            raise ValueError("min_overlap_pct must be a number from 0 to 100.")
        conn = _open_ro()
        try:
            ledger = _ledger(conn, eff_date)
            staleness = _staleness_limits(conn, get_cfg())
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        rep = replay_lots(ledger)
        holdings_list = compute_holdings(ledger, rep, pan=eff_pan, bucket=bucket)
        lt = compute_look_through(
            ledger,
            pan=eff_pan,
            bucket=bucket,
            holdings_list=holdings_list,
            staleness_days=staleness,
            replay=rep,
        )
        payload = lookthrough_payload(lt, pan_id=_pan_id_for(ledger, eff_pan))
        payload["scope"] = mask_pan(eff_pan) if eff_pan else _family_scope(ledger)
        payload["underlying_stocks_total"] = len(lt.underlying_stocks)
        payload["underlying_stocks"] = payload["underlying_stocks"][:safe_top]
        payload["high_overlap_pairs"] = [
            {
                "scheme_a": c.scheme_a_name,
                "scheme_b": c.scheme_b_name,
                "overlap_pct": f"{c.overlap_pct:.1f}",
                "common_stocks": c.common_stocks,
            }
            for c in lt.overlap_matrix
            if c.scheme_a_id < c.scheme_b_id and c.overlap_pct >= min_ov
        ]
        return payload

    def get_income_summary(pan: str | None = None, fy: str | None = None) -> dict[str, Any]:
        """Return dividend, SGB coupon, and EPF/PPF interest summary for an Indian FY."""
        target_fy = _resolve_fy(fy)
        conn = _open_ro()
        try:
            ledger = _ledger(conn)
        finally:
            conn.close()
        eff_pan = _resolve_pan(ledger, pan)
        rep = compute_income(ledger, target_fy, pan=eff_pan)
        rep_pan_id = _pan_id_for(ledger, eff_pan)
        return {
            "fy": rep.fy,
            "scope": mask_pan(eff_pan) if eff_pan else _family_scope(ledger),
            "total_income": f"{to_paisa(rep.total_income):.2f}",
            "taxable_dividend": f"{to_paisa(rep.taxable_dividend):.2f}",
            "exempt_dividend": f"{to_paisa(rep.exempt_dividend):.2f}",
            "taxable_interest": (
                None if rep.taxable_interest is None else f"{to_paisa(rep.taxable_interest):.2f}"
            ),
            "exempt_interest": (
                None if rep.exempt_interest is None else f"{to_paisa(rep.exempt_interest):.2f}"
            ),
            "unknown_interest": f"{to_paisa(rep.unknown_interest):.2f}",
            "rule_version": rep.rule_version,
            "total_dividend": f"{to_paisa(rep.total_dividend):.2f}",
            "gross_interest": f"{to_paisa(rep.gross_interest):.2f}",
            "epf_taxable_interest": (
                None
                if rep.epf_taxable_interest is None
                else f"{to_paisa(rep.epf_taxable_interest):.2f}"
            ),
            "epf_exempt_interest": (
                None
                if rep.epf_exempt_interest is None
                else f"{to_paisa(rep.epf_exempt_interest):.2f}"
            ),
            "epf_unknown_interest": f"{to_paisa(rep.epf_unknown_interest):.2f}",
            "sgb_interest": f"{to_paisa(rep.sgb_interest):.2f}",
            "ppf_interest": f"{to_paisa(rep.ppf_interest):.2f}",
            "other_interest": f"{to_paisa(rep.other_interest):.2f}",
            "dividend_quarters": [
                {
                    "quarter": q.quarter,
                    "label": q.label,
                    "start_date": q.start_date.isoformat(),
                    "end_date": q.end_date.isoformat(),
                    "taxable_dividend": f"{to_paisa(q.taxable_dividend):.2f}",
                    "exempt_dividend": f"{to_paisa(q.exempt_dividend):.2f}",
                    "total_dividend": f"{to_paisa(q.total_dividend):.2f}",
                }
                for q in rep.dividend_quarters
            ],
            "dividend_quarter_basis": rep.dividend_quarter_basis,
            "dividend_period_rule_ids": list(rep.dividend_period_rule_ids),
            "not_verified": rep.not_verified,
            "dividend_115bbda_taxable": f"{to_paisa(rep.dividend_115bbda_taxable):.2f}",
            "rule_notes": [
                {
                    "section": n.section,
                    "status": n.status,
                    "note": n.note,
                    "rule_ids": list(n.rule_ids),
                    "rules": rules_payload(n.rule_ids, rep.fy),
                }
                for n in rep.rule_notes
            ],
            "quality": quality_payload(rep.quality, pan_id=rep_pan_id),
            "by_instrument": [
                {
                    "instrument_name": r.instrument_name,
                    "kind": r.kind,
                    "total_amount": f"{to_paisa(r.total_amount):.2f}",
                    "taxable_amount": (
                        None if r.taxable_amount is None else f"{to_paisa(r.taxable_amount):.2f}"
                    ),
                    "exempt_amount": (
                        None if r.exempt_amount is None else f"{to_paisa(r.exempt_amount):.2f}"
                    ),
                    "unknown_interest": f"{to_paisa(r.unknown_interest):.2f}",
                    "quality": quality_payload(r.quality, pan_id=rep_pan_id),
                }
                for r in rep.by_instrument[:20]
            ],
            "events": [
                {
                    "event_id": e.event_id,
                    "trade_date": e.trade_date.isoformat(),
                    "event_type": e.event_type,
                    "instrument_name": e.instrument_name,
                    "amount": f"{to_paisa(e.amount):.2f}",
                    "taxable_amount": (
                        None if e.taxable_amount is None else f"{to_paisa(e.taxable_amount):.2f}"
                    ),
                    "exempt_amount": (
                        None if e.exempt_amount is None else f"{to_paisa(e.exempt_amount):.2f}"
                    ),
                    "tax_bucket": e.tax_bucket,
                    "rule_section": e.rule_section,
                    "rule_status": e.rule_status,
                    "rule_ids": list(e.rule_ids),
                    "rule_evidence": e.rule_evidence,
                    "rules": rules_payload(e.rule_ids, rep.fy),
                    "assumptions": list(e.assumptions),
                    "rule_version": e.rule_version,
                    "quality": quality_payload(e.quality, pan_id=rep_pan_id),
                }
                for e in rep.events[:50]
            ],
            "rules_disclaimer": RULES_DISCLAIMER,
        }

    return ExtReadService(
        list_pans=list_pans,
        get_overview=get_overview,
        get_data_health=get_data_health,
        get_holdings=get_holdings,
        get_unmatched_sales=get_unmatched_sales,
        get_lots=get_lots,
        list_events=list_events,
        get_reconcile_status=get_reconcile_status,
        get_job_status=get_job_status,
        get_corporate_action_feed=get_corporate_action_feed,
        get_realized_gains=get_realized_gains,
        get_tax_harvesting=get_tax_harvesting,
        get_look_through=get_look_through,
        get_income_summary=get_income_summary,
    )


def create_mcp_server(
    config: Config | None = None,
    *,
    ledger_cache: LedgerCache | None = None,
    config_getter: Callable[[], Config] | None = None,
    read_only: bool = False,
) -> MCPServer:
    _ = ledger_cache  # Read tools always stay strictly on connect_ro (issue #212).
    initial_cfg = config_getter() if config_getter is not None else (config or Config.load())
    get_cfg = config_getter or (lambda: initial_cfg)
    source = "sample" if initial_cfg.sample_mode else "real"
    stdio_permissions = (
        frozenset({"read"}) if read_only else frozenset({"read", "submit", "propose"})
    )
    mcp = MCPServer(
        "Chavanni",
        instructions=(
            f"Access to the {source} Chavanni data set. Read tools are strictly read-only; "
            "write tools (`submit_statement`, `propose_corporate_action`, "
            "`propose_transaction_changes`) only queue items for owner approval in Inbox. "
            + (
                "The CLI and MCP use the real installation unless --sample is passed."
                if not initial_cfg.sample_mode
                else "Sample data only; the real installation is not read or changed."
            )
        ),
    )

    def _tool(fn):
        """Register an MCP tool whose anticipated validation errors reach the client redacted."""

        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except ToolError as exc:
                raise ToolError(redact_text_keep_example(str(exc))) from exc
            except (
                ValueError,
                PermissionError,
                KeyError,
                ReviewQueueError,
                ReviewConflictError,
                ReviewPayloadTooLargeError,
            ) as exc:
                raise ToolError(redact_text_keep_example(str(exc))) from exc

        return mcp.tool()(wrapped)

    # Over HTTP every request carries a token scope, set by the middleware. `create_http_mcp_asgi`
    # turns this on; a request that reaches a tool without one is refused rather than served in full.
    mcp.chavanni_require_token_scope = False  # type: ignore[attr-defined]

    def _effective_scope() -> TokenScope:
        scope = _TOKEN_SCOPE.get()
        if scope is not None:
            return scope
        if mcp.chavanni_require_token_scope:  # type: ignore[attr-defined]
            raise PermissionError("This request is not authorised.")
        return TokenScope(
            allowed_pan_ids=None,
            token_id=None,
            label="Local MCP (stdio)",
            permissions=stdio_permissions,
        )

    def _require_any_permission(*required: str) -> TokenScope:
        scope = _effective_scope()
        if not any(perm in scope.permissions for perm in required):
            needed = " or ".join(required)
            raise PermissionError(
                f"This MCP session does not have the '{needed}' permission."
            )
        return scope

    def _open_rw_for_write(required_permission: str):
        scope = _require_any_permission(required_permission)
        conn = connect_rw(get_cfg().db_path)
        if scope.token_id is not None:
            fresh = recheck_mcp_token_write_permission(conn, scope.token_id, required_permission)
            if fresh is None:
                conn.close()
                raise PermissionError(
                    "This MCP token is no longer active, has been paused, or lacks the "
                    f"'{required_permission}' permission."
                )
            scope = TokenScope(
                allowed_pan_ids=fresh.allowed_pan_ids,
                token_id=fresh.token_id,
                label=fresh.label,
                permissions=frozenset(fresh.permissions),
                auto_apply_cas=fresh.auto_apply_cas,
            )
        return conn, scope

    reads = create_ext_read_service(get_cfg, _effective_scope, pan_id_only=False)
    for read_fn in (
        reads.list_pans,
        reads.get_overview,
        reads.get_data_health,
        reads.get_holdings,
        reads.get_unmatched_sales,
        reads.get_lots,
        reads.list_events,
        reads.get_reconcile_status,
        reads.get_job_status,
        reads.get_corporate_action_feed,
        reads.get_realized_gains,
        reads.get_tax_harvesting,
        reads.get_look_through,
        reads.get_income_summary,
    ):
        _tool(read_fn)

    @_tool
    def get_statement_schema() -> dict[str, Any]:
        """Return the machine-readable `statement-v1` JSON Schema and valid examples."""
        _require_any_permission("read", "submit")
        return statement_v1_json_schema()

    @_tool
    def submit_statement(
        statement: dict[str, Any],
        retry_key: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Submit a `statement-v1` payload to the owner's Inbox review queue (never mutates ledger directly)."""
        conn, scope = _open_rw_for_write("submit")
        try:
            producer = f"mcp_token:{scope.token_id}" if scope.token_id is not None else "mcp_stdio"
            receipt = enqueue_statement(
                conn,
                statement=statement,
                producer=producer,
                producer_label=scope.label,
                retry_key=retry_key,
                title=title,
                allowed_pan_ids=scope.allowed_pan_ids,
                transcribed_by_agent=True,
                token_id=scope.token_id,
            )
            return {
                "submission_id": receipt.submission_id,
                "state": receipt.state,
                "deduplicated": receipt.deduplicated,
            }
        finally:
            conn.close()

    @_tool
    def propose_corporate_action(
        operations: list[dict[str, Any]],
        evidence: dict[str, Any] | list[dict[str, Any]] | None = None,
        choices: list[dict[str, Any]] | None = None,
        retry_key: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Propose one or more corporate actions (e.g. split, bonus, demerger, merger, ISIN change) for owner review in Inbox."""
        conn, scope = _open_rw_for_write("propose")
        try:
            producer = f"mcp_token:{scope.token_id}" if scope.token_id is not None else "mcp_stdio"
            receipt = enqueue_change_set(
                conn,
                operations=operations,
                producer=producer,
                producer_label=scope.label,
                evidence=evidence,
                choices=choices,
                retry_key=retry_key,
                title=title,
                token_id=scope.token_id,
            )
            return {
                "submission_id": receipt.submission_id,
                "state": receipt.state,
                "deduplicated": receipt.deduplicated,
            }
        finally:
            conn.close()

    @_tool
    def propose_transaction_changes(
        changes: list[dict[str, Any]],
        evidence: dict[str, Any] | list[dict[str, Any]] | None = None,
        retry_key: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Propose bulk transaction edits or deletions for owner review in Inbox (max 200 rows per batch).

        Never mutates the ledger directly; every change waits in Inbox -> Review with a full
        before -> after preview (holdings, cash/FD/EPF/PPF balances, custom valuations, realized
        gains and estimated tax).

        Each entry in `changes` (1..200 items, unique `event_id`) must specify:
        - `op`: `"transaction_edit"` or `"transaction_delete"`
        - `event_id`: positive integer ID from `list_events`
        - `expected`: snapshot of the current stored row with 6 mandatory fields (`event_type`,
          `trade_date`, `quantity`, `price`, `amount`, `fees` as exact plain decimal strings from
          `list_events` `exact_*` fields) plus optional detail fields (`cost_known`, `acquired_on`,
          `employee_amount`, `employer_amount`, `voluntary_amount`, `taxable_corpus`)
        - `reason` (optional): short explanation shown to the owner
        - `changes` (required for `"transaction_edit"`): non-empty subset of the 12 editable fields
          (`event_type`, `trade_date`, `quantity`, `price`, `amount`, `fees`, `cost_known`,
          `acquired_on`, `employee_amount`, `employer_amount`, `voluntary_amount`,
          `taxable_corpus`). Omitted fields stay unchanged; pass `""` or `null` to clear clearable
          fields (`acquired_on`, `employee_amount`, `employer_amount`, `voluntary_amount`,
          `taxable_corpus`).
        """
        conn, scope = _open_rw_for_write("propose")
        try:
            producer = f"mcp_token:{scope.token_id}" if scope.token_id is not None else "mcp_stdio"
            receipt = enqueue_transaction_change_set(
                conn,
                changes=changes,
                producer=producer,
                producer_label=scope.label,
                evidence=evidence,
                retry_key=retry_key,
                title=title,
                allowed_pan_ids=scope.allowed_pan_ids,
                token_id=scope.token_id,
            )
            return {
                "submission_id": receipt.submission_id,
                "state": receipt.state,
                "deduplicated": receipt.deduplicated,
            }
        finally:
            conn.close()

    # Validate argument names before Pydantic drops unknown fields, so the error names valid ones.
    original_call_tool = mcp.call_tool

    async def strict_call_tool(
        name: str,
        arguments: dict[str, Any],
        context: Any = None,
    ) -> Any:
        tool = mcp._tool_manager.get_tool(name)
        if tool is not None:
            props = sorted(set((tool.parameters or {}).get("properties", {})))
            unknown = sorted(set(arguments or {}) - set(props))
            if unknown:
                raise ToolError(
                    redact_text_keep_example(
                        f"Unknown argument(s) for {name}: {', '.join(unknown)}. "
                        f"Valid arguments: {', '.join(props)}."
                    )
                )
        try:
            return await original_call_tool(name, arguments, context)
        except ToolError as exc:
            raise ToolError(redact_text_keep_example(str(exc))) from exc

    mcp.call_tool = strict_call_tool  # type: ignore[method-assign]
    return mcp


class BearerTokenMcpMiddleware:
    """ASGI middleware enforcing mcp_http_enabled and Bearer token auth on Streamable HTTP MCP.

    It also puts the token's PAN limit where the tools can read it (`_TOKEN_SCOPE`) for the length of
    the request. Anything that is not a plain HTTP request is refused: this endpoint has no
    WebSocket or other route, and nothing but an authenticated HTTP request may reach the tools.
    """

    def __init__(
        self,
        app: Any,
        config: Config | None = None,
        *,
        config_getter: Callable[[], Config] | None = None,
    ) -> None:
        self.app = app
        if config_getter is not None:
            self._config_getter = config_getter
        elif config is not None:
            self._config_getter = lambda: config
        else:
            raise ValueError("Either config or config_getter must be provided.")

    @property
    def config(self) -> Config:
        return self._config_getter()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await receive()  # the connect message; closing before accepting answers 403
                await send({"type": "websocket.close", "code": 1008})
            return

        cfg = self._config_getter()
        source = b"sample" if cfg.sample_mode else b"real"
        original_send = send

        async def send_with_source(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                if not any(k.lower() == b"x-chavanni-data-source" for k, _ in hdrs):
                    hdrs.append((b"x-chavanni-data-source", source))
                message = {**message, "headers": hdrs}
            await original_send(message)

        send = send_with_source
        token, auth_state = extract_bearer_token(scope)
        if auth_state == "duplicate":
            await self._send_json(
                send,
                401,
                {"error": "Duplicate Authorization headers are not permitted."},
                extra_headers=[(b"www-authenticate", b"Bearer")],
            )
            return

        token_check: McpTokenCheck | None = None
        conn_ro = connect_ro(cfg.db_path)
        try:
            settings = get_app_settings(conn_ro)
            if settings.get("mcp_http_enabled", "true") != "true":
                await self._send_json(
                    send,
                    503,
                    {"error": "Network MCP endpoint is disabled in Chavanni Settings."},
                )
                return
            token_check = check_mcp_token_ro(conn_ro, token) if token else None
        finally:
            conn_ro.close()

        if token_check is None:
            await self._send_json(
                send,
                401,
                {
                    "error": "Valid MCP Bearer token required (Authorization: Bearer chv_...). "
                    "The token may be unknown, revoked or expired."
                },
                extra_headers=[(b"www-authenticate", b"Bearer")],
            )
            return

        if token_check.paused:
            await self._send_json(
                send,
                403,
                {
                    "error": "This MCP Bearer token is paused. Resume it in Chavanni Settings -> "
                    "Connected apps & AI (or with `chavanni mcp-token resume`)."
                },
            )
            return

        if token_check.needs_touch:
            conn_rw = connect_rw(cfg.db_path)
            try:
                touch_mcp_token(conn_rw, token_check.token_id)
            finally:
                conn_rw.close()

        # Normalize mounted sub-path "" -> "/" for Starlette Streamable HTTP route
        if not scope.get("path"):
            scope = dict(scope, path="/")
        reset = _TOKEN_SCOPE.set(
            TokenScope(
                allowed_pan_ids=token_check.allowed_pan_ids,
                token_id=token_check.token_id,
                label=token_check.label,
                permissions=frozenset(token_check.permissions),
                auto_apply_cas=token_check.auto_apply_cas,
            )
        )
        try:
            await self.app(scope, receive, send)
        finally:
            _TOKEN_SCOPE.reset(reset)

    @staticmethod
    async def _send_json(
        send: Any,
        status_code: int,
        payload: dict[str, Any],
        *,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        hdrs = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        if extra_headers:
            hdrs.extend(extra_headers)
        await send({"type": "http.response.start", "status": status_code, "headers": hdrs})
        await send({"type": "http.response.body", "body": body})


def create_http_mcp_asgi(
    config: Config | None,
    mcp_server: MCPServer,
    *,
    config_getter: Callable[[], Config] | None = None,
) -> BearerTokenMcpMiddleware:
    """Create a Bearer-authenticated Streamable HTTP ASGI app for /mcp.

    Serving `mcp_server` over HTTP makes its tools refuse any request that has no token scope.
    """
    from chavanni.web.request_limits import MCP_REQUEST_LIMIT

    mcp_server.chavanni_require_token_scope = True  # type: ignore[attr-defined]
    inner = mcp_server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        max_request_body_size=MCP_REQUEST_LIMIT,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BearerTokenMcpMiddleware(inner, config, config_getter=config_getter)


def _recover_mcp_config(config: Config | None) -> Config:
    from chavanni.core.db.atomic_restore import recover_restore_journal

    cfg = config or Config.load_paths()
    recovered = recover_restore_journal(cfg)
    if recovered or config is None:
        cfg = Config.load(data_dir=cfg.data_dir, config_dir=cfg.config_dir)
    return cfg


def _say_data_source(config: Config) -> None:
    if config.sample_mode:
        print(
            f"Chavanni MCP: using sample data ({config.db_path}); real data is not read.",
            file=sys.stderr,
            flush=True,
        )
    else:
        print(
            f"Chavanni MCP: using real data ({config.db_path}); pass --sample to use sample data.",
            file=sys.stderr,
            flush=True,
        )


def run_mcp_stdio(config: Config | None = None, *, read_only: bool = False) -> None:
    cfg = _recover_mcp_config(config)
    _say_data_source(cfg)
    server = create_mcp_server(cfg, read_only=read_only)
    server.run(transport="stdio")


def build_standalone_http_app(config: Config, mcp: MCPServer) -> Any:
    """Build the ASGI app for `chavanni mcp --http`: Bearer-protected Streamable HTTP at /mcp."""
    mcp_asgi = create_http_mcp_asgi(config, mcp)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async with mcp.session_manager.run():
            yield

    starlette_app = Starlette(routes=[Mount("/mcp", app=mcp_asgi)], lifespan=lifespan)
    starlette_app.router.redirect_slashes = False
    from chavanni.web.request_limits import RequestLimitsMiddleware

    secured_app = SecurityHeadersMiddleware(
        RejectPanQueryMiddleware(
            RequestLimitsMiddleware(starlette_app, config, require_session=False)
        ),
        config,
    )

    async def app(scope: dict, receive: Any, send: Any) -> None:
        # Serve "/mcp" without Starlette's redirect to "/mcp/" (clients do not follow it on POST).
        if scope["type"] == "http" and scope.get("path") == "/mcp":
            scope = dict(scope, path="/mcp/")
        await secured_app(scope, receive, send)

    return app


def _warn_if_exposed(host: str, port: int) -> None:
    """Say loudly that a non-loopback bind sends Bearer tokens over plain HTTP."""
    if host in LOOPBACK_HOSTS:
        return
    msg = (
        f"WARNING: Chavanni MCP is listening on {host}:{port} over plain HTTP. Bearer tokens and "
        "portfolio data cross the network unencrypted. Put a reverse proxy that terminates TLS in "
        "front of it (see deploy/Caddyfile) or bind to 127.0.0.1."
    )
    # Printed, not logged as well: the command has no logging set up yet at this point, so Python's
    # last-resort handler would write the same line to stderr a second time.
    print(msg, file=sys.stderr)


def run_mcp_http(
    config: Config | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
) -> None:
    """Run standalone Streamable HTTP MCP server (Bearer-token protected).

    It binds to loopback by default and serves plain HTTP: for access from another machine, put a
    TLS-terminating reverse proxy in front, or use the `/mcp` route of `chavanni web`.
    """
    cfg = _recover_mcp_config(config)
    _say_data_source(cfg)
    _warn_if_exposed(host, port)
    # Mask PAN-shaped text and tokens in access and error logs, like `chavanni web` (issue #30, #31).
    uvicorn.run(
        build_standalone_http_app(cfg, create_mcp_server(cfg)),
        host=host,
        port=port,
        log_config=uvicorn_log_config(),
    )
