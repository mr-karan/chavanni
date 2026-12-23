"""Inbox review queue routes (issue #212)."""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from chavanni.core.change_sets import ChangeSetValidationError
from chavanni.core.ingest.models import (
    ColumnMappingSuggestedError,
    IngestionError,
    PasswordRequiredError,
)
from chavanni.core.ingest.parsers.standard_statement import parse_standard_statement_dict
from chavanni.core.ingest.pipeline.common import (
    group_question_prompt,
    pan_confirmation_required,
    pan_required_message,
)
from chavanni.core.ledger.corporate_actions import (
    CorporateActionConflict,
    CorporateActionError,
    CorporateActionNotFound,
)
from chavanni.core.log_redaction import redact_text
from chavanni.core.review_queue import (
    ReviewConflictError,
    ReviewItemNotFoundError,
    ReviewQueueError,
    approve_review_item,
    get_review_item,
    list_review_items,
    load_review_json,
    preview_review_item,
    reject_review_item,
    reopen_review_item,
    undo_review_item,
)
from chavanni.core.secrets import mask_pan, mask_pran
from chavanni.web.auth import require_full_session
from chavanni.web.presenters import _s
from chavanni.web.routes.common import (
    DataContextDep,
    DbDep,
    get_config,
    schedule_price_refresh_if_needed,
)
from chavanni.web.schemas import (
    DepositoryGroupDto,
    ReviewApproveRequest,
    ReviewChangeSetPreviewDto,
    ReviewItemDetailDto,
    ReviewItemListResponse,
    ReviewPreviewRequest,
    ReviewPreviewResponse,
    ReviewRejectRequest,
    ReviewStatementDiffEventDto,
    ReviewStatementPreviewDto,
    ReviewStatementUnconfirmedAccountDto,
    SettledDepositoryRowDto,
)

router = APIRouter()


def _data_mode_gen(ctx: DataContextDep) -> str:
    return f"{ctx.mode}:{ctx.generation}"


def opaque_account_key(internal_key: str) -> str:
    """Deterministic, restart-stable opaque account key (never exposes raw PRAN or PAN)."""
    return f"acc_{hashlib.sha256(internal_key.encode('utf-8')).hexdigest()[:16]}"


def opaque_group_key(internal_key: str) -> str:
    """Keyed-HMAC opaque depository group key (never exposes or allows brute-forcing a raw PAN)."""
    from chavanni.web.routes.imports import _GROUP_KEY_SECRET

    digest = hmac.new(_GROUP_KEY_SECRET, internal_key.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"grp_{digest[:32]}"


def _statement_account_key_maps(
    conn: sqlite3.Connection, item_id: int
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    """Return `(acc_int_to_opq, acc_opq_to_int, grp_int_to_opq, grp_opq_to_int)` for a statement item."""
    row = conn.execute(
        "SELECT kind, payload_json FROM review_items WHERE id = ?", (item_id,)
    ).fetchone()
    if row is None or str(row["kind"]) != "statement":
        return {}, {}, {}, {}
    payload = load_review_json(conn, row["payload_json"], {})
    int_to_opq: dict[str, str] = {}
    opq_to_int: dict[str, str] = {}
    grp_int_to_opq: dict[str, str] = {}
    grp_opq_to_int: dict[str, str] = {}
    if payload.get("storage") == "file":
        for ak in payload.get("known_account_keys") or []:
            k = str(ak)
            opq = opaque_account_key(k)
            int_to_opq[k] = opq
            opq_to_int[opq] = k
        for gk in payload.get("known_group_keys") or []:
            k = str(gk)
            opq = opaque_group_key(k)
            grp_int_to_opq[k] = opq
            grp_opq_to_int[opq] = k
        return int_to_opq, opq_to_int, grp_int_to_opq, grp_opq_to_int
    stmt = payload.get("statement")
    if not isinstance(stmt, Mapping):
        return {}, {}, {}, {}
    parsed = parse_standard_statement_dict(
        stmt, transcribed_by_agent=bool(payload.get("transcribed_by_agent", True))
    )
    for acc in parsed.accounts:
        opq = opaque_account_key(acc.account_key)
        int_to_opq[acc.account_key] = opq
        opq_to_int[opq] = acc.account_key
    return int_to_opq, opq_to_int, grp_int_to_opq, grp_opq_to_int


def _translate_choices_to_internal(
    owner_choices: Mapping[str, Any] | None,
    opq_to_int: Mapping[str, str],
    grp_opq_to_int: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    if owner_choices is None:
        return None
    out = dict(owner_choices)
    if isinstance(out.get("pan_confirmations"), Mapping):
        out["pan_confirmations"] = {
            opq_to_int.get(str(k), str(k)): str(v)
            for k, v in out["pan_confirmations"].items()
        }
    if isinstance(out.get("account_overrides"), Mapping):
        out["account_overrides"] = {
            opq_to_int.get(str(k), str(k)): v
            for k, v in out["account_overrides"].items()
        }
    if grp_opq_to_int and isinstance(out.get("depository_answers"), Mapping):
        out["depository_answers"] = {
            grp_opq_to_int.get(str(k), str(k)): str(v)
            for k, v in out["depository_answers"].items()
        }
    return out


def _translate_choices_to_opaque(
    owner_choices: Mapping[str, Any],
    int_to_opq: Mapping[str, str],
    grp_int_to_opq: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    out = dict(owner_choices)
    if isinstance(out.get("pan_confirmations"), Mapping):
        out["pan_confirmations"] = {
            int_to_opq.get(str(k), opaque_account_key(str(k))): str(v)
            for k, v in out["pan_confirmations"].items()
        }
    if isinstance(out.get("account_overrides"), Mapping):
        out["account_overrides"] = {
            int_to_opq.get(str(k), opaque_account_key(str(k))): v
            for k, v in out["account_overrides"].items()
        }
    if isinstance(out.get("depository_answers"), Mapping):
        gmap = grp_int_to_opq or {}
        out["depository_answers"] = {
            gmap.get(str(k), opaque_group_key(str(k))): str(v)
            for k, v in out["depository_answers"].items()
        }
    return out


def _mask_detail_choices(conn: sqlite3.Connection, item_id: int, data: dict[str, Any]) -> dict[str, Any]:
    if data.get("kind") == "statement" and isinstance(data.get("owner_choices"), Mapping):
        int_to_opq, _, grp_int_to_opq, _ = _statement_account_key_maps(conn, item_id)
        data = {
            **data,
            "owner_choices": _translate_choices_to_opaque(
                data["owner_choices"], int_to_opq, grp_int_to_opq
            ),
        }
    return data


@router.get("/api/review-items", response_model=ReviewItemListResponse, tags=["review"])
def api_list_review_items(
    request: Request,
    conn: DbDep,
    state: str = Query(default="all"),
) -> ReviewItemListResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        data = list_review_items(conn, state=state)
    except ReviewQueueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ReviewItemListResponse(**data)


@router.get("/api/review-items/{item_id}", response_model=ReviewItemDetailDto, tags=["review"])
def api_get_review_item(
    item_id: int,
    request: Request,
    conn: DbDep,
) -> ReviewItemDetailDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        data = get_review_item(conn, item_id)
    except ReviewItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ReviewItemDetailDto(**_mask_detail_choices(conn, item_id, data))


@router.post(
    "/api/review-items/{item_id}/preview",
    response_model=ReviewPreviewResponse,
    tags=["review"],
)
def api_preview_review_item(
    item_id: int,
    body: ReviewPreviewRequest,
    request: Request,
    conn: DbDep,
    ctx: DataContextDep,
):
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    int_to_opq, opq_to_int, grp_int_to_opq, grp_opq_to_int = _statement_account_key_maps(conn, item_id)
    internal_choices = _translate_choices_to_internal(
        body.owner_choices, opq_to_int, grp_opq_to_int
    )
    try:
        res = preview_review_item(
            conn,
            cfg,
            item_id,
            owner_choices=internal_choices,
            password=body.password,
            data_mode_generation=_data_mode_gen(ctx),
        )
    except ReviewItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PasswordRequiredError as exc:
        return JSONResponse(
            status_code=400,
            content={"detail": str(exc), "code": "password_required"},
        )
    except ColumnMappingSuggestedError:
        return JSONResponse(
            status_code=400,
            content={
                "detail": (
                    "This CSV/XLSX file needs a column mapping before it can be imported. "
                    "Upload it once in Inbox → Upload or configure a Broker Recipe in Settings → Extensions."
                ),
                "code": "column_mapping_required",
            },
        )
    except ReviewConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={"detail": str(exc), "code": exc.code},
        )
    except (ReviewQueueError, IngestionError, ChangeSetValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    stmt_dto: ReviewStatementPreviewDto | None = None
    cs_dto: ReviewChangeSetPreviewDto | None = None
    if res["kind"] == "statement" and res.get("statement_preview") is not None:
        prev = res["statement_preview"]
        for acc in prev.accounts:
            int_to_opq.setdefault(acc.account_key, opaque_account_key(acc.account_key))
        for g in prev.depository_groups:
            grp_int_to_opq.setdefault(g.group_key, opaque_group_key(g.group_key))
        stmt_dto = ReviewStatementPreviewDto(
            file_sha256=prev.file_sha256,
            filename=prev.filename,
            source_kind=prev.source_kind,
            parser_version=prev.parser_version,
            already_imported=prev.already_imported,
            existing_import_id=prev.existing_import_id,
            transcribed_by_agent=bool(res.get("transcribed_by_agent", True)),
            out_of_scope_pan=bool(res.get("out_of_scope_pan", False)),
            new_count=prev.new_count,
            duplicate_count=prev.duplicate_count,
            conflict_count=prev.conflict_count,
            skipped_before_count=prev.skipped_before_count,
            snapshot_count=len(prev.snapshots),
            unconfirmed_accounts=[
                ReviewStatementUnconfirmedAccountDto(
                    account_key=int_to_opq.get(u.account_key, opaque_account_key(u.account_key)),
                    institution=u.institution,
                    external_id=mask_pran(u.external_id) if u.kind == "nps" else u.external_id,
                    kind=u.kind,
                    detected_pan=u.detected_pan,
                    existing_pan=u.existing_pan,
                    holding_pattern=u.holding_pattern,
                    needs_confirmation=u.needs_confirmation,
                    is_secondary_joint_copy=u.is_secondary_joint_copy,
                    pan_required=pan_confirmation_required(u),
                    pan_required_message=(
                        pan_required_message(u) if pan_confirmation_required(u) else None
                    ),
                    confirmed_pan=u.confirmed_pan,
                    owner_conflict=u.owner_conflict is not None,
                    owner_choice_required=u.owner_choice_required,
                )
                for u in prev.unconfirmed_accounts
            ],
            diff_events=[
                ReviewStatementDiffEventDto(
                    row_index=d.row_index,
                    conflicting_event_id=d.conflicting_event_id,
                    skipped_before=d.skipped_before,
                    status=d.status,
                    reason=redact_text(d.reason),
                    account_key=int_to_opq.get(d.account_key, opaque_account_key(d.account_key)),
                    account_label=d.account_label,
                    instrument_name=d.instrument_name,
                    isin=d.isin,
                    event_type=d.event_type,
                    trade_date=d.trade_date.isoformat(),
                    quantity=f"{d.quantity:.4f}",
                    price=_s(d.price) or "0.00",
                    amount=_s(d.amount) or "0.00",
                    fees=_s(d.fees) or "0.00",
                )
                for d in prev.diff_events
            ],
            depository_groups=[
                DepositoryGroupDto(
                    group_key=grp_int_to_opq.get(g.group_key, opaque_group_key(g.group_key)),
                    pan=mask_pan(g.pan) if g.pan else None,
                    instrument_key=g.instrument_key,
                    instrument_name=g.instrument_name,
                    isin=g.isin,
                    row_indices=list(g.row_indices),
                    add_units=f"{g.add_units:.4f}",
                    skip_units=f"{g.skip_units:.4f}",
                    question_kind=g.question_kind,
                    needs_answer=g.needs_answer,
                    reason=redact_text(g.reason),
                    has_broker_trades=g.has_broker_trades,
                    question_prompt=group_question_prompt(g) if g.needs_answer else None,
                    suggested_answer=g.suggested_answer,
                )
                for g in prev.depository_groups
            ],
            settled_depository=[
                SettledDepositoryRowDto(
                    event_id=st.event_id,
                    account_label=st.account_label,
                    event_type=st.event_type,
                    trade_date=st.trade_date.isoformat(),
                    quantity=f"{st.quantity:.4f}",
                    settled_quantity=f"{st.settled_quantity:.4f}",
                    remainder=f"{st.remainder:.4f}",
                    reason=redact_text(st.reason),
                )
                for st in prev.settled_depository
            ],
            auto_apply_reasons=list(res.get("auto_apply_reasons") or []),
            warnings=list(prev.warnings),
        )
    elif res.get("change_set_preview") is not None:
        cs_dto = ReviewChangeSetPreviewDto(**res["change_set_preview"])

    public_choices = (
        _translate_choices_to_opaque(res["owner_choices"], int_to_opq, grp_int_to_opq)
        if res["kind"] == "statement"
        else res["owner_choices"]
    )
    return ReviewPreviewResponse(
        item_id=item_id,
        kind=res["kind"],
        state=res["state"],
        preview_revision=res["preview_revision"],
        owner_choices=public_choices,
        selected_option_id=res.get("selected_option_id"),
        statement_preview=stmt_dto,
        change_set_preview=cs_dto,
    )


@router.post(
    "/api/review-items/{item_id}/approve",
    response_model=ReviewItemDetailDto,
    tags=["review"],
)
def api_approve_review_item(
    item_id: int,
    body: ReviewApproveRequest,
    request: Request,
    conn: DbDep,
    ctx: DataContextDep,
):
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    _int_to_opq, opq_to_int, _grp_int_to_opq, grp_opq_to_int = _statement_account_key_maps(
        conn, item_id
    )
    internal_choices = _translate_choices_to_internal(
        body.owner_choices, opq_to_int, grp_opq_to_int
    )
    try:
        data = approve_review_item(
            conn,
            cfg,
            item_id,
            preview_revision=body.preview_revision,
            owner_choices=internal_choices,
            password=body.password,
            data_mode_generation=_data_mode_gen(ctx),
        )
    except ReviewItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PasswordRequiredError as exc:
        return JSONResponse(
            status_code=400,
            content={"detail": str(exc), "code": "password_required"},
        )
    except ColumnMappingSuggestedError:
        return JSONResponse(
            status_code=400,
            content={
                "detail": (
                    "This CSV/XLSX file needs a column mapping before it can be imported. "
                    "Upload it once in Inbox → Upload or configure a Broker Recipe in Settings → Extensions."
                ),
                "code": "column_mapping_required",
            },
        )
    except ReviewConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={"detail": str(exc), "code": exc.code},
        )
    except (
        ReviewQueueError,
        IngestionError,
        ChangeSetValidationError,
        CorporateActionError,
        CorporateActionNotFound,
        CorporateActionConflict,
    ) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_price_refresh_if_needed(cfg, conn)
    return ReviewItemDetailDto(**_mask_detail_choices(conn, item_id, data))


@router.post(
    "/api/review-items/{item_id}/reject",
    response_model=ReviewItemDetailDto,
    tags=["review"],
)
def api_reject_review_item(
    item_id: int,
    body: ReviewRejectRequest,
    request: Request,
    conn: DbDep,
) -> ReviewItemDetailDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        data = reject_review_item(conn, item_id, reason=body.reason)
    except ReviewItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ReviewItemDetailDto(**_mask_detail_choices(conn, item_id, data))


@router.post(
    "/api/review-items/{item_id}/reopen",
    response_model=ReviewItemDetailDto,
    tags=["review"],
)
def api_reopen_review_item(
    item_id: int,
    request: Request,
    conn: DbDep,
) -> ReviewItemDetailDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        data = reopen_review_item(conn, item_id)
    except ReviewItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ReviewItemDetailDto(**_mask_detail_choices(conn, item_id, data))


@router.post(
    "/api/review-items/{item_id}/undo",
    response_model=ReviewItemDetailDto,
    tags=["review"],
)
def api_undo_review_item(
    item_id: int,
    request: Request,
    conn: DbDep,
) -> ReviewItemDetailDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        data = undo_review_item(conn, item_id)
    except ReviewItemNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReviewConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={"detail": str(exc), "code": exc.code},
        )
    schedule_price_refresh_if_needed(cfg, conn)
    return ReviewItemDetailDto(**_mask_detail_choices(conn, item_id, data))
