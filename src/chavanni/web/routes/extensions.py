"""Sandboxed WASM plugin management routes for Settings → Extensions."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, Request, UploadFile

from chavanni.core.extensions.manifest import MAX_ZIP_BYTES
from chavanni.core.extensions.plugins import (
    PluginError,
    install_user_plugin_zip,
    list_plugins_with_state,
    preview_plugin_on_sample,
    run_plugin_now,
    set_plugins_global_enabled,
    toggle_plugin,
    uninstall_user_plugin,
    update_plugin_settings,
)
from chavanni.web.auth import require_full_session
from chavanni.web.routes.common import DbDep, get_config
from chavanni.web.schemas import (
    PluginActionResponse,
    PluginDto,
    PluginGlobalToggleRequest,
    PluginGlobalToggleResponse,
    PluginPreviewRequest,
    PluginPreviewResponse,
    PluginRunOutcomeDto,
    PluginSettingsRequest,
    PluginsListResponse,
    PluginToggleRequest,
)

router = APIRouter()


def _outcome_dto(outcome) -> PluginRunOutcomeDto | None:
    if outcome is None:
        return None
    raw = asdict(outcome)
    raw.pop("logs", None)
    return PluginRunOutcomeDto.model_validate(raw)


@router.get(
    "/api/extensions/plugins",
    response_model=PluginsListResponse,
    tags=["extensions"],
)
def list_plugins(request: Request, conn: DbDep) -> PluginsListResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    return PluginsListResponse.model_validate(list_plugins_with_state(conn))


@router.post(
    "/api/extensions/plugins/global",
    response_model=PluginGlobalToggleResponse,
    tags=["extensions"],
)
def toggle_plugins_global(
    body: PluginGlobalToggleRequest,
    request: Request,
    conn: DbDep,
) -> PluginGlobalToggleResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    enabled = set_plugins_global_enabled(conn, body.enabled)
    return PluginGlobalToggleResponse(plugins_enabled=enabled)


@router.post(
    "/api/extensions/plugins/upload",
    response_model=PluginDto,
    tags=["extensions"],
)
async def upload_plugin_zip(
    request: Request,
    conn: DbDep,
    file: Annotated[UploadFile, File(...)],
) -> PluginDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    raw = await file.read(MAX_ZIP_BYTES + 1)
    if len(raw) > MAX_ZIP_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Plugin archive exceeds {MAX_ZIP_BYTES // (1024 * 1024)} MiB limit.",
        )
    try:
        installed = install_user_plugin_zip(conn, raw)
    except PluginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return PluginDto.model_validate(installed)


@router.post(
    "/api/extensions/plugins/{plugin_id}/preview",
    response_model=PluginPreviewResponse,
    tags=["extensions"],
)
def preview_plugin(
    plugin_id: str,
    request: Request,
    conn: DbDep,
    body: PluginPreviewRequest | None = None,
) -> PluginPreviewResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        result = preview_plugin_on_sample(
            conn,
            plugin_id,
            settings_override=body.settings if body is not None else None,
        )
    except PluginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return PluginPreviewResponse.model_validate(result)


@router.post(
    "/api/extensions/plugins/{plugin_id}/toggle",
    response_model=PluginActionResponse,
    tags=["extensions"],
)
def toggle_one_plugin(
    plugin_id: str,
    body: PluginToggleRequest,
    request: Request,
    conn: DbDep,
) -> PluginActionResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        plugin_dict, outcome = toggle_plugin(conn, cfg, plugin_id, enabled=body.enabled)
    except PluginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return PluginActionResponse(
        plugin=PluginDto.model_validate(plugin_dict),
        run=_outcome_dto(outcome),
    )


@router.post(
    "/api/extensions/plugins/{plugin_id}/settings",
    response_model=PluginActionResponse,
    tags=["extensions"],
)
def save_plugin_settings(
    plugin_id: str,
    body: PluginSettingsRequest,
    request: Request,
    conn: DbDep,
) -> PluginActionResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        plugin_dict, outcome = update_plugin_settings(
            conn, cfg, plugin_id, settings=body.settings
        )
    except PluginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return PluginActionResponse(
        plugin=PluginDto.model_validate(plugin_dict),
        run=_outcome_dto(outcome),
    )


@router.post(
    "/api/extensions/plugins/{plugin_id}/run",
    response_model=PluginActionResponse,
    tags=["extensions"],
)
def run_one_plugin(
    plugin_id: str,
    request: Request,
    conn: DbDep,
) -> PluginActionResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        plugin_dict, outcome = run_plugin_now(conn, cfg, plugin_id)
    except PluginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return PluginActionResponse(
        plugin=PluginDto.model_validate(plugin_dict),
        run=_outcome_dto(outcome),
    )


@router.delete(
    "/api/extensions/plugins/{plugin_id}",
    tags=["extensions"],
)
def remove_user_plugin(
    plugin_id: str,
    request: Request,
    conn: DbDep,
) -> dict[str, str]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        uninstall_user_plugin(conn, plugin_id)
    except PluginError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"removed": plugin_id}
