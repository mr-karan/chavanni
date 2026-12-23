"""`chavanni ext test <dir>` CLI handler — runs completely offline with zero DB requirement."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from chavanni.core.extensions.contract import PluginContractError, validate_plugin_output
from chavanni.core.extensions.manifest import (
    ManifestError,
    build_permissions_summary,
    parse_manifest_toml,
    validate_plugin_settings,
)
from chavanni.core.extensions.views import SAMPLE_FIXTURE_DATE, build_sample_plugin_views
from chavanni.core.extensions.wasm_runner import (
    DEFAULT_FUEL_LIMIT,
    MAX_WASM_BYTES,
    WASM_MAGIC,
    WasmSandboxError,
    run_wasm_plugin,
)


def _load_json_arg(raw: str) -> dict[str, Any]:
    path = Path(raw)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("JSON override must be an object.")
    return data


def run_ext_test(
    plugin_dir: Path,
    *,
    settings_arg: str | None = None,
    input_path: Path | None = None,
    timeout_seconds: float = 15.0,
    json_output: bool = False,
) -> int:
    """Validate manifest, execute WASM in isolated Pulley64 sandbox, and check output contract."""
    resolved = plugin_dir.expanduser().resolve()
    manifest_path = resolved / "manifest.toml"
    if not manifest_path.is_file():
        return _fail(f"Missing manifest.toml in {resolved}", json_output=json_output)

    try:
        manifest = parse_manifest_toml(manifest_path.read_bytes())
    except ManifestError as exc:
        return _fail(f"Invalid manifest.toml: {exc}", json_output=json_output)

    wasm_path = resolved / manifest.wasm_file
    if not wasm_path.is_file():
        return _fail(f"Missing WASM file '{manifest.wasm_file}' in {resolved}", json_output=json_output)

    wasm_bytes = wasm_path.read_bytes()
    if len(wasm_bytes) > MAX_WASM_BYTES:
        return _fail(
            f"WASM file exceeds {MAX_WASM_BYTES // (1024 * 1024)} MiB limit ({len(wasm_bytes):,} bytes).",
            json_output=json_output,
        )
    if not wasm_bytes.startswith(WASM_MAGIC):
        return _fail(f"'{manifest.wasm_file}' is not a valid WebAssembly module.", json_output=json_output)

    try:
        settings_override = _load_json_arg(settings_arg) if settings_arg else None
        settings = validate_plugin_settings(manifest, settings_override)
    except Exception as exc:
        return _fail(f"Invalid --settings override: {exc}", json_output=json_output)

    if input_path is not None:
        try:
            raw_in = json.loads(input_path.read_text(encoding="utf-8"))
            if not isinstance(raw_in, dict):
                raise ValueError("--input JSON must be an object.")
            if "views" in raw_in and isinstance(raw_in["views"], dict):
                # Filter to manifest-declared views only.
                views = {k: v for k, v in raw_in["views"].items() if k in manifest.views}
                run_date = str(raw_in.get("run_date") or SAMPLE_FIXTURE_DATE.isoformat())
            else:
                views = {k: v for k, v in raw_in.items() if k in manifest.views}
                run_date = SAMPLE_FIXTURE_DATE.isoformat()
        except Exception as exc:
            return _fail(f"Invalid --input file: {exc}", json_output=json_output)
    else:
        run_date = SAMPLE_FIXTURE_DATE.isoformat()
        views = build_sample_plugin_views(manifest.views, as_of=SAMPLE_FIXTURE_DATE)

    input_payload = {
        "schema_version": 1,
        "run_date": run_date,
        "settings": settings,
        "views": views,
    }

    try:
        exec_res = run_wasm_plugin(
            plugin_id=manifest.id,
            wasm_bytes=wasm_bytes,
            input_payload=input_payload,
            fuel_limit=DEFAULT_FUEL_LIMIT,
            wall_timeout_seconds=timeout_seconds,
        )
        validated = validate_plugin_output(exec_res.output, manifest=manifest)
    except (WasmSandboxError, PluginContractError) as exc:
        return _fail(str(exc), json_output=json_output)

    perms = build_permissions_summary(manifest, source="unverified")
    report = {
        "ok": True,
        "plugin_id": manifest.id,
        "name": manifest.name,
        "version": manifest.version,
        "run_date": run_date,
        "duration_ms": exec_res.duration_ms,
        "fuel_consumed": exec_res.fuel_consumed,
        "fuel_limit": DEFAULT_FUEL_LIMIT,
        "peak_rss_mib": round(exec_res.peak_rss_bytes / (1024 * 1024), 1),
        "stdout_bytes": exec_res.stdout_bytes,
        "permissions_summary": perms,
        "output": validated,
    }

    if json_output:
        print(json.dumps(report, indent=2))
        return 0

    print(f"PASS  {manifest.name} ({manifest.id}@{manifest.version})")
    print(
        f"      time={exec_res.duration_ms}ms  fuel={exec_res.fuel_consumed:,}/{DEFAULT_FUEL_LIMIT:,}  "
        f"rss={report['peak_rss_mib']} MiB  stdout={exec_res.stdout_bytes:,} B"
    )
    print("Permissions:")
    for line in perms:
        print(f"  - {line}")
    print(
        f"Output: {len(validated['cards'])} card(s), {len(validated['alerts'])} alert(s), "
        f"{len(validated['proposals'])} proposal(s), {len(validated['logs'])} log(s)"
    )
    for card in validated["cards"]:
        badge = f" [{card['badge']['label']}]" if card.get("badge") else ""
        print(f"  Card: {card['title']}{badge}")
        if card.get("subtitle"):
            print(f"        {card['subtitle']}")
        for m in card.get("metrics", []):
            print(f"        • {m['label']}: {m['value']}")
        for b in card.get("bars", []):
            delta = f" ({b['delta_pct']} pp)" if b.get("delta_pct") else ""
            target = f" / target {b['target_pct']}%" if b.get("target_pct") else ""
            print(f"        ▪ {b['label']}: {b['current_pct']}%{target}{delta}")
    for alert in validated["alerts"]:
        print(f"  Alert [{alert['severity']}]: {alert['title']}")
    return 0


def _fail(message: str, *, json_output: bool) -> int:
    if json_output:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"FAIL  {message}", file=sys.stderr)
    return 1
