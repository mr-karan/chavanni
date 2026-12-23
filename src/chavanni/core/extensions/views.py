"""Privacy-safe typed view adapters for sandboxed WASM plugins (v1: holdings, overview).

Uses explicit field allowlists — zero raw PANs, zero 12-digit PRANs, zero demat/folio external
account IDs, zero raw account labels, and zero free-text narratives. Every decimal is serialized
as an exact JSON string.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Iterable
from datetime import date
from decimal import Decimal
from typing import Any

from chavanni.core.analytics.lookthrough import _heading_family
from chavanni.core.ledger.engine import (
    HoldingSummary,
    Ledger,
    compute_holdings,
    load_ledger,
    scheme_class_on,
)
from chavanni.core.ledger.models import classify_asset_label
from chavanni.core.log_redaction import mask_pans_in_text, redact_prans, redact_text
from chavanni.core.nps import nps_details_for_instrument

ZERO = Decimal("0")
SAMPLE_FIXTURE_DATE = date(2026, 6, 15)

_SPACED_PAN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}[\s-]*[0-9]{4}[\s-]*[A-Za-z](?![A-Za-z0-9])")
_BARE_12_DIGIT_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")
_EXTRA_HYBRID_PHRASES = (
    "equity savings",
    "aggressive hybrid",
    "conservative hybrid",
    "balanced hybrid",
    "balanced advantage",
    "dynamic asset",
    "multi asset",
    "arbitrage",
)


def _sanitize_view_text(
    text: str,
    *,
    known_pans: Collection[str] = (),
    known_prans: Collection[str] = (),
) -> str:
    """Conservatively mask compact/spaced/dashed PANs, known PRANs, and bare 12-digit numbers."""
    out = mask_pans_in_text(text)
    out = redact_prans(out, known_prans=known_prans or None)
    out = redact_text(out)
    for pan in known_pans:
        clean = pan.strip().upper()
        if len(clean) == 10:
            pattern = re.compile(
                rf"{re.escape(clean[:5])}[\s-]*{re.escape(clean[5:9])}[\s-]*{re.escape(clean[9])}",
                re.IGNORECASE,
            )
            out = pattern.sub("[PAN]", out)
    out = _SPACED_PAN_RE.sub("[PAN]", out)
    out = _BARE_12_DIGIT_RE.sub("[PRAN]", out)
    return out


def _dec_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def classify_holding_asset_class(ledger: Ledger, holding: HoldingSummary) -> tuple[str, str]:
    """Classify a holding into the 7-value derived drift allocation model.

    Returns `(asset_class, source)` where `asset_class` is one of:
      "equity" | "debt" | "gold" | "hybrid" | "international" | "other" | "unknown"

    Explicitly gives hybrid classification precedence BEFORE equity tax-orientation so aggressive
    hybrids, arbitrage funds, and equity savings funds are NEVER misclassified as pure equity.
    """
    kind = holding.kind
    if kind == "equity":
        return ("equity", "kind")
    if kind == "sgb":
        return ("gold", "kind")
    if kind in ("fixed_deposit", "epf", "ppf"):
        return ("debt", "kind")
    if kind == "nps":
        inst = ledger.instruments.get(holding.instrument_id)
        details = nps_details_for_instrument(inst) if inst is not None else None
        if details is None or not details.asset_class:
            return ("unknown", "nps_missing_metadata")
        ac = details.asset_class.upper()
        if ac == "E":
            return ("equity", "nps_scheme")
        if ac in ("C", "G"):
            return ("debt", "nps_scheme")
        if ac == "A":
            return ("other", "nps_scheme")
        return ("unknown", "nps_scheme")

    if kind in ("mutual_fund", "etf"):
        heading = f"{holding.category or ''} {holding.sub_category or ''}".strip().lower()
        # Explicit precedence for equity savings & all hybrid phrases BEFORE equity tax-orientation.
        if any(phrase in heading for phrase in _EXTRA_HYBRID_PHRASES):
            return ("hybrid", "amfi_category")
        family = _heading_family(holding.category, holding.sub_category)
        # Explicit precedence for hybrid, gold, debt, overseas, and FoF BEFORE tax-orientation.
        if family == "hybrid":
            return ("hybrid", "amfi_category")
        if family == "gold":
            return ("gold", "amfi_category")
        if family == "debt":
            return ("debt", "amfi_category")
        if family == "overseas":
            return ("international", "amfi_category")
        if family == "fund of funds":
            return ("other", "amfi_category")

        cls = scheme_class_on(ledger, holding.instrument_id, ledger.as_of)
        if cls.basis == "equity_oriented" and not cls.guessed:
            return ("equity", cls.source)
        if cls.guessed:
            return ("unknown", cls.source)
        if family == "equity":
            return ("equity", "amfi_category")
        return ("other", cls.source)

    return ("unknown", "kind")


def _collect_known_identifiers(
    ledger: Ledger,
    conn: sqlite3.Connection | None = None,
) -> tuple[frozenset[str], frozenset[str]]:
    known_pans = frozenset(str(p).strip().upper() for p in ledger.pans if p)
    prans: set[str] = set()
    for acc in ledger.accounts.values():
        if getattr(acc, "kind", None) == "nps" and getattr(acc, "external_id", None):
            digits = "".join(ch for ch in str(acc.external_id) if ch.isdigit())
            if len(digits) == 12:
                prans.add(digits)
    if conn is not None:
        try:
            for row in conn.execute("SELECT external_id FROM accounts WHERE kind = 'nps'").fetchall():
                digits = "".join(ch for ch in str(row[0] or "") if ch.isdigit())
                if len(digits) == 12:
                    prans.add(digits)
        except sqlite3.Error:
            pass
    return known_pans, frozenset(prans)


def build_holdings_view(
    ledger: Ledger,
    holdings: list[HoldingSummary],
    *,
    known_pans: Collection[str] | None = None,
    known_prans: Collection[str] | None = None,
) -> dict[str, Any]:
    """Build the privacy-safe `holdings` view payload using an explicit field allowlist."""
    if known_pans is None or known_prans is None:
        auto_pans, auto_prans = _collect_known_identifiers(ledger)
        known_pans = auto_pans if known_pans is None else known_pans
        known_prans = auto_prans if known_prans is None else known_prans
    total_priced = ZERO
    priced_count = 0
    unpriced_count = 0
    cost_unknown_count = 0
    items: list[dict[str, Any]] = []

    for h in holdings:
        # Pricing is determined strictly from market_value is not None (custom assets can have
        # an aggregate market value without a unit price).
        is_priced = h.market_value is not None
        if is_priced:
            priced_count += 1
            assert h.market_value is not None
            total_priced += h.market_value
        else:
            unpriced_count += 1
        cost_known = h.cost_basis is not None
        if not cost_known:
            cost_unknown_count += 1

        asset_class, asset_class_source = classify_holding_asset_class(ledger, h)
        alloc_label = classify_asset_label(
            h.kind,
            h.scheme_basis,
            name=h.name,
            category=h.category,
            sub_category=h.sub_category,
            ticker=h.ticker,
            guessed=h.scheme_basis_source == "guess",
        )
        items.append(
            {
                "instrument_id": int(h.instrument_id),
                "name": _sanitize_view_text(h.name, known_pans=known_pans, known_prans=known_prans)[:120],
                "kind": str(h.kind),
                "bucket": str(h.bucket),
                "allocation_label": str(alloc_label),
                "asset_class": asset_class,
                "asset_class_source": asset_class_source,
                "category": (
                    _sanitize_view_text(h.category, known_pans=known_pans, known_prans=known_prans)[:80]
                    if h.category
                    else None
                ),
                "sub_category": (
                    _sanitize_view_text(h.sub_category, known_pans=known_pans, known_prans=known_prans)[:80]
                    if h.sub_category
                    else None
                ),
                "units": _dec_str(h.units),
                "cost_basis": _dec_str(h.cost_basis),
                "cost_known": cost_known,
                "market_value": _dec_str(h.market_value),
                "is_priced": is_priced,
                "currency": "INR",
            }
        )

    return {
        "as_of": ledger.as_of.isoformat(),
        "currency": "INR",
        "holdings_count": len(holdings),
        "priced_count": priced_count,
        "unpriced_count": unpriced_count,
        "cost_unknown_count": cost_unknown_count,
        "valuation_complete": unpriced_count == 0,
        "total_priced_value": _dec_str(total_priced) if (priced_count > 0 or len(holdings) == 0) else None,
        "items": items,
    }


def build_overview_view(ledger: Ledger, holdings: list[HoldingSummary]) -> dict[str, Any]:
    """Build the privacy-safe `overview` view payload using an explicit field allowlist.

    Explicitly distinguishes:
    - Empty portfolio (`holdings_count == 0`) -> `total_market_value = "0"`
    - All holdings unpriced (`holdings_count > 0` and `priced_count == 0`) -> `total_market_value = None`
    - Partially/fully priced (`priced_count > 0`) -> exact decimal string of priced subtotal.
    """
    total_priced = ZERO
    priced_count = 0
    unpriced_count = 0
    cost_unknown_count = 0
    cost_unknown_value = ZERO
    alloc_map: dict[str, dict[str, Any]] = {}

    for h in holdings:
        lbl = classify_asset_label(
            h.kind,
            h.scheme_basis,
            name=h.name,
            category=h.category,
            sub_category=h.sub_category,
            ticker=h.ticker,
            guessed=h.scheme_basis_source == "guess",
        )
        entry = alloc_map.setdefault(
            lbl,
            {
                "label": str(lbl),
                "count": 0,
                "priced_count": 0,
                "unpriced_count": 0,
                "market_value": ZERO,
            },
        )
        entry["count"] += 1
        if h.market_value is None:
            unpriced_count += 1
            entry["unpriced_count"] += 1
        else:
            priced_count += 1
            entry["priced_count"] += 1
            total_priced += h.market_value
            entry["market_value"] += h.market_value
            if h.cost_basis is None:
                cost_unknown_count += 1
                cost_unknown_value += h.market_value
        if h.market_value is None and h.cost_basis is None:
            cost_unknown_count += 1

    if len(holdings) == 0:
        total_mv_str: str | None = "0"
    elif priced_count == 0:
        total_mv_str = None
    else:
        total_mv_str = _dec_str(total_priced)

    alloc_rows = []
    for entry in sorted(alloc_map.values(), key=lambda r: r["market_value"], reverse=True):
        mv = entry["market_value"]
        alloc_rows.append(
            {
                "label": entry["label"],
                "count": entry["count"],
                "priced_count": entry["priced_count"],
                "unpriced_count": entry["unpriced_count"],
                "market_value": _dec_str(mv) if entry["priced_count"] > 0 else None,
            }
        )

    return {
        "as_of": ledger.as_of.isoformat(),
        "currency": "INR",
        "holdings_count": len(holdings),
        "priced_count": priced_count,
        "unpriced_count": unpriced_count,
        "cost_unknown_count": cost_unknown_count,
        "cost_unknown_value": _dec_str(cost_unknown_value),
        "valuation_complete": unpriced_count == 0,
        "total_market_value": total_mv_str,
        "allocation_rows": alloc_rows,
    }


def build_plugin_views(
    conn: sqlite3.Connection,
    requested_views: Iterable[str],
    *,
    as_of: date,
) -> dict[str, Any]:
    """Load a consistent household-scope snapshot and build only manifest-declared views."""
    requested = set(requested_views)
    if not requested:
        return {}
    ledger = load_ledger(conn, as_of)
    holdings = compute_holdings(ledger)
    known_pans, known_prans = _collect_known_identifiers(ledger, conn)
    views: dict[str, Any] = {}
    if "holdings" in requested:
        views["holdings"] = build_holdings_view(
            ledger, holdings, known_pans=known_pans, known_prans=known_prans
        )
    if "overview" in requested:
        views["overview"] = build_overview_view(ledger, holdings)
    return views


def build_sample_plugin_views(
    requested_views: Iterable[str],
    *,
    as_of: date = SAMPLE_FIXTURE_DATE,
) -> dict[str, Any]:
    """Build deterministic privacy-safe sample views (fixed date, zero disk writes)."""
    requested = set(requested_views)
    views: dict[str, Any] = {}
    as_of_str = as_of.isoformat()

    if "holdings" in requested:
        views["holdings"] = {
            "as_of": as_of_str,
            "currency": "INR",
            "holdings_count": 6,
            "priced_count": 5,
            "unpriced_count": 1,
            "cost_unknown_count": 0,
            "valuation_complete": False,
            "total_priced_value": "2500000",
            "items": [
                {
                    "instrument_id": 101,
                    "name": "Nifty 50 Index Direct Growth",
                    "kind": "mutual_fund",
                    "bucket": "equity",
                    "allocation_label": "Equity Mutual Funds",
                    "asset_class": "equity",
                    "asset_class_source": "amfi_category",
                    "category": "Equity",
                    "sub_category": "Index Funds",
                    "units": "5000",
                    "cost_basis": "850000",
                    "cost_known": True,
                    "market_value": "1200000",
                    "is_priced": True,
                    "currency": "INR",
                },
                {
                    "instrument_id": 102,
                    "name": "HDFC Bank Ltd",
                    "kind": "equity",
                    "bucket": "equity",
                    "allocation_label": "Direct Stocks",
                    "asset_class": "equity",
                    "asset_class_source": "kind",
                    "category": None,
                    "sub_category": None,
                    "units": "200",
                    "cost_basis": "290000",
                    "cost_known": True,
                    "market_value": "340000",
                    "is_priced": True,
                    "currency": "INR",
                },
                {
                    "instrument_id": 103,
                    "name": "PPF Account",
                    "kind": "ppf",
                    "bucket": "fixed_income",
                    "allocation_label": "PPF",
                    "asset_class": "debt",
                    "asset_class_source": "kind",
                    "category": None,
                    "sub_category": None,
                    "units": "1",
                    "cost_basis": "460000",
                    "cost_known": True,
                    "market_value": "520000",
                    "is_priced": True,
                    "currency": "INR",
                },
                {
                    "instrument_id": 104,
                    "name": "Sovereign Gold Bond 2028",
                    "kind": "sgb",
                    "bucket": "gold",
                    "allocation_label": "Gold & SGB",
                    "asset_class": "gold",
                    "asset_class_source": "kind",
                    "category": None,
                    "sub_category": None,
                    "units": "20",
                    "cost_basis": "110000",
                    "cost_known": True,
                    "market_value": "190000",
                    "is_priced": True,
                    "currency": "INR",
                },
                {
                    "instrument_id": 105,
                    "name": "Sample Aggressive Hybrid Direct Growth",
                    "kind": "mutual_fund",
                    "bucket": "hybrid",
                    "allocation_label": "Hybrid & Other MFs",
                    "asset_class": "hybrid",
                    "asset_class_source": "amfi_category",
                    "category": "Hybrid",
                    "sub_category": "Aggressive Hybrid Fund",
                    "units": "1000",
                    "cost_basis": "200000",
                    "cost_known": True,
                    "market_value": "250000",
                    "is_priced": True,
                    "currency": "INR",
                },
                {
                    "instrument_id": 106,
                    "name": "Sample Unlisted Bond",
                    "kind": "custom",
                    "bucket": "other",
                    "allocation_label": "Other",
                    "asset_class": "unknown",
                    "asset_class_source": "kind",
                    "category": None,
                    "sub_category": None,
                    "units": "10",
                    "cost_basis": "100000",
                    "cost_known": True,
                    "market_value": None,
                    "is_priced": False,
                    "currency": "INR",
                },
            ],
        }

    if "overview" in requested:
        views["overview"] = {
            "as_of": as_of_str,
            "currency": "INR",
            "holdings_count": 6,
            "priced_count": 5,
            "unpriced_count": 1,
            "cost_unknown_count": 0,
            "cost_unknown_value": "0",
            "valuation_complete": False,
            "total_market_value": "2500000",
            "allocation_rows": [
                {
                    "label": "Equity Mutual Funds",
                    "count": 1,
                    "priced_count": 1,
                    "unpriced_count": 0,
                    "market_value": "1200000",
                },
                {
                    "label": "PPF",
                    "count": 1,
                    "priced_count": 1,
                    "unpriced_count": 0,
                    "market_value": "520000",
                },
                {
                    "label": "Direct Stocks",
                    "count": 1,
                    "priced_count": 1,
                    "unpriced_count": 0,
                    "market_value": "340000",
                },
                {
                    "label": "Hybrid & Other MFs",
                    "count": 1,
                    "priced_count": 1,
                    "unpriced_count": 0,
                    "market_value": "250000",
                },
                {
                    "label": "Gold & SGB",
                    "count": 1,
                    "priced_count": 1,
                    "unpriced_count": 0,
                    "market_value": "190000",
                },
                {
                    "label": "Other",
                    "count": 1,
                    "priced_count": 0,
                    "unpriced_count": 1,
                    "market_value": None,
                },
            ],
        }

    return views
