"""Strict host validation and privacy redaction for WASM plugin outputs (plugin-contract-v1)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from chavanni.core.change_sets import CORPORATE_ACTION_OP_KINDS, validate_change_set_payload
from chavanni.core.extensions.manifest import PluginManifest
from chavanni.core.log_redaction import redact_text

CONTRACT_SCHEMA_PATH = Path(__file__).with_name("plugin-contract-v1.json")

ALLOWED_LINK_PATHS: frozenset[str] = frozenset(
    {
        "/overview",
        "/holdings",
        "/reconcile",
        "/tax",
        "/health",
        "/overlap",
        "/inbox",
        "/settings",
    }
)
ALLOWED_TONES: frozenset[str] = frozenset({"neutral", "info", "positive", "warning", "danger"})
ALLOWED_CALLOUT_TONES: frozenset[str] = frozenset({"neutral", "info", "warning"})
ALLOWED_ALERT_SEVERITIES: frozenset[str] = frozenset({"info", "warning", "action"})

_DECIMAL_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_CARD_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_DEDUP_KEY_RE = re.compile(r"^[a-zA-Z0-9._:/-]{1,120}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class PluginContractError(ValueError):
    """Raised when a plugin output violates plugin-contract-v1 or manifest permissions."""


def load_contract_schema() -> dict[str, Any]:
    return json.loads(CONTRACT_SCHEMA_PATH.read_text(encoding="utf-8"))


def _clean_str(value: Any, *, field: str, min_len: int, max_len: int) -> str:
    if not isinstance(value, str):
        raise PluginContractError(f"Field '{field}' must be a string.")
    if _CONTROL_RE.search(value):
        raise PluginContractError(f"Field '{field}' contains illegal control characters.")
    redacted = redact_text(value.strip())
    if len(redacted) < min_len or len(redacted) > max_len:
        raise PluginContractError(
            f"Field '{field}' must be {min_len}..{max_len} characters (got {len(redacted)})."
        )
    return redacted


def _clean_decimal_str(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or len(value) > 48 or not _DECIMAL_RE.fullmatch(value):
        raise PluginContractError(f"Field '{field}' must be a decimal string.")
    return value


def _check_keys(obj: Any, *, allowed: frozenset[str], field: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise PluginContractError(f"Field '{field}' must be an object.")
    extra = set(obj.keys()) - allowed
    if extra:
        raise PluginContractError(
            f"Field '{field}' contains unsupported key(s): {', '.join(sorted(extra))}."
        )
    return obj


def _validate_card(raw: Any, index: int, seen_keys: set[str]) -> dict[str, Any]:
    card = _check_keys(
        raw,
        allowed=frozenset(
            {
                "key",
                "title",
                "subtitle",
                "badge",
                "disclaimer",
                "metrics",
                "bars",
                "table",
                "callouts",
                "footer",
            }
        ),
        field=f"cards[{index}]",
    )
    key = card.get("key")
    if not isinstance(key, str) or not _CARD_KEY_RE.fullmatch(key):
        raise PluginContractError(f"cards[{index}].key is invalid.")
    if key in seen_keys:
        raise PluginContractError(f"Duplicate card key '{key}'.")
    seen_keys.add(key)

    out: dict[str, Any] = {
        "key": key,
        "title": _clean_str(card.get("title"), field=f"cards[{index}].title", min_len=1, max_len=80),
    }

    if "subtitle" in card and card["subtitle"] is not None:
        out["subtitle"] = _clean_str(
            card["subtitle"], field=f"cards[{index}].subtitle", min_len=0, max_len=160
        )

    if "badge" in card and card["badge"] is not None:
        badge = _check_keys(
            card["badge"], allowed=frozenset({"label", "tone"}), field=f"cards[{index}].badge"
        )
        tone = badge.get("tone")
        if tone not in ALLOWED_TONES:
            raise PluginContractError(f"cards[{index}].badge.tone is invalid.")
        out["badge"] = {
            "label": _clean_str(
                badge.get("label"), field=f"cards[{index}].badge.label", min_len=1, max_len=40
            ),
            "tone": tone,
        }

    if "disclaimer" in card and card["disclaimer"] is not None:
        out["disclaimer"] = _clean_str(
            card["disclaimer"], field=f"cards[{index}].disclaimer", min_len=0, max_len=240
        )

    if "metrics" in card and card["metrics"] is not None:
        raw_metrics = card["metrics"]
        if not isinstance(raw_metrics, list) or len(raw_metrics) > 6:
            raise PluginContractError(f"cards[{index}].metrics must be a list of at most 6 items.")
        metrics: list[dict[str, Any]] = []
        for mi, mraw in enumerate(raw_metrics):
            m = _check_keys(
                mraw,
                allowed=frozenset({"label", "value", "subtext", "tone"}),
                field=f"cards[{index}].metrics[{mi}]",
            )
            item: dict[str, Any] = {
                "label": _clean_str(
                    m.get("label"), field=f"cards[{index}].metrics[{mi}].label", min_len=1, max_len=40
                ),
                "value": _clean_str(
                    m.get("value"), field=f"cards[{index}].metrics[{mi}].value", min_len=1, max_len=40
                ),
            }
            if "subtext" in m and m["subtext"] is not None:
                item["subtext"] = _clean_str(
                    m["subtext"],
                    field=f"cards[{index}].metrics[{mi}].subtext",
                    min_len=0,
                    max_len=80,
                )
            if "tone" in m and m["tone"] is not None:
                if m["tone"] not in ALLOWED_TONES:
                    raise PluginContractError(f"cards[{index}].metrics[{mi}].tone is invalid.")
                item["tone"] = m["tone"]
            metrics.append(item)
        out["metrics"] = metrics

    if "bars" in card and card["bars"] is not None:
        raw_bars = card["bars"]
        if not isinstance(raw_bars, list) or len(raw_bars) > 10:
            raise PluginContractError(f"cards[{index}].bars must be a list of at most 10 items.")
        bars: list[dict[str, Any]] = []
        for bi, braw in enumerate(raw_bars):
            b = _check_keys(
                braw,
                allowed=frozenset(
                    {"label", "current_pct", "target_pct", "delta_pct", "value_display", "tone"}
                ),
                field=f"cards[{index}].bars[{bi}]",
            )
            bar: dict[str, Any] = {
                "label": _clean_str(
                    b.get("label"), field=f"cards[{index}].bars[{bi}].label", min_len=1, max_len=40
                ),
                "current_pct": _clean_decimal_str(
                    b.get("current_pct"), field=f"cards[{index}].bars[{bi}].current_pct"
                ),
            }
            if "target_pct" in b and b["target_pct"] is not None:
                bar["target_pct"] = _clean_decimal_str(
                    b["target_pct"], field=f"cards[{index}].bars[{bi}].target_pct"
                )
            if "delta_pct" in b and b["delta_pct"] is not None:
                bar["delta_pct"] = _clean_decimal_str(
                    b["delta_pct"], field=f"cards[{index}].bars[{bi}].delta_pct"
                )
            if "value_display" in b and b["value_display"] is not None:
                bar["value_display"] = _clean_str(
                    b["value_display"],
                    field=f"cards[{index}].bars[{bi}].value_display",
                    min_len=0,
                    max_len=40,
                )
            if "tone" in b and b["tone"] is not None:
                if b["tone"] not in ALLOWED_TONES:
                    raise PluginContractError(f"cards[{index}].bars[{bi}].tone is invalid.")
                bar["tone"] = b["tone"]
            bars.append(bar)
        out["bars"] = bars

    if "table" in card and card["table"] is not None:
        tbl = _check_keys(
            card["table"], allowed=frozenset({"columns", "rows"}), field=f"cards[{index}].table"
        )
        raw_cols = tbl.get("columns")
        if not isinstance(raw_cols, list) or not (1 <= len(raw_cols) <= 6):
            raise PluginContractError(f"cards[{index}].table.columns must have 1..6 entries.")
        cols = [
            _clean_str(c, field=f"cards[{index}].table.columns[{ci}]", min_len=1, max_len=30)
            for ci, c in enumerate(raw_cols)
        ]
        raw_rows = tbl.get("rows")
        if not isinstance(raw_rows, list) or len(raw_rows) > 25:
            raise PluginContractError(f"cards[{index}].table.rows must have at most 25 rows.")
        rows: list[list[str]] = []
        for ri, rraw in enumerate(raw_rows):
            if not isinstance(rraw, list) or len(rraw) != len(cols):
                raise PluginContractError(
                    f"cards[{index}].table.rows[{ri}] must match column count ({len(cols)})."
                )
            rows.append(
                [
                    _clean_str(
                        cell,
                        field=f"cards[{index}].table.rows[{ri}][{ci}]",
                        min_len=0,
                        max_len=80,
                    )
                    for ci, cell in enumerate(rraw)
                ]
            )
        out["table"] = {"columns": cols, "rows": rows}

    if "callouts" in card and card["callouts"] is not None:
        raw_callouts = card["callouts"]
        if not isinstance(raw_callouts, list) or len(raw_callouts) > 4:
            raise PluginContractError(f"cards[{index}].callouts must have at most 4 items.")
        callouts: list[dict[str, Any]] = []
        for ci, craw in enumerate(raw_callouts):
            c = _check_keys(
                craw,
                allowed=frozenset({"title", "body", "tone"}),
                field=f"cards[{index}].callouts[{ci}]",
            )
            tone = c.get("tone")
            if tone not in ALLOWED_CALLOUT_TONES:
                raise PluginContractError(f"cards[{index}].callouts[{ci}].tone is invalid.")
            callouts.append(
                {
                    "title": _clean_str(
                        c.get("title"),
                        field=f"cards[{index}].callouts[{ci}].title",
                        min_len=1,
                        max_len=80,
                    ),
                    "body": _clean_str(
                        c.get("body"),
                        field=f"cards[{index}].callouts[{ci}].body",
                        min_len=1,
                        max_len=400,
                    ),
                    "tone": tone,
                }
            )
        out["callouts"] = callouts

    if "footer" in card and card["footer"] is not None:
        out["footer"] = _clean_str(
            card["footer"], field=f"cards[{index}].footer", min_len=0, max_len=200
        )

    return out


def _validate_alert(raw: Any, index: int) -> dict[str, Any]:
    alert = _check_keys(
        raw,
        allowed=frozenset({"dedup_key", "severity", "title", "body", "link_path"}),
        field=f"alerts[{index}]",
    )
    dedup_key = alert.get("dedup_key")
    if not isinstance(dedup_key, str) or not _DEDUP_KEY_RE.fullmatch(dedup_key):
        raise PluginContractError(f"alerts[{index}].dedup_key is invalid.")
    severity = alert.get("severity")
    if severity not in ALLOWED_ALERT_SEVERITIES:
        raise PluginContractError(
            f"alerts[{index}].severity must be one of: {', '.join(sorted(ALLOWED_ALERT_SEVERITIES))}."
        )
    out: dict[str, Any] = {
        "dedup_key": dedup_key,
        "severity": severity,
        "title": _clean_str(
            alert.get("title"), field=f"alerts[{index}].title", min_len=1, max_len=120
        ),
        "body": _clean_str(
            alert.get("body"), field=f"alerts[{index}].body", min_len=1, max_len=600
        ),
    }
    if "link_path" in alert and alert["link_path"] is not None:
        link_path = alert["link_path"]
        if not isinstance(link_path, str) or link_path not in ALLOWED_LINK_PATHS:
            raise PluginContractError(
                f"alerts[{index}].link_path '{link_path}' is not an allowed internal destination."
            )
        out["link_path"] = link_path
    return out


def _validate_proposal(raw: Any, index: int) -> dict[str, Any]:
    prop = _check_keys(
        raw,
        allowed=frozenset({"title", "retry_key", "operations", "evidence"}),
        field=f"proposals[{index}]",
    )
    title = _clean_str(prop.get("title"), field=f"proposals[{index}].title", min_len=1, max_len=160)
    retry_key: str | None = None
    if "retry_key" in prop and prop["retry_key"] is not None:
        retry_key = _clean_str(
            prop["retry_key"], field=f"proposals[{index}].retry_key", min_len=1, max_len=120
        )

    raw_evidence = prop.get("evidence")
    norm_evidence: list[dict[str, str]] | None = None
    if raw_evidence is not None:
        if not isinstance(raw_evidence, list) or len(raw_evidence) > 10:
            raise PluginContractError(f"proposals[{index}].evidence must have at most 10 items.")
        norm_evidence = []
        for ei, eraw in enumerate(raw_evidence):
            ev = _check_keys(
                eraw,
                allowed=frozenset({"source", "quote"}),
                field=f"proposals[{index}].evidence[{ei}]",
            )
            ev_out: dict[str, str] = {
                "source": _clean_str(
                    ev.get("source"),
                    field=f"proposals[{index}].evidence[{ei}].source",
                    min_len=1,
                    max_len=120,
                )
            }
            if "quote" in ev and ev["quote"] is not None:
                ev_out["quote"] = _clean_str(
                    ev["quote"],
                    field=f"proposals[{index}].evidence[{ei}].quote",
                    min_len=0,
                    max_len=1000,
                )
            norm_evidence.append(ev_out)

    try:
        validated = validate_change_set_payload(
            operations=prop.get("operations"),
            evidence=norm_evidence,
            default_op="corporate_action",
            allowed_ops=CORPORATE_ACTION_OP_KINDS,
            max_ops=10,
        )
    except Exception as exc:
        raise PluginContractError(
            f"proposals[{index}] failed corporate-action validation: {redact_text(str(exc))}"
        ) from exc

    out: dict[str, Any] = {
        "title": title,
        "operations": _redact_recursive(validated["operations"]),
        "evidence": validated["evidence"],
    }
    if retry_key is not None:
        out["retry_key"] = retry_key
    return out


def _redact_recursive(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [_redact_recursive(item) for item in value]
    if isinstance(value, dict):
        return {k: _redact_recursive(v) for k, v in value.items()}
    return value


def validate_plugin_output(
    raw_output: Any,
    *,
    manifest: PluginManifest,
) -> dict[str, Any]:
    """Validate and redact raw plugin stdout JSON against plugin-contract-v1 and manifest."""
    data = _check_keys(
        raw_output,
        allowed=frozenset({"schema_version", "cards", "alerts", "proposals", "logs"}),
        field="output",
    )
    if data.get("schema_version") != 1 or isinstance(data.get("schema_version"), bool):
        raise PluginContractError("Plugin output must set schema_version = 1.")

    raw_cards = data.get("cards")
    raw_alerts = data.get("alerts")
    raw_proposals = data.get("proposals")
    raw_logs = data.get("logs")

    if not isinstance(raw_cards, list):
        raise PluginContractError("Plugin output 'cards' must be an array.")
    if not isinstance(raw_alerts, list):
        raise PluginContractError("Plugin output 'alerts' must be an array.")
    if not isinstance(raw_proposals, list):
        raise PluginContractError("Plugin output 'proposals' must be an array.")
    if not isinstance(raw_logs, list):
        raise PluginContractError("Plugin output 'logs' must be an array.")

    if raw_cards and "cards" not in manifest.outputs:
        raise PluginContractError("Plugin emitted cards without declaring 'cards' in manifest.outputs.")
    if raw_alerts and "alerts" not in manifest.outputs:
        raise PluginContractError("Plugin emitted alerts without declaring 'alerts' in manifest.outputs.")
    if raw_proposals and "proposals" not in manifest.outputs:
        raise PluginContractError(
            "Plugin emitted proposals without declaring 'proposals' in manifest.outputs."
        )

    if len(raw_cards) > 3:
        raise PluginContractError("Plugin emitted more than 3 cards.")
    if len(raw_alerts) > 10:
        raise PluginContractError("Plugin emitted more than 10 alerts.")
    if len(raw_proposals) > 5:
        raise PluginContractError("Plugin emitted more than 5 proposals.")
    if len(raw_logs) > 50:
        raise PluginContractError("Plugin emitted more than 50 log lines.")

    seen_card_keys: set[str] = set()
    cards = [_validate_card(c, i, seen_card_keys) for i, c in enumerate(raw_cards)]
    alerts = [_validate_alert(a, i) for i, a in enumerate(raw_alerts)]
    proposals = [_validate_proposal(p, i) for i, p in enumerate(raw_proposals)]
    logs = [
        _clean_str(line, field=f"logs[{i}]", min_len=0, max_len=300)
        for i, line in enumerate(raw_logs)
    ]

    return {
        "schema_version": 1,
        "cards": cards,
        "alerts": alerts,
        "proposals": proposals,
        "logs": logs,
    }
