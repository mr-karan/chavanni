"""Depository (CDSL) group snapshots, matching helpers and skip-row selection (issue #14).

Settlement itself is derived at read time by `core/ledger/settlement.py`. Preview no longer computes
its own holdings arithmetic: it runs the real import transaction inside a SAVEPOINT (once with
every group answered "add", once with "skip"), takes a per-(PAN, instrument) snapshot at one fixed
date (`today_ist()`), and rolls the transaction back. Commit does the same writes, takes the
snapshot again before COMMIT, and rolls back if it differs from the preview for the chosen answer.

This module only holds the snapshot builder and the deterministic helper that decides which
incoming depository rows a "skip" answer keeps (rows fully settled by broker trades without
changing any stored depository row). It never writes to the ledger.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.ingest.models import GroupSnapshot, ParsedEvent
from chavanni.core.ledger.models import (
    ZERO,
    Account,
    Ledger,
    LedgerEvent,
)
from chavanni.core.ledger.quality import is_bonus_credit, normalize_demat_id
from chavanni.core.ledger.settlement import (
    DEPOSITORY_ACCOUNT_KINDS,
    DEPOSITORY_TXN_KEY,
    KIND_MARKET,
    KIND_OFF_MARKET,
    USER_ADDED_KEY,
    Allocation,
    BrokerTrade,
    RowMatch,
    classify_narration,
    depository_event_identity,
    depository_order_key,
    depository_row_of,
    is_depository_row,
    is_market_sale,
    match_live_events,
    match_settlements,
)

BROKER_EVENT_TYPES = frozenset({"BUY", "SELL"})
DEPOSITORY_EVENT_TYPES = frozenset({"TRANSFER_IN", "TRANSFER_OUT"})

# Preview question kinds.
QUESTION_CREDIT = "credit"
QUESTION_BONUS = "bonus"
QUESTION_DEBIT = "debit"
QUESTION_MARKET_SALE = "market_sale"


@dataclass(frozen=True, slots=True)
class IncomingRow:
    """A row of the file being imported, with the PAN and instrument it resolves to."""

    row_index: int
    event: ParsedEvent
    pan: str | None
    instrument_id: int | None
    account_identity: tuple[str, str, str]
    instrument_name: str = ""
    isin: str | None = None
    instrument_kind: str = ""

    @property
    def account_label(self) -> str:
        _, institution, external_id = self.account_identity
        return format_account_label(institution, external_id)


@dataclass(frozen=True, slots=True)
class StoredSettlement:
    """A depository row already in the ledger that incoming broker trades now settle."""

    event: LedgerEvent
    account_label: str
    allocations: tuple[Allocation, ...]
    remainder: Decimal
    reason: str

    @property
    def settled(self) -> Decimal:
        return sum((a.quantity for a in self.allocations), ZERO)


@dataclass(slots=True)
class LiveState:
    """Live source rows, accounts, settlement matches and account labels loaded together."""

    events_by_id: dict[int, LedgerEvent]
    accounts: dict[int, Account]
    matches: dict[int, RowMatch]
    labels: dict[int, str]


@dataclass(slots=True)
class CapturedState:
    """Per-group snapshots plus the matching live source state they were built from."""

    snapshots: dict[str, GroupSnapshot]
    live: LiveState


def trade_text(
    allocs: Sequence[Allocation],
    events_by_id: Mapping[int, LedgerEvent],
    labels: Mapping[int, str],
) -> str:
    parts: list[str] = []
    for a in allocs:
        where_labels = sorted(
            {
                labels[events_by_id[ref].account_id]
                for ref in a.refs
                if ref in events_by_id and events_by_id[ref].account_id in labels
            }
        )
        where = f" ({', '.join(where_labels)})" if where_labels else ""
        parts.append(f"net {a.side} of {a.quantity:f} on {a.trade_date.isoformat()}{where}")
    return "; ".join(parts)


def qty_text(q: Decimal) -> str:
    return format(q.normalize(), "f")


def dec_text(val: Decimal) -> str:
    return qty_text(val)


def opt_dec_text(val: Decimal | None) -> str:
    return "" if val is None else qty_text(val)


def question_kind_for(ev: ParsedEvent) -> str:
    if ev.event_type == "TRANSFER_IN":
        return QUESTION_BONUS if is_bonus_credit(ev.detail) else QUESTION_CREDIT
    if is_market_sale(ev.event_type, ev.detail):
        return QUESTION_MARKET_SALE
    return QUESTION_DEBIT


def group_question_kind(
    dep_rows: Sequence[IncomingRow], dropped: Sequence[IncomingRow]
) -> str:
    rows = list(dropped) or list(dep_rows)
    if rows and all(
        r.event.event_type == "TRANSFER_IN" and is_bonus_credit(r.event.detail)
        for r in rows
    ):
        return QUESTION_BONUS
    debits = [r for r in rows if r.event.event_type == "TRANSFER_OUT"]
    if debits:
        if any(is_market_sale(r.event.event_type, r.event.detail) for r in debits):
            return QUESTION_MARKET_SALE
        return QUESTION_DEBIT
    return QUESTION_CREDIT


def group_reason(instrument_name: str, question_kind: str, added: Decimal) -> str:
    amount = qty_text(abs(added))
    if added > ZERO:
        head = f"This file adds {amount} units of {instrument_name} that no broker trade explains"
    elif added < ZERO:
        head = f"This file removes {amount} units of {instrument_name} that no broker trade explains"
    else:
        head = f"This file changes {instrument_name} in a way no broker trade explains"
    if question_kind == QUESTION_BONUS:
        tail = "add them (cost ₹0) or skip them."
    elif question_kind == QUESTION_CREDIT:
        tail = "add them (cost unknown) or skip them."
    elif question_kind == QUESTION_MARKET_SALE:
        tail = (
            "add them as a sale with unknown proceeds, left out of capital gains until you import "
            "the broker's tradebook, or skip them."
        )
    else:
        tail = "record them or skip them."
    return f"{head}: {tail}"


def _is_demat_account(acc: Account) -> bool:
    return (
        acc.kind == "demat"
        and (acc.institution or "").strip().upper() in ("CDSL", "NSDL")
        and acc.status == "active"
        and acc.superseded_by is None
    )


def own_demat_credit_sources(
    incoming_rows: Sequence[IncomingRow], accounts: Mapping[int, Account]
) -> dict[int, Account]:
    """Incoming off-market credits whose counter-party BO id is the same person's own demat."""
    by_bo: dict[tuple[str, str], Account] = {}
    for acc in accounts.values():
        if not acc.owner_pan or not _is_demat_account(acc):
            continue
        number = normalize_demat_id(acc.external_id)
        if number:
            by_bo.setdefault((acc.owner_pan.strip().upper(), number), acc)
    out: dict[int, Account] = {}
    for row in incoming_rows:
        ev = row.event
        if ev.event_type != "TRANSFER_IN" or not row.pan:
            continue
        detail = ev.detail if isinstance(ev.detail, dict) else {}
        if is_bonus_credit(detail) or classify_narration(detail) != KIND_OFF_MARKET:
            continue
        raw = str(detail.get("counter_bo_id") or "").strip()
        if not raw:
            continue
        counter = normalize_demat_id(raw)
        if not counter or counter == normalize_demat_id(row.account_identity[2]):
            continue
        source = by_bo.get((row.pan.strip().upper(), counter))
        if source is not None:
            out[row.row_index] = source
    return out


def _leaves_by_transfer(ev: LedgerEvent) -> bool:
    """A transfer out that isn't the delivery of a sale."""
    if ev.event_type != "TRANSFER_OUT":
        return False
    return not is_depository_row(ev) or classify_narration(ev.detail) != KIND_MARKET


def own_demat_held_units(
    ledger: Ledger | None,
    credits: Sequence[tuple[int, date, Decimal]],
    instrument_id: int,
) -> bool:
    """Whether the records plainly hold the credited units at the own demats that sent them.

    `credits` are (source account, transfer date, units). Only the plain case counts: each source
    demat with its linked brokers held at least what it sent by then, and nothing of this share
    happened to the person since the first transfer day. After a later trade, split or bonus the
    records can't tell whether the credited units are still the ones held, so nothing is suggested.
    Nor when units already left by a transfer: it may be the other side of this one, taken off the
    records before.
    """
    if ledger is None or not credits:
        return False
    from chavanni.core.ledger.account_links import account_links, account_role
    from chavanni.core.ledger.engine import replay_checkpoints

    first_day = min(day for _source, day, _units in credits)
    owners = {ledger.accounts[source].owner_pan for source, _day, _units in credits}
    if any(
        ca.ex_date >= first_day or (ca.allotment_date is not None and ca.allotment_date >= first_day)
        for actions in ledger.corporate_actions.values()
        for ca in actions
    ) or any(
        ledger.accounts[ev.account_id].owner_pan in owners
        and (ev.trade_date >= first_day or _leaves_by_transfer(ev))
        for ev in ledger.events
        if ev.account_id in ledger.accounts
    ):
        return False
    links = account_links(ledger)
    places: dict[int, set[int]] = {source: {source} for source, _day, _units in credits}
    for aid, acc in ledger.accounts.items():
        if acc.status == "active" and acc.superseded_by is None and account_role(acc) == "broker":
            demat = links.demat_of(aid)
            if demat in places:
                places[demat].add(int(aid))
    states = replay_checkpoints(ledger, [first_day])
    for source, accounts in places.items():
        held = sum(
            (
                states[(aid, instrument_id)][0][0]
                for aid in accounts
                if (aid, instrument_id) in states
            ),
            ZERO,
        )
        if held < sum((units for s, _day, units in credits if s == source), ZERO):
            return False
    return True


def own_demat_question_reason(
    instrument_name: str, added: Decimal, source_label: str
) -> str:
    if added >= ZERO:
        head = f"This file adds {qty_text(abs(added))} units of {instrument_name} from your demat {source_label}."
    else:
        head = f"This file removes {qty_text(abs(added))} units of {instrument_name} from your demat {source_label}."
    return (
        f"{head} Skip keeps the units with their cost; Add would count them twice "
        "if they are already in the records."
    )


# --------------------------------------------------------------------------------------
# Loading live source rows and taking per-group snapshots
# --------------------------------------------------------------------------------------


def _account_from_row(r: sqlite3.Row, pan_map: dict[str, str] | None = None) -> Account:
    raw_owner = r["owner_pan"]
    owner = pan_map.get(str(raw_owner), raw_owner) if raw_owner and pan_map else raw_owner
    return Account(
        id=int(r["id"]),
        kind=str(r["kind"]),
        institution=str(r["institution"] or ""),
        external_id=str(r["external_id"] or ""),
        owner_pan=owner,
        holding_pattern=str(r["holding_pattern"] or "single"),
        owner_confirmed_at=r["owner_confirmed_at"],
        status=str(r["status"] or "active"),
        superseded_by=r["superseded_by"],
    )


def load_accounts(conn: sqlite3.Connection) -> dict[int, Account]:
    from chavanni.core.pans import pan_by_db_value

    pan_map = pan_by_db_value(conn)
    accounts: dict[int, Account] = {}
    for r in conn.execute("SELECT * FROM accounts ORDER BY id ASC"):
        acc = _account_from_row(r, pan_map)
        accounts[acc.id] = acc
    return accounts


def _load_live_events(
    conn: sqlite3.Connection,
    instrument_ids: Sequence[int],
    as_of: date,
) -> list[LedgerEvent]:
    ids = sorted({int(i) for i in instrument_ids})
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT le.*
        FROM ledger_events le
        WHERE le.trade_date <= ?
          AND le.instrument_id IN ({placeholders})
          AND le.event_type != 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        ORDER BY le.trade_date ASC, le.id ASC
        """,
        (as_of.isoformat(), *ids),
    ).fetchall()
    events: list[LedgerEvent] = []
    for r in rows:
        try:
            detail = json.loads(r["detail"] or "{}")
        except json.JSONDecodeError:
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        events.append(
            LedgerEvent(
                id=int(r["id"]),
                event_type=r["event_type"],
                account_id=int(r["account_id"]),
                instrument_id=int(r["instrument_id"]),
                trade_date=date.fromisoformat(r["trade_date"]),
                settle_date=date.fromisoformat(r["settle_date"]) if r["settle_date"] else None,
                quantity=Decimal(r["quantity"]),
                price=Decimal(r["price"]),
                amount=Decimal(r["amount"]),
                fees=Decimal(r["fees"]),
                currency=r["currency"],
                related_event_id=r["related_event_id"],
                source_kind=r["source_kind"],
                import_file_id=r["import_file_id"],
                dedup_key=str(r["dedup_key"]),
                occurrence_index=int(r["occurrence_index"]),
                detail=detail,
            )
        )
    return events


def capture_live_state(
    conn: sqlite3.Connection,
    instrument_ids: Sequence[int],
    *,
    as_of: date,
) -> LiveState:
    accounts = load_accounts(conn)
    events = _load_live_events(conn, instrument_ids, as_of)
    labels = {
        aid: format_account_label(acc.institution, acc.external_id, acc.kind) for aid, acc in accounts.items()
    }
    matches = match_live_events(events, accounts)
    return LiveState(
        events_by_id={ev.id: ev for ev in events},
        accounts=accounts,
        matches=matches,
        labels=labels,
    )


def _account_identity(acc: Account) -> tuple[str, str, str]:
    return (
        acc.kind,
        acc.institution,
        acc.external_id,
    )


def _canonical_lot(ledger: Ledger, lot) -> tuple[object, ...]:
    acc = ledger.accounts.get(lot.account_id)
    account = _account_identity(acc) if acc is not None else ("", "", "")
    return (
        *account,
        lot.acq_date.isoformat(),
        lot.event_type,
        dec_text(lot.original_units),
        dec_text(lot.remaining_units),
        dec_text(lot.unit_cost),
        dec_text(lot.remaining_cost),
        dec_text(lot.remaining_fees),
        bool(lot.is_sgb_primary),
        bool(lot.cost_known),
        bool(lot.acquired_known),
        lot.quality_note or "",
        lot.recorded_on.isoformat() if lot.recorded_on else "",
        lot.split_date.isoformat() if lot.split_date else "",
        lot.bonus_action_id if lot.bonus_action_id is not None else "",
        dec_text(lot.bonus_stripping_adjustment),
        lot.bonus_stripping_note or "",
    )


def _canonical_realized_row(row) -> tuple[object, ...]:
    return (
        row.account_label,
        row.instrument_name,
        row.isin or "",
        row.kind,
        row.scheme_basis,
        row.acq_date.isoformat(),
        row.sell_date.isoformat(),
        str(row.holding_days),
        dec_text(row.units),
        dec_text(row.actual_cost),
        opt_dec_text(row.fmv_2018_total),
        bool(row.grandfathered),
        dec_text(row.cost_of_acquisition),
        dec_text(row.sale_consideration),
        dec_text(row.transfer_expenses),
        dec_text(row.stt),
        dec_text(row.gain),
        row.term,
        row.section,
        opt_dec_text(row.tax_rate_pct),
        row.rule_version,
        row.rule_note or "",
        dec_text(row.bonus_stripping_loss_ignored),
        dec_text(row.bonus_stripping_cost_adjustment),
        dec_text(row.bonus_stripping_unallocated_loss),
        row.bonus_stripping_note or "",
    )


def _canonical_incomplete_row(row) -> tuple[object, ...]:
    return (
        row.account_label,
        row.instrument_name,
        row.isin or "",
        row.kind,
        row.scheme_basis,
        row.acq_date.isoformat() if row.acq_date else "",
        row.sell_date.isoformat(),
        "" if row.holding_days is None else str(row.holding_days),
        dec_text(row.units),
        opt_dec_text(row.actual_cost),
        opt_dec_text(row.sale_consideration),
        dec_text(row.transfer_expenses),
        dec_text(row.stt),
        row.term or "",
        row.section or "",
        bool(row.possibly_112a),
        tuple(row.reasons),
        row.note or "",
    )


def _dep_match_state(match: RowMatch | None) -> tuple[object, ...]:
    if match is None:
        return ("0", "0", ())
    settled = match.settled
    remainder = max(ZERO, match.row.quantity - settled)
    allocs = tuple(
        sorted(
            (
                a.side,
                a.trade_date.isoformat(),
                dec_text(a.quantity),
            )
            for a in match.allocations
        )
    )
    return (dec_text(settled), dec_text(remainder), allocs)


def _canonical_depository_row(ev: LedgerEvent, acc: Account, match: RowMatch | None) -> tuple[object, ...]:
    identity = depository_event_identity(ev, acc)
    settled, remainder, allocs = _dep_match_state(match)
    return (identity, settled, remainder, allocs)


def capture_state(
    conn: sqlite3.Connection,
    specs: Mapping[str, tuple[str, int | None]],
    instrument_ids: Sequence[int],
    *,
    as_of: date,
) -> CapturedState:
    """Snapshot each (PAN, instrument) group and return the live state used to build it."""
    from chavanni.core.ledger.engine import fy_bounds, indian_fy, load_ledger, replay_lots
    from chavanni.core.tax.gains import realized_gains

    ids = sorted(
        {
            int(i)
            for i in instrument_ids
            if i is not None
        }
        | {int(iid) for _pan, iid in specs.values() if iid is not None}
    )
    ledger = load_ledger(conn, as_of=as_of, instrument_ids=ids)
    source_events = ledger.source_events
    if isinstance(source_events, dict):
        source_by_id = {int(k): v for k, v in source_events.items()}
    else:
        source_by_id = {}
    labels = {
        aid: format_account_label(acc.institution, acc.external_id, acc.kind) for aid, acc in ledger.accounts.items()
    }
    matches = ledger.settlement_matches
    if not isinstance(matches, dict):
        matches = {}
    live = LiveState(
        events_by_id=source_by_id,
        accounts=ledger.accounts,
        matches=matches,
        labels=labels,
    )
    rep = replay_lots(ledger)

    pans = sorted({pan for pan, _iid in specs.values()})
    fy_by_pan: dict[str, set[str]] = {p: set() for p in pans}
    for m in rep.closed_matches:
        if m.owner_pan in fy_by_pan:
            fy_by_pan[m.owner_pan].add(indian_fy(m.sell_date))
    gains_by_pan_fy: dict[tuple[str, str], object] = {}
    for pan in pans:
        for fy in sorted(fy_by_pan.get(pan, ())):
            fy_bounds(fy)
            gains_by_pan_fy[(pan, fy)] = realized_gains(ledger, fy, pan, replay=rep)

    resolution = ledger.link_resolution or ledger.memo.get("_link_resolution")
    snapshots: dict[str, GroupSnapshot] = {}
    for group_key, (pan, instrument_id) in specs.items():
        if instrument_id is None:
            snapshots[group_key] = GroupSnapshot()
            continue
        iid = (
            resolution.survivor(int(instrument_id))
            if resolution is not None
            else int(instrument_id)
        )
        if iid not in ledger.instruments:
            snapshots[group_key] = GroupSnapshot()
            continue
        units = sum(
            (
                val
                for (aid, inst_id), val in rep.units_by_acc_inst.items()
                if inst_id == iid
                and (acc := ledger.accounts.get(aid)) is not None
                and acc.owner_pan == pan
            ),
            ZERO,
        )
        lots = tuple(
            sorted(
                (
                    _canonical_lot(ledger, lot)
                    for lot in rep.open_lots
                    if lot.instrument_id == iid
                    and lot.owner_pan == pan
                    and lot.remaining_units > ZERO
                ),
                key=repr,
            )
        )
        realized_rows: list[tuple[object, ...]] = []
        incomplete_rows: list[tuple[object, ...]] = []
        for (_p, _fy), report in gains_by_pan_fy.items():
            if _p != pan:
                continue
            for row in report.rows:
                if row.instrument_id == iid:
                    realized_rows.append(_canonical_realized_row(row))
            for row in report.incomplete_rows:
                if row.instrument_id == iid:
                    incomplete_rows.append(_canonical_incomplete_row(row))
        realized_tuple = tuple(sorted(realized_rows, key=repr))
        incomplete_tuple = tuple(sorted(incomplete_rows, key=repr))

        dep_states: list[tuple[object, ...]] = []
        for ev in live.events_by_id.values():
            if ev.instrument_id != iid or not is_depository_row(ev):
                continue
            acc = live.accounts.get(ev.account_id)
            if (
                acc is None
                or acc.status != "active"
                or acc.superseded_by is not None
                or acc.owner_pan != pan
                or acc.kind not in DEPOSITORY_ACCOUNT_KINDS
            ):
                continue
            dep_states.append(_canonical_depository_row(ev, acc, live.matches.get(ev.id)))
        dep_tuple = tuple(sorted(dep_states, key=repr))

        unmatched: list[tuple[object, ...]] = []
        for ud in rep.unmatched_disposals:
            if ud.instrument_id != iid:
                continue
            acc = ledger.accounts.get(ud.account_id)
            if acc is None or acc.owner_pan != pan:
                continue
            unmatched.append(
                (
                    format_account_label(acc.institution, acc.external_id, acc.kind),
                    ud.date.isoformat(),
                    dec_text(ud.units),
                )
            )
        snapshots[group_key] = GroupSnapshot(
            units=units,
            open_lots=lots,
            realized_rows=realized_tuple,
            incomplete_rows=incomplete_tuple,
            depository_rows=dep_tuple,
            unmatched_disposals=tuple(sorted(unmatched, key=repr)),
        )
    return CapturedState(snapshots=snapshots, live=live)


def snapshot_without_rows(
    snapshot: GroupSnapshot, identities: set[tuple[object, ...]]
) -> GroupSnapshot:
    """Snapshot with the newly added incoming rows removed from the stored-row state list."""
    if not identities:
        return snapshot
    return replace(
        snapshot,
        depository_rows=tuple(
            state for state in snapshot.depository_rows if state[0] not in identities
        ),
    )


def stored_settlements_from_states(
    before: LiveState,
    after: LiveState,
    relevant: set[tuple[str, int]],
    instrument_ids: set[int],
) -> list[StoredSettlement]:
    """Stored depository rows whose settled quantity increased because of the incoming file."""
    found: list[StoredSettlement] = []
    for ev_id, ev in sorted(before.events_by_id.items()):
        if not is_depository_row(ev) or ev.instrument_id not in instrument_ids:
            continue
        acc = before.accounts.get(ev.account_id)
        if (
            acc is None
            or acc.status != "active"
            or acc.superseded_by is not None
            or not acc.owner_pan
            or acc.kind not in DEPOSITORY_ACCOUNT_KINDS
        ):
            continue
        if (acc.owner_pan, ev.instrument_id) not in relevant:
            continue
        before_match = before.matches.get(ev_id)
        before_settled = before_match.settled if before_match is not None else ZERO
        after_match = after.matches.get(ev_id)
        after_settled = after_match.settled if after_match is not None else ZERO
        if after_match is None or after_settled <= before_settled:
            continue
        qty = abs(ev.quantity)
        remainder = max(ZERO, qty - after_settled)
        days = trade_text(after_match.allocations, after.events_by_id, after.labels)
        added_note = (
            " This row was added earlier; these trades now explain it."
            if ev.detail.get(USER_ADDED_KEY)
            else ""
        )
        found.append(
            StoredSettlement(
                event=ev,
                account_label=after.labels.get(ev.account_id, ""),
                allocations=after_match.allocations,
                remainder=remainder,
                reason=(
                    f"Settled by this file's trades ({days}); the units stay counted once, "
                    f"with the cost from the trades.{added_note}"
                ),
            )
        )
    return found


# --------------------------------------------------------------------------------------
# Skip answer: keep only incoming rows fully settled by broker trades without disturbing stored
# --------------------------------------------------------------------------------------


def _synthetic_event(row: IncomingRow, instrument_id: int, acc_id: int, source_kind: str) -> LedgerEvent:
    ev = row.event
    return LedgerEvent(
        id=-(row.row_index + 1),
        event_type=ev.event_type,
        account_id=acc_id,
        instrument_id=instrument_id,
        trade_date=ev.trade_date,
        settle_date=ev.settle_date,
        quantity=ev.quantity,
        price=ev.price,
        amount=ev.amount,
        fees=ev.fees,
        currency=ev.currency,
        related_event_id=None,
        source_kind=source_kind,
        import_file_id=None,
        dedup_key=ev.dedup_key,
        occurrence_index=ev.occurrence_index,
        detail=dict(ev.detail),
    )


def _eligible_group_event(ev: LedgerEvent, accounts: Mapping[int, Account], pan: str, instrument_id: int) -> bool:
    if ev.instrument_id != instrument_id:
        return False
    acc = accounts.get(ev.account_id)
    return (
        acc is not None
        and acc.status == "active"
        and acc.superseded_by is None
        and acc.owner_pan == pan
        and acc.kind in DEPOSITORY_ACCOUNT_KINDS
    )


def _is_broker_trade(ev: LedgerEvent) -> bool:
    return ev.event_type in BROKER_EVENT_TYPES and not ev.detail.get(DEPOSITORY_TXN_KEY)


def _match_by_key(match: RowMatch | None) -> dict[tuple[str, date], Decimal]:
    out: dict[tuple[str, date], Decimal] = {}
    if match is None:
        return out
    for a in match.allocations:
        key = (a.side, a.trade_date)
        out[key] = out.get(key, ZERO) + a.quantity
    return out


def select_settled_rows(
    pre_live: LiveState,
    pan: str,
    instrument_id: int,
    dep_rows: Sequence[IncomingRow],
    other_rows: Sequence[IncomingRow],
    *,
    account_by_key: Mapping[str, Account],
    source_kind: str,
) -> set[int]:
    """Row indices of incoming depository rows kept by the "skip" answer.

    Keep only rows that the matcher fully settles against broker capacity left after the stored
    depository rows, without changing any stored row's match state. Drop partial/unmatched rows,
    re-run the matcher so freed capacity can be used, and repeat until stable. Deterministic order
    comes from `depository_order_key` (row content), never CSV position or event ids.
    """
    if not dep_rows:
        return set()
    accounts = dict(pre_live.accounts)
    accounts.update({a.id: a for a in account_by_key.values()})
    stored_events = [
        ev
        for ev in pre_live.events_by_id.values()
        if _eligible_group_event(ev, accounts, pan, instrument_id)
    ]
    syn_other: list[LedgerEvent] = []
    for row in other_rows:
        acc = account_by_key.get(row.event.account_key)
        if acc is None:
            continue
        syn_other.append(_synthetic_event(row, instrument_id, acc.id, source_kind))
    syn_dep: dict[int, LedgerEvent] = {}
    row_acc: dict[int, Account] = {}
    for row in dep_rows:
        acc = account_by_key.get(row.event.account_key)
        if acc is None:
            continue
        syn_dep[row.row_index] = _synthetic_event(row, instrument_id, acc.id, source_kind)
        row_acc[row.row_index] = acc
    if not syn_dep:
        return set()

    base_events = stored_events + syn_other
    base_matches = match_live_events(base_events, accounts)
    stored_dep_ids = {ev.id for ev in stored_events if is_depository_row(ev)}

    net_by_day: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for ev in base_events:
        if not _is_broker_trade(ev):
            continue
        q = abs(ev.quantity)
        net_by_day[ev.trade_date] += q if ev.event_type == "BUY" else -q
    capacity: dict[tuple[str, date], Decimal] = {}
    for day, net in net_by_day.items():
        if net > ZERO:
            capacity[("buy", day)] = net
        elif net < ZERO:
            capacity[("sell", day)] = -net
    for sid in stored_dep_ids:
        for key, qty in _match_by_key(base_matches.get(sid)).items():
            capacity[key] = max(ZERO, capacity.get(key, ZERO) - qty)
    pseudo_trades = [
        BrokerTrade(ref=-(idx + 1), trade_date=day, quantity=qty, side=side)
        for idx, ((side, day), qty) in enumerate(sorted(capacity.items(), key=lambda kv: (kv[0][0], kv[0][1])))
        if qty > ZERO
    ]

    def _residual_keep(rows: list[IncomingRow]) -> list[IncomingRow]:
        keep = sorted(
            [r for r in rows if r.row_index in syn_dep],
            key=lambda r: depository_order_key(syn_dep[r.row_index], row_acc[r.row_index]),
        )
        while keep:
            dep_objs = [
                depository_row_of(syn_dep[rec.row_index], idx) for idx, rec in enumerate(keep)
            ]
            matches = {m.row.key: m for m in match_settlements(dep_objs, pseudo_trades)}
            # Drop partial rows first so their released capacity can settle a later row.
            partial = {
                rec.row_index
                for rec in keep
                if (m := matches.get(syn_dep[rec.row_index].id)) is not None
                and ZERO < m.settled < abs(syn_dep[rec.row_index].quantity)
            }
            if partial:
                keep = [rec for rec in keep if rec.row_index not in partial]
                continue
            zero = {
                rec.row_index
                for rec in keep
                if (m := matches.get(syn_dep[rec.row_index].id)) is None
                or m.settled <= ZERO
            }
            if zero:
                keep = [rec for rec in keep if rec.row_index not in zero]
                continue
            break
        return keep

    excluded: set[int] = set()
    while True:
        candidates = [r for r in dep_rows if r.row_index not in excluded]
        keep = _residual_keep(candidates)
        if not keep:
            return set()
        combined = base_events + [syn_dep[rec.row_index] for rec in keep]
        combined_matches = match_live_events(combined, accounts)
        bad: set[int] = set()
        for rec in keep:
            m = combined_matches.get(syn_dep[rec.row_index].id)
            if m is None or m.settled < abs(syn_dep[rec.row_index].quantity):
                bad.add(rec.row_index)
        lost_keys: set[tuple[str, date]] = set()
        for sid in stored_dep_ids:
            before_state = _match_state_tuple(base_matches.get(sid))
            after_state = _match_state_tuple(combined_matches.get(sid))
            if before_state == after_state:
                continue
            before_alloc = _match_by_key(base_matches.get(sid))
            after_alloc = _match_by_key(combined_matches.get(sid))
            for key in set(before_alloc) | set(after_alloc):
                if after_alloc.get(key, ZERO) < before_alloc.get(key, ZERO):
                    lost_keys.add(key)
        if lost_keys:
            for rec in keep:
                m = combined_matches.get(syn_dep[rec.row_index].id)
                if m is not None and any(
                    (a.side, a.trade_date) in lost_keys for a in m.allocations
                ):
                    bad.add(rec.row_index)
        if bad:
            excluded |= bad
            continue
        return {rec.row_index for rec in keep}


def _match_state_tuple(match: RowMatch | None) -> tuple[object, ...]:
    return _dep_match_state(match)
