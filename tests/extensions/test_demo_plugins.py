"""Accuracy and edge-case tests for bundled asset_drift and goal_projection WASM plugins (#213)."""

from __future__ import annotations

from chavanni.core.extensions.contract import validate_plugin_output
from chavanni.core.extensions.plugins import discover_bundled_plugins
from chavanni.core.extensions.wasm_runner import DEFAULT_FUEL_LIMIT, run_wasm_plugin


def _run_bundled(plugin_id: str, *, views: dict, settings: dict | None = None, run_date: str = "2026-06-15"):
    plugin = discover_bundled_plugins()[plugin_id]
    merged_settings = plugin.manifest.default_settings()
    if settings:
        merged_settings.update(settings)
    payload = {
        "schema_version": 1,
        "run_date": run_date,
        "settings": merged_settings,
        "views": views,
    }
    res = run_wasm_plugin(
        plugin_id=plugin_id,
        wasm_bytes=plugin.wasm_bytes,
        input_payload=payload,
        fuel_limit=DEFAULT_FUEL_LIMIT,
    )
    validated = validate_plugin_output(res.output, manifest=plugin.manifest)
    return validated, res


def test_asset_drift_exact_math_and_threshold_boundary() -> None:
    """4.96% drift must NOT trigger 5% threshold; 5.00% drift MUST trigger it."""
    # Core = 10000 INR: Equity = 6496 (64.96% -> +4.96 pp vs 60%), Debt = 2504, Gold = 1000.
    views_496 = {
        "holdings": {
            "as_of": "2026-06-15",
            "currency": "INR",
            "holdings_count": 3,
            "priced_count": 3,
            "unpriced_count": 0,
            "valuation_complete": True,
            "items": [
                {"instrument_id": 1, "asset_class": "equity", "market_value": "6496", "is_priced": True},
                {"instrument_id": 2, "asset_class": "debt", "market_value": "2504", "is_priced": True},
                {"instrument_id": 3, "asset_class": "gold", "market_value": "1000", "is_priced": True},
            ],
        }
    }
    out_496, _ = _run_bundled("asset_drift", views=views_496)
    assert out_496["alerts"] == [], "4.96% drift must NOT trigger a 5% threshold!"
    bars = {b["label"]: b for b in out_496["cards"][0]["bars"]}
    assert bars["Equity"]["current_pct"] == "65.0"
    assert bars["Equity"]["delta_pct"] == "5.0"
    assert bars["Equity"]["tone"] == "positive"

    # Now 6500 / 10000 = exact 65.00% (+5.00 pp) -> MUST trigger alert!
    views_500 = {
        "holdings": {
            "as_of": "2026-06-15",
            "currency": "INR",
            "holdings_count": 3,
            "priced_count": 3,
            "unpriced_count": 0,
            "valuation_complete": True,
            "items": [
                {"instrument_id": 1, "asset_class": "equity", "market_value": "6500", "is_priced": True},
                {"instrument_id": 2, "asset_class": "debt", "market_value": "2500", "is_priced": True},
                {"instrument_id": 3, "asset_class": "gold", "market_value": "1000", "is_priced": True},
            ],
        }
    }
    out_500, _ = _run_bundled("asset_drift", views=views_500)
    assert len(out_500["alerts"]) == 1
    assert out_500["alerts"][0]["dedup_key"] == "drift:2026-06"
    assert out_500["alerts"][0]["link_path"] == "/overview"


def test_asset_drift_separates_hybrid_unknown_and_unpriced_and_suppresses_alert() -> None:
    """Hybrid, unknown, and unpriced holdings are reported separately and unpriced suppresses alerts."""
    views = {
        "holdings": {
            "as_of": "2026-06-15",
            "currency": "INR",
            "holdings_count": 5,
            "priced_count": 4,
            "unpriced_count": 1,
            "valuation_complete": False,
            "items": [
                {"instrument_id": 1, "asset_class": "equity", "market_value": "800000", "is_priced": True},
                {"instrument_id": 2, "asset_class": "debt", "market_value": "200000", "is_priced": True},
                {"instrument_id": 3, "asset_class": "hybrid", "market_value": "300000", "is_priced": True},
                {"instrument_id": 4, "asset_class": "unknown", "market_value": "50000", "is_priced": True},
                {"instrument_id": 5, "asset_class": "equity", "market_value": None, "is_priced": False},
            ],
        }
    }
    out, _ = _run_bundled("asset_drift", views=views)
    assert out["alerts"] == [], "Unpriced holdings must suppress drift alerts"
    card = out["cards"][0]
    bars = {b["label"]: b for b in card["bars"]}
    assert bars["Equity"]["current_pct"] == "80.0"
    assert bars["Debt"]["current_pct"] == "20.0"
    assert bars["Gold"]["current_pct"] == "0.0"
    table_labels = [row[0] for row in card["table"]["rows"]]
    assert "Hybrid" in table_labels
    assert "Unknown class" in table_labels
    assert "Unpriced" in table_labels


def test_asset_drift_empty_portfolio() -> None:
    views = {"holdings": {"as_of": "2026-06-15", "holdings_count": 0, "priced_count": 0, "unpriced_count": 0, "items": []}}
    out, _ = _run_bundled("asset_drift", views=views)
    assert len(out["cards"]) == 1
    assert out["alerts"] == []
    assert out["cards"][0]["badge"]["label"] == "No core holdings"


def test_goal_projection_determinism_zero_vol_and_max_horizon() -> None:
    """Goal projection is deterministic, handles 0% vol (P10==P50==P90), and completes 40y fast."""
    views = {
        "overview": {
            "as_of": "2026-06-15",
            "currency": "INR",
            "holdings_count": 3,
            "priced_count": 3,
            "unpriced_count": 0,
            "total_market_value": "2500000",
        }
    }
    out1, _ = _run_bundled("goal_projection", views=views)
    out2, _ = _run_bundled("goal_projection", views=views)
    assert out1 == out2
    card = out1["cards"][0]
    assert "Estimate only" in card["disclaimer"]
    assert "not financial advice" in card["disclaimer"]
    assert any("Assumptions" in c["title"] for c in card["callouts"])

    # Zero volatility -> P10 == P50 == P90.
    out_zvol, _ = _run_bundled("goal_projection", views=views, settings={"volatility_pct": "0"})
    rows = out_zvol["cards"][0]["table"]["rows"]
    assert rows[0][1] == rows[1][1] == rows[2][1]

    # Max horizon 40 years must stay comfortably within fuel and latency budgets.
    out_40, res_40 = _run_bundled("goal_projection", views=views, settings={"years": 40})
    assert len(out_40["cards"]) == 1
    assert res_40.fuel_consumed < DEFAULT_FUEL_LIMIT // 2
    assert res_40.duration_ms < 5000


def test_goal_projection_all_unpriced_vs_empty() -> None:
    """All-unpriced portfolio must NOT silently assume ₹0 corpus."""
    all_unpriced = {
        "overview": {
            "as_of": "2026-06-15",
            "currency": "INR",
            "holdings_count": 2,
            "priced_count": 0,
            "unpriced_count": 2,
            "total_market_value": None,
        }
    }
    # With SIP=0 -> unavailable card noting unknown corpus.
    out_no_sip, _ = _run_bundled("goal_projection", views=all_unpriced, settings={"monthly_sip_inr": "0"})
    assert out_no_sip["cards"][0]["badge"]["label"] == "Corpus unknown"
    assert "unknown" in out_no_sip["cards"][0]["callouts"][0]["title"].lower()

    # With SIP > 0 -> explicitly labelled SIP-only estimate.
    out_sip, _ = _run_bundled("goal_projection", views=all_unpriced, settings={"monthly_sip_inr": "25000"})
    assert "SIP-only" in out_sip["cards"][0]["subtitle"]
    assert any("SIP-only" in c["title"] for c in out_sip["cards"][0]["callouts"])
