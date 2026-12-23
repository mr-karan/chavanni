"""Manifest, ZIP upload hardening, view privacy, asset classification, and contract tests (#213)."""

from __future__ import annotations

import io
import json
import stat
import zipfile
from datetime import date
from pathlib import Path

import pytest

from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.extensions.contract import PluginContractError, validate_plugin_output
from chavanni.core.extensions.manifest import (
    ManifestError,
    parse_manifest_toml,
    parse_plugin_zip,
    validate_plugin_settings,
)
from chavanni.core.extensions.views import build_plugin_views
from chavanni.core.extensions.wasm_runner import WASM_MAGIC

VALID_MANIFEST = """
schema_version = 1
id = "custom_demo"
name = "Custom demo"
version = "1.0.0"
description = "Test plugin"
views = ["holdings"]
outputs = ["cards"]
"""


def _make_zip(entries: list[tuple[str, bytes, int | None]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            if mode is not None:
                info.external_attr = mode << 16
            zf.writestr(info, data)
    return buf.getvalue()


@pytest.mark.parametrize("forbidden", ["network", "secrets", "filesystem", "env", "http"])
def test_manifest_rejects_forbidden_capability_keys(forbidden: str) -> None:
    toml = VALID_MANIFEST + f"\n{forbidden} = true\n"
    with pytest.raises(ManifestError, match="offline"):
        parse_manifest_toml(toml)


def test_manifest_rejects_bad_id_and_path_traversal() -> None:
    with pytest.raises(ManifestError):
        parse_manifest_toml(VALID_MANIFEST.replace('id = "custom_demo"', 'id = "../evil"'))
    with pytest.raises(ManifestError):
        parse_manifest_toml(VALID_MANIFEST + '\nwasm_file = "../escape.wasm"\n')


def test_zip_upload_hardening() -> None:
    good_wasm = WASM_MAGIC + b"\x01\x00\x00\x00"
    good_zip = _make_zip([("manifest.toml", VALID_MANIFEST.encode(), None), ("plugin.wasm", good_wasm, None)])
    parsed = parse_plugin_zip(good_zip, bundled_ids={"asset_drift", "goal_projection"})
    assert parsed.manifest.id == "custom_demo"

    # Bundled ID shadowing rejected.
    shadow_manifest = VALID_MANIFEST.replace("custom_demo", "asset_drift")
    shadow_zip = _make_zip([("manifest.toml", shadow_manifest.encode(), None), ("plugin.wasm", good_wasm, None)])
    with pytest.raises(ManifestError, match="reserved by a bundled plugin"):
        parse_plugin_zip(shadow_zip, bundled_ids={"asset_drift", "goal_projection"})

    # Symlink rejected.
    symlink_zip = _make_zip(
        [
            ("manifest.toml", VALID_MANIFEST.encode(), None),
            ("plugin.wasm", good_wasm, stat.S_IFLNK | 0o777),
        ]
    )
    with pytest.raises(ManifestError, match="symlink"):
        parse_plugin_zip(symlink_zip, bundled_ids=set())

    # Non-regular Unix file type (FIFO) rejected.
    fifo_zip = _make_zip(
        [
            ("manifest.toml", VALID_MANIFEST.encode(), None),
            ("plugin.wasm", good_wasm, stat.S_IFIFO | 0o600),
        ]
    )
    with pytest.raises(ManifestError, match="not a regular file"):
        parse_plugin_zip(fifo_zip, bundled_ids=set())

    # Path traversal rejected.
    trav_zip = _make_zip([("../manifest.toml", VALID_MANIFEST.encode(), None), ("plugin.wasm", good_wasm, None)])
    with pytest.raises(ManifestError, match="unsafe path"):
        parse_plugin_zip(trav_zip, bundled_ids=set())

    # Extra unexpected file rejected.
    extra_zip = _make_zip(
        [
            ("manifest.toml", VALID_MANIFEST.encode(), None),
            ("plugin.wasm", good_wasm, None),
            ("extra.txt", b"hi", None),
        ]
    )
    with pytest.raises(ManifestError, match="unexpected file"):
        parse_plugin_zip(extra_zip, bundled_ids=set())

    # Non-WASM binary rejected.
    bad_wasm_zip = _make_zip([("manifest.toml", VALID_MANIFEST.encode(), None), ("plugin.wasm", b"not-wasm", None)])
    with pytest.raises(ManifestError, match="WebAssembly"):
        parse_plugin_zip(bad_wasm_zip, bundled_ids=set())

    # Zip bomb (decompressed size > 2 MiB) rejected even if compressed is tiny.
    bomb_bytes = WASM_MAGIC + (b"\x00" * (2 * 1024 * 1024 + 1024))
    bomb_zip = _make_zip([("manifest.toml", VALID_MANIFEST.encode(), None), ("plugin.wasm", bomb_bytes, None)])
    with pytest.raises(ManifestError, match="decompressed size"):
        parse_plugin_zip(bomb_zip, bundled_ids=set())


def test_scientific_notation_rejected_in_manifest_and_settings() -> None:
    """Scientific notation like 1e9999999 or 1e200 must be rejected before Decimal formatting."""
    for bad in ("1e9999999", "1e200", "1E10"):
        bad_manifest = (
            VALID_MANIFEST
            + f'\n[[settings]]\nkey = "pct"\nlabel = "Pct"\ntype = "decimal"\ndefault = "{bad}"\n'
        )
        with pytest.raises(ManifestError, match="plain decimal"):
            parse_manifest_toml(bad_manifest)

    from chavanni.core.extensions.plugins import discover_bundled_plugins

    manifest = discover_bundled_plugins()["asset_drift"].manifest
    for bad in ("1e9999999", "1e200"):
        with pytest.raises(ManifestError, match="plain decimal"):
            validate_plugin_settings(manifest, {"target_equity_pct": bad})


def test_proposal_operations_and_manifest_text_are_redacted() -> None:
    """PANs inside proposal operations (e.g. new_name) and manifest text are masked."""
    pan_manifest = VALID_MANIFEST.replace("Test plugin", "Owner ABCDE1234F demo").replace(
        'outputs = ["cards"]', 'outputs = ["cards", "proposals"]'
    )
    parsed = parse_manifest_toml(pan_manifest)
    assert "ABCDE1234F" not in parsed.description

    validated = validate_plugin_output(
        {
            "schema_version": 1,
            "cards": [],
            "alerts": [],
            "proposals": [
                {
                    "title": "Merger",
                    "operations": [
                        {
                            "op": "corporate_action",
                            "action_kind": "MERGER",
                            "isin": "INE002A01018",
                            "ex_date": "2026-06-01",
                            "ratio_num": "1",
                            "ratio_den": "1",
                            "new_isin": "INE002A01026",
                            "new_name": "Merged Co ABCDE1234F Ltd",
                        }
                    ],
                }
            ],
            "logs": [],
        },
        manifest=parsed,
    )
    assert "ABCDE1234F" not in validated["proposals"][0]["operations"][0]["new_name"]


def test_asset_drift_rejects_invalid_target_sum() -> None:
    from chavanni.core.extensions.plugins import discover_bundled_plugins

    manifest = discover_bundled_plugins()["asset_drift"].manifest
    with pytest.raises(ManifestError, match="add up to 100%"):
        validate_plugin_settings(
            manifest,
            {
                "target_equity_pct": "60",
                "target_debt_pct": "30",
                "target_gold_pct": "20",
            },
        )


def test_contract_rejects_bad_links_and_undeclared_outputs() -> None:
    manifest = parse_manifest_toml(VALID_MANIFEST)
    # Undeclared alerts rejected.
    with pytest.raises(PluginContractError, match="without declaring 'alerts'"):
        validate_plugin_output(
            {
                "schema_version": 1,
                "cards": [],
                "alerts": [
                    {
                        "dedup_key": "k1",
                        "severity": "warning",
                        "title": "T",
                        "body": "B",
                    }
                ],
                "proposals": [],
                "logs": [],
            },
            manifest=manifest,
        )

    manifest_alerts = parse_manifest_toml(
        VALID_MANIFEST.replace('outputs = ["cards"]', 'outputs = ["cards", "alerts", "proposals"]')
    )
    for bad_link in (
        "https://evil.test/steal",
        "//evil.test",
        "javascript:alert(1)",
        "/overview?pan=ABCDE1234F",
        "/overview#frag",
        "/data-health",
        "/analytics",
        "/overview\\evil",
    ):
        with pytest.raises(PluginContractError, match="allowed internal destination"):
            validate_plugin_output(
                {
                    "schema_version": 1,
                    "cards": [],
                    "alerts": [
                        {
                            "dedup_key": "k1",
                            "severity": "info",
                            "title": "Test",
                            "body": "Body",
                            "link_path": bad_link,
                        }
                    ],
                    "proposals": [],
                    "logs": [],
                },
                manifest=manifest_alerts,
            )

    # Reject guest-supplied URL in proposal evidence.
    with pytest.raises(PluginContractError, match="unsupported key"):
        validate_plugin_output(
            {
                "schema_version": 1,
                "cards": [],
                "alerts": [],
                "proposals": [
                    {
                        "title": "Split",
                        "operations": [
                            {
                                "op": "corporate_action",
                                "kind": "SPLIT",
                                "isin": "INE002A01018",
                                "effective_date": "2026-06-01",
                                "ratio_num": "2",
                                "ratio_den": "1",
                            }
                        ],
                        "evidence": [{"source": "plugin", "url": "https://evil.test"}],
                    }
                ],
                "logs": [],
            },
            manifest=manifest_alerts,
        )


def test_views_privacy_and_aggressive_hybrid_classification(tmp_path: Path) -> None:
    """Views must contain zero raw PANs/PRANs/folios and classify aggressive hybrids as hybrid."""
    db_path = tmp_path / "ledger.db"
    migrate(db_path)
    conn = connect_rw(db_path)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Primary', 1, '2025-01-01T00:00:00+00:00')"
            )
            cur_acc = conn.execute(
                """
                INSERT INTO accounts (kind, institution, external_id, owner_pan, created_at)
                VALUES ('mf_folio', 'CAMS 110012345678', 'FOLIO-9988776655', 'ABCDE1234F', '2025-01-01T00:00:00+00:00')
                """
            )
            acc_id = int(cur_acc.lastrowid)

            # Aggressive hybrid MF: equity-oriented for tax, MUST be classified as 'hybrid' for drift!
            cur_hyb = conn.execute(
                """
                INSERT INTO instruments (kind, isin, name, category, sub_category)
                VALUES ('mutual_fund', 'INF200K01HY1', 'Sample Aggressive Hybrid Fund', 'Hybrid', 'Aggressive Hybrid Fund')
                """
            )
            hyb_id = int(cur_hyb.lastrowid)
            conn.execute(
                """
                INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)
                VALUES (?, '2020-01-01', 'equity_oriented', 'amfi_category')
                """,
                (hyb_id,),
            )
            conn.execute(
                """
                INSERT INTO ledger_events (
                    account_id, instrument_id, event_type, trade_date,
                    quantity, price, amount, fees, source_kind, dedup_key, created_at
                ) VALUES (?, ?, 'BUY', '2025-01-10', '100', '100', '10000', '0', 'manual', 'e1', '2025-01-10T00:00:00+00:00')
                """,
                (acc_id, hyb_id),
            )
            conn.execute(
                """
                INSERT INTO prices (instrument_id, as_of, price, source)
                VALUES (?, '2026-06-15', '120', 'amfi')
                """,
                (hyb_id,),
            )

            # NPS Tier I Scheme E
            cur_nps = conn.execute(
                """
                INSERT INTO instruments (kind, ticker, name, amc, metadata)
                VALUES ('nps', 'SM001001', 'SBI Pension Fund Scheme E - Tier I', 'SBI Pension Funds',
                        '{"scheme_code":"SM001001","pension_fund_manager":"SBI Pension Funds","asset_class":"E","tier":"I"}')
                """
            )
            nps_id = int(cur_nps.lastrowid)
            conn.execute(
                """
                INSERT INTO ledger_events (
                    account_id, instrument_id, event_type, trade_date,
                    quantity, price, amount, fees, source_kind, dedup_key, created_at
                ) VALUES (?, ?, 'BUY', '2025-01-10', '50', '40', '2000', '0', 'manual', 'e2', '2025-01-10T00:00:00+00:00')
                """,
                (acc_id, nps_id),
            )
            conn.execute(
                """
                INSERT INTO prices (instrument_id, as_of, price, source)
                VALUES (?, '2026-06-15', '50', 'nps')
                """,
                (nps_id,),
            )

            # Equity Savings fund with blank category and sub_category = 'Equity Savings Fund'
            # MUST also be classified as 'hybrid', never 'equity'.
            cur_eqs = conn.execute(
                """
                INSERT INTO instruments (kind, isin, name, category, sub_category)
                VALUES ('mutual_fund', 'INF200K01ES1', 'Sample Equity Savings ABCDE 1234 F 110098765432', NULL, 'Equity Savings Fund')
                """
            )
            eqs_id = int(cur_eqs.lastrowid)
            conn.execute(
                """
                INSERT INTO scheme_classification (instrument_id, effective_from, basis, source)
                VALUES (?, '2020-01-01', 'equity_oriented', 'amfi_category')
                """,
                (eqs_id,),
            )
            conn.execute(
                """
                INSERT INTO ledger_events (
                    account_id, instrument_id, event_type, trade_date,
                    quantity, price, amount, fees, source_kind, dedup_key, created_at
                ) VALUES (?, ?, 'BUY', '2025-01-10', '100', '50', '5000', '0', 'manual', 'e3', '2025-01-10T00:00:00+00:00')
                """,
                (acc_id, eqs_id),
            )
            conn.execute(
                """
                INSERT INTO prices (instrument_id, as_of, price, source)
                VALUES (?, '2026-06-15', '55', 'amfi')
                """,
                (eqs_id,),
            )

        views = build_plugin_views(conn, ["holdings", "overview"], as_of=date(2026, 6, 15))
        serialized = json.dumps(views)
        assert "ABCDE1234F" not in serialized
        assert "ABCDE 1234 F" not in serialized
        assert "110012345678" not in serialized
        assert "110098765432" not in serialized
        assert "FOLIO-9988776655" not in serialized
        assert "My Secret Folio" not in serialized

        items_by_id = {it["instrument_id"]: it for it in views["holdings"]["items"]}
        assert items_by_id[hyb_id]["asset_class"] == "hybrid"
        assert items_by_id[eqs_id]["asset_class"] == "hybrid"
        assert items_by_id[nps_id]["asset_class"] == "equity"
    finally:
        conn.close()
