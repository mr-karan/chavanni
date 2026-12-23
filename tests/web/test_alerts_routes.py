"""Web API tests for /api/alerts routes, 422 secret scrubbing, /api/meta, and sample mode (#214)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.egress import SafeHttpResponse
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name


def _make_client(tmp_path, *, sample_mode: bool = False) -> tuple[TestClient, Config]:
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
    try:
        sess = create_session(conn, scope="full", device="pytest")
    finally:
        conn.close()
    app = create_app(cfg)
    client = TestClient(app, base_url="https://localhost", headers={"Origin": "https://localhost"})
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client, cfg


def test_alerts_routes_lifecycle_and_meta_sync(tmp_path, monkeypatch):
    client, cfg = _make_client(tmp_path)
    # Seed a pending corporate action review item so Rule 5 emits an alert.
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO review_items (
                    kind, state, producer, producer_label, title, summary,
                    content_sha256, payload_json, created_at, updated_at
                ) VALUES (
                    'change_set', 'pending', 'builtin:ca', 'Corporate actions',
                    'Split 1:5 INFY', 'Ex-date 2026-03-01', 'sha1', ?,
                    '2026-03-02T00:00:00Z', '2026-03-02T00:00:00Z'
                )
                """,
                (json.dumps({"operations": [{"op": "corporate_action"}]}),),
            )
    finally:
        conn.close()

    # Run rules via API
    r_run = client.post("/api/alerts/run")
    assert r_run.status_code == 200
    body = r_run.json()
    assert body["created"] == 1
    assert body["active_alert_count"] == 1
    assert body["alerts_version"]

    # Meta and data-mode reflect active_alert_count
    meta = client.get("/api/meta").json()
    assert meta["active_alert_count"] == 1
    assert meta["alerts_version"] == body["alerts_version"]
    dm = client.get("/api/data-mode").json()
    assert dm["active_alert_count"] == 1

    # List, snooze, reopen, dismiss
    listed = client.get("/api/alerts?state=active").json()
    assert len(listed["alerts"]) == 1
    alert_id = listed["alerts"][0]["id"]

    r_sn = client.post(f"/api/alerts/{alert_id}/snooze", json={"days": 7})
    assert r_sn.status_code == 200
    assert r_sn.json()["state"] == "snoozed"
    assert client.get("/api/meta").json()["active_alert_count"] == 0

    r_re = client.post(f"/api/alerts/{alert_id}/reopen")
    assert r_re.status_code == 200
    assert r_re.json()["state"] == "active"

    r_dis = client.post(f"/api/alerts/{alert_id}/dismiss")
    assert r_dis.status_code == 200
    assert r_dis.json()["state"] == "dismissed"

    # Rules GET + PUT
    rules = client.get("/api/alerts/rules").json()
    assert len(rules) == 5
    r_put_rule = client.put(
        "/api/alerts/rules/holding_concentration",
        json={"enabled": True, "severity": "warning", "config": {"max_pct": "30", "scope": "family"}},
    )
    assert r_put_rule.status_code == 200
    assert r_put_rule.json()["enabled"] is True

    # Webhook PUT + GET (never returns secrets) + Test
    r_wh = client.put(
        "/api/alerts/webhook",
        json={
            "enabled": True,
            "preset": "telegram",
            "min_severity": "warning",
            "chat_id": "123456789",
            "telegram_bot_token": "999888777:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        },
    )
    assert r_wh.status_code == 200
    wh_dto = r_wh.json()
    assert wh_dto["has_telegram_bot_token"] is True
    assert "999888777" not in json.dumps(wh_dto)

    monkeypatch.setattr(
        "chavanni.core.alerts.safe_request",
        lambda *_a, **_kw: SafeHttpResponse(status_code=200, headers={}, body=b'{"ok":true}'),
    )
    r_test = client.post("/api/alerts/webhook/test")
    assert r_test.status_code == 200
    assert r_test.json()["delivered"] is True

    # Reserved secret namespace blocked on /api/settings/secrets
    r_sec = client.post(
        "/api/settings/secrets",
        json={"name": "alert_webhook.custom_url", "value": "https://evil.test"},
    )
    assert r_sec.status_code == 400


def test_webhook_422_strips_secret_inputs_and_ctx(tmp_path):
    client, _cfg = _make_client(tmp_path)
    secret_val = "999888777:SUPERSECRET_DO_NOT_ECHO_IN_422"
    resp = client.put(
        "/api/alerts/webhook",
        json={
            "enabled": True,
            "preset": "not_a_real_preset",
            "telegram_bot_token": secret_val,
        },
    )
    assert resp.status_code == 422
    raw = resp.text
    assert secret_val not in raw
    for item in resp.json()["detail"]:
        assert "input" not in item
        assert "ctx" not in item


def test_sample_mode_allows_local_run_but_refuses_webhook_routes(tmp_path):
    client, _cfg = _make_client(tmp_path, sample_mode=True)
    assert client.post("/api/alerts/run").status_code == 200
    assert (
        client.put("/api/alerts/webhook", json={"enabled": True, "preset": "custom"}).status_code
        == 400
    )
    assert client.post("/api/alerts/webhook/test").status_code == 400
    assert client.post("/api/alerts/webhook/resume").status_code == 400


def test_put_webhook_non_https_returns_400_without_echoing_secret(tmp_path):
    client, _cfg = _make_client(tmp_path)
    secret_url = "http://example.com/hook?tok=DO_NOT_ECHO_SECRET_500"
    resp = client.put(
        "/api/alerts/webhook",
        json={
            "enabled": True,
            "preset": "custom",
            "min_severity": "warning",
            "custom_url": secret_url,
        },
    )
    assert resp.status_code == 400
    assert "https://" in resp.json()["detail"]
    assert "DO_NOT_ECHO_SECRET_500" not in resp.text
