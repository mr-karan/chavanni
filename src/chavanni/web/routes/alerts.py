"""Inbox alerts, alert rules, and phone webhook API routes (issue #214)."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque

from fastapi import APIRouter, HTTPException, Query, Request

from chavanni.core.alert_rules import (
    evaluate_alert_rules,
    list_alert_rules,
    update_alert_rule,
)
from chavanni.core.alerts import (
    AlertValidationError,
    alerts_status,
    deliver_due_alerts,
    dismiss_alert,
    get_webhook_config_dto,
    list_alerts,
    reopen_alert,
    resume_webhook,
    retry_alert_delivery,
    save_webhook_config,
    send_test_webhook,
    snooze_alert,
)
from chavanni.core.data_mode import read_active_mode
from chavanni.core.egress import SafeEgressPolicyError
from chavanni.core.secrets import SecretKeyError
from chavanni.web.auth import require_full_session
from chavanni.web.routes.common import DbDep, get_config
from chavanni.web.schemas import (
    AlertDto,
    AlertRuleDto,
    AlertRuleUpdateRequest,
    AlertRunResponse,
    AlertsListResponse,
    AlertSnoozeRequest,
    WebhookConfigDto,
    WebhookConfigUpdateRequest,
    WebhookTestResponse,
)

log = logging.getLogger(__name__)
router = APIRouter()

_TEST_RATE_LOCK = threading.Lock()
_TEST_RATE_BUCKETS: dict[str, deque[float]] = {}
_TEST_RATE_LIMIT = 10
_TEST_RATE_WINDOW_S = 60.0


def _check_test_rate_limit(session_id: str) -> None:
    now = time.monotonic()
    with _TEST_RATE_LOCK:
        # Prune expired buckets across sessions so disconnected sessions do not accumulate.
        stale_keys: list[str] = []
        for sid, q in _TEST_RATE_BUCKETS.items():
            while q and now - q[0] > _TEST_RATE_WINDOW_S:
                q.popleft()
            if not q and sid != session_id:
                stale_keys.append(sid)
        for sid in stale_keys:
            _TEST_RATE_BUCKETS.pop(sid, None)

        bucket = _TEST_RATE_BUCKETS.setdefault(session_id, deque())
        if len(bucket) >= _TEST_RATE_LIMIT:
            raise HTTPException(
                status_code=429,
                detail="Too many webhook test requests. Wait a minute and try again.",
            )
        bucket.append(now)


def _spawn_delivery_worker(request: Request, cfg) -> None:
    """Kick off background webhook delivery tracked by RestoreCoordinator (never in sample mode)."""
    if cfg.sample_mode or read_active_mode(cfg) == "sample":
        return
    coordinator = getattr(request.app.state, "restore_coordinator", None)

    def _run() -> None:
        try:
            if coordinator is not None:
                try:
                    with coordinator.track_job():
                        deliver_due_alerts(cfg)
                except HTTPException:
                    # Restore in progress: skip background delivery cleanly.
                    return
            else:
                deliver_due_alerts(cfg)
        except Exception:
            log.warning("Background alert delivery worker failed.")

    t = threading.Thread(target=_run, name="api-deliver-alerts", daemon=True)
    t.start()


@router.get("/api/alerts", response_model=AlertsListResponse, tags=["alerts"])
def get_alerts(
    request: Request,
    conn: DbDep,
    state: str = Query(default="active"),
) -> AlertsListResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        data = list_alerts(conn, state=state)
    except AlertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AlertsListResponse(**data)


@router.post("/api/alerts/run", response_model=AlertRunResponse, tags=["alerts"])
def run_alerts_now(request: Request, conn: DbDep) -> AlertRunResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    summary = evaluate_alert_rules(conn, cfg)
    if summary.get("enqueued_deliveries", 0) > 0:
        _spawn_delivery_worker(request, cfg)
    active_count, version = alerts_status(conn)
    return AlertRunResponse(
        **summary,
        active_alert_count=active_count,
        alerts_version=version,
    )


@router.post("/api/alerts/{alert_id}/dismiss", response_model=AlertDto, tags=["alerts"])
def post_dismiss_alert(alert_id: int, request: Request, conn: DbDep) -> AlertDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    out = dismiss_alert(conn, alert_id)
    if out is None:
        raise HTTPException(status_code=404, detail="Alert not found.")
    return AlertDto(**out)


@router.post("/api/alerts/{alert_id}/snooze", response_model=AlertDto, tags=["alerts"])
def post_snooze_alert(
    alert_id: int,
    body: AlertSnoozeRequest,
    request: Request,
    conn: DbDep,
) -> AlertDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        out = snooze_alert(conn, alert_id, days=body.days, until=body.until)
    except AlertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if out is None:
        raise HTTPException(status_code=404, detail="Alert not found.")
    return AlertDto(**out)


@router.post("/api/alerts/{alert_id}/reopen", response_model=AlertDto, tags=["alerts"])
def post_reopen_alert(alert_id: int, request: Request, conn: DbDep) -> AlertDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    out = reopen_alert(conn, alert_id)
    if out is None:
        raise HTTPException(status_code=404, detail="Alert not found.")
    return AlertDto(**out)


@router.post("/api/alerts/{alert_id}/retry-delivery", response_model=AlertDto, tags=["alerts"])
def post_retry_delivery(alert_id: int, request: Request, conn: DbDep) -> AlertDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        out = retry_alert_delivery(conn, cfg, alert_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Alert not found.") from exc
    except AlertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _spawn_delivery_worker(request, cfg)
    return AlertDto(**out)


@router.get("/api/alerts/rules", response_model=list[AlertRuleDto], tags=["alerts"])
def get_alert_rules(request: Request, conn: DbDep) -> list[AlertRuleDto]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    return [AlertRuleDto(**r) for r in list_alert_rules(conn)]


@router.put("/api/alerts/rules/{rule_id}", response_model=AlertRuleDto, tags=["alerts"])
def put_alert_rule(
    rule_id: str,
    body: AlertRuleUpdateRequest,
    request: Request,
    conn: DbDep,
) -> AlertRuleDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        updated = update_alert_rule(
            conn,
            rule_id,
            enabled=body.enabled,
            severity=body.severity,
            config=body.config,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Alert rule not found.") from exc
    except AlertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AlertRuleDto(**updated)


@router.get("/api/alerts/webhook", response_model=WebhookConfigDto, tags=["alerts"])
def get_webhook_config(request: Request, conn: DbDep) -> WebhookConfigDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    return WebhookConfigDto(**get_webhook_config_dto(conn))


@router.put("/api/alerts/webhook", response_model=WebhookConfigDto, tags=["alerts"])
def put_webhook_config(
    body: WebhookConfigUpdateRequest,
    request: Request,
    conn: DbDep,
) -> WebhookConfigDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        updated = save_webhook_config(conn, cfg, body.model_dump())
    except AlertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SafeEgressPolicyError as exc:
        raise HTTPException(status_code=400, detail=exc.safe_message) from exc
    except SecretKeyError as exc:
        raise HTTPException(
            status_code=500,
            detail="Master key is unavailable; webhook credentials could not be saved.",
        ) from exc
    return WebhookConfigDto(**updated)


@router.post("/api/alerts/webhook/resume", response_model=WebhookConfigDto, tags=["alerts"])
def post_resume_webhook(request: Request, conn: DbDep) -> WebhookConfigDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        updated = resume_webhook(conn, cfg)
    except AlertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return WebhookConfigDto(**updated)


@router.post("/api/alerts/webhook/test", response_model=WebhookTestResponse, tags=["alerts"])
def post_test_webhook(request: Request, conn: DbDep) -> WebhookTestResponse:
    cfg = get_config(request)
    sess = require_full_session(request, conn, cfg)
    _check_test_rate_limit(sess.session_id)
    try:
        res = send_test_webhook(conn, cfg)
    except AlertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return WebhookTestResponse(**res)
