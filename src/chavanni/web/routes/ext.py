"""Bearer-authenticated REST API (`/api/ext/*`) for connected apps (issue #215).

All read endpoints share the exact same `connect_ro`-only read service as MCP (`ExtReadService`),
resolving `pan_id` strictly by opaque ID (never labels or masked PANs). Authentication, `paused`
state, `mcp_http_enabled`, and route permissions are enforced in `RequestLimitsMiddleware` before
request bodies or multipart uploads are parsed; write endpoints also recheck the token inside
`write_tx` and explicitly refuse Sample Data mode.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.datastructures import UploadFile

from chavanni.core.db.connect import connect_rw
from chavanni.core.ingest.statement_schema import statement_v1_json_schema
from chavanni.core.log_redaction import redact_text_keep_example
from chavanni.core.review_queue import (
    MAX_REVIEW_FILE_BYTES,
    ReviewConflictError,
    ReviewPayloadTooLargeError,
    ReviewQueueError,
    enqueue_change_set,
    enqueue_statement,
    enqueue_transaction_change_set,
    submit_external_file,
)
from chavanni.core.settings import record_app_run
from chavanni.mcp.server import BucketFilter, ExtReadService, TokenScope, create_ext_read_service
from chavanni.web.routes.common import get_real_config
from chavanni.web.schemas import (
    ConnectedAppRunDto,
    ExtAppRunRequest,
    ExtAppRunResponse,
    ExtProposeCorporateActionRequest,
    ExtProposeTransactionChangesRequest,
    ExtSubmissionReceiptDto,
    ExtSubmitStatementRequest,
)

router = APIRouter(prefix="/api/ext", tags=["ext"])

_MAX_MULTIPART_FIELDS = 12
_MAX_MULTIPART_FILES = 1


def _get_ext_scope(request: Request) -> TokenScope:
    scope = getattr(request.state, "ext_token_scope", None)
    if not isinstance(scope, TokenScope):
        raise HTTPException(
            status_code=401,
            detail="Valid Bearer token required (Authorization: Bearer chv_...).",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return scope


ExtScopeDep = Annotated[TokenScope, Depends(_get_ext_scope)]


def _require_perm(scope: TokenScope, *required: str) -> None:
    if not any(p in scope.permissions for p in required):
        needed = " or ".join(required)
        raise HTTPException(
            status_code=403,
            detail=f"This token does not have the '{needed}' permission.",
        )


def _require_real_write_context(request: Request) -> None:
    cfg = get_real_config(request)
    if cfg.sample_mode:
        raise HTTPException(
            status_code=400,
            detail="Connected app writes are not available in Sample Data mode.",
        )
    data_mode = getattr(request.app.state, "data_mode", None)
    if data_mode is not None:
        raw_mode = getattr(data_mode, "current_mode", "real")
        active_mode = raw_mode() if callable(raw_mode) else raw_mode
        if active_mode == "sample":
            raise HTTPException(
                status_code=400,
                detail="Connected app writes are not available while Sample Data mode is active.",
            )


def _reads(request: Request, scope: TokenScope) -> ExtReadService:
    _require_perm(scope, "read")
    return create_ext_read_service(
        lambda: get_real_config(request),
        lambda: scope,
        pan_id_only=True,
    )


def _call_read(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=redact_text_keep_example(str(exc))) from exc
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=redact_text_keep_example(str(exc))) from exc


def _call_write(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=redact_text_keep_example(str(exc))) from exc
    except ReviewPayloadTooLargeError as exc:
        raise HTTPException(status_code=413, detail=redact_text_keep_example(str(exc))) from exc
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=redact_text_keep_example(str(exc))) from exc
    except (ReviewQueueError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=redact_text_keep_example(str(exc))) from exc


def _producer_for(scope: TokenScope) -> str:
    if scope.token_id is None:
        raise HTTPException(status_code=401, detail="Valid Bearer token required.")
    return f"mcp_token:{scope.token_id}"


# --- 14 Read Endpoints (1:1 parity with MCP read tools) -----------------------------------------


@router.get("/pans")
def ext_list_pans(request: Request, scope: ExtScopeDep) -> list[dict[str, Any]]:
    return _call_read(_reads(request, scope).list_pans)


@router.get("/overview")
def ext_get_overview(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    bucket: BucketFilter = "all",
    as_of: str | None = Query(default=None),
) -> dict[str, Any]:
    return _call_read(_reads(request, scope).get_overview, pan=pan_id, bucket=bucket, as_of=as_of)


@router.get("/data-health")
def ext_get_data_health(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    bucket: BucketFilter = "all",
    as_of: str | None = Query(default=None),
) -> dict[str, Any]:
    return _call_read(_reads(request, scope).get_data_health, pan=pan_id, bucket=bucket, as_of=as_of)


@router.get("/holdings")
def ext_get_holdings(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    bucket: BucketFilter = "all",
    as_of: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call_read(_reads(request, scope).get_holdings, pan=pan_id, bucket=bucket, as_of=as_of)


@router.get("/unmatched-sales")
def ext_get_unmatched_sales(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    bucket: BucketFilter = "all",
    as_of: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call_read(
        _reads(request, scope).get_unmatched_sales,
        pan=pan_id,
        bucket=bucket,
        as_of=as_of,
    )


@router.get("/lots")
def ext_get_lots(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    instrument_id: int | None = Query(default=None),
    bucket: BucketFilter = "all",
    as_of: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _call_read(
        _reads(request, scope).get_lots,
        pan=pan_id,
        instrument_id=instrument_id,
        bucket=bucket,
        as_of=as_of,
    )


@router.get("/events")
def ext_list_events(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    instrument_id: int | None = Query(default=None),
    event_type: str | None = Query(default=None),
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    return _call_read(
        _reads(request, scope).list_events,
        pan=pan_id,
        instrument_id=instrument_id,
        event_type=event_type,
        from_date=from_date,
        to_date=to_date,
        limit=limit,
        offset=offset,
    )


@router.get("/reconcile")
def ext_get_reconcile(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    bucket: BucketFilter = "all",
) -> list[dict[str, Any]]:
    return _call_read(_reads(request, scope).get_reconcile_status, pan=pan_id, bucket=bucket)


@router.get("/jobs")
def ext_get_jobs(
    request: Request,
    scope: ExtScopeDep,
    limit: int = Query(default=10, ge=1, le=200),
) -> list[dict[str, Any]]:
    return _call_read(_reads(request, scope).get_job_status, limit=limit)


@router.get("/realized-gains")
def ext_get_realized_gains(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    fy: str | None = Query(default=None),
    include_rows: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    return _call_read(
        _reads(request, scope).get_realized_gains,
        pan=pan_id,
        fy=fy,
        include_rows=include_rows,
        limit=limit,
    )


@router.get("/tax-harvesting")
def ext_get_tax_harvesting(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    fy: str | None = Query(default=None),
    bucket: BucketFilter = "all",
    limit: int = Query(default=25, ge=1, le=200),
) -> dict[str, Any]:
    return _call_read(
        _reads(request, scope).get_tax_harvesting,
        pan=pan_id,
        fy=fy,
        bucket=bucket,
        limit=limit,
    )


@router.get("/look-through")
def ext_get_look_through(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    bucket: BucketFilter = "all",
    as_of: str | None = Query(default=None),
    top_n: int = Query(default=25, ge=1, le=100),
    min_overlap_pct: float = Query(default=25.0, ge=0.0, le=100.0),
) -> dict[str, Any]:
    return _call_read(
        _reads(request, scope).get_look_through,
        pan=pan_id,
        bucket=bucket,
        as_of=as_of,
        top_n=top_n,
        min_overlap_pct=min_overlap_pct,
    )


@router.get("/income")
def ext_get_income(
    request: Request,
    scope: ExtScopeDep,
    pan_id: str | None = Query(default=None),
    fy: str | None = Query(default=None),
) -> dict[str, Any]:
    return _call_read(_reads(request, scope).get_income_summary, pan=pan_id, fy=fy)


@router.get("/corporate-action-feed")
def ext_get_corporate_action_feed(
    request: Request,
    scope: ExtScopeDep,
    isin: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    exchange: Literal["NSE", "BSE"] | None = Query(default=None),
    category: str | None = Query(default=None),
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    held_only: bool = Query(default=True),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    return _call_read(
        _reads(request, scope).get_corporate_action_feed,
        isin=isin,
        symbol=symbol,
        exchange=exchange,
        category=category,
        from_date=from_date,
        to_date=to_date,
        held_only=held_only,
        limit=limit,
    )


# --- Schema, Submissions, Proposals, and App Run Summaries --------------------------------------


@router.get("/statement-schema")
def ext_get_statement_schema(scope: ExtScopeDep) -> dict[str, Any]:
    _require_perm(scope, "read", "submit")
    return statement_v1_json_schema()


@router.post("/submit/statement", response_model=ExtSubmissionReceiptDto)
def ext_submit_statement(
    body: ExtSubmitStatementRequest,
    request: Request,
    scope: ExtScopeDep,
) -> ExtSubmissionReceiptDto:
    _require_perm(scope, "submit")
    _require_real_write_context(request)
    cfg = get_real_config(request)
    conn = connect_rw(cfg.db_path)
    try:
        receipt = _call_write(
            enqueue_statement,
            conn,
            statement=body.statement,
            producer=_producer_for(scope),
            producer_label=scope.label,
            retry_key=body.retry_key,
            title=body.title,
            allowed_pan_ids=scope.allowed_pan_ids,
            transcribed_by_agent=True,
            token_id=scope.token_id,
        )
    finally:
        conn.close()
    return ExtSubmissionReceiptDto(
        submission_id=receipt.submission_id,
        state=receipt.state,
        deduplicated=receipt.deduplicated,
    )


def _parse_optional_bool_field(raw: str | None, field_name: str) -> bool | None:
    if raw is None or not raw.strip():
        return None
    val = raw.strip().lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    raise HTTPException(status_code=400, detail=f"{field_name} must be 'true' or 'false'.")


@router.post("/submit/file", response_model=ExtSubmissionReceiptDto)
async def ext_submit_file(
    request: Request,
    scope: ExtScopeDep,
) -> ExtSubmissionReceiptDto:
    _require_perm(scope, "submit")
    _require_real_write_context(request)
    try:
        form = await request.form(
            max_files=_MAX_MULTIPART_FILES,
            max_fields=_MAX_MULTIPART_FIELDS,
            max_part_size=MAX_REVIEW_FILE_BYTES + 1,
        )
    except Exception as exc:  # noqa: BLE001
        if "maximum size" in str(exc).lower() or "too large" in str(exc).lower():
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds the {MAX_REVIEW_FILE_BYTES // (1024 * 1024)} MiB limit.",
            ) from exc
        raise HTTPException(status_code=400, detail="Invalid multipart form upload.") from exc

    try:
        # Never allow caller-supplied PDF passwords on external submissions.
        if "password" in form:
            raise HTTPException(
                status_code=400,
                detail="Passwords cannot be sent to /api/ext/submit/file; save CAS passwords in Chavanni Settings.",
            )
        allowed_fields = {
            "file",
            "channel",
            "email_dkim_passed",
            "email_from_domain",
            "email_sender_domain",
            "retry_key",
            "title",
        }
        unknown_fields = sorted(set(form.keys()) - allowed_fields)
        if unknown_fields:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown form field(s): {', '.join(unknown_fields)}.",
            )
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(status_code=400, detail="A 'file' upload part is required.")

        raw_bytes = await upload.read(MAX_REVIEW_FILE_BYTES + 1)
        if len(raw_bytes) > MAX_REVIEW_FILE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds the {MAX_REVIEW_FILE_BYTES // (1024 * 1024)} MiB limit.",
            )
        filename = upload.filename or "statement.pdf"
        media_type = upload.content_type or "application/octet-stream"

        def _str_field(name: str) -> str | None:
            val = form.get(name)
            if val is None:
                return None
            if isinstance(val, UploadFile):
                raise HTTPException(status_code=400, detail=f"Field '{name}' must be text.")
            return str(val)

        channel = _str_field("channel")
        email_dkim_passed = _parse_optional_bool_field(
            _str_field("email_dkim_passed"), "email_dkim_passed"
        )
        email_from_domain = _str_field("email_from_domain")
        email_sender_domain = _str_field("email_sender_domain")
        retry_key = _str_field("retry_key")
        title = _str_field("title")
    finally:
        await form.close()

    cfg = get_real_config(request)
    conn = connect_rw(cfg.db_path)
    try:
        receipt = _call_write(
            submit_external_file,
            conn,
            cfg,
            raw_bytes=raw_bytes,
            filename=filename,
            media_type=media_type,
            producer=_producer_for(scope),
            producer_label=scope.label,
            token_id=scope.token_id,
            retry_key=retry_key,
            title=title,
            channel=channel,
            email_dkim_passed=email_dkim_passed,
            email_from_domain=email_from_domain,
            email_sender_domain=email_sender_domain,
        )
    finally:
        conn.close()
    return ExtSubmissionReceiptDto(
        submission_id=receipt.submission_id,
        state=receipt.state,
        deduplicated=receipt.deduplicated,
    )


@router.post("/propose/corporate-action", response_model=ExtSubmissionReceiptDto)
def ext_propose_corporate_action(
    body: ExtProposeCorporateActionRequest,
    request: Request,
    scope: ExtScopeDep,
) -> ExtSubmissionReceiptDto:
    _require_perm(scope, "propose")
    _require_real_write_context(request)
    cfg = get_real_config(request)
    conn = connect_rw(cfg.db_path)
    try:
        receipt = _call_write(
            enqueue_change_set,
            conn,
            operations=body.operations,
            producer=_producer_for(scope),
            producer_label=scope.label,
            evidence=body.evidence,
            choices=body.choices,
            retry_key=body.retry_key,
            title=body.title,
            token_id=scope.token_id,
        )
    finally:
        conn.close()
    return ExtSubmissionReceiptDto(
        submission_id=receipt.submission_id,
        state=receipt.state,
        deduplicated=receipt.deduplicated,
    )


@router.post("/propose/transaction-changes", response_model=ExtSubmissionReceiptDto)
def ext_propose_transaction_changes(
    body: ExtProposeTransactionChangesRequest,
    request: Request,
    scope: ExtScopeDep,
) -> ExtSubmissionReceiptDto:
    _require_perm(scope, "propose")
    _require_real_write_context(request)
    cfg = get_real_config(request)
    conn = connect_rw(cfg.db_path)
    try:
        receipt = _call_write(
            enqueue_transaction_change_set,
            conn,
            changes=body.changes,
            producer=_producer_for(scope),
            producer_label=scope.label,
            evidence=body.evidence,
            retry_key=body.retry_key,
            title=body.title,
            allowed_pan_ids=scope.allowed_pan_ids,
            token_id=scope.token_id,
        )
    finally:
        conn.close()
    return ExtSubmissionReceiptDto(
        submission_id=receipt.submission_id,
        state=receipt.state,
        deduplicated=receipt.deduplicated,
    )


@router.post("/app-runs", response_model=ExtAppRunResponse)
def ext_post_app_run(
    body: ExtAppRunRequest,
    request: Request,
    scope: ExtScopeDep,
) -> ExtAppRunResponse:
    _require_real_write_context(request)
    if scope.token_id is None:
        raise HTTPException(status_code=401, detail="Valid Bearer token required.")
    cfg = get_real_config(request)
    conn = connect_rw(cfg.db_path)
    try:
        run = _call_write(
            record_app_run,
            conn,
            scope.token_id,
            app_name=body.app_name,
            app_version=body.app_version,
            coverage=body.coverage,
            stats=body.stats,
            errors=body.errors,
        )
    finally:
        conn.close()
    return ExtAppRunResponse(recorded=True, run=ConnectedAppRunDto(**run))
