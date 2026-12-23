"""MCP tokens: expiry, per-PAN limits on every tool, constant-time check, logs, bind address (#31)."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.settings import create_mcp_token, list_mcp_tokens
from chavanni.mcp import server as mcp_server
from chavanni.mcp.server import BearerTokenMcpMiddleware, create_http_mcp_asgi, create_mcp_server
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN_A = "ABCDE1234F"  # Aarav (Primary) in the demo data
PAN_B = "FGHIJ5678K"  # Meera (Spouse)
HDRS = {"Origin": "https://localhost"}
ACCEPT = {"Accept": "application/json, text/event-stream"}

# The 13 tools and the arguments that exercise them (without a PAN).
TOOL_ARGS: dict[str, dict] = {
    "list_pans": {},
    "get_overview": {},
    "get_data_health": {},
    "get_holdings": {},
    "get_unmatched_sales": {},
    "get_lots": {},
    "list_events": {"limit": 500},
    "get_reconcile_status": {},
    "get_job_status": {},
    "get_realized_gains": {"include_rows": True, "limit": 500},
    "get_tax_harvesting": {},
    "get_look_through": {},
    "get_income_summary": {},
    "get_corporate_action_feed": {},
}
PAN_TOOLS = [t for t in TOOL_ARGS if t not in ("list_pans", "get_job_status", "get_corporate_action_feed")]


@pytest.fixture
def env(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    seed_demo_data(conn)
    ids = __import__("chavanni.core.pans", fromlist=["pan_ids"]).pan_ids(conn)
    _, _, full = create_mcp_token(conn, "full access")
    _, _, only_a = create_mcp_token(conn, "A only", allowed_pan_ids=[ids[PAN_A]])
    _, _, only_b = create_mcp_token(conn, "B only", allowed_pan_ids=[ids[PAN_B]])
    sess = create_session(conn, scope="full")
    app = create_app(cfg)
    with TestClient(app, base_url="https://localhost") as client:
        yield {
            "cfg": cfg,
            "conn": conn,
            "ids": ids,
            "client": client,
            "full": full,
            "a": only_a,
            "b": only_b,
            "sess": sess,
        }
    conn.close()


def _rpc(client: TestClient, token: str, method: str, params: dict | None = None):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {token}", **ACCEPT},
    )


def _call(client: TestClient, token: str, tool: str, args: dict | None = None) -> tuple[bool, str, object]:
    """Returns (is_error, raw response text, parsed payload)."""
    r = _rpc(client, token, "tools/call", {"name": tool, "arguments": args or {}})
    assert r.status_code == 200, r.text
    body = r.json()
    if "error" in body:
        return True, r.text, None
    res = body["result"]
    payload = res.get("structuredContent")
    if isinstance(payload, dict) and "result" in payload:
        payload = payload["result"]
    if payload is None and res.get("content"):
        try:
            payload = json.loads(res["content"][0]["text"])
        except (ValueError, KeyError):
            payload = res["content"][0].get("text")
    return bool(res.get("isError")), r.text, payload


def _markers_of_b(conn: sqlite3.Connection) -> list[str]:
    """Text that only appears in the other family member's data."""
    from chavanni.core.pans import pan_db_value

    out = [
        r[0]
        for r in conn.execute(
            "SELECT external_id FROM accounts WHERE owner_pan = ?", (pan_db_value(conn, PAN_B),)
        )
    ]
    out += ["Meera", PAN_B, PAN_B[-4:]]
    return out


def _b_only_instruments(conn: sqlite3.Connection) -> list[int]:
    from chavanni.core.pans import pan_db_value

    rows = conn.execute(
        """
        SELECT DISTINCT e.instrument_id FROM ledger_events e JOIN accounts a ON a.id = e.account_id
        WHERE a.owner_pan = ?
          AND e.instrument_id NOT IN (
              SELECT e2.instrument_id FROM ledger_events e2 JOIN accounts a2 ON a2.id = e2.account_id
              WHERE a2.owner_pan = ?)
        """,
        (pan_db_value(conn, PAN_B), pan_db_value(conn, PAN_A)),
    ).fetchall()
    return [int(r[0]) for r in rows]


# --- Expiry and the "existing tokens keep working" rule ----------------------------------------


def test_expired_token_is_refused_and_future_token_works(env) -> None:
    conn, client = env["conn"], env["client"]
    _, _, past = create_mcp_token(conn, "old", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    _, _, future = create_mcp_token(conn, "new", expires_at=datetime.now(UTC) + timedelta(days=30))
    assert _rpc(client, past, "tools/list").status_code == 401
    assert _rpc(client, future, "tools/list").status_code == 200
    assert _rpc(client, env["full"], "tools/list").status_code == 200  # no expiry


def test_token_expires_by_the_clock(env, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, client = env["conn"], env["client"]
    soon = datetime.now(UTC) + timedelta(hours=1)
    _, _, tok = create_mcp_token(conn, "soon", expires_at=soon)
    assert _rpc(client, tok, "tools/list").status_code == 200
    conn.execute("UPDATE mcp_tokens SET expires_at = ? WHERE token_prefix = ?", ((soon - timedelta(hours=2)).isoformat(), tok[:12]))
    assert _rpc(client, tok, "tools/list").status_code == 401


def test_listing_marks_old_tokens_as_no_expiry_all_pans(env) -> None:
    rows = {r["label"]: r for r in list_mcp_tokens(env["conn"])}
    assert rows["full access"]["expires_at"] is None
    assert rows["full access"]["allowed_pan_ids"] is None
    assert rows["A only"]["allowed_pan_ids"] == [env["ids"][PAN_A]]


def test_token_limit_must_name_known_pans(env) -> None:
    with pytest.raises(ValueError):
        create_mcp_token(env["conn"], "bad", allowed_pan_ids=["p000000000000"])
    with pytest.raises(ValueError):
        create_mcp_token(env["conn"], "empty", allowed_pan_ids=[])


def test_settings_api_creates_limited_expiring_tokens(env) -> None:
    cfg, client, conn = env["cfg"], env["client"], env["conn"]
    client.cookies.set(session_cookie_name(cfg), env["sess"].session_id)
    r = client.post(
        "/api/settings/mcp-tokens",
        json={"label": "limited", "expires_in_days": 30, "pan_ids": [env["ids"][PAN_A]]},
        headers=HDRS,
    )
    assert r.status_code == 200, r.text
    created = r.json()
    assert created["expires_at"]
    assert [p["pan_id"] for p in created["allowed_pans"]] == [env["ids"][PAN_A]]
    assert PAN_A not in r.text

    # The raw token is never stored.
    stored = " ".join(str(c) for row in conn.execute("SELECT * FROM mcp_tokens").fetchall() for c in tuple(row))
    assert created["token"] not in stored

    listed = {t["label"]: t for t in client.get("/api/settings/mcp-tokens").json()}
    assert listed["limited"]["expires_at"] == created["expires_at"]
    assert listed["limited"]["expired"] is False
    assert listed["full access"]["expires_at"] is None
    assert listed["full access"]["allowed_pans"] is None

    # Omitting expires_in_days defaults to 1 year (365 days); explicit null creates a non-expiring token.
    default_1y = client.post("/api/settings/mcp-tokens", json={"label": "default-1y"}, headers=HDRS)
    assert default_1y.status_code == 200 and default_1y.json()["expires_at"] is not None
    ok = client.post(
        "/api/settings/mcp-tokens",
        json={"label": "open", "expires_in_days": None},
        headers=HDRS,
    )
    assert ok.status_code == 200 and ok.json()["expires_at"] is None and ok.json()["allowed_pans"] is None
    assert client.post("/api/settings/mcp-tokens", json={"label": "x", "pan_ids": ["pNOPE"]}, headers=HDRS).status_code == 400
    assert client.post("/api/settings/mcp-tokens", json={"label": "x", "pan_ids": []}, headers=HDRS).status_code in (400, 422)
    assert client.post("/api/settings/mcp-tokens", json={"label": "x", "expires_in_days": 0}, headers=HDRS).status_code == 422


# --- A limited token cannot read another PAN through any of the 13 tools ------------------------


def test_there_are_exactly_the_thirteen_tools(env) -> None:
    r = _rpc(env["client"], env["a"], "tools/list")
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert names == set(TOOL_ARGS) | {
        "get_statement_schema",
        "submit_statement",
        "propose_corporate_action",
        "propose_transaction_changes",
    }


@pytest.mark.parametrize("tool", list(TOOL_ARGS))
def test_limited_token_family_scope_contains_only_allowed_pans(env, tool: str) -> None:
    conn, client = env["conn"], env["client"]
    err, text, _ = _call(client, env["a"], tool, TOOL_ARGS[tool])
    assert not err, text
    for marker in _markers_of_b(conn):
        assert marker not in text, f"{tool}: output for a token limited to A contains {marker!r}"


def _strip(payload):  # noqa: ANN001
    """Drop the fields that name the scope; everything else must match."""
    if isinstance(payload, dict):
        return {k: _strip(v) for k, v in payload.items() if k not in ("scope", "pan", "by_pan")}
    if isinstance(payload, list):
        return [_strip(v) for v in payload]
    return payload


@pytest.mark.parametrize("tool", PAN_TOOLS)
def test_limited_token_family_totals_equal_the_allowed_pans_own_totals(env, tool: str) -> None:
    client = env["client"]
    args = TOOL_ARGS[tool]
    err, text, limited = _call(client, env["a"], tool, args)
    assert not err, text
    err2, text2, own = _call(client, env["full"], tool, {**args, "pan": PAN_A})
    assert not err2, text2
    err3, _t3, everyone = _call(client, env["full"], tool, args)
    assert _strip(limited) == _strip(own)
    # ...and it is not just the whole family's numbers.
    assert _strip(limited) != _strip(everyone) or tool in (
        "get_look_through",
        "get_unmatched_sales",
    )


def test_each_token_sees_its_own_pan_not_the_others(env) -> None:
    client = env["client"]
    _, _, a_ov = _call(client, env["a"], "get_overview")
    _, _, b_ov = _call(client, env["b"], "get_overview")
    _, _, all_ov = _call(client, env["full"], "get_overview")
    assert a_ov["net_worth"] != b_ov["net_worth"]
    assert float(a_ov["net_worth"]) + float(b_ov["net_worth"]) == pytest.approx(float(all_ov["net_worth"]), abs=0.05)


@pytest.mark.parametrize("tool", PAN_TOOLS)
@pytest.mark.parametrize("how", ["full", "masked", "label", "lowercase"])
def test_limited_token_cannot_ask_for_another_pan(env, tool: str, how: str) -> None:
    conn, client = env["conn"], env["client"]
    ref = {"full": PAN_B, "masked": "******" + PAN_B[-4:], "label": "Meera (Spouse)", "lowercase": PAN_B.lower()}[how]
    err, text, payload = _call(client, env["a"], tool, {**TOOL_ARGS[tool], "pan": ref})
    for marker in _markers_of_b(conn):
        if marker == ref:
            continue  # the error text may repeat what the caller typed
        assert marker not in text, f"{tool}/{how}: leaked {marker!r}"
    assert err, f"{tool}/{how}: expected the request to be refused, got {text[:300]}"


@pytest.mark.parametrize("tool", ["get_lots", "list_events"])
def test_limited_token_cannot_reach_another_pans_instruments(env, tool: str) -> None:
    conn, client = env["conn"], env["client"]
    only_b = _b_only_instruments(conn)
    assert only_b, "the demo data should have instruments only the second PAN holds"
    owner_saw_some = False
    missing_err, missing_text, _ = _call(client, env["a"], tool, {"instrument_id": 99999999})
    assert missing_err and "Unknown instrument_id" in missing_text
    for inst in only_b:
        err, text, _payload = _call(client, env["a"], tool, {"instrument_id": inst})
        # A hidden instrument must read exactly like one that does not exist (#166 review).
        assert err, text
        assert text == missing_text, (text, missing_text)
        _err_b, _t, payload_b = _call(client, env["b"], tool, {"instrument_id": inst})
        owner_saw_some = owner_saw_some or bool(payload_b)
    assert owner_saw_some, "the owner's own token should see them (test would prove nothing otherwise)"


def test_get_holdings_and_look_through_of_limited_token_exclude_other_holdings(env) -> None:
    conn, client = env["conn"], env["client"]
    _, _, holdings = _call(client, env["a"], "get_holdings")
    only_b = set(_b_only_instruments(conn))
    assert only_b.isdisjoint({h["instrument_id"] for h in holdings})
    for h in holdings:
        assert h["owner_pans"] == ["******" + PAN_A[-4:]]


def test_list_pans_shows_only_allowed_pans(env) -> None:
    client = env["client"]
    _, _, pans = _call(client, env["a"], "list_pans")
    assert [p["masked_pan"] for p in pans] == ["******" + PAN_A[-4:]]
    _, _, all_pans = _call(client, env["full"], "list_pans")
    assert len(all_pans) == 2


def test_job_status_still_works_for_limited_tokens(env) -> None:
    err, text, payload = _call(env["client"], env["a"], "get_job_status")
    assert not err, text
    assert isinstance(payload, list)


def test_pan_limit_survives_a_pan_being_renamed_but_fails_closed_if_it_vanishes(env) -> None:
    conn, client = env["conn"], env["client"]
    from chavanni.core.pans import pan_db_value

    conn.execute(
        "UPDATE pans SET label = 'Renamed' WHERE pan = ?", (pan_db_value(conn, PAN_A),)
    )
    _, _, pans = _call(client, env["a"], "list_pans")
    assert [p["label"] for p in pans] == ["Renamed"]
    conn.execute("UPDATE mcp_tokens SET allowed_pan_ids = '[\"p999999999999\"]' WHERE token_prefix = ?", (env["a"][:12],))
    _, _, none = _call(client, env["a"], "list_pans")
    assert none == []
    err, text, ov = _call(client, env["a"], "get_overview")
    assert not err and ov["holdings_count"] == 0


def test_tool_called_over_http_without_token_context_is_refused(env) -> None:
    """If the request's token never reached the tool, it must not default to full access."""
    cfg = env["cfg"]
    mcp = create_mcp_server(cfg)
    create_http_mcp_asgi(cfg, mcp)  # serving over HTTP turns scope enforcement on
    with pytest.raises(Exception):  # noqa: B017, PT011
        asyncio.run(mcp.call_tool("get_overview", {}))


def test_stdio_server_stays_unrestricted(env) -> None:
    cfg = env["cfg"]
    mcp = create_mcp_server(cfg)
    res = asyncio.run(mcp.call_tool("list_pans", {}))
    assert len(res.structured_content["result"]) == 2


def test_standalone_http_app_also_enforces_the_limit(env) -> None:
    cfg = env["cfg"]
    app = mcp_server.build_standalone_http_app(cfg, create_mcp_server(cfg))
    with TestClient(app) as client:
        err, text, pans = _call(client, env["a"], "list_pans")
        assert not err, text
        assert len(pans) == 1
        err, text, _ = _call(client, env["a"], "get_overview", {"pan": PAN_B})
        assert err


# --- Token check details --------------------------------------------------------------------


def test_token_hash_is_compared_in_constant_time(env, monkeypatch: pytest.MonkeyPatch) -> None:
    import hmac

    calls: list[tuple] = []
    real = hmac.compare_digest

    def spy(a, b):  # noqa: ANN001
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    assert _rpc(env["client"], env["full"], "tools/list").status_code == 200
    assert calls, "token hashes should be compared with hmac.compare_digest"
    assert _rpc(env["client"], "chv_" + "x" * 43, "tools/list").status_code == 401


def test_revoked_and_unknown_tokens_still_refused(env) -> None:
    client = env["client"]
    tid = env["conn"].execute("SELECT id FROM mcp_tokens WHERE label = 'A only'").fetchone()[0]
    env["conn"].execute("UPDATE mcp_tokens SET revoked_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (tid,))
    assert _rpc(client, env["a"], "tools/list").status_code == 401
    assert _rpc(client, "chv_nope", "tools/list").status_code == 401


def test_non_http_scopes_are_not_passed_through_without_a_token(env) -> None:
    cfg = env["cfg"]
    inner_calls: list[str] = []

    async def inner(scope, receive, send):  # noqa: ANN001
        inner_calls.append(scope["type"])

    mw = BearerTokenMcpMiddleware(inner, cfg)
    sent: list[dict] = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):  # noqa: ANN001
        sent.append(message)

    asyncio.run(mw({"type": "websocket", "path": "/", "headers": []}, receive, send))
    assert inner_calls == []
    assert any(m["type"] == "websocket.close" for m in sent)


# --- Logs and the network bind address ----------------------------------------------------------


def test_log_filter_masks_mcp_tokens_in_query_strings() -> None:
    from chavanni.core.log_redaction import PanRedactingFilter

    secret = "chv_" + "AbC123-_xyz" * 4
    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "POST", f"/mcp?access_token={secret}&x=1", "1.1", 401),
        None,
    )
    assert PanRedactingFilter().filter(rec) is True
    assert isinstance(rec.args, tuple) and len(rec.args) == 5
    msg = rec.getMessage()
    assert secret not in msg and "AbC123" not in msg
    assert "/mcp?access_token=" in msg and "&x=1" in msg


def test_log_filter_masks_tokens_in_messages_and_exceptions() -> None:
    from chavanni.core.log_redaction import PanRedactingFilter, redact_secrets

    secret = "chv_" + "Qq9" * 14
    try:
        raise ValueError(f"bad header Bearer {secret}")
    except ValueError:
        import sys

        exc_info = sys.exc_info()
    rec = logging.LogRecord("chavanni", logging.ERROR, __file__, 1, f"token {secret} and %s", (secret,), exc_info)
    PanRedactingFilter().filter(rec)
    assert secret not in logging.Formatter().format(rec)
    assert redact_secrets("a chv_%s b" % ("Z" * 20)) == "a chv_*** b"
    assert redact_secrets("nothing to hide here") == "nothing to hide here"


def test_standalone_mcp_binds_to_loopback_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from chavanni.cli import main as cli_main

    seen: dict = {}
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(mcp_server.uvicorn, "run", lambda app, **kw: seen.update(kw))
    cli_main.main(["mcp", "--http"])
    assert seen["host"] == "127.0.0.1"


def test_standalone_mcp_warns_loudly_on_a_network_bind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    monkeypatch.setattr(mcp_server.uvicorn, "run", lambda app, **kw: None)

    mcp_server.run_mcp_http(cfg, host="127.0.0.1", port=8798)
    assert "plain HTTP" not in capsys.readouterr().err

    mcp_server.run_mcp_http(cfg, host="0.0.0.0", port=8798)
    err = capsys.readouterr().err
    assert "plain HTTP" in err and "TLS" in err and "0.0.0.0" in err


def test_cli_creates_expiring_limited_tokens_and_lists_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from chavanni.cli import main as cli_main

    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(tmp_path / "cfg"))
    cli_main.main(["migrate"])
    cli_main.main(["seed-demo"])
    cfg = Config.load()
    conn = connect_rw(cfg.db_path)
    from chavanni.core.pans import pan_db_value

    pan_id = conn.execute(
        "SELECT pan_id FROM pans WHERE pan = ?", (pan_db_value(conn, PAN_A),)
    ).fetchone()[0]
    conn.close()
    capsys.readouterr()

    cli_main.main(["mcp-token", "create", "--label", "cli", "--expires-in-days", "7", "--pan-id", pan_id])
    out = capsys.readouterr().out
    assert "Expires:" in out and "never" not in out and "only " + pan_id in out
    cli_main.main(["mcp-token", "create", "--label", "forever", "--no-expiry"])
    assert "Expires: never. PANs: all." in capsys.readouterr().out
    cli_main.main(["mcp-token", "list"])
    listing = capsys.readouterr().out
    assert f"pans={pan_id}" in listing and "pans=all PANs" in listing and "expires=no expiry" in listing
    with pytest.raises(SystemExit):
        cli_main.main(["mcp-token", "create", "--pan-id", "pNOPE"])
