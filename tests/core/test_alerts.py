"""Tests for core/alerts.py: privacy guard, webhook presets, templates, delivery worker, restore pause, and redaction."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from chavanni.core.alerts import (
    BUILTIN_SOURCE,
    AlertInput,
    AlertValidationError,
    PrivacyGuardError,
    PrivacySnapshot,
    assert_outbound_privacy,
    deliver_due_alerts,
    dismiss_alert,
    get_webhook_config_dto,
    ingest_alerts,
    render_custom_template,
    resume_webhook,
    save_webhook_config,
    send_test_webhook,
    validate_custom_template,
)
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.db.restore import finalize_staged_database
from chavanni.core.egress import SafeHttpResponse
from chavanni.core.log_redaction import redact_secrets
from chavanni.core.scheduler import SchedulerLoop
from chavanni.core.secrets import is_reserved_secret_name, list_secret_names, set_secret


def _make_cfg(tmp_path, *, sample_mode: bool = False) -> tuple[Config, sqlite3.Connection]:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "cfg"
    cfg = Config(
        data_dir=data_dir,
        config_dir=config_dir,
        db_path=data_dir / "chavanni.db",
        imports_dir=data_dir / "imports",
        backups_dir=data_dir / "backups",
        locks_dir=data_dir / "locks",
        sample_mode=sample_mode,
    )
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.config_dir.mkdir(parents=True, exist_ok=True)
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    return cfg, conn


@pytest.mark.parametrize(
    "bad_text",
    [
        "Alert for ABCDE1234F today",
        "Lowercase pan abcde1234f",
        "Spaced lowercase abcde 1234 f here",
        "Mixed sep ABCDE-1234 F here",
        "Single spaced A B C D E 1 2 3 4 F here",
        "Bare 12 digit 123456789012 inside",
        "Grouped 1234 5678-9012 inside",
        "Prefixed ref123456789012 inside",
        "Contextual PRAN: AB12CD34EF56",
        "Known alphanumeric PRAN99887766",
    ],
)
def test_outbound_privacy_guard_refuses_pan_and_pran_variants(bad_text):
    snap = PrivacySnapshot(
        known_pans=frozenset({"ABCDE1234F"}),
        known_prans=frozenset({"PRAN99887766"}),
        allowed_pan_ids=frozenset({"p012345678901"}),
    )
    with pytest.raises(PrivacyGuardError):
        assert_outbound_privacy(
            snapshot=snap,
            fields={"title": "Alert", "body": bad_text, "link": "/tax?pan_id=p012345678901"},
            rendered_body=json.dumps({"text": bad_text}).encode("utf-8"),
            content_type="application/json",
        )


def test_outbound_privacy_guard_permits_validated_opaque_pan_id():
    snap = PrivacySnapshot(
        known_pans=frozenset({"ABCDE1234F"}),
        known_prans=frozenset(),
        allowed_pan_ids=frozenset({"p012345678901"}),
    )
    assert_outbound_privacy(
        snapshot=snap,
        fields={
            "title": "112A headroom left for Self (FY 2025-26)",
            "body": "Self can realize up to ₹75,000 more Section 112A LTCG.",
            "link": "/tax?pan_id=p012345678901",
        },
        rendered_body=b'{"title":"112A headroom","link":"/tax?pan_id=p012345678901"}',
        content_type="application/json",
    )


def test_custom_template_validation_and_single_pass_rendering():
    # Single-pass substitution prevents secondary expansion of `{body}` inside title.
    out = render_custom_template(
        '{"t": "{title}", "b": "{body}", "l": "{link}"}',
        "application/json",
        title='Quote "and" {body}',
        body="Line1\nLine2",
        link="/tax",
    )
    parsed = json.loads(out.decode("utf-8"))
    assert parsed["t"] == 'Quote "and" {body}'
    assert parsed["b"] == "Line1\nLine2"
    assert parsed["l"] == "/tax"

    for bad in (
        '{"a": "{unknown}"}',
        '{"a": "{title"',
        '{"a": "title}"}',
        '{"a": "{{title}}"}',
        '{"{title}": "x"}',
        '{"a": 1, "a": 2}',
        '{"a": NaN}',
        "not json",
    ):
        with pytest.raises(AlertValidationError):
            validate_custom_template(bad, "application/json")


def test_webhook_presets_destination_binding_and_ntfy_unicode_title(tmp_path, monkeypatch):
    cfg, conn = _make_cfg(tmp_path)
    try:
        # Save ntfy with allow_local_address=True
        dto = save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "ntfy",
                "min_severity": "info",
                "server_url": "https://ntfy.example.test",
                "ntfy_topic": "my-alerts",
                "ntfy_token": "tk_secret_123",
                "allow_local_address": True,
            },
        )
        assert dto["allow_local_address"] is True
        assert dto["has_ntfy_topic"] is True
        assert dto["has_ntfy_token"] is True
        # Reserved secrets never appear in list_secret_names
        assert list_secret_names(conn) == []
        assert is_reserved_secret_name("alert_webhook.ntfy_token")

        # Changing server_url without replacing/reconfirming credentials must fail!
        with pytest.raises(AlertValidationError):
            save_webhook_config(
                conn,
                cfg,
                {
                    "enabled": True,
                    "preset": "ntfy",
                    "min_severity": "info",
                    "server_url": "https://ntfy.other.test",
                },
            )

        # Replacing credentials resets allow_local_address to False unless explicitly re-checked.
        dto2 = save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "ntfy",
                "min_severity": "info",
                "server_url": "https://ntfy.other.test",
                "ntfy_topic": "new-topic",
                "ntfy_token": "tk_new_456",
            },
        )
        assert dto2["allow_local_address"] is False

        # Test ntfy delivery with Rupee symbol in Title (RFC 2047 encoded, ASCII-safe).
        captured: dict[str, object] = {}

        def fake_safe_request(method, url, *, headers=None, content=None, policy=None, ssl_context=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            captured["content"] = content
            return SafeHttpResponse(status_code=200, headers={}, body=b"ok")

        monkeypatch.setattr("chavanni.core.alerts.safe_request", fake_safe_request)
        ingest_alerts(
            conn,
            cfg,
            [
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key="ntfy:rupee",
                    rule_id="ltcg_112a_headroom",
                    severity="action",
                    title="₹50,000 headroom left",
                    body="Open Tax to review.",
                    link="/tax",
                )
            ],
        )
        summary = deliver_due_alerts(cfg)
        assert summary["delivered"] == 1
        title_hdr = str(captured["headers"]["Title"])
        title_hdr.encode("ascii")  # Must be pure ASCII (RFC 2047)
        assert title_hdr.startswith("=?utf-8?b?")
    finally:
        conn.close()


def test_dismissal_during_slow_batch_and_retry_backoff(tmp_path, monkeypatch):
    cfg, conn = _make_cfg(tmp_path)
    try:
        save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "slack",
                "min_severity": "info",
                "slack_url": "https://hooks.slack.com/services/T000/B000/SECRETTOKEN123",
            },
        )
        ingest_alerts(
            conn,
            cfg,
            [
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key="a1",
                    rule_id="statement_stale",
                    severity="warning",
                    title="Alert 1 <script>&",
                    body="Body 1",
                    link="/inbox?tab=upload",
                ),
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key="a2",
                    rule_id="statement_stale",
                    severity="warning",
                    title="Alert 2",
                    body="Body 2",
                    link="/inbox?tab=upload",
                ),
            ],
        )
        alert2_id = int(
            conn.execute("SELECT id FROM alerts WHERE dedup_key = 'a2'").fetchone()["id"]
        )

        sent_payloads: list[dict] = []

        def fake_send(_method, _url, *, headers=None, content=None, policy=None, ssl_context=None):
            payload = json.loads((content or b"{}").decode("utf-8"))
            sent_payloads.append(payload)
            # While Alert 1 is in flight, user dismisses Alert 2!
            if len(sent_payloads) == 1:
                c2 = connect_rw(cfg.db_path)
                try:
                    dismiss_alert(c2, alert2_id)
                finally:
                    c2.close()
                return SafeHttpResponse(status_code=503, headers={}, body=b"unavailable")
            return SafeHttpResponse(status_code=200, headers={}, body=b"ok")

        monkeypatch.setattr("chavanni.core.alerts.safe_request", fake_send)
        res = deliver_due_alerts(cfg)
        # Alert 1 gets transient 503 -> scheduled for retry; Alert 2 was dismissed -> NOT sent!
        assert len(sent_payloads) == 1
        assert "&lt;script&gt;&amp;" in sent_payloads[0]["text"]
        assert res["retried"] == 1
        assert res["delivered"] == 0

        d1 = conn.execute(
            "SELECT status, attempt_count, next_attempt_at FROM alert_deliveries WHERE alert_id != ?",
            (alert2_id,),
        ).fetchone()
        assert d1["status"] == "pending"
        assert d1["attempt_count"] == 1
        assert d1["next_attempt_at"] is not None
    finally:
        conn.close()


def test_restore_pauses_webhook_and_keeps_restored_deliveries_terminal(tmp_path):
    cfg, conn = _make_cfg(tmp_path)
    try:
        save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "discord",
                "min_severity": "info",
                "discord_url": "https://discord.com/api/webhooks/12345/abcdefTOKEN",
            },
        )
        ingest_alerts(
            conn,
            cfg,
            [
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key="r1",
                    rule_id="statement_stale",
                    severity="warning",
                    title="Stale statement",
                    body="Import a new statement.",
                    link="/inbox?tab=upload",
                )
            ],
        )
        # Simulate an in-flight 'claimed' row too.
        with write_tx(conn):
            conn.execute(
                "UPDATE alert_deliveries SET status = 'claimed', claim_token = 'tok', claimed_at = ?",
                (datetime.now(UTC).isoformat(),),
            )
    finally:
        conn.close()

    finalize_staged_database(cfg.db_path)

    conn = connect_rw(cfg.db_path)
    try:
        wh = get_webhook_config_dto(conn)
        assert wh["paused"] is True
        assert wh["pause_reason"] == "restored_from_backup"
        st = conn.execute("SELECT status FROM alert_deliveries").fetchone()["status"]
        assert st == "skipped_paused"

        # After Resume, previously paused deliveries MUST remain terminal (`skipped_paused`).
        wh2 = resume_webhook(conn, cfg)
        assert wh2["paused"] is False
        st2 = conn.execute("SELECT status FROM alert_deliveries").fetchone()["status"]
        assert st2 == "skipped_paused"
    finally:
        conn.close()


def test_sample_mode_blocks_webhook_network_calls(tmp_path, monkeypatch):
    cfg, conn = _make_cfg(tmp_path, sample_mode=True)
    try:
        called = False

        def boom(*_a, **_kw):
            nonlocal called
            called = True
            raise AssertionError("Network must never be called in sample mode")

        monkeypatch.setattr("chavanni.core.alerts.safe_request", boom)
        with pytest.raises(AlertValidationError):
            save_webhook_config(conn, cfg, {"enabled": True, "preset": "custom"})
        with pytest.raises(AlertValidationError):
            send_test_webhook(conn, cfg)
        assert deliver_due_alerts(cfg) == {
            "attempted": 0,
            "delivered": 0,
            "failed": 0,
            "retried": 0,
            "blocked_privacy": 0,
        }
        assert called is False
    finally:
        conn.close()


def test_scheduler_tick_sweeps_due_deliveries_when_no_cron_due(tmp_path, monkeypatch):
    cfg, conn = _make_cfg(tmp_path)
    try:
        save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "discord",
                "min_severity": "info",
                "discord_url": "https://discord.com/api/webhooks/12345/abcdefTOKEN",
            },
        )
        # Disable all scheduled cron jobs so due_jobs() is empty!
        with write_tx(conn):
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES "
                "('sched_sync_bhavcopy_enabled', 'false', '2026-01-01T00:00:00Z'),"
                "('sched_sync_nav_enabled', 'false', '2026-01-01T00:00:00Z'),"
                "('sched_sync_benchmark_enabled', 'false', '2026-01-01T00:00:00Z'),"
                "('sched_sync_mf_portfolios_enabled', 'false', '2026-01-01T00:00:00Z'),"
                "('sched_sync_corporate_actions_enabled', 'false', '2026-01-01T00:00:00Z'),"
                "('sched_evaluate_alerts_enabled', 'false', '2026-01-01T00:00:00Z'),"
                "('sched_backup_enabled', 'false', '2026-01-01T00:00:00Z'),"
                "('sched_run_plugins_enabled', 'false', '2026-01-01T00:00:00Z')"
            )
        ingest_alerts(
            conn,
            cfg,
            [
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key="sched1",
                    rule_id="statement_stale",
                    severity="warning",
                    title="Retry me",
                    body="Body",
                )
            ],
            now=datetime.now(UTC) - timedelta(minutes=2),
        )
    finally:
        conn.close()

    delivered_urls: list[str] = []
    monkeypatch.setattr(
        "chavanni.core.alerts.safe_request",
        lambda _m, url, **_kw: (
            delivered_urls.append(url),
            SafeHttpResponse(status_code=200, headers={}, body=b""),
        )[1],
    )
    loop = SchedulerLoop(cfg, emit_stdout=False)
    due = loop.tick()
    assert due == []
    assert loop.wait_for_active_jobs(timeout=5.0)
    assert len(delivered_urls) == 1


def test_log_redaction_masks_webhook_urls_without_letter_c():
    # Telegram URL with NO letter 'c'/'C' or '%' anywhere in the string!
    raw_tg = "POST /bot99887766:AAH1234567890_XYZ/send"
    red_tg = redact_secrets(raw_tg)
    assert "AAH1234567890_XYZ" not in red_tg
    assert "/bot[REDACTED]" in red_tg

    raw_dc = "https://discord.com/api/webhooks/123456789/SuperSecretToken_99"
    assert "SuperSecretToken_99" not in redact_secrets(raw_dc)

    raw_sl = "https://hooks.slack.com/services/T11111/B22222/SecretToken333"
    assert "SecretToken333" not in redact_secrets(raw_sl)

    # Percent-encoded webhook URL tokens must also be redacted.
    enc_tg = "https://api.telegram.org/bot123456%3AAAHsecret_token_999/sendMessage"
    red_enc_tg = redact_secrets(enc_tg)
    assert "AAHsecret_token_999" not in red_enc_tg
    assert "/bot[REDACTED]" in red_enc_tg

    enc_dc = "https://discord.com/api/webhooks/123456/secret%5Ftoken"
    red_enc_dc = redact_secrets(enc_dc)
    assert "secret" not in red_enc_dc
    assert "/api/webhooks/[REDACTED]" in red_enc_dc


def test_inflight_transient_failure_cancelled_on_config_or_dismissal_change(tmp_path, monkeypatch):
    cfg, conn = _make_cfg(tmp_path)
    try:
        save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "slack",
                "min_severity": "info",
                "slack_url": "https://hooks.slack.com/services/T000/B000/OLDTOKEN123",
            },
        )
        ingest_alerts(
            conn,
            cfg,
            [
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key="inflight1",
                    rule_id="statement_stale",
                    severity="warning",
                    title="Inflight alert",
                    body="Body",
                )
            ],
        )

        def fake_send_and_change_config(*_a, **_kw):
            # While attempt 1 is in flight, user switches webhook destination!
            c2 = connect_rw(cfg.db_path)
            try:
                save_webhook_config(
                    c2,
                    cfg,
                    {
                        "enabled": True,
                        "preset": "slack",
                        "min_severity": "info",
                        "slack_url": "https://hooks.slack.com/services/T999/B999/NEWTOKEN999",
                    },
                )
            finally:
                c2.close()
            return SafeHttpResponse(status_code=503, headers={}, body=b"unavailable")

        monkeypatch.setattr("chavanni.core.alerts.safe_request", fake_send_and_change_config)
        deliver_due_alerts(cfg)

        # Must be cancelled (not re-queued as pending for the NEW destination!).
        row = conn.execute("SELECT status, next_attempt_at FROM alert_deliveries").fetchone()
        assert row["status"] == "cancelled"
        assert row["next_attempt_at"] is None
    finally:
        conn.close()


def test_cloud_presets_force_local_false_and_bind_credentials_across_presets(tmp_path):
    cfg, conn = _make_cfg(tmp_path)
    try:
        # Cloud-only preset (telegram) forces allow_local_address=False even if requested True.
        dto = save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "telegram",
                "min_severity": "info",
                "chat_id": "123456",
                "telegram_bot_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ123",
                "allow_local_address": True,
            },
        )
        assert dto["allow_local_address"] is False

        # Changing Telegram chat_id with saved bot token requires replacement/clear/reconfirm.
        with pytest.raises(AlertValidationError):
            save_webhook_config(
                conn,
                cfg,
                {
                    "enabled": True,
                    "preset": "telegram",
                    "min_severity": "info",
                    "chat_id": "999999",
                },
            )

        # Non-ASCII ntfy token / custom auth header rejected at save time.
        with pytest.raises(AlertValidationError):
            save_webhook_config(
                conn,
                cfg,
                {
                    "enabled": True,
                    "preset": "ntfy",
                    "min_severity": "info",
                    "server_url": "https://ntfy.sh",
                    "ntfy_topic": "my-topic",
                    "ntfy_token": "tok_₹_nonascii",
                },
            )

        # Changing custom destination with allow_local_address=True requires explicit reconfirm_credentials=True.
        save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "custom",
                "min_severity": "info",
                "custom_url": "https://127.0.0.1:9001/hook",
                "allow_local_address": True,
            },
        )
        with pytest.raises(AlertValidationError):
            save_webhook_config(
                conn,
                cfg,
                {
                    "enabled": True,
                    "preset": "custom",
                    "min_severity": "info",
                    "custom_url": "https://127.0.0.1:9002/hook",
                    "allow_local_address": True,
                },
            )
        reconfirmed = save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "custom",
                "min_severity": "info",
                "custom_url": "https://127.0.0.1:9002/hook",
                "allow_local_address": True,
                "reconfirm_credentials": True,
            },
        )
        assert reconfirmed["allow_local_address"] is True
    finally:
        conn.close()


def test_secret_decryption_failure_is_permanent_sanitized_error(tmp_path):
    cfg, conn = _make_cfg(tmp_path)
    try:
        save_webhook_config(
            conn,
            cfg,
            {
                "enabled": True,
                "preset": "discord",
                "min_severity": "info",
                "discord_url": "https://discord.com/api/webhooks/12345/abcdefTOKEN",
            },
        )
        ingest_alerts(
            conn,
            cfg,
            [
                AlertInput(
                    source=BUILTIN_SOURCE,
                    dedup_key="badkey1",
                    rule_id="statement_stale",
                    severity="warning",
                    title="Alert",
                    body="Body",
                )
            ],
        )
        # Corrupt the master key to simulate plain DB restore with wrong key.
        (cfg.config_dir / "master.key").unlink()
        set_secret(conn, cfg, "other_secret", "val")  # generates a brand-new random master key
    finally:
        conn.close()

    res = deliver_due_alerts(cfg)
    assert res["failed"] == 1
    conn = connect_rw(cfg.db_path)
    try:
        row = conn.execute("SELECT status, last_error FROM alert_deliveries").fetchone()
        assert row["status"] == "failed"
        assert "decrypted" in str(row["last_error"]).lower()
    finally:
        conn.close()
