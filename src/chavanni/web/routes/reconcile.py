"""Reconciliation routes."""

from __future__ import annotations

import logging

from fastapi import (
    APIRouter,
    Query,
    Request,
)

from chavanni.core.ledger.engine import (
    compute_reconcile,
)
from chavanni.core.ledger.quality import (
    reconcile_row_quality,
)
from chavanni.core.ledger.settlement import find_possible_double_counts
from chavanni.web.auth import (
    require_full_session,
)
from chavanni.web.presenters import (
    _pan_id_for,
    _quality_dto,
    _s,
    _scope_pan,
)
from chavanni.web.routes.common import (
    DbDep,
    get_config,
    get_ledger_cache,
)
from chavanni.web.schemas import (
    PossibleDoubleCountDto,
    ReconcileAccountPartDto,
    ReconcileRowDto,
)

log = logging.getLogger(__name__)


router = APIRouter()


@router.get("/api/reconcile", response_model=list[ReconcileRowDto], tags=["reconcile"])
def get_reconcile(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
    bucket: str = Query(default="all"),
) -> list[ReconcileRowDto]:
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    key = ("reconcile", pan, bucket)
    rows = ledger_cache.derived(
        ledger, key, lambda: compute_reconcile(ledger, pan=pan or None, bucket=bucket)
    )
    return [
        ReconcileRowDto(
            quality=_quality_dto(
                reconcile_row_quality(
                    r, ledger=ledger, pan_id=_pan_id_for(ledger, r.owner_pan)
                ),
                pan_id=_pan_id_for(ledger, r.owner_pan),
            ),
            account_id=r.account_id,
            account_label=r.account_label,
            owner_pan=r.owner_pan,
            instrument_id=r.instrument_id,
            instrument_name=r.instrument_name,
            isin=r.isin,
            as_of=r.as_of.isoformat(),
            source_kind=r.source_kind,
            reported_units=f"{r.reported_units:.4f}",
            computed_units=f"{r.computed_units:.4f}",
            diff_units=f"{r.diff_units:.4f}",
            reported_value=_s(r.reported_value),
            status=r.status,
            scope=r.scope,
            breakdown=[
                ReconcileAccountPartDto(
                    account_label=pt.account_label,
                    computed_units=f"{pt.computed_units:.4f}",
                    reported_units=(
                        f"{pt.reported_units:.4f}" if pt.reported_units is not None else None
                    ),
                    as_of=pt.as_of.isoformat() if pt.as_of is not None else None,
                )
                for pt in r.breakdown
            ],
            note=r.note,
            transcribed_by_agent=r.transcribed_by_agent,
            corporate_action_hint=r.corporate_action_hint,
        )
        for r in rows
    ]


@router.get(
    "/api/reconcile/possible-double-counts",
    response_model=list[PossibleDoubleCountDto],
    tags=["reconcile"],
)
def get_possible_double_counts(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
) -> list[PossibleDoubleCountDto]:
    """Shares counted twice: broker trades plus a depository row that the trades already explain.

    Report only; nothing is changed.
    """
    cfg = get_config(request)
    ledger_cache = get_ledger_cache(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger = ledger_cache.get()
    found = ledger_cache.derived(
        ledger, ("double-counts",), lambda: find_possible_double_counts(ledger)
    )
    return [
        PossibleDoubleCountDto(
            instrument_id=f.instrument_id,
            instrument_name=f.instrument_name,
            isin=f.isin,
            units=f"{f.units:.4f}",
            depository_event_ids=list(f.depository_event_ids),
            depository_import_ids=list(f.depository_import_ids),
            broker_event_ids=list(f.broker_event_ids),
            depository_accounts=list(f.depository_accounts),
            broker_accounts=list(f.broker_accounts),
        )
        for f in found
        if not pan or f.pan == pan
    ]
