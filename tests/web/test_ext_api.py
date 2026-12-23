"""Tests for `/api/ext/*` REST API, Bearer auth/limits, 14-endpoint MCP parity, and Data Health token expiry."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.settings import (
    create_mcp_token,
    pause_mcp_token,
    record_app_run,
    revoke_mcp_token,
    set_app_settings,
)
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN_A = "AAAPA1111A"  # privacy-scan: allow
PAN_B = "BBBPB2222B"  # privacy-scan: allow
ORIGIN = {"Origin": "http://testserver"}


def _seed_two_pan_env(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, pan_id, label, is_primary, created_at) VALUES (?, 'p_aarav', 'Aarav', 1, '2024-01-01T00:00:00+00:00')",
            (PAN_A,),
        )
        conn.execute(
            "INSERT INTO pans (pan, pan_id, label, is_primary, created_at) VALUES (?, 'p_bhavna', 'Bhavna', 0, '2024-01-01T00:00:00+00:00')",
            (PAN_B,),
        )
    ids = {
        str(r["pan"]): str(r["pan_id"])
        for r in conn.execute("SELECT pan, pan_id FROM pans").fetchall()
    }

    csv_a = (
        b"symbol,isin,trade_date,exchange,segment,series,trade_type,quantity,price,trade_id,order_id\n"
        b"TCS,INE467B01029,2024-01-10,NSE,EQ,EQ,buy,10,3500.00,T1,O1\n"
    )
    p_a = preview_import(conn, csv_a, "zerodha_a.csv")
    commit_import(
        conn,
        cfg,
        p_a,
        csv_a,
        pan_confirmations={u.account_key: PAN_A for u in p_a.unconfirmed_accounts},
    )

    csv_b = (
        b"symbol,isin,trade_date,exchange,segment,series,trade_type,quantity,price,trade_id,order_id\n"
        b"INFY,INE009A01021,2024-02-10,NSE,EQ,EQ,buy,20,1500.00,T2,O2\n"
    )
    p_b = preview_import(conn, csv_b, "zerodha_b.csv")
    commit_import(
        conn,
        cfg,
        p_b,
        csv_b,
        pan_confirmations={u.account_key: PAN_B for u in p_b.unconfirmed_accounts},
    )

    sess = create_session(conn)
    _, _, tok_all = create_mcp_token(conn, "Full Read", permissions=("read",))
    _, _, tok_a = create_mcp_token(
        conn, "PAN A Only", allowed_pan_ids=[ids[PAN_A]], permissions=("read",)
    )
    tid_submit, _, tok_submit = create_mcp_token(
        conn, "Email Fetcher", permissions=("submit",)
    )
    _, _, tok_ai = create_mcp_token(
        conn, "AI Agent", permissions=("read", "submit", "propose")
    )
    app = create_app(cfg)
    return {
        "cfg": cfg,
        "conn": conn,
        "app": app,
        "sess": sess,
        "ids": ids,
        "tok_all": tok_all,
        "tok_a": tok_a,
        "tid_submit": tid_submit,
        "tok_submit": tok_submit,
        "tok_ai": tok_ai,
    }


def _mcp_call(client: TestClient, token: str, tool_name: str, args: dict[str, Any] | None = None):
    resp = client.post(
        "/mcp/",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": args or {}},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "error" not in body, body
    result = body["result"]
    assert not result.get("isError"), result
    if "structuredContent" in result and "result" in result["structuredContent"]:
        return result["structuredContent"]["result"]
    return json.loads(result["content"][0]["text"])


def test_ext_auth_prebody_limits_duplicate_header_and_zero_cookie_mixing(tmp_path: Path) -> None:
    env = _seed_two_pan_env(tmp_path)
    cfg, conn = env["cfg"], env["conn"]
    try:
      with TestClient(env["app"]) as client:
        # 1. Valid session cookie WITHOUT Bearer token -> 401 on /api/ext/* (zero cookie mixing!)
        client.cookies.set(session_cookie_name(cfg), env["sess"].session_id)
        r = client.get("/api/ext/pans")
        assert r.status_code == 401
        assert r.headers.get("www-authenticate") == "Bearer"
        client.cookies.clear()

        # 2. Invalid token with oversized Content-Length -> 401 BEFORE 413 body check!
        r_big_unauth = client.post(
            "/api/ext/submit/file",
            headers={
                "Authorization": "Bearer chv_not_a_real_token",
                "Content-Length": str(30 * 1024 * 1024),
            },
            content=b"",
        )
        assert r_big_unauth.status_code == 401

        # 3. Duplicate Authorization headers rejected on BOTH /api/ext/* and /mcp!
        dup_headers = [
            ("Authorization", f"Bearer {env['tok_all']}"),
            ("Authorization", f"Bearer {env['tok_a']}"),
        ]
        assert client.get("/api/ext/pans", headers=dup_headers).status_code == 401
        assert (
            client.post(
                "/mcp/",
                headers=[*dup_headers, ("Accept", "application/json, text/event-stream")],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            ).status_code
            == 401
        )

        # 4. Pre-body size limit on /api/ext/submit/file is 21 MiB (NOT 513 MiB backup limit!)
        r_over_file = client.post(
            "/api/ext/submit/file",
            headers={
                "Authorization": f"Bearer {env['tok_submit']}",
                "Content-Length": str(22 * 1024 * 1024),
            },
            content=b"",
        )
        assert r_over_file.status_code == 413

        # 5. Pre-body size limit on /api/ext/app-runs is 64 KiB
        r_over_run = client.post(
            "/api/ext/app-runs",
            headers={"Authorization": f"Bearer {env['tok_submit']}"},
            content=b"{" + b" " * (70 * 1024) + b"}",
        )
        assert r_over_run.status_code == 413

        # 6. Read-only token gets 403 BEFORE multipart parsing on /api/ext/submit/file
        r_ro_submit = client.post(
            "/api/ext/submit/file",
            headers={
                "Authorization": f"Bearer {env['tok_all']}",
                "Content-Length": str(22 * 1024 * 1024),
            },
            content=b"",
        )
        assert r_ro_submit.status_code == 403

        # 7. RejectPanQueryMiddleware blocks ?pan= on /api/ext/*; pan_id accepts opaque ID only!
        hdr_all = {"Authorization": f"Bearer {env['tok_all']}"}
        assert client.get(f"/api/ext/holdings?pan={PAN_A}", headers=hdr_all).status_code == 400
        assert client.get("/api/ext/holdings?pan_id=Aarav", headers=hdr_all).status_code == 400
        ok_pan = client.get(f"/api/ext/holdings?pan_id={env['ids'][PAN_A]}", headers=hdr_all)
        assert ok_pan.status_code == 200
        assert ok_pan.headers.get("x-chavanni-data-source") == "real"

        # 8. Caller-supplied `password` field on /api/ext/submit/file is rejected with 400
        r_pw = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_submit']}"},
            data={"channel": "direct", "password": "secret"},
            files={"file": ("cas.pdf", b"%PDF-1.4\n%test\n", "application/pdf")},
        )
        assert r_pw.status_code == 400
        assert "password" in r_pw.json()["detail"].lower()

        # 9. Paused token -> 403; mcp_http_enabled=false -> 503 on both /mcp and /api/ext/*
        pause_mcp_token(conn, env["tid_submit"])
        assert (
            client.post(
                "/api/ext/app-runs",
                headers={"Authorization": f"Bearer {env['tok_submit']}"},
                json={"app_name": "test"},
            ).status_code
            == 403
        )
        set_app_settings(conn, {"mcp_http_enabled": "false"})
        assert client.get("/api/ext/pans", headers=hdr_all).status_code == 503
        assert (
            client.post(
                "/mcp/",
                headers={**hdr_all, "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            ).status_code
            == 503
        )
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("rest_path", "mcp_tool"),
    [
        ("/api/ext/pans", "list_pans"),
        ("/api/ext/overview", "get_overview"),
        ("/api/ext/data-health", "get_data_health"),
        ("/api/ext/holdings", "get_holdings"),
        ("/api/ext/unmatched-sales", "get_unmatched_sales"),
        ("/api/ext/lots", "get_lots"),
        ("/api/ext/events", "list_events"),
        ("/api/ext/reconcile", "get_reconcile_status"),
        ("/api/ext/jobs", "get_job_status"),
        ("/api/ext/realized-gains", "get_realized_gains"),
        ("/api/ext/tax-harvesting", "get_tax_harvesting"),
        ("/api/ext/look-through", "get_look_through"),
        ("/api/ext/income", "get_income_summary"),
        ("/api/ext/corporate-action-feed", "get_corporate_action_feed"),
    ],
)
def test_ext_read_endpoints_match_mcp_one_to_one(
    tmp_path: Path, rest_path: str, mcp_tool: str
) -> None:
    env = _seed_two_pan_env(tmp_path)
    conn = env["conn"]
    try:
        with TestClient(env["app"]) as client:
            for tok in (env["tok_all"], env["tok_a"]):
                rest_resp = client.get(rest_path, headers={"Authorization": f"Bearer {tok}"})
                assert rest_resp.status_code == 200, rest_resp.text
                mcp_data = _mcp_call(client, tok, mcp_tool)
                assert rest_resp.json() == mcp_data

            # Submit-only token gets 403 on every read endpoint
            r_sub = client.get(rest_path, headers={"Authorization": f"Bearer {env['tok_submit']}"})
            assert r_sub.status_code == 403
    finally:
        conn.close()


def test_cross_transport_retry_dedup_app_runs_and_token_patch(tmp_path: Path) -> None:
    env = _seed_two_pan_env(tmp_path)
    cfg, conn = env["cfg"], env["conn"]
    try:
      with TestClient(env["app"]) as client:
        # GET /api/ext/statement-schema allowed for submit-only token
        r_schema = client.get(
            "/api/ext/statement-schema",
            headers={"Authorization": f"Bearer {env['tok_submit']}"},
        )
        assert r_schema.status_code == 200
        assert "properties" in r_schema.json()

        # Submit statement via REST, then replay exact same retry_key via MCP -> deduplicated!
        stmt = r_schema.json()["examples"][0]
        r1 = client.post(
            "/api/ext/submit/statement",
            headers={"Authorization": f"Bearer {env['tok_ai']}"},
            json={"statement": stmt, "retry_key": "cross-transport-key-1"},
        )
        assert r1.status_code == 200
        assert r1.json()["deduplicated"] is False

        r2 = _mcp_call(
            client,
            env["tok_ai"],
            "submit_statement",
            {"statement": stmt, "retry_key": "cross-transport-key-1"},
        )
        assert r2["deduplicated"] is True
        assert r2["submission_id"] == r1.json()["submission_id"]

        # POST /api/ext/app-runs works for submit-only token and surfaces in Settings
        r_run = client.post(
            "/api/ext/app-runs",
            headers={"Authorization": f"Bearer {env['tok_submit']}"},
            json={
                "app_name": "chavanni-imap-cas",
                "app_version": "0.1.0",
                "coverage": "INBOX · last 14d",
                "stats": {"messages_checked": 4, "submitted": 1},
                "errors": [],
            },
        )
        assert r_run.status_code == 200

        # PATCH /api/settings/mcp-tokens/{id} toggles auto_apply_cas on submit token, refuses read-only
        client.cookies.set(session_cookie_name(cfg), env["sess"].session_id)
        tokens = {t["label"]: t for t in client.get("/api/settings/mcp-tokens").json()}
        assert tokens["Email Fetcher"]["last_run"]["coverage"] == "INBOX · last 14d"
        assert tokens["Email Fetcher"]["auto_apply_cas"] is False

        p_ok = client.patch(
            f"/api/settings/mcp-tokens/{env['tid_submit']}",
            headers=ORIGIN,
            json={"auto_apply_cas": True},
        )
        assert p_ok.status_code == 200
        assert p_ok.json()["auto_apply_cas"] is True

        ro_id = tokens["Full Read"]["id"]
        p_bad = client.patch(
            f"/api/settings/mcp-tokens/{ro_id}",
            headers=ORIGIN,
            json={"auto_apply_cas": True},
        )
        assert p_bad.status_code == 400
    finally:
        conn.close()


def test_data_health_token_expiry_warning_owner_only_and_cache_invalidation(tmp_path: Path) -> None:
    env = _seed_two_pan_env(tmp_path)
    cfg, conn = env["cfg"], env["conn"]
    try:
      with TestClient(env["app"]) as client:
        # Create an active, in-use token expiring in 10 days (via connected_app_runs.last_run_at)
        exp_soon = datetime.now(UTC) + timedelta(days=10)
        tid_soon, _, _ = create_mcp_token(
            conn,
            "Expiring Fetcher",
            expires_at=exp_soon,
            permissions=("submit",),
        )
        record_app_run(conn, tid_soon, app_name="chavanni-imap-cas", coverage="INBOX")

        # Create an UNUSED token expiring in 5 days -> must NOT warn!
        create_mcp_token(
            conn,
            "Unused Expiring",
            expires_at=datetime.now(UTC) + timedelta(days=5),
            permissions=("read",),
        )

        # Owner household Data Health MUST show warning for Expiring Fetcher ONLY
        client.cookies.set(session_cookie_name(cfg), env["sess"].session_id)
        dh = client.get("/api/data-health").json()
        tok_items = [it for it in dh["items"] if it["code"] == "token_expiring_soon"]
        assert len(tok_items) == 1
        assert tok_items[0]["subject"] == "Expiring Fetcher"

        # PAN-scoped Data Health and external /api/ext/data-health MUST NOT expose token warnings!
        dh_pan = client.get(f"/api/data-health?pan_id={env['ids'][PAN_A]}").json()
        assert not any(it["code"] == "token_expiring_soon" for it in dh_pan["items"])
        ext_dh = client.get(
            "/api/ext/data-health",
            headers={"Authorization": f"Bearer {env['tok_all']}"},
        ).json()
        assert not any(it["code"] == "token_expiring_soon" for it in ext_dh["items"])

        # Revoking the token immediately invalidates the Data Health cache!
        revoke_mcp_token(conn, tid_soon)
        dh_after = client.get("/api/data-health").json()
        assert not any(it["code"] == "token_expiring_soon" for it in dh_after["items"])

        # Also verify pausing clears the warning immediately
        tid_p, _, _ = create_mcp_token(
            conn,
            "Pausable Fetcher",
            expires_at=datetime.now(UTC) + timedelta(days=7),
            permissions=("submit",),
        )
        with write_tx(conn):
            conn.execute(
                "UPDATE mcp_tokens SET last_used_at = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), tid_p),
            )
        dh_before_pause = client.get("/api/data-health").json()
        assert any(it["subject"] == "Pausable Fetcher" for it in dh_before_pause["items"])
        pause_mcp_token(conn, tid_p)
        dh_after_pause = client.get("/api/data-health").json()
        assert not any(it["subject"] == "Pausable Fetcher" for it in dh_after_pause["items"])
    finally:
        conn.close()


def test_ext_sample_mode_refuses_all_writes_and_missing_channel_rejected(tmp_path: Path) -> None:
    """Regression for MUST-FIX #1 (explicit channel required) and #2 (Sample Data mode write guard)."""
    env = _seed_two_pan_env(tmp_path)
    cfg, conn = env["cfg"], env["conn"]
    try:
      with TestClient(env["app"]) as client:
        # Missing channel on /api/ext/submit/file -> HTTP 400 (never silently defaults to 'direct')
        r_no_ch = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_submit']}"},
            files={"file": ("cas.pdf", b"%PDF-1.4\n%test\n", "application/pdf")},
        )
        assert r_no_ch.status_code == 400
        assert "channel" in r_no_ch.json()["detail"].lower()

        # Enter Sample Data mode via the web API
        client.cookies.set(session_cookie_name(cfg), env["sess"].session_id)
        enter = client.post("/api/sample-data/enter", headers=ORIGIN)
        assert enter.status_code == 200, enter.text
        client.cookies.clear()

        # Every /api/ext/* write endpoint MUST return HTTP 400 while Sample Data mode is active!
        ai_hdr = {"Authorization": f"Bearer {env['tok_ai']}"}
        sub_hdr = {"Authorization": f"Bearer {env['tok_submit']}"}

        assert (
            client.post(
                "/api/ext/submit/statement",
                headers=ai_hdr,
                json={"statement": {}},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/ext/submit/file",
                headers=sub_hdr,
                data={"channel": "direct"},
                files={"file": ("cas.pdf", b"%PDF-1.4\n%test\n", "application/pdf")},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/ext/propose/corporate-action",
                headers=ai_hdr,
                json={"operations": []},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/ext/propose/transaction-changes",
                headers=ai_hdr,
                json={"changes": []},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/ext/app-runs",
                headers=sub_hdr,
                json={"app_name": "test"},
            ).status_code
            == 400
        )
    finally:
        conn.close()


def test_restricted_token_job_status_scrubs_backup_and_alert_details(tmp_path: Path) -> None:
    """Regression for MUST-FIX #7: PAN-restricted tokens cannot see household backup paths or alert counts."""
    env = _seed_two_pan_env(tmp_path)
    conn = env["conn"]
    try:
        with write_tx(conn):
            conn.execute(
                """
                INSERT INTO job_runs (job_name, status, started_at, finished_at, summary, error)
                VALUES ('backup', 'failed', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:01+00:00',
                        '{"path": "/mnt/nas/private-household/chavanni.db"}',
                        'PermissionError: /mnt/nas/private-household/chavanni.db')
                """
            )
            conn.execute(
                """
                INSERT INTO job_runs (job_name, status, started_at, finished_at, summary, error)
                VALUES ('evaluate-alerts', 'ok', '2026-01-01T00:01:00+00:00', '2026-01-01T00:01:01+00:00',
                        '{"created": 5, "household_rules": 3}', NULL)
                """
            )
        with TestClient(env["app"]) as client:
            r_rest = client.get(
                "/api/ext/jobs",
                headers={"Authorization": f"Bearer {env['tok_a']}"},
            )
            assert r_rest.status_code == 200
            raw_text = r_rest.text
            assert "/mnt/nas/private-household" not in raw_text
            assert "household_rules" not in raw_text

            mcp_jobs = _mcp_call(client, env["tok_a"], "get_job_status")
            assert json.dumps(mcp_jobs) == json.dumps(r_rest.json())
    finally:
        conn.close()
