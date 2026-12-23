"""Refuse unauthenticated requests and oversized bodies before reading them (#169).

This is one pure ASGI middleware in front of the web app (and the standalone HTTP MCP app).
Authentication is checked from the session cookie against the real database before the body is
touched for every method. The short open list is the health check, the sign-in routes and the
public app shell/assets on GET/HEAD; `/mcp` authenticates with its Bearer token before its body is
read. Every other route has a limit chosen by kind, counted from Content-Length when present and
from the bytes that actually arrive (including chunked bodies with no Content-Length). Bodies of
GET, HEAD, DELETE and OPTIONS are limited to a few KB.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from starlette.requests import cookie_parser

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_ro
from chavanni.web.auth import hash_session_id, session_cookie_name

SIGNIN_REQUEST_LIMIT = 16 * 1024
FEW_KB_REQUEST_LIMIT = 16 * 1024
JSON_REQUEST_LIMIT = 4 * 1024 * 1024
# 5 MiB statement payload plus JSON-RPC envelope overhead (issue #212).
MCP_REQUEST_LIMIT = 6 * 1024 * 1024
# A 50 MiB statement file plus multipart overhead (existing endpoint cap is 50 * 1024 * 1024).
IMPORT_REQUEST_LIMIT = 54_000_000
# A 512 MiB encrypted full backup plus small multipart overhead allowance.
FULL_BACKUP_UPLOAD_LIMIT = 512 * 1024 * 1024
FULL_BACKUP_UPLOAD_REQUEST_LIMIT = FULL_BACKUP_UPLOAD_LIMIT + 1024 * 1024
# A 20 MiB external statement file plus 1 MiB multipart metadata envelope (issue #215).
EXT_FILE_REQUEST_LIMIT = 21 * 1024 * 1024
EXT_APP_RUN_LIMIT = 64 * 1024
_STREAMING_UPLOAD_PATHS = frozenset({"/api/backup/restore/upload", "/api/ext/submit/file"})
_REREAD_RE = re.compile(r"^/api/imports/[^/]+/reread$")
_SMALL_BODY_METHODS = frozenset({"GET", "HEAD", "DELETE", "OPTIONS"})
_IMPORT_PATHS = frozenset({"/api/imports/preview", "/api/imports/mapping/plan"})


class BodyTooLargeError(Exception):
    """Raised by the streaming body counter when an upload exceeds its route limit."""


def request_limit(method: str, path: str) -> int:
    """The body limit for one method and route kind, in bytes."""
    verb = method.upper()
    if path.startswith("/api/auth/"):
        return SIGNIN_REQUEST_LIMIT
    if verb in _SMALL_BODY_METHODS:
        return FEW_KB_REQUEST_LIMIT
    if path == "/api/backup/restore/upload":
        return FULL_BACKUP_UPLOAD_REQUEST_LIMIT
    if path == "/api/ext/submit/file":
        return EXT_FILE_REQUEST_LIMIT
    if path == "/api/ext/app-runs":
        return EXT_APP_RUN_LIMIT
    if path.startswith("/api/ext/submit/") or path.startswith("/api/ext/propose/"):
        return MCP_REQUEST_LIMIT
    if path in _IMPORT_PATHS or _REREAD_RE.match(path):
        return IMPORT_REQUEST_LIMIT
    if path == "/mcp" or path.startswith("/mcp/"):
        return MCP_REQUEST_LIMIT
    return JSON_REQUEST_LIMIT


def _headers_dict(scope: dict[str, Any]) -> dict[bytes, bytes]:
    out: dict[bytes, bytes] = {}
    for key, value in scope.get("headers", []):
        k = bytes(key).lower()
        if k not in out:
            out[k] = bytes(value)
    return out


def _cookie_header(scope: dict[str, Any]) -> str:
    parts = [
        bytes(value).decode("latin1")
        for key, value in scope.get("headers", [])
        if bytes(key).lower() == b"cookie"
    ]
    return "; ".join(parts)


def _session_cookie(scope: dict[str, Any], name: str) -> str | None:
    """Read cookies the way Starlette/FastAPI does: last duplicate wins and quotes are stripped."""
    raw = _cookie_header(scope)
    if not raw:
        return None
    # Starlette's own lenient parser, so an unrelated cookie with JSON in it (e.g. Google's
    # g_state on localhost) cannot hide the session cookie the way SimpleCookie.load() does.
    return cookie_parser(raw).get(name)


def _session_status(config: Config, scope: dict[str, Any]) -> tuple[int, str | None] | None:
    """(error_status, error_message) when the request has no valid full session, else None."""
    token = _session_cookie(scope, session_cookie_name(config))
    if not token:
        return 401, "Authentication required."
    try:
        conn = connect_ro(config.db_path)
    except Exception:  # noqa: BLE001 - a missing database cannot authenticate anyone
        return 401, "Authentication required."
    try:
        row = conn.execute(
            "SELECT scope, expires_at FROM sessions WHERE token_hash = ?",
            (hash_session_id(token),),
        ).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    finally:
        conn.close()
    if row is None or str(row["expires_at"]) <= datetime.now(UTC).isoformat():
        return 401, "Authentication required."
    if str(row["scope"]) != "full":
        return 403, "Recovery session may only register a new passkey."
    return None


def _needs_session(method: str, path: str) -> bool:
    """Whether this method/path needs a full session before its body is read."""
    if path == "/api/health" or path.startswith("/api/auth/"):
        return False
    if path == "/mcp" or path.startswith("/mcp/"):
        return False  # Bearer-authenticated; checked separately before reading
    if path == "/api/ext" or path.startswith("/api/ext/"):
        return False  # Bearer-authenticated; checked separately before reading (zero cookie mixing)
    if path == "/api" or path.startswith("/api/"):
        return True
    # The sign-in shell, hashed assets and page routes are public only to GET/HEAD.
    return method.upper() not in ("GET", "HEAD")


async def _send_json(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status: int,
    detail: str,
    *,
    close: bool = False,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    if close:
        headers.append((b"connection", b"close"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _required_ext_permissions(method: str, path: str) -> tuple[str, ...] | None:
    """Return any-of required permissions for `/api/ext/*` (None = any active unpaused token)."""
    if path == "/api/ext/app-runs":
        return None
    if path == "/api/ext/statement-schema":
        return ("read", "submit")
    if path.startswith("/api/ext/submit/"):
        return ("submit",)
    if path.startswith("/api/ext/propose/"):
        return ("propose",)
    if method in ("GET", "HEAD", "OPTIONS"):
        return ("read",)
    return ("submit", "propose")


def _authenticate_ext_request(
    config: Config, scope: dict[str, Any], method: str, path: str
) -> tuple[int, str, list[tuple[bytes, bytes]]] | Any:
    """Authenticate and authorize `/api/ext/*` BEFORE body or multipart parsing.

    Returns either a `(status, detail, extra_headers)` error tuple or a `TokenScope`.
    """
    from chavanni.core.db.connect import connect_rw
    from chavanni.core.settings import check_mcp_token_ro, get_app_settings, touch_mcp_token
    from chavanni.mcp.server import TokenScope, extract_bearer_token

    token, auth_state = extract_bearer_token(scope)
    if auth_state == "duplicate":
        return (
            401,
            "Duplicate Authorization headers are not permitted.",
            [(b"www-authenticate", b"Bearer")],
        )
    try:
        conn_ro = connect_ro(config.db_path)
    except Exception:  # noqa: BLE001
        return (
            401,
            "Valid Bearer token required (Authorization: Bearer chv_...).",
            [(b"www-authenticate", b"Bearer")],
        )
    try:
        if get_app_settings(conn_ro).get("mcp_http_enabled", "true") != "true":
            return (
                503,
                "Connected apps & MCP HTTP access is disabled in Chavanni Settings.",
                [],
            )
        check = check_mcp_token_ro(conn_ro, token) if token else None
    finally:
        conn_ro.close()

    if check is None:
        return (
            401,
            "Valid Bearer token required (Authorization: Bearer chv_...). "
            "The token may be unknown, revoked or expired.",
            [(b"www-authenticate", b"Bearer")],
        )
    if check.paused:
        return (
            403,
            "This Bearer token is paused. Resume it in Chavanni Settings -> Connected apps & AI.",
            [],
        )
    required = _required_ext_permissions(method, path)
    perms = frozenset(check.permissions)
    if required is not None and not any(p in perms for p in required):
        needed = " or ".join(required)
        return (
            403,
            f"This token does not have the '{needed}' permission.",
            [],
        )
    if check.needs_touch:
        conn_rw = connect_rw(config.db_path)
        try:
            touch_mcp_token(conn_rw, check.token_id)
        finally:
            conn_rw.close()

    return TokenScope(
        allowed_pan_ids=check.allowed_pan_ids,
        token_id=check.token_id,
        label=check.label,
        permissions=perms,
        auto_apply_cas=check.auto_apply_cas,
    )


def _mcp_token_valid(config: Config, scope: dict[str, Any]) -> bool:
    from chavanni.mcp.server import extract_bearer_token

    token, auth_state = extract_bearer_token(scope)
    if auth_state != "ok" or not token:
        return False
    try:
        from chavanni.core.settings import check_mcp_token_ro, get_app_settings

        conn = connect_ro(config.db_path)
        try:
            if get_app_settings(conn).get("mcp_http_enabled", "true") != "true":
                return False
            check = check_mcp_token_ro(conn, token)
            return check is not None and not check.paused
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return False


class RequestLimitsMiddleware:
    """Authenticate first, then enforce the route's body limit before reading the body."""

    def __init__(
        self,
        app: Any,
        config: Config | None = None,
        *,
        config_getter: Callable[[], Config] | None = None,
        require_session: bool = True,
    ) -> None:
        self.app = app
        if config_getter is not None:
            self._config_getter = config_getter
        elif config is not None:
            self._config_getter = lambda: config
        else:
            raise ValueError("Either config or config_getter must be provided.")
        self.require_session = require_session

    @property
    def config(self) -> Config:
        return self._config_getter()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or "/"
        method = str(scope.get("method", "GET")).upper()
        headers = _headers_dict(scope)
        cfg = self._config_getter()

        if self.require_session and _needs_session(method, path):
            refused = _session_status(cfg, scope)
            if refused is not None:
                status, detail = refused
                await _send_json(send, status, detail or "Authentication required.", close=True)
                return

        is_mcp = path == "/mcp" or path.startswith("/mcp/")
        if is_mcp:
            # The inner Bearer middleware checks the token before reading the body; only read the
            # body here once the token is known to be valid, so an unauthenticated MCP request is
            # still refused without touching its body.
            if not _mcp_token_valid(cfg, scope):
                await self.app(scope, receive, send)
                return

        is_ext = path == "/api/ext" or path.startswith("/api/ext/")
        if is_ext:
            source_hdr = b"sample" if cfg.sample_mode else b"real"
            orig_send = send

            async def send_with_ext_source(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.start":
                    hdrs = list(message.get("headers", []))
                    if not any(k.lower() == b"x-chavanni-data-source" for k, _ in hdrs):
                        hdrs.append((b"x-chavanni-data-source", source_hdr))
                    message = {**message, "headers": hdrs}
                await orig_send(message)

            send = send_with_ext_source
            auth_res = _authenticate_ext_request(cfg, scope, method, path)
            if isinstance(auth_res, tuple):
                status, detail, extra_headers = auth_res
                await _send_json(
                    send,
                    status,
                    detail,
                    close=True,
                    extra_headers=extra_headers,
                )
                return
            scope.setdefault("state", {})["ext_token_scope"] = auth_res

        limit = request_limit(method, path)
        raw_cl = headers.get(b"content-length")
        if raw_cl is not None:
            try:
                declared = int(raw_cl.decode("ascii").strip())
            except (ValueError, UnicodeDecodeError):
                await _send_json(send, 400, "Invalid Content-Length header.", close=True)
                return
            if declared < 0:
                await _send_json(send, 400, "Invalid Content-Length header.", close=True)
                return
            if declared > limit:
                await _send_json(send, 413, "Request body is too large.", close=True)
                return

        if path in _STREAMING_UPLOAD_PATHS and method == "POST":
            # Stream large backup uploads without buffering 512 MiB in memory.
            received = 0
            exceeded = False
            response_started = False

            async def counting_receive() -> dict[str, Any]:
                nonlocal received, exceeded
                message = await receive()
                if message.get("type") == "http.request":
                    body = message.get("body", b"") or b""
                    received += len(body)
                    if received > limit:
                        exceeded = True
                        raise BodyTooLargeError("Request body is too large.")
                return message

            async def tracking_send(message: dict[str, Any]) -> None:
                nonlocal response_started
                if exceeded:
                    # FastAPI's multipart dependency catches generic Exception from request.form()
                    # and attempts to send a 400; suppress it so we emit a clean 413 instead.
                    return
                if message.get("type") == "http.response.start":
                    response_started = True
                await send(message)

            try:
                await self.app(scope, counting_receive, tracking_send)
            except BodyTooLargeError:
                exceeded = True
            if exceeded and not response_started:
                await _send_json(send, 413, "Request body is too large.", close=True)
            return

        # Read the body while counting the bytes that actually arrive, up to the route's limit.
        # A body with no Content-Length (chunked) is counted the same way; a body larger than the
        # limit is refused before the app ever sees its first byte.
        chunks: list[bytes] = []
        received = 0
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                break
            if message.get("type") != "http.request":
                continue
            body = message.get("body", b"") or b""
            received += len(body)
            if received > limit:
                await _send_json(send, 413, "Request body is too large.", close=True)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break

        index = 0

        async def replay_receive() -> dict[str, Any]:
            nonlocal index
            if index < len(chunks):
                body = chunks[index]
                index += 1
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": index < len(chunks) or (not chunks),
                }
            if index == 0 and not chunks:
                index = 1
                return {"type": "http.request", "body": b"", "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)
