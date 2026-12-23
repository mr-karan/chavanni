"""Settings, tokens, sessions, passkeys, secrets and backup routes."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import PlainTextResponse

from chavanni.core.analytics.data_health import second_backup_status
from chavanni.core.backup_folders import (
    SecondBackupConfirmRequired,
    SecondBackupError,
    configure_second_backup_folder,
    list_backup_files,
    resolve_backup_entry,
)
from chavanni.core.clock import today_ist
from chavanni.core.config import ConfigError, validate_config_toml_bytes
from chavanni.core.db.atomic_restore import (
    install_state_atomically,
    read_bundle_state,
)
from chavanni.core.db.backup import BackupError
from chavanni.core.db.connect import SCHEMA_VERSION, connect_rw, write_tx
from chavanni.core.db.full_backup import (
    FULL_BACKUP_EXTENSION,
    PassphraseError,
    create_full_backup_bytes,
    prepare_full_backup_state,
)
from chavanni.core.db.restore import RestoreError, restore_database
from chavanni.core.diagnostics import build_diagnostics_payload, build_diagnostics_text
from chavanni.core.feeds.corporate_actions_coverage import corporate_action_coverage
from chavanni.core.ingest.accounts import normalize_account_name
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.recipes import (
    MAX_RECIPE_BYTES,
    RecipeAlreadyExistsError,
    RecipeBundledCollisionError,
    RecipeNotFoundError,
    RecipeValidationError,
    delete_user_recipe,
    install_user_recipe,
    list_all_recipes,
    set_recipe_enabled,
)
from chavanni.core.ledger.account_links import set_account_link
from chavanni.core.ledger.mutations import (
    list_ignored_instruments,
    remove_ignored_instrument,
)
from chavanni.core.log_redaction import redact_text
from chavanni.core.pans import pan_for_id
from chavanni.core.permissions import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE
from chavanni.core.scheduler import get_job_schedules, update_job_schedule
from chavanni.core.secrets import (
    SecretKeyError,
    is_reserved_secret_name,
    list_secret_names,
    set_secret,
)
from chavanni.core.settings import (
    create_mcp_token,
    get_effective_app_settings,
    list_mcp_tokens,
    normalize_mcp_permissions,
    pause_mcp_token,
    resume_mcp_token,
    revoke_mcp_token,
    set_app_settings,
    set_mcp_token_auto_apply,
    token_is_expiring_soon,
)
from chavanni.web.auth import (
    LOCAL_START_HOST,
    list_sessions,
    recovery_key_status,
    regenerate_recovery_key,
    require_full_session,
    revoke_other_sessions,
    revoke_session,
    set_session_cookie,
    webauthn_status,
)
from chavanni.web.request_limits import FULL_BACKUP_UPLOAD_LIMIT
from chavanni.web.routes.common import (
    DataContextDep,
    DbDep,
    RealDbDep,
    get_config,
    get_real_config,
)
from chavanni.web.schemas import (
    AccountLinkResponse,
    AccountLinkUpdateRequest,
    BackupFileDto,
    BrokerRecipeDeleteResponse,
    BrokerRecipeDto,
    BrokerRecipeUpdateRequest,
    ConnectedAppRunDto,
    CorporateActionCoverageDto,
    CorporateActionFeedResponse,
    CorporateActionFeedRowDto,
    DiagnosticsResponse,
    IgnoredInstrumentDto,
    McpTokenCreatedResponse,
    McpTokenCreateRequest,
    McpTokenDto,
    McpTokenPanDto,
    McpTokenUpdateRequest,
    PanDto,
    PanRenameRequest,
    PanUpsertRequest,
    PasskeyDto,
    PreferencesUpdateRequest,
    PreferencesUpdateResponse,
    ReassignPanRequest,
    RecoveryKeyCreatedResponse,
    RecoveryKeyStatusDto,
    RestoreLocalBackupRequest,
    RestoreResponse,
    ScheduledJobDto,
    ScheduleUpdateRequest,
    SecondBackupFolderDto,
    SecretSetRequest,
    SessionDto,
    SettingsSummaryResponse,
    SignOutOthersResponse,
    SqliteId,
)

log = logging.getLogger(__name__)


router = APIRouter()

_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

def _token_pans(conn: sqlite3.Connection, pan_id_list: list[str] | None) -> list[McpTokenPanDto] | None:
    if pan_id_list is None:
        return None
    labels = {str(r["pan_id"]): str(r["label"]) for r in conn.execute("SELECT pan_id, label FROM pans")}
    return [
        McpTokenPanDto(pan_id=pid, label=redact_text(labels.get(pid, "Removed PAN")))
        for pid in pan_id_list
    ]


@router.get("/api/settings/summary", response_model=SettingsSummaryResponse, tags=["settings"])
def get_settings_summary(request: Request, conn: DbDep) -> SettingsSummaryResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    prefs = get_effective_app_settings(conn, cfg)
    jmode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
    dismissed_cnt = int(conn.execute("SELECT count(*) FROM dismissed_notes").fetchone()[0])
    db_size = cfg.db_path.stat().st_size if cfg.db_path.exists() else 0

    backups = [BackupFileDto(**b) for b in list_backup_files(cfg)]
    raw_files: list[Path] = []
    if cfg.imports_dir.is_dir():
        try:
            raw_files = [p for p in cfg.imports_dir.iterdir() if p.is_file() and not p.is_symlink()]
        except OSError:
            raw_files = []
    raw_size = 0
    for raw_file in raw_files:
        try:
            raw_size += raw_file.stat().st_size
        except OSError:
            pass
    second = second_backup_status(conn, cfg)

    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    host = request.headers.get("host") or f"{cfg.hostname}:8765"
    mcp_url = f"{scheme}://{host}/mcp"
    repo_root = Path(__file__).resolve().parents[4]
    stdio_cmd = f"uv run --directory {repo_root} chavanni mcp"

    return SettingsSummaryResponse(
        db_path=str(cfg.db_path),
        schema_version=SCHEMA_VERSION,
        db_size_bytes=db_size,
        journal_mode=jmode,
        mcp_http_enabled=(prefs.get("mcp_http_enabled", "true") == "true"),
        mcp_http_url=mcp_url,
        mcp_stdio_command=stdio_cmd,
        preferences=prefs,
        dismissed_notes_count=dismissed_cnt,
        backups=backups,
        scheduled_jobs=[ScheduledJobDto(**j) for j in get_job_schedules(conn)],
        ignored_instruments=[IgnoredInstrumentDto(**it) for it in list_ignored_instruments(conn)],
        imports_path=str(cfg.imports_dir),
        raw_statements_count=len(raw_files),
        raw_statements_size_bytes=raw_size,
        second_backup=SecondBackupFolderDto(**second),
        corporate_action_coverage=CorporateActionCoverageDto(**corporate_action_coverage(conn)),
    )


@router.get(
    "/api/corporate-action-feed",
    response_model=CorporateActionFeedResponse,
    tags=["settings"],
)
def get_corporate_action_feed_api(
    request: Request,
    conn: DbDep,
    isin: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    exchange: str | None = Query(default=None),
    category: str | None = Query(default=None),
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> CorporateActionFeedResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    clauses: list[str] = []
    params: list[object] = []
    if isin:
        clauses.append("(upper(isin) = ? OR upper(new_isin) = ?)")
        u = isin.strip().upper()
        params.extend([u, u])
    if symbol:
        clauses.append("upper(symbol) = ?")
        params.append(symbol.strip().upper())
    if exchange:
        clauses.append("upper(exchange) = ?")
        params.append(exchange.strip().upper())
    if category:
        clauses.append("event_category = ?")
        params.append(category.strip().lower())
    if from_date:
        clauses.append("ex_date >= ?")
        params.append(from_date.strip()[:10])
    if to_date:
        clauses.append("ex_date <= ?")
        params.append(to_date.strip()[:10])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    total = int(
        conn.execute(f"SELECT count(*) FROM corporate_action_feed {where_sql}", params).fetchone()[0]
    )
    rows = conn.execute(
        f"""
        SELECT id, source, exchange, trade_date, ex_date, record_date, symbol, series,
               scrip_code, isin, new_isin, raw_purpose, event_category, prev_close,
               close_price, source_file, source_url, fetched_at
        FROM corporate_action_feed
        {where_sql}
        ORDER BY ex_date DESC, id DESC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    return CorporateActionFeedResponse(
        rows=[CorporateActionFeedRowDto(**dict(r)) for r in rows],
        total_count=total,
        truncated=total > len(rows),
        coverage=CorporateActionCoverageDto(**corporate_action_coverage(conn)),
    )


@router.delete("/api/settings/ignored-instruments/{instrument_id}", tags=["settings"])
def restore_ignored_instrument(instrument_id: int, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    removed = remove_ignored_instrument(conn, instrument_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Ignored instrument not found.")
    return {"restored": True, "instrument_id": instrument_id}


@router.put("/api/settings/schedules/{job_name}", response_model=ScheduledJobDto, tags=["settings"])
def put_job_schedule(
    job_name: str,
    body: ScheduleUpdateRequest,
    request: Request,
    conn: DbDep,
) -> ScheduledJobDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        updated = update_job_schedule(conn, job_name, enabled=body.enabled, cron=body.cron)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ScheduledJobDto(**updated)


@router.patch("/api/settings/preferences", response_model=PreferencesUpdateResponse, tags=["settings"])
def update_preferences(
    body: PreferencesUpdateRequest, request: Request, conn: DbDep
) -> PreferencesUpdateResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    prefs = dict(body.preferences)
    warning: str | None = None
    if "backup_second_dir" in prefs:
        try:
            normalized, warning = configure_second_backup_folder(
                cfg, prefs["backup_second_dir"], confirm=body.confirm_backup_second_dir
            )
        except SecondBackupConfirmRequired as exc:
            raise HTTPException(
                status_code=409,
                detail={"message": str(exc), "requires_confirmation": True},
            ) from exc
        except SecondBackupError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Could not save the second backup folder: {exc.strerror or exc}.",
            ) from exc
        prefs["backup_second_dir"] = normalized
    try:
        set_app_settings(conn, prefs, config=cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    second = second_backup_status(conn, cfg)
    return PreferencesUpdateResponse(
        preferences=get_effective_app_settings(conn, cfg),
        warning=warning,
        second_backup=SecondBackupFolderDto(**second),
    )


@router.post("/api/settings/pans", response_model=PanDto, tags=["settings"])
def upsert_pan(body: PanUpsertRequest, request: Request, conn: DbDep) -> PanDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    pan = body.pan.strip().upper()
    if not _PAN_RE.match(pan):
        raise HTTPException(status_code=400, detail="PAN must match format ABCDE1234F.")
    now = datetime.now(UTC).isoformat()
    # A blank label must not fall back to the PAN: labels are shown unmasked in pickers.
    try:
        clean_label = normalize_account_name(body.label, field="Person label")
    except IngestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    label = clean_label or f"Member {pan[-4:]}"
    with write_tx(conn):
        if body.is_primary:
            conn.execute("UPDATE pans SET is_primary = 0")
        conn.execute(
            """
            INSERT INTO pans (pan, label, is_primary, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(pan) DO UPDATE SET
                label = excluded.label,
                is_primary = excluded.is_primary
            """,
            (pan, label, 1 if body.is_primary else 0, now),
        )
        row = conn.execute("SELECT pan_id FROM pans WHERE pan = ?", (pan,)).fetchone()
    return PanDto(
        pan=pan, pan_id=row["pan_id"], label=redact_text(label), is_primary=body.is_primary
    )


@router.patch("/api/settings/pans/{pan_id}", response_model=PanDto, tags=["settings"])
def rename_pan(
    pan_id: str, body: PanRenameRequest, request: Request, conn: DbDep
) -> PanDto:
    """Rename a PAN using its opaque `pan_id`."""
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    clean_pan = pan_for_id(conn, pan_id)
    if clean_pan is None:
        raise HTTPException(status_code=404, detail="PAN not found.")
    row = conn.execute("SELECT * FROM pans WHERE pan = ?", (clean_pan,)).fetchone()
    is_prim = bool(body.is_primary) if body.is_primary is not None else bool(row["is_primary"])
    try:
        clean_label = normalize_account_name(body.label, field="Person label")
    except IngestionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    label = clean_label or f"Member {clean_pan[-4:]}"
    with write_tx(conn):
        if body.is_primary:
            conn.execute("UPDATE pans SET is_primary = 0")
        conn.execute(
            "UPDATE pans SET label = ?, is_primary = ? WHERE pan = ?",
            (label, 1 if is_prim else 0, clean_pan),
        )
    return PanDto(pan=clean_pan, pan_id=row["pan_id"], label=redact_text(label), is_primary=is_prim)


@router.post("/api/settings/accounts/{account_id}/reassign-pan", tags=["settings"])
def reassign_account_pan(
    account_id: int, body: ReassignPanRequest, request: Request, conn: DbDep
) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    new_pan = body.owner_pan.strip().upper()
    if not _PAN_RE.match(new_pan):
        raise HTTPException(status_code=400, detail="PAN must match format ABCDE1234F.")
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Account not found.")
    now = datetime.now(UTC).isoformat()
    moved_ids = [account_id]
    if str(row["kind"]) == "nps":
        moved_ids = [
            int(r["id"])
            for r in conn.execute(
                """
                SELECT id FROM accounts
                WHERE kind = 'nps' AND external_id = ? AND status = 'active'
                ORDER BY id
                """,
                (str(row["external_id"]),),
            )
        ]
        if account_id not in moved_ids:
            moved_ids.append(account_id)
        moved_ids.sort()
    with write_tx(conn):
        if conn.execute("SELECT 1 FROM pans WHERE pan = ?", (new_pan,)).fetchone() is None:
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, ?, 0, ?)",
                (new_pan, f"Member {new_pan[-4:]}", now),
            )
        marks = ",".join("?" for _ in moved_ids)
        conn.execute(
            f"UPDATE accounts SET owner_pan = ?, owner_confirmed_at = ? WHERE id IN ({marks})",
            (new_pan, now, *moved_ids),
        )
    return {
        "account_id": account_id,
        "owner_pan": new_pan,
        "moved_account_ids": moved_ids,
        "message": (
            "Moved all active NPS accounts of this PRAN together to the new PAN."
            if str(row["kind"]) == "nps"
            else "Account PAN updated."
        ),
    }


@router.put(
    "/api/settings/accounts/{account_id}/link",
    response_model=AccountLinkResponse,
    tags=["settings"],
)
def put_account_link(
    account_id: SqliteId,
    body: AccountLinkUpdateRequest,
    request: Request,
    conn: DbDep,
) -> AccountLinkResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    outside = body.outside_demat or body.holds_in_account_id == "outside"
    if outside and body.holds_in_account_id not in (None, "outside"):
        raise HTTPException(
            status_code=400,
            detail="Choose either a demat account or a demat outside Chavanni, not both.",
        )
    target = (
        None
        if outside or body.holds_in_account_id is None
        else int(body.holds_in_account_id)
    )
    try:
        result = set_account_link(
            conn,
            account_id,
            target,
            outside=outside,
            target_kind=body.target_kind,
            instrument_id=body.instrument_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AccountLinkResponse(
        account_id=int(result["account_id"]),
        target_kind=result.get("target_kind"),
        instrument_id=result.get("instrument_id"),
        holds_in_account_id=result["holds_in_account_id"],
        outside_demat=bool(result.get("outside_demat", False)),
        message=(
            "Broker account set to a demat outside Chavanni."
            if result.get("outside_demat")
            else "Broker account fund folio link updated."
            if result.get("target_kind") == "folio"
            and result["holds_in_account_id"] is not None
            else "Broker account link updated."
            if result["holds_in_account_id"] is not None
            else "Broker account fund folio link removed."
            if result.get("target_kind") == "folio"
            else "Broker account link removed."
        ),
    )


def _token_dto(conn: sqlite3.Connection, row: dict, *, now_dt: datetime) -> McpTokenDto:
    now_iso = now_dt.isoformat()
    allowed = row.get("allowed_pan_ids")
    last_run_raw = row.get("last_run")
    return McpTokenDto(
        id=row["id"],
        label=row["label"],
        token_prefix=row["token_prefix"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        revoked_at=row["revoked_at"],
        paused_at=row.get("paused_at"),
        expires_at=row["expires_at"],
        expired=row["expires_at"] is not None and row["expires_at"] <= now_iso,
        expiring_soon=token_is_expiring_soon(
            row["expires_at"],
            revoked_at=row["revoked_at"],
            paused_at=row.get("paused_at"),
            now=now_dt,
        ),
        permissions=row["permissions"],
        auto_apply_cas=bool(row.get("auto_apply_cas", False)),
        allowed_pans=_token_pans(conn, allowed),
        last_run=ConnectedAppRunDto(**last_run_raw) if last_run_raw else None,
    )


@router.get("/api/settings/mcp-tokens", response_model=list[McpTokenDto], tags=["settings"])
def get_mcp_tokens(request: Request, conn: RealDbDep) -> list[McpTokenDto]:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    now_dt = datetime.now(UTC)
    return [_token_dto(conn, r, now_dt=now_dt) for r in list_mcp_tokens(conn)]


@router.post("/api/settings/mcp-tokens", response_model=McpTokenCreatedResponse, tags=["settings"])
def post_mcp_token(
    body: McpTokenCreateRequest,
    request: Request,
    conn: RealDbDep,
    ctx: DataContextDep,
) -> McpTokenCreatedResponse:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    if ctx.mode == "sample":
        raise HTTPException(
            status_code=400,
            detail="MCP tokens belong to your real data and cannot be changed in Sample Data mode.",
        )
    expires_at = (
        datetime.now(UTC) + timedelta(days=body.expires_in_days)
        if body.expires_in_days is not None
        else None
    )
    try:
        norm_perms = normalize_mcp_permissions(body.permissions, preset=body.preset)
        tid, prefix, raw = create_mcp_token(
            conn,
            body.label,
            expires_at=expires_at,
            allowed_pan_ids=body.pan_ids,
            permissions=norm_perms,
            auto_apply_cas=body.auto_apply_cas,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    token_label = normalize_account_name(body.label, field="Token label") or "Remote AI Agent"
    return McpTokenCreatedResponse(
        id=tid,
        label=token_label,
        token_prefix=prefix,
        token=raw,
        expires_at=expires_at.isoformat() if expires_at is not None else None,
        permissions=list(norm_perms),
        auto_apply_cas=bool(body.auto_apply_cas),
        allowed_pans=_token_pans(conn, body.pan_ids),
    )


@router.patch("/api/settings/mcp-tokens/{token_id}", response_model=McpTokenDto, tags=["settings"])
def patch_mcp_token(
    token_id: int,
    body: McpTokenUpdateRequest,
    request: Request,
    conn: RealDbDep,
    ctx: DataContextDep,
) -> McpTokenDto:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    if ctx.mode == "sample":
        raise HTTPException(
            status_code=400,
            detail="MCP tokens belong to your real data and cannot be changed in Sample Data mode.",
        )
    try:
        updated = set_mcp_token_auto_apply(conn, token_id, body.auto_apply_cas)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Active token not found.")
    return _token_dto(conn, updated, now_dt=datetime.now(UTC))


@router.post("/api/settings/mcp-tokens/{token_id}/pause", tags=["settings"])
def post_pause_mcp_token(
    token_id: int, request: Request, conn: RealDbDep, ctx: DataContextDep
) -> dict:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    if ctx.mode == "sample":
        raise HTTPException(
            status_code=400,
            detail="MCP tokens belong to your real data and cannot be changed in Sample Data mode.",
        )
    paused = pause_mcp_token(conn, token_id)
    if not paused:
        raise HTTPException(status_code=404, detail="Active unpaused token not found.")
    return {"paused": True, "id": token_id}


@router.post("/api/settings/mcp-tokens/{token_id}/resume", tags=["settings"])
def post_resume_mcp_token(
    token_id: int, request: Request, conn: RealDbDep, ctx: DataContextDep
) -> dict:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    if ctx.mode == "sample":
        raise HTTPException(
            status_code=400,
            detail="MCP tokens belong to your real data and cannot be changed in Sample Data mode.",
        )
    resumed = resume_mcp_token(conn, token_id)
    if not resumed:
        raise HTTPException(status_code=404, detail="Paused token not found.")
    return {"resumed": True, "id": token_id}


@router.delete("/api/settings/mcp-tokens/{token_id}", tags=["settings"])
def delete_mcp_token(
    token_id: int, request: Request, conn: RealDbDep, ctx: DataContextDep
) -> dict:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    if ctx.mode == "sample":
        raise HTTPException(
            status_code=400,
            detail="MCP tokens belong to your real data and cannot be changed in Sample Data mode.",
        )
    revoked = revoke_mcp_token(conn, token_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="Active token not found.")
    return {"revoked": True, "id": token_id}


@router.get("/api/settings/sessions", response_model=list[SessionDto], tags=["settings"])
def get_sessions(request: Request, conn: RealDbDep) -> list[SessionDto]:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    return [SessionDto(**r) for r in list_sessions(conn, sess.row_id)]


@router.post(
    "/api/settings/sessions/sign-out-others",
    response_model=SignOutOthersResponse,
    tags=["settings"],
)
def sign_out_other_sessions(
    request: Request, conn: RealDbDep, ctx: DataContextDep
) -> SignOutOthersResponse:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    return SignOutOthersResponse(signed_out=revoke_other_sessions(conn, sess.row_id))


@router.delete("/api/settings/sessions/{session_id}", tags=["settings"])
def sign_out_session(
    session_id: int, request: Request, conn: RealDbDep, ctx: DataContextDep
) -> dict:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    if session_id == sess.row_id:
        raise HTTPException(
            status_code=400,
            detail="This is the session you are using. Use Sign out to end it.",
        )
    if not revoke_session(conn, session_id):
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"signed_out": True, "id": session_id}


@router.get("/api/settings/recovery-key", response_model=RecoveryKeyStatusDto, tags=["settings"])
def get_recovery_key_status(request: Request, conn: RealDbDep) -> RecoveryKeyStatusDto:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    return RecoveryKeyStatusDto(**recovery_key_status(conn))


@router.post("/api/settings/recovery-key", response_model=RecoveryKeyCreatedResponse, tags=["settings"])
def post_recovery_key(
    request: Request, conn: RealDbDep, ctx: DataContextDep
) -> RecoveryKeyCreatedResponse:
    """Make a new recovery key; any unused earlier one stops working. Shown once."""
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    key, created = regenerate_recovery_key(conn)
    return RecoveryKeyCreatedResponse(recovery_key=key, created_at=created)


@router.get("/api/settings/passkeys", response_model=list[PasskeyDto], tags=["settings"])
def get_passkeys(request: Request, conn: RealDbDep) -> list[PasskeyDto]:
    cfg = get_real_config(request)
    require_full_session(request, conn, cfg)
    launch_mode = getattr(request.app.state, "launch_mode", "web")
    rp_id, _ = webauthn_status(request, cfg)
    rows = conn.execute(
        "SELECT id, label, created_at, last_used_at, rp_id FROM webauthn_credentials ORDER BY id DESC"
    ).fetchall()
    out: list[PasskeyDto] = []
    for r in rows:
        row_rp_id = r["rp_id"]
        if rp_id is None:
            matches = False
        elif launch_mode == "start" or rp_id == LOCAL_START_HOST:
            matches = row_rp_id == rp_id
        else:
            matches = row_rp_id == rp_id or row_rp_id is None
        out.append(
            PasskeyDto(
                id=int(r["id"]),
                label=r["label"],
                created_at=r["created_at"],
                last_used_at=r["last_used_at"],
                rp_id=row_rp_id,
                matches_current_host=matches,
            )
        )
    return out


@router.delete("/api/settings/passkeys/{cred_id}", tags=["settings"])
def delete_passkey(
    cred_id: int, request: Request, conn: RealDbDep, ctx: DataContextDep
) -> dict:
    cfg = get_real_config(request)
    sess = require_full_session(request, conn, cfg)
    with write_tx(conn):
        target = conn.execute(
            "SELECT id, rp_id FROM webauthn_credentials WHERE id = ?",
            (cred_id,),
        ).fetchone()
        if target is None:
            raise HTTPException(status_code=404, detail="Passkey not found.")
        target_rp = target["rp_id"]
        if target_rp != LOCAL_START_HOST:
            if target_rp is not None:
                rp_cnt = int(
                    conn.execute(
                        "SELECT count(*) FROM webauthn_credentials WHERE rp_id = ?",
                        (target_rp,),
                    ).fetchone()[0]
                )
                if rp_cnt <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Cannot delete the only passkey for this server address. "
                            "Register a replacement passkey first."
                        ),
                    )
            else:
                web_cnt = int(
                    conn.execute(
                        "SELECT count(*) FROM webauthn_credentials WHERE rp_id IS NULL OR rp_id != ?",
                        (LOCAL_START_HOST,),
                    ).fetchone()[0]
                )
                if web_cnt <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot delete your only passkey. Register a replacement passkey first.",
                    )
        conn.execute("DELETE FROM webauthn_credentials WHERE id = ?", (cred_id,))
        # Sessions do not record which passkey made them, and the passkey may have been removed
        # because the device holding it was lost: end every other session, keep this one.
        signed_out = conn.execute("DELETE FROM sessions WHERE id != ?", (sess.row_id,)).rowcount
    return {"deleted": True, "id": cred_id, "signed_out": signed_out}


@router.get("/api/settings/secrets", response_model=list[str], tags=["settings"])
def get_secrets_names(request: Request, conn: DbDep) -> list[str]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    return list_secret_names(conn)


@router.post("/api/settings/secrets", tags=["settings"])
def save_secret(body: SecretSetRequest, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    name = body.name.strip()
    if not name or not body.value:
        raise HTTPException(status_code=400, detail="Secret name and value are required.")
    if not _SECRET_NAME_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail="Secret name may only contain letters, digits, '.', '_', and '-' (max 128 chars).",
        )
    if is_reserved_secret_name(name):
        raise HTTPException(
            status_code=400,
            detail="This secret namespace is reserved for alert webhook settings.",
        )
    try:
        set_secret(conn, cfg, name, body.value)
    except SecretKeyError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"saved": True, "name": name}


@router.delete("/api/settings/secrets/{name}", tags=["settings"])
def delete_secret(name: str, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    clean_name = name.strip()
    if not _SECRET_NAME_RE.match(clean_name):
        raise HTTPException(status_code=400, detail="Invalid secret name.")
    if is_reserved_secret_name(clean_name):
        raise HTTPException(
            status_code=400,
            detail="This secret namespace is reserved for alert webhook settings.",
        )
    with write_tx(conn):
        cur = conn.execute("DELETE FROM secrets WHERE name = ?", (clean_name,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Secret not found.")
    return {"deleted": True, "name": clean_name}


@router.post("/api/settings/notes/reset", tags=["settings"])
def reset_dismissed_notes(request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    with write_tx(conn):
        cur = conn.execute("DELETE FROM dismissed_notes")
    return {"cleared": cur.rowcount}


@router.post("/api/backup/full", tags=["settings"])
async def create_full_backup_api(request: Request, conn: DbDep) -> Response:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=400, detail="Send a JSON object with a text passphrase."
        ) from exc
    if not isinstance(body, dict) or not isinstance(body.get("passphrase"), str):
        raise HTTPException(
            status_code=400, detail="Send a JSON object with a text passphrase."
        )
    passphrase = body["passphrase"]
    try:
        content = create_full_backup_bytes(cfg, conn, passphrase)
    except (PassphraseError, BackupError, UnicodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not create the backup: {exc.strerror or exc}",
        ) from exc
    sample_part = "sample-" if cfg.sample_mode else ""
    filename = f"chavanni-full-{sample_part}{today_ist().isoformat()}{FULL_BACKUP_EXTENSION}"
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _check_restore_auth_and_mode(request: Request) -> None:
    """Authenticate via short-lived real DB connection (closed immediately) and refuse sample mode."""
    real_cfg = get_real_config(request)
    conn = connect_rw(real_cfg.db_path)
    try:
        require_full_session(request, conn, real_cfg)
    finally:
        conn.close()
    controller = request.app.state.data_mode
    if controller.current_mode() == "sample":
        raise HTTPException(
            status_code=400,
            detail="In-app restore is not available in sample mode. Leave sample mode first.",
        )


def _format_restore_response(
    *,
    kind: str,
    source_name: str,
    outcome,
) -> RestoreResponse:
    res = outcome.result
    saved_name = res.saved_current.name if getattr(res, "saved_current", None) is not None else None
    saved_verified = bool(getattr(res, "saved_current_verified", False))
    master_key_restored = bool(getattr(res, "master_key_restored", False))
    statements_restored = int(getattr(res, "statements_restored", 0))
    config_restored = bool(getattr(res, "config_restored", False))

    parts = [f"Restored {source_name}."]
    if saved_name:
        parts.append(f"Your previous data was saved as {saved_name}.")
    if outcome.reauth_required:
        parts.append("Sign in again to continue with the restored configuration.")
    return RestoreResponse(
        restored=True,
        kind=kind,
        source_name=source_name,
        source_version=int(res.source_version),
        restored_version=int(res.restored_version),
        saved_current_name=saved_name,
        saved_current_verified=saved_verified,
        master_key_restored=master_key_restored,
        statements_restored=statements_restored,
        config_restored=config_restored,
        session_preserved=outcome.session_preserved,
        reauth_required=outcome.reauth_required,
        has_matching_passkey=outcome.has_matching_passkey,
        passkey_warning=outcome.passkey_warning,
        message=" ".join(parts),
    )


@router.post("/api/backup/restore", response_model=RestoreResponse, tags=["settings"])
async def restore_local_backup_api(
    body: RestoreLocalBackupRequest,
    request: Request,
    response: Response,
) -> RestoreResponse:
    _check_restore_auth_and_mode(request)
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirmation is required before restoring a backup.",
        )
    real_cfg = get_real_config(request)
    try:
        entry_path, is_bundle = resolve_backup_entry(real_cfg, body.kind, body.name)
    except RestoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    bundle_state = None
    if is_bundle:
        try:
            bundle_state = read_bundle_state(entry_path, entry_path.name)
            if bundle_state.config_files.get("config.toml") is not None:
                validate_config_toml_bytes(
                    bundle_state.config_files["config.toml"] or b"",
                    label=f"{entry_path.name}:config.toml",
                )
        except (RestoreError, ConfigError) as exc:
            raise HTTPException(status_code=400, detail=f"{exc} Nothing was changed." if isinstance(exc, ConfigError) else str(exc)) from exc

    coordinator = request.app.state.restore_coordinator

    def _do_restore(post_stage_hook, db_lock):
        if bundle_state is not None:
            return install_state_atomically(
                real_cfg,
                bundle_state,
                source=entry_path,
                allow_overwrite=True,
                db_lock=db_lock,
                post_stage_hook=post_stage_hook,
            )
        return restore_database(
            real_cfg,
            entry_path,
            db_lock=db_lock,
            post_stage_hook=post_stage_hook,
        )

    outcome = await coordinator.execute_restore(
        request,
        restore_fn=_do_restore,
        replaces_config=is_bundle,
        restored_config_toml=(
            bundle_state.config_files.get("config.toml") if bundle_state is not None else None
        ),
    )
    if outcome.new_session is not None:
        set_session_cookie(response, outcome.reloaded_config, outcome.new_session)
    return _format_restore_response(
        kind=body.kind,
        source_name=entry_path.name,
        outcome=outcome,
    )


@router.post("/api/backup/restore/upload", response_model=RestoreResponse, tags=["settings"])
async def restore_uploaded_full_backup_api(
    request: Request,
    response: Response,
    file: Annotated[UploadFile, File()],
    passphrase: Annotated[str, Form()],
    confirm: Annotated[str, Form()] = "false",
) -> RestoreResponse:
    _check_restore_auth_and_mode(request)
    confirmed = str(confirm).strip().lower() in ("true", "1", "yes")
    if not confirmed:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirmation is required before restoring an encrypted full backup.",
        )
    if not passphrase:
        raise HTTPException(
            status_code=400,
            detail="Enter the passphrase used when this encrypted backup was created.",
        )

    real_cfg = get_real_config(request)
    coordinator = request.app.state.restore_coordinator
    source_name = Path(file.filename or "uploaded-backup.chavanni-backup").name

    with coordinator.upload_slot():
        real_cfg.ensure_dirs()
        with tempfile.TemporaryDirectory(
            dir=real_cfg.data_dir, prefix=".upload-restore-"
        ) as tmp_dir:
            os.chmod(tmp_dir, PRIVATE_DIR_MODE)
            upload_path = Path(tmp_dir) / "backup.chavanni-backup"
            total_bytes = 0
            fd = os.open(
                upload_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                PRIVATE_FILE_MODE,
            )
            try:
                with os.fdopen(fd, "wb") as out_fh:
                    while True:
                        chunk = await file.read(64 * 1024)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > FULL_BACKUP_UPLOAD_LIMIT:
                            raise HTTPException(
                                status_code=413,
                                detail="Encrypted backup file exceeds the 512 MiB upload limit.",
                            )
                        out_fh.write(chunk)
                    out_fh.flush()
            finally:
                await file.close()

            if total_bytes == 0:
                raise HTTPException(
                    status_code=400,
                    detail="The uploaded backup file is empty. Nothing was changed.",
                )

            try:
                state = await asyncio.to_thread(
                    prepare_full_backup_state, upload_path, passphrase
                )
            except RestoreError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        def _do_restore(post_stage_hook, db_lock):
            return install_state_atomically(
                real_cfg,
                state,
                source=Path(source_name),
                allow_overwrite=True,
                db_lock=db_lock,
                post_stage_hook=post_stage_hook,
            )

        outcome = await coordinator.execute_restore(
            request,
            restore_fn=_do_restore,
            replaces_config=True,
            restored_config_toml=state.config_files.get("config.toml"),
        )
        if outcome.new_session is not None:
            set_session_cookie(response, outcome.reloaded_config, outcome.new_session)
        return _format_restore_response(
            kind="encrypted-full",
            source_name=source_name,
            outcome=outcome,
        )


@router.get("/api/settings/diagnostics", response_model=DiagnosticsResponse, tags=["settings"])
def get_diagnostics_api(
    request: Request,
    conn: RealDbDep,
    lines: Annotated[int, Query(ge=1, le=1500)] = 200,
) -> DiagnosticsResponse:
    real_cfg = get_real_config(request)
    require_full_session(request, conn, real_cfg, touch=False)
    launch_mode = str(getattr(request.app.state, "launch_mode", "web"))
    data_mode = str(request.app.state.data_mode.current_mode())
    log_file = getattr(request.app.state, "log_file", None)
    payload = build_diagnostics_payload(
        real_cfg,
        launch_mode=launch_mode,
        data_mode=data_mode,
        log_file=log_file,
        lines=lines,
    )
    return DiagnosticsResponse(**payload)


@router.get("/api/settings/diagnostics/download", tags=["settings"])
def download_diagnostics_api(
    request: Request,
    conn: RealDbDep,
    lines: Annotated[int, Query(ge=1, le=1500)] = 1000,
) -> PlainTextResponse:
    real_cfg = get_real_config(request)
    require_full_session(request, conn, real_cfg, touch=False)
    launch_mode = str(getattr(request.app.state, "launch_mode", "web"))
    data_mode = str(request.app.state.data_mode.current_mode())
    log_file = getattr(request.app.state, "log_file", None)
    text = build_diagnostics_text(
        real_cfg,
        launch_mode=launch_mode,
        data_mode=data_mode,
        log_file=log_file,
        lines=lines,
    )
    filename = f"chavanni-diagnostics-{today_ist().isoformat()}.txt"
    return PlainTextResponse(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _recipe_dto(recipe, enabled: bool) -> BrokerRecipeDto:
    return BrokerRecipeDto(
        id=recipe.id,
        name=recipe.name,
        broker=recipe.broker,
        report_name=recipe.report_name,
        status=recipe.status,
        source=recipe.source,
        file_kind=recipe.file_kind,
        kind=recipe.kind,
        download_hint=recipe.download_hint,
        enabled=enabled,
        columns=list(recipe.columns),
        created_at=recipe.created_at,
    )


@router.get("/api/settings/recipes", response_model=list[BrokerRecipeDto], tags=["settings"])
def list_broker_recipes_api(request: Request, conn: DbDep) -> list[BrokerRecipeDto]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg, touch=False)
    return [_recipe_dto(r, enabled) for r, enabled in list_all_recipes(conn)]


@router.post("/api/settings/recipes", response_model=BrokerRecipeDto, tags=["settings"])
def upload_broker_recipe_api(
    request: Request,
    conn: DbDep,
    file: Annotated[UploadFile, File()],
) -> BrokerRecipeDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    raw = file.file.read(MAX_RECIPE_BYTES + 1)
    if len(raw) > MAX_RECIPE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Recipe file exceeds the {MAX_RECIPE_BYTES // 1024} KB limit.",
        )
    try:
        recipe, enabled = install_user_recipe(conn, raw)
    except RecipeAlreadyExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (RecipeBundledCollisionError, RecipeValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _recipe_dto(recipe, enabled)


@router.patch(
    "/api/settings/recipes/{recipe_id}",
    response_model=BrokerRecipeDto,
    tags=["settings"],
)
def update_broker_recipe_api(
    recipe_id: str,
    body: BrokerRecipeUpdateRequest,
    request: Request,
    conn: DbDep,
) -> BrokerRecipeDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        recipe, enabled = set_recipe_enabled(conn, recipe_id, body.enabled)
    except RecipeNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RecipeValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _recipe_dto(recipe, enabled)


@router.delete(
    "/api/settings/recipes/{recipe_id}",
    response_model=BrokerRecipeDeleteResponse,
    tags=["settings"],
)
def delete_broker_recipe_api(
    recipe_id: str,
    request: Request,
    conn: DbDep,
) -> BrokerRecipeDeleteResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        delete_user_recipe(conn, recipe_id)
    except RecipeNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RecipeValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return BrokerRecipeDeleteResponse(deleted=True, id=recipe_id)
