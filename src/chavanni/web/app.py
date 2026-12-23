"""FastAPI application factory for the Chavanni Ledger Workbench."""

from __future__ import annotations

import contextlib
import logging
import math
import os
import secrets
import socket
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    FastAPI,
    Request,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from chavanni import __version__
from chavanni.core.config import Config, ConfigHolder
from chavanni.core.data_mode import DataModeController
from chavanni.core.db.restore import DatabaseAccessLock
from chavanni.core.diagnostics import ensure_ring_handler_attached
from chavanni.core.ledger.cache import LedgerCache
from chavanni.core.scheduler import ManagedScheduler
from chavanni.mcp.server import create_http_mcp_asgi, create_mcp_server
from chavanni.web.auth import sweep_handoff_files
from chavanni.web.rate_limit import AuthRateLimits
from chavanni.web.request_limits import BodyTooLargeError, RequestLimitsMiddleware
from chavanni.web.restore_coordinator import (
    PostRestoreReloadError,
    RestoreCoordinator,
    RestoreGateMiddleware,
    sweep_orphaned_upload_dirs,
)
from chavanni.web.routes import (
    alerts,
    analytics,
    auth,
    exports,
    ext,
    extensions,
    health,
    imports,
    jobs,
    nps,
    portfolio,
    reconcile,
    review,
    sample,
    settings,
    spa,
    tax,
)
from chavanni.web.runtime_state import WEB_LOCK_FILENAME as WEB_LOCK_FILENAME
from chavanni.web.runtime_state import (
    RuntimeHeartbeat,
    RuntimeRecord,
    WebProcessLock,
    read_runtime_record,
    remove_runtime_record,
    write_runtime_record_if_owner,
)
from chavanni.web.security_headers import (
    RejectPanQueryMiddleware,
    SecurityHeadersMiddleware,
    add_security_headers,
    internal_error_response,
)

log = logging.getLogger(__name__)


class AllowedHostMiddleware:
    """Refuse any HTTP request whose Host header does not exactly match `allowed_host`."""

    def __init__(self, app: ASGIApp, allowed_host: str) -> None:
        self.app = app
        normalized = allowed_host.strip().lower()
        self._allowed: frozenset[str] = (
            frozenset({normalized, normalized[:-3]})
            if normalized.endswith(":80")
            else frozenset({normalized})
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            hosts = [
                v.decode("latin-1").strip().lower()
                for k, v in scope.get("headers", [])
                if k.lower() == b"host"
            ]
            if len(hosts) != 1 or hosts[0] not in self._allowed:
                path = scope.get("path", "")
                response = PlainTextResponse(
                    "Host not allowed.",
                    status_code=403,
                    headers={
                        "Cache-Control": "no-store",
                        "Connection": "close",
                    },
                )
                response.raw_headers = add_security_headers(list(response.raw_headers), path)
                if scope.get("method") == "HEAD":
                    async def send_headers_only(message: dict[str, Any]) -> None:
                        if message["type"] == "http.response.body":
                            message = {**message, "body": b""}
                        await send(message)

                    await response(scope, receive, send_headers_only)
                else:
                    await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


@contextlib.contextmanager
def _single_web_process_lock(cfg: Config):
    """Refuse a second web server on the same data folder (the rate limits are in memory)."""
    lock = WebProcessLock.acquire(cfg)
    if lock is None:
        raise RuntimeError(
            "Another Chavanni web server is already using this data folder. Run only one web "
            "server process per data folder: the recovery-key and bootstrap-token rate limits "
            "are kept in memory, so separate workers would not share them."
        )
    try:
        yield lock
    finally:
        lock.release()


def _tighten_data_permissions(cfg: Config) -> None:
    try:
        cfg.ensure_dirs()  # logs one warning per path it could not change
    except OSError as exc:
        log.warning(
            "Could not make Chavanni's data folder (%s) or config folder (%s) private (%s). Other "
            "users on this machine may be able to read them; fix the folder permissions (chmod 700).",
            cfg.data_dir,
            cfg.config_dir,
            exc.strerror or exc,
        )


_MAX_ERROR_VALUE_DEPTH = 12


def _json_safe_error_value(value: object, *, depth: int = 0) -> object:
    """Make FastAPI validation details JSON-safe even for non-finite or deeply nested JSON input."""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, dict):
        if depth >= _MAX_ERROR_VALUE_DEPTH:
            return "[nested value truncated]"
        return {str(k): _json_safe_error_value(v, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if depth >= _MAX_ERROR_VALUE_DEPTH:
            return "[nested value truncated]"
        return [_json_safe_error_value(v, depth=depth + 1) for v in value]
    if isinstance(value, str):
        from chavanni.core.log_redaction import redact_text

        return redact_text(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        from chavanni.core.log_redaction import redact_text

        text = str(value)
        return redact_text(text) if len(text) == 12 and text.isdigit() else value
    if value is None:
        return value
    from chavanni.core.log_redaction import redact_text

    return redact_text(str(value))


def create_app(
    config: Config | None = None,
    *,
    tighten_permissions: bool = True,
    startup_sync: bool = False,
    launch_mode: Literal["web", "start"] = "web",
    run_scheduler: bool = False,
    expected_host: str | None = None,
    held_web_lock: WebProcessLock | None = None,
    held_db_lock: DatabaseAccessLock | None = None,
    instance_id: str | None = None,
    runtime_port: int | None = None,
    heartbeat: RuntimeHeartbeat | None = None,
    log_file: Path | None = None,
    job_shutdown_timeout: float = 15.0,
    scheduler_poll_seconds: float = 20.0,
) -> FastAPI:
    """Build the web app.

    Unless `tighten_permissions` is False (used to export the OpenAPI schema, which must not touch
    anyone's data folders), the data and config folders are created private and any group/other
    access on Chavanni's own files is removed, so this holds also when the app is served by
    something other than `chavanni web`. A failure only logs a warning (issue #73).
    """
    if startup_sync and run_scheduler:
        raise ValueError("startup_sync and run_scheduler cannot both be True.")
    ensure_ring_handler_attached()
    if config is None:
        cfg = Config.load_paths() if tighten_permissions else Config.load()
    else:
        cfg = config
    if tighten_permissions:
        from chavanni.core.db.atomic_restore import recover_restore_journal

        recovered = recover_restore_journal(cfg)
        if recovered or config is None:
            cfg = Config.load(data_dir=cfg.data_dir, config_dir=cfg.config_dir)
            if launch_mode == "start" and runtime_port is not None:
                from chavanni.cli.start import start_mode_config

                cfg = start_mode_config(cfg, runtime_port)
        _tighten_data_permissions(cfg)
        sweep_orphaned_upload_dirs(cfg.data_dir)
    config_holder = ConfigHolder(cfg)
    ledger_cache = LedgerCache(cfg.db_path)
    # The real cache also serves MCP (which always reads the real installation). The controller
    # owns a separate cache for sample data.
    data_mode = DataModeController(
        cfg, ledger_cache, prepare_sample=tighten_permissions
    )
    mcp_server = create_mcp_server(
        cfg,
        ledger_cache=ledger_cache,
        config_getter=lambda: config_holder.current,
    )
    mcp_asgi = create_http_mcp_asgi(
        cfg,
        mcp_server,
        config_getter=lambda: config_holder.current,
    )
    managed_scheduler: ManagedScheduler | None = None
    if run_scheduler:
        managed_scheduler = ManagedScheduler(
            lambda: config_holder.current,
            poll_seconds=scheduler_poll_seconds,
            shutdown_timeout=job_shutdown_timeout,
            emit_stdout=False,
        )

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        lock = held_web_lock
        if lock is None:
            lock = WebProcessLock.acquire(config_holder.current)
            if lock is None:
                raise RuntimeError(
                    "Another Chavanni web server is already using this data folder. Run only one web "
                    "server process per data folder: the recovery-key and bootstrap-token rate limits "
                    "are kept in memory, so separate workers would not share them."
                )

        effective_instance_id = _app.state.instance_id
        active_heartbeat: RuntimeHeartbeat | None = heartbeat

        try:
            cur_cfg = config_holder.current
            runtime_record: RuntimeRecord | None = None
            if runtime_port is not None:
                if not effective_instance_id:
                    effective_instance_id = secrets.token_urlsafe(16)
                    _app.state.instance_id = effective_instance_id
                now_iso = datetime.now(UTC).isoformat()
                runtime_host = (
                    expected_host.split(":", 1)[0] if expected_host else cur_cfg.hostname
                )
                existing = read_runtime_record(cur_cfg)
                started_at = (
                    existing.started_at
                    if existing is not None and existing.instance_id == effective_instance_id
                    else now_iso
                )
                runtime_record = RuntimeRecord(
                    mode=launch_mode,
                    status="ready",
                    pid=os.getpid(),
                    host=runtime_host,
                    port=runtime_port,
                    hostname=socket.gethostname(),
                    started_at=started_at,
                    updated_at=now_iso,
                    instance_id=effective_instance_id,
                )
                write_runtime_record_if_owner(cur_cfg, runtime_record)
            elif held_web_lock is not None and effective_instance_id:
                existing = read_runtime_record(cur_cfg)
                if existing is not None and existing.instance_id == effective_instance_id:
                    now_iso = datetime.now(UTC).isoformat()
                    runtime_record = RuntimeRecord(
                        mode=existing.mode,
                        status="ready",
                        pid=existing.pid,
                        host=existing.host,
                        port=existing.port,
                        hostname=existing.hostname,
                        started_at=existing.started_at,
                        updated_at=now_iso,
                        instance_id=existing.instance_id,
                    )
                    write_runtime_record_if_owner(cur_cfg, runtime_record)

            if runtime_record is not None:
                if active_heartbeat is not None:
                    active_heartbeat.update_record(runtime_record)
                    active_heartbeat.start()
                else:
                    on_tick = (
                        (
                            lambda: sweep_handoff_files(
                                config_holder.current.locks_dir, max_age_seconds=90.0
                            )
                        )
                        if launch_mode == "start"
                        else None
                    )
                    active_heartbeat = RuntimeHeartbeat(
                        cur_cfg, runtime_record, on_tick=on_tick
                    )
                    active_heartbeat.start()

            if managed_scheduler is not None:
                managed_scheduler.start()
            elif startup_sync:
                from chavanni.core.scheduler import start_startup_sync

                def _startup_sync() -> None:
                    try:
                        start_startup_sync(config_holder.current)
                    except Exception as exc:  # background catch-up must not crash the app
                        log.warning("Startup sync failed: %s", exc)

                threading.Thread(
                    target=_startup_sync, name="startup-sync", daemon=True
                ).start()

            async with mcp_server.session_manager.run():
                yield
        finally:
            if managed_scheduler is not None:
                managed_scheduler.stop()
            end_cfg = config_holder.current
            sweep_handoff_files(end_cfg.locks_dir, remove_all=True)
            data_mode.close()
            _app.state.ledger_cache.close()
            if active_heartbeat is not None:
                active_heartbeat.stop()
            if effective_instance_id:
                remove_runtime_record(end_cfg, effective_instance_id)
            lock.release()

    # No interactive API docs and no public schema: Swagger UI and ReDoc load scripts from a CDN,
    # which the Content-Security-Policy (and a private household app) rightly refuses. The OpenAPI
    # schema for the frontend types comes from `chavanni export-openapi`, not from the server.
    app = FastAPI(
        title="Chavanni API",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.add_exception_handler(Exception, internal_error_response)

    @app.exception_handler(BodyTooLargeError)
    async def _body_too_large_error(
        request: Request, _exc: BodyTooLargeError
    ) -> JSONResponse:
        resp = JSONResponse(
            status_code=413,
            content={"detail": "Request body is too large."},
            headers={"Connection": "close"},
        )
        resp.raw_headers = add_security_headers(list(resp.raw_headers), request.url.path)
        return resp

    @app.exception_handler(PostRestoreReloadError)
    async def _post_restore_reload_error(
        request: Request, exc: PostRestoreReloadError
    ) -> JSONResponse:
        resp = JSONResponse(
            status_code=500,
            content={"detail": str(exc)},
        )
        resp.raw_headers = add_security_headers(list(resp.raw_headers), request.url.path)
        return resp

    @app.exception_handler(RequestValidationError)
    async def _request_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = _json_safe_error_value(exc.errors())
        if request.url.path.startswith("/api/alerts/webhook") and isinstance(errors, list):
            sanitized = []
            for err in errors:
                if isinstance(err, dict):
                    sanitized.append(
                        {
                            k: v
                            for k, v in err.items()
                            if k not in ("input", "ctx")
                        }
                    )
                else:
                    sanitized.append(err)
            errors = sanitized
        return JSONResponse(
            status_code=422,
            content={"detail": errors},
        )

    restore_coordinator = RestoreCoordinator(
        app=app,
        config_holder=config_holder,
        data_mode=data_mode,
        db_lock=held_db_lock,
        managed_scheduler=managed_scheduler,
        launch_mode=launch_mode,
        runtime_port=runtime_port,
    )

    app.state.config = cfg
    app.state.real_config = cfg
    app.state.config_holder = config_holder
    app.state.data_mode = data_mode
    app.state.auth_limits = AuthRateLimits()
    app.state.ledger_cache = ledger_cache
    app.state.launch_mode = launch_mode
    app.state.instance_id = instance_id
    app.state.expected_host = expected_host
    app.state.db_lock = held_db_lock
    app.state.log_file = log_file
    app.state.restore_coordinator = restore_coordinator

    @app.middleware("http")
    async def _mcp_exact_path(request: Request, call_next):
        if request.scope.get("path") == "/mcp":
            request.scope["path"] = "/mcp/"
        return await call_next(request)

    # Middleware stack (innermost added first, outermost added last):
    # AllowedHostMiddleware -> SecurityHeadersMiddleware -> RestoreGateMiddleware
    #   -> RejectPanQueryMiddleware -> RequestLimitsMiddleware -> FastAPI
    app.add_middleware(
        RequestLimitsMiddleware,
        config_getter=lambda: config_holder.current,
    )
    app.add_middleware(RejectPanQueryMiddleware)
    app.add_middleware(RestoreGateMiddleware, coordinator=restore_coordinator)
    # Added after other app middlewares so every response gets the headers, including static files,
    # the mounted /mcp app, restore gate 503s and refusals from the request-limits middleware.
    app.add_middleware(
        SecurityHeadersMiddleware,
        config_getter=lambda: config_holder.current,
    )
    if expected_host:
        # Added LAST so it is outermost, before even SecurityHeadersMiddleware (its own 403
        # responses still attach security headers via add_security_headers).
        app.add_middleware(AllowedHostMiddleware, allowed_host=expected_host)

    # --- Routers ---
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(sample.router)
    app.include_router(portfolio.router)
    app.include_router(nps.router)
    app.include_router(tax.instrument_router)
    app.include_router(reconcile.router)
    app.include_router(tax.router)
    app.include_router(analytics.router)
    app.include_router(imports.router)
    app.include_router(review.router)
    app.include_router(alerts.router)
    app.include_router(portfolio.actions_router)
    app.include_router(jobs.router)
    app.include_router(portfolio.notes_router)
    app.include_router(tax.income_router)
    app.include_router(portfolio.search_router)
    app.include_router(settings.router)
    app.include_router(exports.router)
    app.include_router(ext.router)
    app.include_router(extensions.router)

    # --- Network Streamable HTTP MCP (/mcp, Bearer-token protected) ---
    app.mount("/mcp", mcp_asgi)

    # --- Static SPA & fallback ---
    spa.mount_spa(app)

    return app
