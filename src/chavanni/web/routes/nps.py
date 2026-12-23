"""NPS accounts, contributions, scheme changes, charges and hand-entered NAVs."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, DecimalException, localcontext

from fastapi import APIRouter, HTTPException, Query, Request

from chavanni.core.db.connect import write_tx
from chavanni.core.ledger.engine import compute_holdings
from chavanni.core.ledger.mutations import (
    ShortfallRequiredError,
    check_event_decimal_bounds,
    parse_event_date,
    parse_event_decimal,
)
from chavanni.core.ledger.save_keys import (
    SaveKeyConflict,
    SaveKeyGone,
    clean_save_key,
    find_event_rows,
    fingerprint_request_body,
    require_event_rows_active,
    with_save_meta,
)
from chavanni.core.nps import (
    NPS_TAX_NOTE,
    NpsValidationError,
    find_or_create_nps_account,
    normalize_nps_tier,
    normalize_pran,
    parse_nps_nav,
    record_nps_charge,
    record_nps_contribution,
    record_nps_scheme_change,
    set_nps_nav,
)
from chavanni.core.secrets import mask_pran
from chavanni.core.settings import get_app_settings, set_app_settings
from chavanni.web.auth import require_full_session
from chavanni.web.presenters import (
    _event_dto,
    _holding_dto,
    _scope_pan,
    _staleness_limits,
)
from chavanni.web.routes.common import (
    DbDep,
    get_config,
    get_ledger_cache,
    schedule_price_refresh_if_needed,
)
from chavanni.web.schemas import (
    NpsAccountCreateRequest,
    NpsAccountDto,
    NpsChargeRequest,
    NpsContributionRequest,
    NpsNavFeedRequest,
    NpsNavFeedResponse,
    NpsNavRequest,
    NpsSchemeChangeRequest,
    NpsSummaryResponse,
)

router = APIRouter()

_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")


def _pan(value: str) -> str:
    pan = str(value or "").strip().upper()
    if not _PAN_RE.match(pan):
        raise HTTPException(status_code=400, detail="PAN must match format ABCDE1234F.")
    return pan


def _ensure_pan(conn, pan: str, now: str) -> None:
    from chavanni.core.pans import ensure_pan

    ensure_pan(conn, pan, now)


def _resolve_nps_account(
    conn, pan: str, account_id: int | None, pran: str | None
) -> tuple[str, str | None]:
    """Return (PRAN, tier) from an account id when given, else from the request's PRAN."""
    if account_id is None:
        if not pran:
            raise HTTPException(status_code=400, detail="PRAN or account_id is required.")
        return pran, None
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
    if row is None or str(row["kind"]) != "nps" or row["status"] != "active":
        raise HTTPException(status_code=404, detail="NPS account not found.")
    from chavanni.core.pans import decrypt_pan_value

    if row["owner_pan"] and str(decrypt_pan_value(conn, row["owner_pan"]) or "").upper() != pan:
        raise HTTPException(status_code=400, detail="That NPS account belongs to another PAN.")
    tier = "I" if str(row["institution"]).strip().lower().endswith("tier i") else "II"
    return str(row["external_id"]), tier


def _account_dto(conn, row) -> NpsAccountDto:
    tier = "I" if str(row["institution"]).strip().lower().endswith("tier i") else "II"
    from chavanni.core.account_labels import account_label

    return NpsAccountDto(
        id=int(row["id"]),
        owner_pan=str(__import__("chavanni.core.pans", fromlist=["decrypt_pan_value"]).decrypt_pan_value(conn, row["owner_pan"]) or ""),
        institution=str(row["institution"]),
        tier=tier,
        pran_masked=mask_pran(str(row["external_id"])),
        locked=tier == "I",
        label=account_label(row["institution"], row["external_id"], "nps"),
    )


@router.get("/api/nps/summary", response_model=NpsSummaryResponse, tags=["portfolio"])
def get_nps_summary(
    request: Request,
    conn: DbDep,
    pan_id: str | None = Query(default=None),
) -> NpsSummaryResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    pan = _scope_pan(conn, pan_id)
    ledger_cache = get_ledger_cache(request)
    ledger = ledger_cache.get()
    staleness = _staleness_limits(conn, cfg)
    prefs = get_app_settings(conn)

    def key_check():
        current = get_app_settings(conn)
        return (
            "nps-summary",
            pan,
            tuple(sorted(_staleness_limits(conn, cfg).items())),
            current.get("nps_nav_feed_enabled", "false"),
        )

    key = (
        "nps-summary",
        pan,
        tuple(sorted(staleness.items())),
        prefs.get("nps_nav_feed_enabled", "false"),
    )

    def build() -> NpsSummaryResponse:
        rep = ledger_cache.replay(ledger)
        from chavanni.core.ledger.engine import compute_reconcile

        rec_rows = compute_reconcile(ledger, pan=pan or None, bucket="all")
        holdings = [
            _holding_dto(
                ledger,
                h,
                replay=rep,
                reconcile_rows=rec_rows,
                pan=pan or None,
                bucket="all",
                staleness_days=staleness,
            )
            for h in compute_holdings(ledger, rep, pan=pan or None, bucket="all")
            if h.kind == "nps"
        ]
        account_rows = conn.execute(
            "SELECT * FROM accounts WHERE kind = 'nps' AND status = 'active' ORDER BY institution, id"
        ).fetchall()
        from chavanni.core.pans import decrypt_pan_value

        accounts = [
            _account_dto(conn, r)
            for r in account_rows
            if pan is None or str(decrypt_pan_value(conn, r["owner_pan"]) or "").upper() == pan
        ]
        events = []
        for ev in reversed(ledger.events):
            acc = ledger.accounts.get(ev.account_id)
            inst = ledger.instruments.get(ev.instrument_id)
            if acc is None or inst is None or inst.kind != "nps":
                continue
            if pan and acc.owner_pan != pan:
                continue
            events.append(_event_dto(ledger, ev))
            if len(events) >= 200:
                break
        return NpsSummaryResponse(
            accounts=accounts,
            holdings=holdings,
            events=events,
            tax_note=NPS_TAX_NOTE,
            nav_feed_enabled=prefs.get("nps_nav_feed_enabled", "false") == "true",
        )

    return ledger_cache.derived(ledger, key, build, key_check=key_check)


@router.post("/api/nps/accounts", response_model=NpsAccountDto, tags=["portfolio"])
def add_nps_account(body: NpsAccountCreateRequest, request: Request, conn: DbDep) -> NpsAccountDto:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        pan = _pan(body.pan)
        pran = normalize_pran(body.pran)
        tier = normalize_nps_tier(body.tier)
    except (NpsValidationError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        raise HTTPException(status_code=400, detail=detail) from exc
    now = datetime.now(UTC).isoformat()
    try:
        with write_tx(conn):
            _ensure_pan(conn, pan, now)
            account_id = find_or_create_nps_account(
                conn, pan=pan, pran=pran, tier=tier, now=now
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    assert row is not None
    return _account_dto(conn, row)


def _save_key_and_fp(body, request: Request, conn) -> tuple[str | None, str | None]:
    require_full_session(request, conn, get_config(request))
    try:
        key = clean_save_key(body.save_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    fp = fingerprint_request_body(body) if key else None
    return key, fp


def _replay_event_save(conn, save_key: str | None, save_fp: str | None):
    if not save_key:
        return None
    try:
        rows = find_event_rows(conn, save_key, save_fp or "")
        if not rows:
            return None
        require_event_rows_active(conn, rows)
    except SaveKeyConflict as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SaveKeyGone as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    import json

    first = rows[0]
    detail = json.loads(first["detail"] or "{}")
    reply = dict(detail.get("save_reply") or {})
    if "from_event_id" in reply or any(
        str(r["event_type"]) == "TRANSFER_IN" for r in rows
    ):
        out_row = next((r for r in rows if r["event_type"] == "TRANSFER_OUT"), None)
        in_row = next((r for r in rows if r["event_type"] == "TRANSFER_IN"), None)
        if out_row is not None:
            reply["from_event_id"] = int(out_row["id"])
        if in_row is not None:
            reply["to_event_id"] = int(in_row["id"])
        return reply
    reply["event_id"] = int(first["id"])
    return reply


@router.post("/api/nps/contributions", tags=["portfolio"])
def add_nps_contribution(body: NpsContributionRequest, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    save_key, save_fp = _save_key_and_fp(body, request, conn)
    try:
        pan = _pan(body.pan)
        pran_value, account_tier = _resolve_nps_account(
            conn, pan, body.account_id, body.pran
        )
        tier_value = body.tier or account_tier
        if not tier_value:
            raise HTTPException(status_code=400, detail="NPS tier is required.")
        trade_d = parse_event_date(body.trade_date)
        qty = parse_event_decimal("quantity", body.quantity)
        price = parse_nps_nav(body.price)
        fees = parse_event_decimal("fees", (body.fees or "0").strip() or "0")
        amount_text = (body.amount or "").strip()
        if amount_text:
            amount = parse_event_decimal("amount", amount_text)
        else:
            with localcontext() as ctx:
                ctx.prec = 60
                amount = (qty * price).quantize(Decimal("0.01"))
        amount = check_event_decimal_bounds("amount", amount)
    except (ValueError, DecimalException) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    now = datetime.now(UTC).isoformat()
    try:
        with write_tx(conn):
            replay = _replay_event_save(conn, save_key, save_fp)
            if replay is not None:
                return replay
            _ensure_pan(conn, pan, now)
            result = record_nps_contribution(
                conn,
                pan=pan,
                pran=pran_value,
                tier=tier_value,
                scheme_code=body.scheme_code,
                pension_fund_manager=body.pension_fund_manager,
                asset_class=body.asset_class,
                name=body.name,
                trade_date=trade_d,
                quantity=qty,
                price=price,
                amount=amount,
                fees=fees,
                employee_amount=body.employee_amount,
                employer_amount=body.employer_amount,
                voluntary_amount=body.voluntary_amount,
                now=now,
                save_meta=with_save_meta({}, save_key, save_fp) if save_key else None,
            )
    except ShortfallRequiredError as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_price_refresh_if_needed(cfg, conn)
    return result


@router.post("/api/nps/scheme-changes", tags=["portfolio"])
def add_nps_scheme_change(body: NpsSchemeChangeRequest, request: Request, conn: DbDep) -> dict:
    cfg = get_config(request)
    save_key, save_fp = _save_key_and_fp(body, request, conn)
    try:
        pan = _pan(body.pan)
        pran_value, _account_tier = _resolve_nps_account(
            conn, pan, body.account_id, body.pran
        )
        trade_d = parse_event_date(body.trade_date)
        out_text = body.units_out.strip()
        in_text = body.units_in.strip()
        if not out_text or not in_text:
            raise HTTPException(
                status_code=400,
                detail="Both units_out (units leaving) and units_in (units arriving) are required.",
            )
        units_out = parse_event_decimal("units_out", out_text)
        units_in = parse_event_decimal("units_in", in_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    now = datetime.now(UTC).isoformat()
    try:
        with write_tx(conn):
            replay = _replay_event_save(conn, save_key, save_fp)
            if replay is not None:
                return replay
            _ensure_pan(conn, pan, now)
            result = record_nps_scheme_change(
                conn,
                pan=pan,
                pran=pran_value,
                from_instrument_id=int(body.from_instrument_id),
                trade_date=trade_d,
                units_out=units_out,
                units_in=units_in,
                to_scheme_code=body.to_scheme_code,
                to_pension_fund_manager=body.to_pension_fund_manager,
                to_asset_class=body.to_asset_class,
                to_tier=body.to_tier,
                to_name=body.to_name,
                now=now,
                confirm_shortfall=bool(body.confirm_shortfall),
                save_meta=with_save_meta({}, save_key, save_fp) if save_key else None,
            )
    except ShortfallRequiredError as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_price_refresh_if_needed(cfg, conn)
    return result


@router.post("/api/nps/charges", tags=["portfolio"])
def add_nps_charge(body: NpsChargeRequest, request: Request, conn: DbDep) -> dict:
    save_key, save_fp = _save_key_and_fp(body, request, conn)
    try:
        pan = _pan(body.pan)
        pran_value, _account_tier = _resolve_nps_account(
            conn, pan, body.account_id, body.pran
        )
        trade_d = parse_event_date(body.trade_date)
        units = parse_event_decimal("quantity", body.quantity)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    now = datetime.now(UTC).isoformat()
    try:
        with write_tx(conn):
            replay = _replay_event_save(conn, save_key, save_fp)
            if replay is not None:
                return replay
            _ensure_pan(conn, pan, now)
            result = record_nps_charge(
                conn,
                pan=pan,
                pran=pran_value,
                instrument_id=int(body.instrument_id),
                trade_date=trade_d,
                units=units,
                now=now,
                confirm_shortfall=bool(body.confirm_shortfall),
                save_meta=with_save_meta({}, save_key, save_fp) if save_key else None,
            )
    except ShortfallRequiredError as exc:
        raise HTTPException(status_code=409, detail=exc.detail()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@router.post("/api/nps/nav-feed", response_model=NpsNavFeedResponse, tags=["portfolio"])
def set_nps_nav_feed(
    body: NpsNavFeedRequest, request: Request, conn: DbDep
) -> NpsNavFeedResponse:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    updated = set_app_settings(
        conn, {"nps_nav_feed_enabled": "true" if body.enabled else "false"}, config=cfg
    )
    return NpsNavFeedResponse(enabled=updated.get("nps_nav_feed_enabled") == "true")


def _nav_payload(
    conn, instrument_id: int, nav_day
) -> dict:
    price_row = conn.execute(
        """
        SELECT price, source FROM prices
        WHERE instrument_id = ? AND as_of = ?
        ORDER BY CASE source
            WHEN 'amfi_nav' THEN 3
            WHEN 'nse_bhavcopy' THEN 3
            WHEN 'protean_nps_nav' THEN 3
            WHEN 'mfapi_nifty50_tri' THEN 2
            ELSE 1
        END ASC, source ASC
        LIMIT 1
        """,
        (int(instrument_id), nav_day.isoformat()),
    ).fetchone()
    if price_row is None:
        raise HTTPException(status_code=404, detail="No NAV is recorded for that date.")
    return {
        "instrument_id": int(instrument_id),
        "as_of": nav_day.isoformat(),
        "price": format(Decimal(str(price_row["price"])), "f"),
        "source": str(price_row["source"]),
    }


@router.get("/api/nps/nav", tags=["portfolio"])
def get_nps_nav_by_scheme(
    request: Request,
    conn: DbDep,
    scheme_code: str = Query(description="NPS scheme code."),
    tier: str = Query(description="NPS tier I or II."),
    as_of: str = Query(description="NAV date, YYYY-MM-DD."),
) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        nav_day = parse_event_date(as_of, field_name="as_of")
        code = str(scheme_code or "").strip().upper()
        clean_tier = normalize_nps_tier(tier)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from chavanni.core.nps import nps_details_from_metadata

    found: int | None = None
    for row in conn.execute("SELECT * FROM instruments WHERE kind = 'nps' ORDER BY id"):
        try:
            import json

            meta = json.loads(row["metadata"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        details = nps_details_from_metadata(
            meta if isinstance(meta, dict) else {},
            ticker=row["ticker"],
            amc=row["amc"],
        )
        if (
            details is not None
            and details.scheme_code == code
            and details.tier == clean_tier
        ):
            found = int(row["id"])
            break
    if found is None:
        raise HTTPException(status_code=404, detail="NPS scheme not found.")
    return _nav_payload(conn, found, nav_day)


@router.get("/api/nps/schemes/{instrument_id}/nav", tags=["portfolio"])
def get_nps_nav(
    instrument_id: int,
    request: Request,
    conn: DbDep,
    as_of: str = Query(description="NAV date, YYYY-MM-DD."),
) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        nav_day = parse_event_date(as_of, field_name="as_of")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    row = conn.execute(
        "SELECT id, kind FROM instruments WHERE id = ?", (int(instrument_id),)
    ).fetchone()
    if row is None or str(row["kind"]) != "nps":
        raise HTTPException(status_code=404, detail="NPS scheme not found.")
    return _nav_payload(conn, int(instrument_id), nav_day)


@router.post("/api/nps/schemes/{instrument_id}/nav", tags=["portfolio"])
def set_manual_nps_nav(
    instrument_id: int, body: NpsNavRequest, request: Request, conn: DbDep
) -> dict:
    cfg = get_config(request)
    require_full_session(request, conn, cfg)
    try:
        as_of = parse_event_date(body.as_of, field_name="as_of")
        price = parse_nps_nav(body.price)
        set_nps_nav(conn, instrument_id=int(instrument_id), as_of=as_of, nav=price)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "instrument_id": int(instrument_id),
        "as_of": as_of.isoformat(),
        "price": format(price, "f"),
        "source": "manual",
    }
