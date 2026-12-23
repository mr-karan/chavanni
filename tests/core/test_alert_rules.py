"""Tests for the 5 fixed built-in alert rules in core/alert_rules.py (#214)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date

import pytest

from chavanni.core.alert_rules import (
    evaluate_alert_rules,
    list_alert_rules,
    update_alert_rule,
    validate_rule_config,
)
from chavanni.core.alerts import AlertValidationError, dismiss_alert, list_alerts
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate


def _setup_db(tmp_path) -> tuple[Config, sqlite3.Connection]:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "cfg"
    cfg = Config(
        data_dir=data_dir,
        config_dir=config_dir,
        db_path=data_dir / "chavanni.db",
        imports_dir=data_dir / "imports",
        backups_dir=data_dir / "backups",
        locks_dir=data_dir / "locks",
    )
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.config_dir.mkdir(parents=True, exist_ok=True)
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    return cfg, conn


def _seed_basic_equity(conn: sqlite3.Connection, *, price: str | None = "200") -> tuple[str, int, int]:
    """Insert one PAN, one broker account, one equity instrument, and one BUY event."""
    now = "2026-01-01T00:00:00Z"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Self', 1, ?)",
            (now,),
        )
        pan_id = str(
            conn.execute("SELECT pan_id FROM pans WHERE pan = 'ABCDE1234F'").fetchone()["pan_id"]
        )
        cur_acc = conn.execute(
            "INSERT INTO accounts (owner_pan, kind, institution, external_id, status, created_at) "
            "VALUES ('ABCDE1234F', 'broker', 'Zerodha', 'ZD99887766', 'active', ?)",
            (now,),
        )
        acc_id = int(cur_acc.lastrowid)
        cur_inst = conn.execute(
            "INSERT INTO instruments (isin, ticker, name, kind) "
            "VALUES ('INE002A01018', 'RELIANCE', 'Reliance Industries', 'equity')"
        )
        inst_id = int(cur_inst.lastrowid)
        conn.execute(
            """
            INSERT INTO ledger_events (
                source_kind, dedup_key, event_type, trade_date, account_id, instrument_id,
                quantity, price, amount, fees, detail, created_at
            ) VALUES (
                'manual', 'k1', 'BUY', '2024-01-10', ?, ?, '100', '100', '10000', '0', '{}', ?
            )
            """,
            (acc_id, inst_id, now),
        )
        if price is not None:
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, price, source) "
                "VALUES (?, '2026-03-10', ?, 'nse_bhavcopy')",
                (inst_id, price),
            )
    return pan_id, acc_id, inst_id


def test_rule_config_validation():
    assert len(validate_rule_config("ltcg_112a_headroom", {"min_headroom_inr": "50000"})) == 3
    with pytest.raises(AlertValidationError):
        validate_rule_config("ltcg_112a_headroom", {"window_end_mmdd": "03-31"})
    with pytest.raises(AlertValidationError):
        validate_rule_config(
            "ltcg_112a_headroom",
            {"window_start_mmdd": "03-20", "window_end_mmdd": "03-10"},
        )
    with pytest.raises(AlertValidationError):
        validate_rule_config("holding_concentration", {"max_pct": "100", "scope": "family"})


def test_rule1_ltcg_112a_window_known_and_unknown(tmp_path):
    cfg, conn = _setup_db(tmp_path)
    try:
        pan_id, acc_id, inst_id = _seed_basic_equity(conn)

        # Outside window (Feb 15) -> no 112A alert.
        evaluate_alert_rules(conn, cfg, today=date(2026, 2, 15))
        alerts_feb = [a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "ltcg_112a_headroom"]
        assert alerts_feb == []

        # Inside window (Mar 10) -> 112A headroom is full ₹1,25,000 (> ₹50,000 threshold).
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        alerts_mar = [a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "ltcg_112a_headroom"]
        assert len(alerts_mar) == 1
        assert alerts_mar[0]["figure_unknown"] is False
        assert "without increasing estimated tax" in alerts_mar[0]["body"]
        assert alerts_mar[0]["link"] == f"/tax?pan_id={pan_id}"

        # Add an unmatched SELL (exceeds held 100 units) so tax totals become incomplete -> figure_unknown with NO ₹ figure!
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO ledger_events (
                    source_kind, dedup_key, event_type, trade_date, account_id, instrument_id,
                    quantity, price, amount, fees, detail, created_at
                ) VALUES (
                    'manual', 'k_unmatched', 'SELL', '2026-03-05', ?, ?, '200', '200', '40000', '0', '{}', '2026-03-05T00:00:00Z'
                )
                """,
                (acc_id, inst_id),
            )
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        alerts_unk = [a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "ltcg_112a_headroom"]
        assert len(alerts_unk) == 1
        assert alerts_unk[0]["figure_unknown"] is True
        assert "₹" not in alerts_unk[0]["body"]
    finally:
        conn.close()


def test_rule2_statement_stale_account_specific_and_masked(tmp_path):
    cfg, conn = _setup_db(tmp_path)
    try:
        _pan_id, acc_id, _inst_id = _seed_basic_equity(conn)
        with write_tx(conn):
            cur = conn.execute(
                "INSERT INTO import_files (filename, parser_version, source_kind, sha256, imported_at) "
                "VALUES ('tb.csv', '1', 'zerodha_tradebook', 'sha1', '2026-01-01T00:00:00Z')"
            )
            imp_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO import_file_coverage (import_file_id, account_id, coverage_start, coverage_end) "
                "VALUES (?, ?, '2025-04-01', '2026-01-01')",
                (imp_id, acc_id),
            )
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        stale = [a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "statement_stale"]
        assert len(stale) == 1
        assert "import age" in stale[0]["body"]
        # Non-NPS external_id ZD99887766 must be masked!
        assert "ZD99887766" not in stale[0]["body"]
        assert "******7766" in stale[0]["body"]
        assert stale[0]["link"] == "/inbox?tab=upload"
    finally:
        conn.close()


def test_rule3_price_feed_uses_data_date_not_run_time_and_hides_raw_error(tmp_path):
    cfg, conn = _setup_db(tmp_path)
    try:
        _seed_basic_equity(conn)
        with write_tx(conn):
            # Job ran TODAY (2026-03-10), but its data_date is 2026-02-20 (stale!).
            conn.execute(
                """
                INSERT INTO job_runs (job_name, started_at, finished_at, status, summary, error)
                VALUES (
                    'sync-bhavcopy', '2026-03-10T08:00:00Z', '2026-03-10T08:01:00Z', 'ok',
                    '{"data_date":"2026-02-20"}', NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO job_runs (job_name, started_at, finished_at, status, summary, error)
                VALUES (
                    'sync-bhavcopy', '2026-03-10T09:00:00Z', '2026-03-10T09:01:00Z', 'failed',
                    '{}', 'RAW_SECRET_TRACEBACK_999'
                )
                """
            )
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        feed_alerts = [
            a
            for a in list_alerts(conn)["alerts"]
            if a["rule_id"] == "price_feed_stale" and "bhavcopy" in a["dedup_key"]
        ]
        assert len(feed_alerts) == 1
        assert "2026-02-20" in feed_alerts[0]["body"]
        assert "RAW_SECRET_TRACEBACK_999" not in feed_alerts[0]["body"]
        assert feed_alerts[0]["link"] == "/inbox?tab=jobs&job=sync-bhavcopy"
    finally:
        conn.close()


def test_rule4_holding_concentration_and_unpriced_unknown(tmp_path):
    cfg, conn = _setup_db(tmp_path)
    try:
        _pan_id, _acc_id, inst_id = _seed_basic_equity(conn, price=None)
        update_alert_rule(
            conn,
            "holding_concentration",
            enabled=True,
            severity="warning",
            config={"max_pct": "25", "scope": "family"},
        )

        # Unpriced holding -> figure_unknown with NO percentage!
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        c_alerts = [a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "holding_concentration"]
        assert len(c_alerts) == 1
        assert c_alerts[0]["figure_unknown"] is True
        assert "%" not in c_alerts[0]["body"]
        assert c_alerts[0]["link"] == "/health"

        # Add price -> 100% concentration (> 25%)!
        with write_tx(conn):
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, price, source) "
                "VALUES (?, '2026-03-10', '200', 'nse_bhavcopy')",
                (inst_id,),
            )
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        c_alerts2 = [a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "holding_concentration"]
        assert len(c_alerts2) == 1
        assert c_alerts2[0]["figure_unknown"] is False
        assert "100.0%" in c_alerts2[0]["body"]
        assert c_alerts2[0]["link"] == f"/holdings?instrument={inst_id}"
    finally:
        conn.close()


def test_rule5_corporate_action_review_and_notice_copy_and_dedup_dismiss(tmp_path):
    cfg, conn = _setup_db(tmp_path)
    try:
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO review_items (
                    kind, state, producer, producer_label, title, summary,
                    content_sha256, payload_json, created_at, updated_at
                ) VALUES (
                    'change_set', 'pending', 'builtin:ca', 'Corporate actions',
                    'Bonus 1:1 RELIANCE', 'Ex-date 2026-03-01', 'sha_a', ?,
                    '2026-03-02T00:00:00Z', '2026-03-02T00:00:00Z'
                )
                """,
                (json.dumps({"operations": [{"op": "corporate_action", "kind": "bonus"}]}),),
            )
            conn.execute(
                """
                INSERT INTO review_items (
                    kind, state, producer, producer_label, title, summary,
                    content_sha256, payload_json, created_at, updated_at
                ) VALUES (
                    'change_set', 'pending', 'builtin:ca', 'Corporate actions',
                    'Demerger XYZ', 'Needs details', 'sha_b', ?,
                    '2026-03-02T00:00:00Z', '2026-03-02T00:00:00Z'
                )
                """,
                (json.dumps({"operations": [{"op": "corporate_action_notice"}]}),),
            )

        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        ca_alerts = [
            a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "corporate_action_review"
        ]
        assert len(ca_alerts) == 2
        by_title = {a["title"]: a for a in ca_alerts}
        notice_alert = next(v for k, v in by_title.items() if "needs details" in k.lower())
        assert "approve" not in notice_alert["body"].lower()
        assert notice_alert["link"] == "/inbox?tab=review"

        # Dismiss one alert -> re-running rules must NOT recreate it!
        dismiss_alert(conn, notice_alert["id"])
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        ca_after = [
            a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "corporate_action_review"
        ]
        assert len(ca_after) == 1

        # Resolve review_items -> remaining alert auto-resolves!
        with write_tx(conn):
            conn.execute("UPDATE review_items SET state = 'applied'")
        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        ca_final = [
            a for a in list_alerts(conn)["alerts"] if a["rule_id"] == "corporate_action_review"
        ]
        assert ca_final == []
        assert len(list_alert_rules(conn)) == 5
    finally:
        conn.close()


def test_rule3_statement_prices_do_not_mask_missing_amfi_or_nps_feeds(tmp_path):
    cfg, conn = _setup_db(tmp_path)
    try:
        now = "2026-03-10T00:00:00Z"
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Self', 1, ?)",
                (now,),
            )
            acc_mf = int(
                conn.execute(
                    "INSERT INTO accounts (owner_pan, kind, institution, external_id, status, created_at) "
                    "VALUES ('ABCDE1234F', 'mf_folio', 'CAMS', '123456', 'active', ?)",
                    (now,),
                ).lastrowid
            )
            acc_nps = int(
                conn.execute(
                    "INSERT INTO accounts (owner_pan, kind, institution, external_id, status, created_at) "
                    "VALUES ('ABCDE1234F', 'nps', 'Protean', '110011001100', 'active', ?)",
                    (now,),
                ).lastrowid
            )
            inst_mf = int(
                conn.execute(
                    "INSERT INTO instruments (isin, name, kind) VALUES ('INF200K01VA8', 'PPFAS Flexi Cap', 'mutual_fund')"
                ).lastrowid
            )
            inst_nps = int(
                conn.execute(
                    "INSERT INTO instruments (ticker, name, kind) VALUES ('SM008001', 'HDFC NPS Tier I E', 'nps')"
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO ledger_events (source_kind, dedup_key, event_type, trade_date, account_id, instrument_id, "
                "quantity, price, amount, fees, detail, created_at) VALUES "
                "('cas_cams', 'mf1', 'BUY', '2025-01-01', ?, ?, '100', '50', '5000', '0', '{}', ?)",
                (acc_mf, inst_mf, now),
            )
            conn.execute(
                "INSERT INTO ledger_events (source_kind, dedup_key, event_type, trade_date, account_id, instrument_id, "
                "quantity, price, amount, fees, detail, created_at) VALUES "
                "('nps_statement', 'nps1', 'BUY', '2025-01-01', ?, ?, '100', '30', '3000', '0', '{}', ?)",
                (acc_nps, inst_nps, now),
            )
            # Fresh CAS and NPS statement prices (NOT amfi_nav / protean_nps_nav!)
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, price, source) VALUES (?, '2026-03-10', '60', 'cas_cams')",
                (inst_mf,),
            )
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, price, source) VALUES (?, '2026-03-10', '35', 'nps_statement')",
                (inst_nps,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES ('nps_nav_feed_enabled', 'true', ?)",
                (now,),
            )

        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        nav_alerts = [
            a
            for a in list_alerts(conn)["alerts"]
            if a["rule_id"] == "price_feed_stale" and a["dedup_key"].startswith("price_feed_stale:sync-nav:")
        ]
        # Both AMFI and NPS must report unknown data date despite fresh statement prices!
        assert len(nav_alerts) == 2
        assert all(a["figure_unknown"] is True for a in nav_alerts)
    finally:
        conn.close()


def test_failed_sync_nps_nav_keeps_3_day_staleness_limit(tmp_path):
    """A failed sync-nps-nav run must keep the 3-day amfi_nav staleness limit (not loosen to 5d)."""
    cfg, conn = _setup_db(tmp_path)
    try:
        now = "2026-03-10T00:00:00Z"
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Primary', 1, ?)",
                (now,),
            )
            acc_nps = int(
                conn.execute(
                    "INSERT INTO accounts (owner_pan, kind, institution, external_id, status, created_at) VALUES "
                    "('ABCDE1234F', 'nps', 'NPS', '110012345678', 'active', ?)",
                    (now,),
                ).lastrowid
            )
            inst_nps = int(
                conn.execute(
                    "INSERT INTO instruments (kind, name, isin) VALUES ('nps', 'HDFC NPS E', NULL)",
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO ledger_events (source_kind, dedup_key, event_type, trade_date, account_id, instrument_id, "
                "quantity, price, amount, fees, detail, created_at) VALUES "
                "('nps_statement', 'nps1', 'BUY', '2025-01-01', ?, ?, '100', '30', '3000', '0', '{}', ?)",
                (acc_nps, inst_nps, now),
            )
            # 4 days old NPS NAV (past 3-day limit, inside 5-day fallback!)
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, price, source) VALUES (?, '2026-03-06', '35', 'protean_nps_nav')",
                (inst_nps,),
            )
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, error) VALUES "
                "('sync-nps-nav', 'failed', ?, ?, 'upstream timeout')",
                (now, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES ('nps_nav_feed_enabled', 'true', ?)",
                (now,),
            )

        evaluate_alert_rules(conn, cfg, today=date(2026, 3, 10))
        nps_alerts = [
            a for a in list_alerts(conn)["alerts"]
            if a["rule_id"] == "price_feed_stale" and "NPS" in a["title"]
        ]
        assert len(nps_alerts) == 1
        assert nps_alerts[0]["figure_unknown"] is False
    finally:
        conn.close()
