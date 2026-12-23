"""Background job routes."""

from __future__ import annotations

import logging
from datetime import date

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)

from chavanni.core.jobs import JOBS, run_corporate_actions_backfill_job, run_job
from chavanni.web.auth import (
    require_full_session,
)
from chavanni.web.routes.common import (
    DbDep,
    get_config,
)
from chavanni.web.schemas import (
    CorporateActionBackfillRequest,
    JobRunDto,
)

log = logging.getLogger(__name__)


router = APIRouter()


@router.get("/api/jobs", response_model=list[JobRunDto], tags=["jobs"])
def list_jobs(request: Request, conn: DbDep) -> list[JobRunDto]:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    rows = conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT 40").fetchall()
    return [
        JobRunDto(
            id=r["id"],
            job_name=r["job_name"],
            status=r["status"],
            started_at=r["started_at"],
            finished_at=r["finished_at"],
            summary=r["summary"] or "{}",
            error=r["error"],
        )
        for r in rows
    ]


@router.post("/api/jobs/{job_name}/run", tags=["jobs"])
def trigger_job(job_name: str, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    if job_name not in JOBS:
        raise HTTPException(status_code=404, detail=f"Unknown job '{job_name}'.")
    if cfg.sample_mode and job_name not in ("backup", "run-plugins"):
        raise HTTPException(
            status_code=400,
            detail="Feeds and sync jobs do not run for sample data. Sample mode makes no network requests.",
        )
    try:
        coordinator = getattr(request.app.state, "restore_coordinator", None)
        if coordinator is not None:
            with coordinator.track_job():
                res = run_job(cfg, job_name)
        else:
            res = run_job(cfg, job_name)
    except HTTPException:
        raise
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"job_name": res.job_name, "status": res.status, "summary": res.summary}


@router.post("/api/jobs/sync-corporate-actions/backfill", tags=["jobs"])
def backfill_corporate_actions(
    body: CorporateActionBackfillRequest,
    request: Request,
    conn: DbDep,
) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    if cfg.sample_mode:
        raise HTTPException(
            status_code=400,
            detail="Feeds and sync jobs do not run for sample data. Sample mode makes no network requests.",
        )
    try:
        start_d = date.fromisoformat(body.start_date.strip())
        end_d = date.fromisoformat(body.end_date.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="start_date and end_date must be YYYY-MM-DD."
        ) from exc
    try:
        coordinator = getattr(request.app.state, "restore_coordinator", None)
        if coordinator is not None:
            with coordinator.track_job():
                res = run_corporate_actions_backfill_job(cfg, start_d, end_d, max_span_days=366)
        else:
            res = run_corporate_actions_backfill_job(cfg, start_d, end_d, max_span_days=366)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"job_name": res.job_name, "status": res.status, "summary": res.summary}
