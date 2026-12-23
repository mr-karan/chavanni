"""Extensible change-set validation, savepoint preview, atomic apply, and atomic undo (#212, #217).

Supports:
- `"corporate_action"` (issue #212): corporate actions (`SPLIT`, `BONUS`, `DEMERGER`, `MERGER`, `ISIN_CHANGE`)
- `"transaction_edit"` and `"transaction_delete"` (issue #217): bulk edits and deletions of ledger events
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any
from urllib.parse import urlparse

from chavanni.core.account_labels import account_label as format_account_label
from chavanni.core.clock import today_ist
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline.common import _detail_dict
from chavanni.core.ingest.pipeline.undo import (
    _check_saved_records,
    _insert_row_copy,
    _is_active,
)
from chavanni.core.ledger import corporate_actions as corp_actions
from chavanni.core.ledger.engine import (
    EPF_EMPLOYEE_KEY,
    EPF_EMPLOYER_KEY,
    EPF_TAXABLE_CORPUS_KEY,
    indian_fy,
    latest_price,
    load_ledger,
    replay_lots,
)
from chavanni.core.ledger.isin_history import (
    canonical_instrument_id,
    clean_isin,
    instrument_group_ids,
    resolve_isin_row,
    stored_instrument_row_by_isin,
    valid_isin_format,
)
from chavanni.core.ledger.models import ZERO
from chavanni.core.ledger.mutations import (
    ACQUIRED_ON_EVENT_TYPES,
    ALLOWED_EDIT_EVENT_TYPES,
    ShortfallRequiredError,
    _append_user_reversal,
    _expanded_change_deletion,
    _stored_facts,
    check_new_shortfalls,
    delete_events_detailed,
    edit_event,
    format_event_decimal,
    parse_event_decimal,
    unmatched_units_by_key,
)
from chavanni.core.ledger.quality import ACQUIRED_ON_KEY, CUSTOM_VALUE_ORDER_KEY, plain_units
from chavanni.core.ledger.user_actions import (
    action_checksum,
    commits_so_far,
    content_checksum,
    recount_saved_actions,
)
from chavanni.core.log_redaction import redact_text_keep_example
from chavanni.core.rounding import to_paisa
from chavanni.core.secrets import mask_pan
from chavanni.core.tax.gains import realized_gains

MAX_OPS_PER_OPTION = 20
MAX_BULK_CHANGE_ROWS = 200
MAX_CHOICES = 10
MAX_EVIDENCE_ITEMS = 10
MAX_EVIDENCE_SOURCE_CHARS = 300
MAX_EVIDENCE_QUOTE_CHARS = 1000
MAX_EVIDENCE_URL_CHARS = 500
MAX_LABEL_CHARS = 200
MAX_REASON_CHARS = 500

CORPORATE_ACTION_OP_KINDS = frozenset({"corporate_action"})
NOTICE_OP_KINDS = frozenset({"corporate_action_notice"})
INTERNAL_CORPORATE_ACTION_OP_KINDS = frozenset({"corporate_action", "corporate_action_notice"})
TRANSACTION_OP_KINDS = frozenset({"transaction_edit", "transaction_delete"})

_ALLOWED_NOTICE_KINDS = frozenset(
    {"DEMERGER", "MERGER", "RIGHTS", "CAPITAL_REDUCTION", "UNPARSEABLE", "OTHER"}
)
_ALLOWED_NOTICE_KEYS = frozenset(
    {
        "op",
        "notice_kind",
        "instrument_id",
        "isin",
        "ex_date",
        "record_date",
        "purpose_text",
        "guidance",
    }
)
_CA_KIND_CANONICAL_ORDER: dict[str, int] = {
    "SPLIT": 0,
    "BONUS": 1,
    "DEMERGER": 2,
    "MERGER": 3,
    "ISIN_CHANGE": 4,
}

_MANDATORY_EXPECTED_FIELDS = (
    "event_type",
    "trade_date",
    "quantity",
    "price",
    "amount",
    "fees",
)
_OPTIONAL_EXPECTED_FIELDS = (
    "cost_known",
    "acquired_on",
    "employee_amount",
    "employer_amount",
    "voluntary_amount",
    "taxable_corpus",
)
_ALLOWED_EXPECTED_KEYS = frozenset(_MANDATORY_EXPECTED_FIELDS) | frozenset(_OPTIONAL_EXPECTED_FIELDS)
_EDITABLE_FIELDS = (
    "event_type",
    "trade_date",
    "quantity",
    "price",
    "amount",
    "fees",
    "cost_known",
    "acquired_on",
    "employee_amount",
    "employer_amount",
    "voluntary_amount",
    "taxable_corpus",
)
_ALLOWED_EDITABLE_KEYS = frozenset(_EDITABLE_FIELDS)
_CLEARABLE_FIELDS = frozenset(
    {"acquired_on", "employee_amount", "employer_amount", "voluntary_amount", "taxable_corpus"}
)
_DECIMAL_CHANGE_FIELDS = frozenset(
    {
        "quantity",
        "price",
        "amount",
        "fees",
        "employee_amount",
        "employer_amount",
        "voluntary_amount",
        "taxable_corpus",
    }
)
_ALLOWED_TXN_EDIT_KEYS = frozenset({"op", "event_id", "expected", "changes", "reason"})
_ALLOWED_TXN_DELETE_KEYS = frozenset({"op", "event_id", "expected", "reason"})

_STRICT_DECIMAL_KEYS = frozenset({"ratio_num", "ratio_den", "retained_cost_pct", "new_cost_pct"})
_ALLOWED_CA_OP_KEYS = frozenset(
    {
        "op",
        "action_kind",
        "instrument_id",
        "isin",
        "ex_date",
        "record_date",
        "allotment_date",
        "ratio_num",
        "ratio_den",
        "retained_cost_pct",
        "new_cost_pct",
        "new_instrument_id",
        "new_isin",
        "new_name",
    }
)


class ChangeSetValidationError(ValueError):
    """Syntactic or domain validation failure on a change-set proposal (redacted)."""

    def __init__(self, message: str) -> None:
        super().__init__(redact_text_keep_example(message))


class ChangeSetUndoBlockedError(ValueError):
    """Raised when an applied change set cannot be safely undone (HTTP 409)."""

    def __init__(self, message: str) -> None:
        super().__init__(redact_text_keep_example(message))


@dataclass(frozen=True, slots=True)
class OperationHandler:
    """Handler contract for one change-set operation kind."""

    kind: str
    validate: Callable[[Mapping[str, Any], str], dict[str, Any]]
    canonicalize: Callable[[Mapping[str, Any]], dict[str, Any]]
    describe: Callable[[Mapping[str, Any]], str]


def is_transaction_change_set(ops: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if `ops` contains transaction_edit / transaction_delete operations."""
    return any(str(op.get("op") or "").lower() in TRANSACTION_OP_KINDS for op in ops)


def is_notice_change_set(ops: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if `ops` contains informational `corporate_action_notice` items."""
    return bool(ops) and all(str(op.get("op") or "").lower() in NOTICE_OP_KINDS for op in ops)


def _normalized_ratio_pair(raw_num: Any, raw_den: Any) -> tuple[str, str]:
    """Reduce positive rational ratios to canonical lowest terms (`10:2` -> `5:1`)."""
    try:
        f = Fraction(Decimal(str(raw_num))) / Fraction(Decimal(str(raw_den)))
        if f > 0:
            return str(f.numerator), str(f.denominator)
    except (InvalidOperation, ValueError, ZeroDivisionError):
        pass
    return str(raw_num), str(raw_den)


def _require_decimal_string(raw: Any, path: str, *, default: str | None = None) -> str | None:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (bool, int, float)) or not isinstance(raw, str):
        raise ChangeSetValidationError(
            f"{path} must be a decimal string (e.g. '2' or '50.00'), not a JSON {type(raw).__name__}."
        )
    text = raw.strip()
    if not text:
        return default
    return text


def _validate_strict_date_str(raw: Any, path: str) -> str:
    if not isinstance(raw, str):
        raise ChangeSetValidationError(f"{path} must be a YYYY-MM-DD date string.")
    text = raw.strip()
    if len(text) != 10:
        raise ChangeSetValidationError(f"{path} must be YYYY-MM-DD.")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ChangeSetValidationError(f"{path} must be a valid YYYY-MM-DD date.") from exc
    return text


def _validate_expected_decimal_str(raw: Any, path: str) -> str:
    if isinstance(raw, (bool, int, float)) or not isinstance(raw, str):
        raise ChangeSetValidationError(
            f"{path} must be an exact decimal string, not a JSON {type(raw).__name__}."
        )
    text = raw.strip()
    if not text:
        raise ChangeSetValidationError(f"{path} must be a non-empty decimal string.")
    if any(ch in text for ch in ("e", "E", ",", "_", " ")):
        raise ChangeSetValidationError(f"{path} must be a plain decimal string (no exponents or commas).")
    try:
        val = Decimal(text)
    except InvalidOperation as exc:
        raise ChangeSetValidationError(f"{path} is not a valid decimal string.") from exc
    if not val.is_finite():
        raise ChangeSetValidationError(f"{path} must be a finite decimal string.")
    return text


def _validate_evidence_item(raw: Any, path: str) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise ChangeSetValidationError(f"{path} must be a JSON object.")
    unknown = sorted(set(raw.keys()) - {"source", "url", "quote"})
    if unknown:
        raise ChangeSetValidationError(f"{path}: unknown field(s): {', '.join(unknown)}.")
    source = raw.get("source")
    if not isinstance(source, str) or not source.strip():
        raise ChangeSetValidationError(f"{path}.source must be a non-empty string.")
    source_clean = source.strip()
    if len(source_clean) > MAX_EVIDENCE_SOURCE_CHARS:
        raise ChangeSetValidationError(
            f"{path}.source exceeds {MAX_EVIDENCE_SOURCE_CHARS} characters."
        )
    out: dict[str, str] = {"source": source_clean}
    url = raw.get("url")
    if url is not None and url != "":
        if not isinstance(url, str):
            raise ChangeSetValidationError(f"{path}.url must be a string.")
        url_clean = url.strip()
        if len(url_clean) > MAX_EVIDENCE_URL_CHARS:
            raise ChangeSetValidationError(
                f"{path}.url exceeds {MAX_EVIDENCE_URL_CHARS} characters."
            )
        parsed = urlparse(url_clean)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ChangeSetValidationError(f"{path}.url must be an http(s) URL.")
        out["url"] = url_clean
    quote = raw.get("quote")
    if quote is not None and quote != "":
        if not isinstance(quote, str):
            raise ChangeSetValidationError(f"{path}.quote must be a string.")
        quote_clean = quote.strip()
        if len(quote_clean) > MAX_EVIDENCE_QUOTE_CHARS:
            raise ChangeSetValidationError(
                f"{path}.quote exceeds {MAX_EVIDENCE_QUOTE_CHARS} characters."
            )
        out["quote"] = quote_clean
    return out


def validate_evidence(evidence: Any, path: str = "evidence") -> list[dict[str, str]]:
    """Validate optional evidence (single object or list of objects)."""
    if evidence is None:
        return []
    if isinstance(evidence, Mapping):
        return [_validate_evidence_item(evidence, path)]
    if isinstance(evidence, list):
        if len(evidence) > MAX_EVIDENCE_ITEMS:
            raise ChangeSetValidationError(
                f"{path} can have at most {MAX_EVIDENCE_ITEMS} items."
            )
        return [_validate_evidence_item(item, f"{path}[{i}]") for i, item in enumerate(evidence)]
    raise ChangeSetValidationError(f"{path} must be an object or array of objects.")


def _validate_corporate_action_op(raw: Mapping[str, Any], path: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ChangeSetValidationError(f"{path} must be a JSON object.")
    unknown = sorted(set(raw.keys()) - _ALLOWED_CA_OP_KEYS)
    if unknown:
        raise ChangeSetValidationError(f"{path}: unknown field(s): {', '.join(unknown)}.")

    action_kind = str(raw.get("action_kind") or "").strip().upper()
    if action_kind not in corp_actions.SUPPORTED_KINDS:
        raise ChangeSetValidationError(
            f"{path}.action_kind must be one of: {', '.join(corp_actions.SUPPORTED_KINDS)}."
        )

    raw_isin = raw.get("isin")
    raw_inst_id = raw.get("instrument_id")
    isin: str | None = None
    inst_id: int | None = None
    if raw_isin is not None and raw_isin != "":
        if not isinstance(raw_isin, str):
            raise ChangeSetValidationError(f"{path}.isin must be a string.")
        cleaned = clean_isin(raw_isin)
        if not valid_isin_format(cleaned):
            raise ChangeSetValidationError(
                f"{path}.isin '{raw_isin}' is not a valid 12-character ISIN."
            )
        isin = cleaned
    if raw_inst_id is not None:
        if isinstance(raw_inst_id, bool) or not isinstance(raw_inst_id, int) or raw_inst_id <= 0:
            raise ChangeSetValidationError(f"{path}.instrument_id must be a positive integer.")
        inst_id = raw_inst_id
    if isin is None and inst_id is None:
        raise ChangeSetValidationError(f"{path}: provide either 'isin' or 'instrument_id'.")

    ratio_num = _require_decimal_string(raw.get("ratio_num"), f"{path}.ratio_num", default="1")
    ratio_den = _require_decimal_string(raw.get("ratio_den"), f"{path}.ratio_den", default="1")
    retained_cost_pct = _require_decimal_string(
        raw.get("retained_cost_pct"), f"{path}.retained_cost_pct", default=None
    )
    new_cost_pct = _require_decimal_string(
        raw.get("new_cost_pct"), f"{path}.new_cost_pct", default=None
    )

    new_isin_raw = raw.get("new_isin")
    new_isin: str | None = None
    if new_isin_raw is not None and new_isin_raw != "":
        if not isinstance(new_isin_raw, str):
            raise ChangeSetValidationError(f"{path}.new_isin must be a string.")
        cleaned_new = clean_isin(new_isin_raw)
        if not valid_isin_format(cleaned_new):
            raise ChangeSetValidationError(
                f"{path}.new_isin '{new_isin_raw}' is not a valid 12-character ISIN."
            )
        new_isin = cleaned_new

    new_inst_id_raw = raw.get("new_instrument_id")
    new_inst_id: int | None = None
    if new_inst_id_raw is not None:
        if (
            isinstance(new_inst_id_raw, bool)
            or not isinstance(new_inst_id_raw, int)
            or new_inst_id_raw <= 0
        ):
            raise ChangeSetValidationError(f"{path}.new_instrument_id must be a positive integer.")
        new_inst_id = new_inst_id_raw

    new_name_raw = raw.get("new_name")
    new_name: str | None = None
    if new_name_raw is not None and new_name_raw != "":
        if not isinstance(new_name_raw, str):
            raise ChangeSetValidationError(f"{path}.new_name must be a string.")
        new_name = new_name_raw.strip()
        if len(new_name) > MAX_LABEL_CHARS:
            raise ChangeSetValidationError(
                f"{path}.new_name exceeds {MAX_LABEL_CHARS} characters."
            )

    try:
        draft = corp_actions.parse_draft(
            instrument_id=inst_id or 1,
            action_kind=action_kind,
            ex_date=raw.get("ex_date"),
            record_date=raw.get("record_date"),
            allotment_date=raw.get("allotment_date"),
            ratio_num=ratio_num,
            ratio_den=ratio_den,
            retained_cost_pct=retained_cost_pct,
            new_cost_pct=new_cost_pct,
            new_instrument_id=new_inst_id,
            new_isin=new_isin,
            new_name=new_name,
        )
    except corp_actions.CorporateActionError as exc:
        raise ChangeSetValidationError(f"{path}: {exc}") from exc

    normalized: dict[str, Any] = {
        "op": "corporate_action",
        "action_kind": draft.action_kind,
        "ex_date": draft.ex_date.isoformat(),
        "ratio_num": corp_actions.plain(draft.ratio_num),
        "ratio_den": corp_actions.plain(draft.ratio_den),
    }
    if isin is not None:
        normalized["isin"] = isin
    if inst_id is not None:
        normalized["instrument_id"] = inst_id
    if draft.record_date is not None:
        normalized["record_date"] = draft.record_date.isoformat()
    if draft.allotment_date is not None:
        normalized["allotment_date"] = draft.allotment_date.isoformat()
    if draft.retained_cost_pct is not None:
        normalized["retained_cost_pct"] = corp_actions.plain(draft.retained_cost_pct)
    if draft.new_instrument_id is not None:
        normalized["new_instrument_id"] = draft.new_instrument_id
    if draft.new_isin is not None:
        normalized["new_isin"] = draft.new_isin
    if draft.new_name is not None:
        normalized["new_name"] = draft.new_name
    return normalized


def _validate_expected_block(raw_expected: Any, path: str) -> dict[str, Any]:
    if not isinstance(raw_expected, Mapping):
        raise ChangeSetValidationError(f"{path}.expected must be a JSON object.")
    unknown = sorted(set(raw_expected.keys()) - _ALLOWED_EXPECTED_KEYS)
    if unknown:
        raise ChangeSetValidationError(
            f"{path}.expected: unknown field(s): {', '.join(unknown)}."
        )
    missing = [f for f in _MANDATORY_EXPECTED_FIELDS if f not in raw_expected]
    if missing:
        raise ChangeSetValidationError(
            f"{path}.expected is missing required field(s): {', '.join(missing)}."
        )
    ev_type_raw = raw_expected["event_type"]
    if not isinstance(ev_type_raw, str) or not ev_type_raw.strip():
        raise ChangeSetValidationError(f"{path}.expected.event_type must be a non-empty string.")
    out: dict[str, Any] = {
        "event_type": ev_type_raw.strip().upper(),
        "trade_date": _validate_strict_date_str(
            raw_expected["trade_date"], f"{path}.expected.trade_date"
        ),
        "quantity": _validate_expected_decimal_str(
            raw_expected["quantity"], f"{path}.expected.quantity"
        ),
        "price": _validate_expected_decimal_str(raw_expected["price"], f"{path}.expected.price"),
        "amount": _validate_expected_decimal_str(
            raw_expected["amount"], f"{path}.expected.amount"
        ),
        "fees": _validate_expected_decimal_str(raw_expected["fees"], f"{path}.expected.fees"),
    }
    if "cost_known" in raw_expected:
        ck = raw_expected["cost_known"]
        if ck is not None and not isinstance(ck, bool):
            raise ChangeSetValidationError(f"{path}.expected.cost_known must be a boolean or null.")
        out["cost_known"] = ck
    if "acquired_on" in raw_expected:
        acq = raw_expected["acquired_on"]
        if acq is None or acq == "":
            out["acquired_on"] = None
        else:
            out["acquired_on"] = _validate_strict_date_str(acq, f"{path}.expected.acquired_on")
    for amt_key in ("employee_amount", "employer_amount", "voluntary_amount", "taxable_corpus"):
        if amt_key in raw_expected:
            val = raw_expected[amt_key]
            if val is None or val == "":
                out[amt_key] = None
            else:
                out[amt_key] = _validate_expected_decimal_str(
                    val, f"{path}.expected.{amt_key}"
                )
    return out


def _validate_reason(raw_reason: Any, path: str) -> str | None:
    if raw_reason is None:
        return None
    if not isinstance(raw_reason, str):
        raise ChangeSetValidationError(f"{path}.reason must be a string.")
    cleaned = raw_reason.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_REASON_CHARS:
        raise ChangeSetValidationError(f"{path}.reason exceeds {MAX_REASON_CHARS} characters.")
    return redact_text_keep_example(cleaned)


def _validate_event_id(raw_id: Any, path: str) -> int:
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        raise ChangeSetValidationError(f"{path}.event_id must be a positive integer.")
    return raw_id


def _validate_transaction_edit_op(raw: Mapping[str, Any], path: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ChangeSetValidationError(f"{path} must be a JSON object.")
    unknown = sorted(set(raw.keys()) - _ALLOWED_TXN_EDIT_KEYS)
    if unknown:
        raise ChangeSetValidationError(f"{path}: unknown field(s): {', '.join(unknown)}.")
    event_id = _validate_event_id(raw.get("event_id"), path)
    expected = _validate_expected_block(raw.get("expected"), path)
    reason = _validate_reason(raw.get("reason"), path)

    raw_changes = raw.get("changes")
    if not isinstance(raw_changes, Mapping) or not raw_changes:
        raise ChangeSetValidationError(
            f"{path}.changes must be a non-empty JSON object of editable fields."
        )
    unknown_changes = sorted(set(raw_changes.keys()) - _ALLOWED_EDITABLE_KEYS)
    if unknown_changes:
        raise ChangeSetValidationError(
            f"{path}.changes: unknown or non-editable field(s): {', '.join(unknown_changes)}."
        )
    norm_changes: dict[str, Any] = {}
    for key, val in raw_changes.items():
        fpath = f"{path}.changes.{key}"
        if key == "event_type":
            if not isinstance(val, str) or not val.strip():
                raise ChangeSetValidationError(f"{fpath} must be a non-empty string.")
            ev_t = val.strip().upper()
            if ev_t not in ALLOWED_EDIT_EVENT_TYPES:
                raise ChangeSetValidationError(f"{fpath}: unsupported event_type '{val}'.")
            norm_changes[key] = ev_t
        elif key == "trade_date":
            norm_changes[key] = _validate_strict_date_str(val, fpath)
        elif key == "cost_known":
            if not isinstance(val, bool):
                raise ChangeSetValidationError(f"{fpath} must be a boolean.")
            norm_changes[key] = val
        elif key == "acquired_on":
            if val is None or val == "":
                norm_changes[key] = ""
            else:
                norm_changes[key] = _validate_strict_date_str(val, fpath)
        elif key in _CLEARABLE_FIELDS:
            # employee_amount, employer_amount, voluntary_amount, taxable_corpus
            if val is None or val == "":
                norm_changes[key] = ""
            else:
                if isinstance(val, (bool, int, float)) or not isinstance(val, str):
                    raise ChangeSetValidationError(
                        f"{fpath} must be a decimal string or null/empty to clear."
                    )
                try:
                    parse_event_decimal(key, val)
                except ValueError as exc:
                    raise ChangeSetValidationError(f"{fpath}: {exc}") from exc
                norm_changes[key] = val.strip()
        else:
            # quantity, price, amount, fees (cannot clear)
            if isinstance(val, (bool, int, float)) or not isinstance(val, str) or not val.strip():
                raise ChangeSetValidationError(
                    f"{fpath} must be a non-empty plain decimal string."
                )
            try:
                parse_event_decimal(key, val)
            except ValueError as exc:
                raise ChangeSetValidationError(f"{fpath}: {exc}") from exc
            norm_changes[key] = val.strip()

    out: dict[str, Any] = {
        "op": "transaction_edit",
        "event_id": event_id,
        "expected": expected,
        "changes": norm_changes,
    }
    if reason is not None:
        out["reason"] = reason
    return out


def _validate_transaction_delete_op(raw: Mapping[str, Any], path: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ChangeSetValidationError(f"{path} must be a JSON object.")
    unknown = sorted(set(raw.keys()) - _ALLOWED_TXN_DELETE_KEYS)
    if unknown:
        raise ChangeSetValidationError(f"{path}: unknown field(s): {', '.join(unknown)}.")
    event_id = _validate_event_id(raw.get("event_id"), path)
    expected = _validate_expected_block(raw.get("expected"), path)
    reason = _validate_reason(raw.get("reason"), path)
    out: dict[str, Any] = {
        "op": "transaction_delete",
        "event_id": event_id,
        "expected": expected,
    }
    if reason is not None:
        out["reason"] = reason
    return out


def _validate_corporate_action_notice_op(raw: Mapping[str, Any], path: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ChangeSetValidationError(f"{path} must be a JSON object.")
    unknown = sorted(set(raw.keys()) - _ALLOWED_NOTICE_KEYS)
    if unknown:
        raise ChangeSetValidationError(
            f"{path}: unknown or disallowed field(s) for corporate_action_notice: "
            f"{', '.join(unknown)}. Informational notices must not carry guessed numbers."
        )
    nk_raw = raw.get("notice_kind")
    if not isinstance(nk_raw, str) or nk_raw.strip().upper() not in _ALLOWED_NOTICE_KINDS:
        raise ChangeSetValidationError(
            f"{path}.notice_kind must be one of: {', '.join(sorted(_ALLOWED_NOTICE_KINDS))}."
        )
    notice_kind = nk_raw.strip().upper()
    ex_date = _validate_strict_date_str(raw.get("ex_date"), f"{path}.ex_date")
    record_date: str | None = None
    if raw.get("record_date") not in (None, ""):
        record_date = _validate_strict_date_str(raw.get("record_date"), f"{path}.record_date")

    isin_raw = raw.get("isin")
    isin: str | None = None
    if isin_raw is not None and isin_raw != "":
        if not isinstance(isin_raw, str):
            raise ChangeSetValidationError(f"{path}.isin must be a string.")
        cleaned = clean_isin(isin_raw)
        if not valid_isin_format(cleaned):
            raise ChangeSetValidationError(f"{path}.isin '{isin_raw}' is not a valid 12-char ISIN.")
        isin = cleaned

    inst_id_raw = raw.get("instrument_id")
    inst_id: int | None = None
    if inst_id_raw is not None:
        if isinstance(inst_id_raw, bool) or not isinstance(inst_id_raw, int) or inst_id_raw <= 0:
            raise ChangeSetValidationError(f"{path}.instrument_id must be a positive integer.")
        inst_id = inst_id_raw

    if isin is None and inst_id is None:
        raise ChangeSetValidationError(f"{path}: either isin or instrument_id is required.")

    purpose_raw = raw.get("purpose_text")
    if not isinstance(purpose_raw, str) or not purpose_raw.strip():
        raise ChangeSetValidationError(f"{path}.purpose_text must be a non-empty string.")
    purpose_text = " ".join(purpose_raw.split())
    if len(purpose_text) > MAX_EVIDENCE_QUOTE_CHARS:
        raise ChangeSetValidationError(
            f"{path}.purpose_text exceeds {MAX_EVIDENCE_QUOTE_CHARS} characters."
        )

    guidance_raw = raw.get("guidance")
    guidance: str | None = None
    if guidance_raw is not None and guidance_raw != "":
        if not isinstance(guidance_raw, str):
            raise ChangeSetValidationError(f"{path}.guidance must be a string.")
        guidance = guidance_raw.strip()
        if len(guidance) > MAX_EVIDENCE_QUOTE_CHARS:
            raise ChangeSetValidationError(
                f"{path}.guidance exceeds {MAX_EVIDENCE_QUOTE_CHARS} characters."
            )

    out: dict[str, Any] = {
        "op": "corporate_action_notice",
        "notice_kind": notice_kind,
        "ex_date": ex_date,
        "purpose_text": purpose_text,
    }
    if isin is not None:
        out["isin"] = isin
    if inst_id is not None:
        out["instrument_id"] = inst_id
    if record_date is not None:
        out["record_date"] = record_date
    if guidance is not None:
        out["guidance"] = guidance
    return out


def _canonicalize_corporate_action_op(op: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(op.get("action_kind") or "").upper()
    raw_num = str(op.get("ratio_num", "1"))
    raw_den = str(op.get("ratio_den", "1"))
    if kind in ("SPLIT", "BONUS"):
        raw_num, raw_den = _normalized_ratio_pair(raw_num, raw_den)
    return {
        "op": "corporate_action",
        "action_kind": kind,
        "isin": op.get("isin"),
        "instrument_id": op.get("instrument_id"),
        "ex_date": op.get("ex_date"),
        "record_date": op.get("record_date"),
        "allotment_date": op.get("allotment_date"),
        "ratio_num": raw_num,
        "ratio_den": raw_den,
        "retained_cost_pct": op.get("retained_cost_pct"),
        "new_instrument_id": op.get("new_instrument_id"),
        "new_isin": op.get("new_isin"),
        "new_name": op.get("new_name"),
    }


def _canonicalize_corporate_action_notice_op(op: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "op": "corporate_action_notice",
        "notice_kind": str(op.get("notice_kind") or "").upper(),
        "isin": op.get("isin"),
        "instrument_id": op.get("instrument_id"),
        "ex_date": op.get("ex_date"),
        "record_date": op.get("record_date"),
        "purpose_text": " ".join(str(op.get("purpose_text") or "").upper().split()),
    }


def _canonicalize_transaction_edit_op(op: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "op": "transaction_edit",
        "event_id": int(op["event_id"]),
        "expected": dict(op.get("expected") or {}),
        "changes": dict(op.get("changes") or {}),
        "reason": op.get("reason"),
    }


def _canonicalize_transaction_delete_op(op: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "op": "transaction_delete",
        "event_id": int(op["event_id"]),
        "expected": dict(op.get("expected") or {}),
        "reason": op.get("reason"),
    }


def _describe_corporate_action_op(op: Mapping[str, Any]) -> str:
    kind = str(op.get("action_kind") or "").upper()
    target = op.get("isin") or f"instrument #{op.get('instrument_id')}"
    ex = op.get("ex_date", "")
    rnum = op.get("ratio_num", "1")
    rden = op.get("ratio_den", "1")
    if kind == "SPLIT":
        return f"Split {target} ({rnum}:{rden}) on {ex}"
    if kind == "BONUS":
        return f"Bonus {target} ({rnum} for {rden}) on {ex}"
    if kind == "ISIN_CHANGE":
        return f"ISIN change {target} → {op.get('new_isin') or op.get('new_name') or 'new ISIN'} on {ex}"
    if kind == "DEMERGER":
        new_co = op.get("new_name") or op.get("new_isin") or "resulting company"
        pct = op.get("retained_cost_pct")
        pct_text = f", {pct}% cost retained" if pct is not None else ""
        return f"Demerger {target} → {new_co} ({rnum}:{rden}{pct_text}) on {ex}"
    if kind == "MERGER":
        new_co = op.get("new_name") or op.get("new_isin") or "merged company"
        return f"Merger {target} → {new_co} ({rnum}:{rden}) on {ex}"
    return f"{kind} {target} on {ex}"


def _describe_corporate_action_notice_op(op: Mapping[str, Any]) -> str:
    kind = str(op.get("notice_kind") or "OTHER").replace("_", " ").title()
    target = op.get("isin") or f"instrument #{op.get('instrument_id')}"
    ex = op.get("ex_date", "")
    return f"{kind} notice for {target} on {ex} (needs details)"


def _describe_transaction_edit_op(op: Mapping[str, Any]) -> str:
    fields = ", ".join(sorted((op.get("changes") or {}).keys()))
    return f"Edit transaction #{op.get('event_id')} ({fields})"


def _describe_transaction_delete_op(op: Mapping[str, Any]) -> str:
    return f"Delete transaction #{op.get('event_id')}"


OPERATION_HANDLERS: dict[str, OperationHandler] = {
    "corporate_action": OperationHandler(
        kind="corporate_action",
        validate=_validate_corporate_action_op,
        canonicalize=_canonicalize_corporate_action_op,
        describe=_describe_corporate_action_op,
    ),
    "corporate_action_notice": OperationHandler(
        kind="corporate_action_notice",
        validate=_validate_corporate_action_notice_op,
        canonicalize=_canonicalize_corporate_action_notice_op,
        describe=_describe_corporate_action_notice_op,
    ),
    "transaction_edit": OperationHandler(
        kind="transaction_edit",
        validate=_validate_transaction_edit_op,
        canonicalize=_canonicalize_transaction_edit_op,
        describe=_describe_transaction_edit_op,
    ),
    "transaction_delete": OperationHandler(
        kind="transaction_delete",
        validate=_validate_transaction_delete_op,
        canonicalize=_canonicalize_transaction_delete_op,
        describe=_describe_transaction_delete_op,
    ),
}


def validate_operations(
    operations: Any,
    *,
    path: str = "operations",
    default_op: str = "corporate_action",
    allowed_ops: frozenset[str] | None = None,
    max_ops: int | None = None,
) -> list[dict[str, Any]]:
    """Syntactically validate a list of change-set operations without DB lookups."""
    limit = max_ops if max_ops is not None else MAX_OPS_PER_OPTION
    if not isinstance(operations, list) or not operations:
        raise ChangeSetValidationError(f"{path} must be a non-empty array of operations.")
    if len(operations) > limit:
        raise ChangeSetValidationError(f"{path} can have at most {limit} operations.")
    out: list[dict[str, Any]] = []
    seen_event_ids: set[int] = set()
    for idx, raw in enumerate(operations):
        if not isinstance(raw, Mapping):
            raise ChangeSetValidationError(f"{path}[{idx}] must be a JSON object.")
        raw_op = raw.get("op")
        if raw_op is None or raw_op == "":
            if default_op:
                op_kind = default_op.strip().lower()
            else:
                raise ChangeSetValidationError(f"{path}[{idx}].op is required.")
        else:
            if not isinstance(raw_op, str):
                raise ChangeSetValidationError(f"{path}[{idx}].op must be a string.")
            op_kind = raw_op.strip().lower()
        if allowed_ops is not None and op_kind not in allowed_ops:
            raise ChangeSetValidationError(
                f"{path}[{idx}].op '{op_kind}' is not allowed for this tool. "
                f"Allowed: {', '.join(sorted(allowed_ops))}."
            )
        handler = OPERATION_HANDLERS.get(op_kind)
        if handler is None:
            raise ChangeSetValidationError(
                f"{path}[{idx}].op '{op_kind}' is not supported. "
                f"Supported: {', '.join(sorted(OPERATION_HANDLERS))}."
            )
        norm = handler.validate(raw, f"{path}[{idx}]")
        if op_kind in TRANSACTION_OP_KINDS:
            eid = int(norm["event_id"])
            if eid in seen_event_ids:
                raise ChangeSetValidationError(
                    f"{path}[{idx}].event_id #{eid} appears more than once in this batch."
                )
            seen_event_ids.add(eid)
        out.append(norm)
    return out


def validate_change_set_payload(
    *,
    operations: Any,
    evidence: Any = None,
    choices: Any = None,
    default_op: str = "corporate_action",
    allowed_ops: frozenset[str] | None = None,
    max_ops: int | None = None,
) -> dict[str, Any]:
    """Validate and normalize a change-set submission payload (no DB access)."""
    norm_ops = validate_operations(
        operations,
        path="operations",
        default_op=default_op,
        allowed_ops=allowed_ops,
        max_ops=max_ops,
    )
    has_notice = any(str(op.get("op") or "") in NOTICE_OP_KINDS for op in norm_ops)
    if has_notice:
        if len(norm_ops) != 1 or not is_notice_change_set(norm_ops):
            raise ChangeSetValidationError(
                "Informational corporate_action_notice items must be standalone and cannot be "
                "mixed with executable operations."
            )
        if choices is not None:
            raise ChangeSetValidationError(
                "Informational corporate_action_notice items cannot define choices."
            )
    norm_evidence = validate_evidence(evidence, path="evidence")
    options: list[dict[str, Any]] = []

    if choices is not None:
        if not isinstance(choices, list) or not choices:
            raise ChangeSetValidationError("choices must be a non-empty array when provided.")
        if len(choices) > MAX_CHOICES:
            raise ChangeSetValidationError(f"choices can have at most {MAX_CHOICES} options.")
        seen_ids: set[str] = set()
        for idx, raw_choice in enumerate(choices):
            cpath = f"choices[{idx}]"
            if not isinstance(raw_choice, Mapping):
                raise ChangeSetValidationError(f"{cpath} must be a JSON object.")
            unknown = sorted(set(raw_choice.keys()) - {"id", "label", "operations", "evidence"})
            if unknown:
                raise ChangeSetValidationError(f"{cpath}: unknown field(s): {', '.join(unknown)}.")
            label = raw_choice.get("label")
            if not isinstance(label, str) or not label.strip():
                raise ChangeSetValidationError(f"{cpath}.label must be a non-empty string.")
            label_clean = label.strip()
            if len(label_clean) > MAX_LABEL_CHARS:
                raise ChangeSetValidationError(
                    f"{cpath}.label exceeds {MAX_LABEL_CHARS} characters."
                )
            cid_raw = raw_choice.get("id")
            if cid_raw is not None and (not isinstance(cid_raw, str) or not cid_raw.strip()):
                raise ChangeSetValidationError(f"{cpath}.id must be a non-empty string.")
            cid = cid_raw.strip() if isinstance(cid_raw, str) else f"option-{idx + 1}"
            if cid in seen_ids:
                raise ChangeSetValidationError(f"{cpath}.id '{cid}' is duplicated.")
            seen_ids.add(cid)
            choice_ops = validate_operations(
                raw_choice.get("operations"),
                path=f"{cpath}.operations",
                default_op=default_op,
                allowed_ops=allowed_ops,
                max_ops=max_ops,
            )
            if any(str(op.get("op") or "") in NOTICE_OP_KINDS for op in choice_ops):
                raise ChangeSetValidationError(
                    f"{cpath}.operations: corporate_action_notice cannot appear inside choices."
                )
            choice_ev = validate_evidence(raw_choice.get("evidence"), path=f"{cpath}.evidence")
            options.append(
                {
                    "id": cid,
                    "label": label_clean,
                    "operations": choice_ops,
                    "evidence": choice_ev or norm_evidence,
                    "ops_fingerprint": canonical_ops_fingerprint(choice_ops),
                }
            )
    else:
        if is_transaction_change_set(norm_ops):
            edits = sum(1 for o in norm_ops if o.get("op") == "transaction_edit")
            deletes = sum(1 for o in norm_ops if o.get("op") == "transaction_delete")
            parts: list[str] = []
            if edits:
                parts.append(f"{edits} edit{'s' if edits != 1 else ''}")
            if deletes:
                parts.append(f"{deletes} deletion{'s' if deletes != 1 else ''}")
            primary_label = "Transaction changes: " + ", ".join(parts)
        else:
            primary_label = " + ".join(describe_operation(op) for op in norm_ops)
        options.append(
            {
                "id": "option-1",
                "label": primary_label[:MAX_LABEL_CHARS],
                "operations": norm_ops,
                "evidence": norm_evidence,
                "ops_fingerprint": canonical_ops_fingerprint(norm_ops),
            }
        )

    return {
        "operations": norm_ops,
        "evidence": norm_evidence,
        "options": options,
    }


def describe_operation(op: Mapping[str, Any]) -> str:
    handler = OPERATION_HANDLERS.get(str(op.get("op") or "corporate_action"))
    if handler is None:
        return str(op.get("op") or "operation")
    return handler.describe(op)


def _canonical_target_token(conn: sqlite3.Connection | None, op: Mapping[str, Any]) -> str | None:
    """Canonical target instrument token for MERGER/DEMERGER/ISIN_CHANGE."""
    new_id = op.get("new_instrument_id")
    new_isin = op.get("new_isin")
    if conn is not None:
        if isinstance(new_id, int):
            row = conn.execute("SELECT id, isin FROM instruments WHERE id = ?", (new_id,)).fetchone()
            if row is not None:
                canon = canonical_instrument_id(conn, int(row["id"]))
                crow = conn.execute("SELECT isin FROM instruments WHERE id = ?", (canon,)).fetchone()
                if crow is not None and crow["isin"]:
                    return f"ISIN:{str(crow['isin']).upper()}"
                return f"ID:{canon}"
        if isinstance(new_isin, str) and new_isin:
            cleaned = clean_isin(new_isin)
            row = resolve_isin_row(conn, cleaned)
            if row is not None:
                canon = canonical_instrument_id(conn, int(row["id"]))
                crow = conn.execute("SELECT isin FROM instruments WHERE id = ?", (canon,)).fetchone()
                if crow is not None and crow["isin"]:
                    return f"ISIN:{str(crow['isin']).upper()}"
                return f"ID:{canon}"
            return f"ISIN:{cleaned}"
    if isinstance(new_isin, str) and new_isin:
        return f"ISIN:{clean_isin(new_isin)}"
    if isinstance(new_id, int):
        return f"ID:{new_id}"
    return None


def canonical_ops_fingerprint(
    ops: Sequence[Mapping[str, Any]],
    *,
    conn: sqlite3.Connection | None = None,
) -> str:
    """Deterministic SHA-256 fingerprint of a normalized operation sequence."""
    canonical: list[dict[str, Any]] = []
    for op in ops:
        entry = OPERATION_HANDLERS[str(op.get("op") or "corporate_action")].canonicalize(op)
        if conn is not None and entry.get("op") in ("corporate_action", "corporate_action_notice"):
            entry["instrument"] = _canonical_instrument_token(conn, entry)
            entry.pop("isin", None)
            entry.pop("instrument_id", None)
            if entry.get("op") == "corporate_action":
                target_tok = _canonical_target_token(conn, entry)
                if target_tok is not None:
                    entry["target_instrument"] = target_tok
                    entry.pop("new_isin", None)
                    entry.pop("new_instrument_id", None)
        canonical.append(entry)
    # Standardize same-day corporate-action operation order (`SPLIT -> BONUS -> ... -> ISIN_CHANGE`)
    # so `[BONUS, SPLIT]` and `[SPLIT, BONUS]` for the same instrument and ex_date share one fingerprint.
    if (
        len(canonical) > 1
        and all(e.get("op") == "corporate_action" for e in canonical)
        and len({(e.get("instrument") or e.get("isin") or e.get("instrument_id"), e.get("ex_date")) for e in canonical}) == 1
    ):
        canonical.sort(
            key=lambda e: (
                _CA_KIND_CANONICAL_ORDER.get(str(e.get("action_kind") or ""), 99),
                json.dumps(e, sort_keys=True, separators=(",", ":")),
            )
        )
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _canonical_instrument_token(conn: sqlite3.Connection, op: Mapping[str, Any]) -> str:
    """Canonical instrument identifier for dedup keys (collapses linked ISINs when known)."""
    inst_id = op.get("instrument_id")
    isin = op.get("isin")
    if isinstance(inst_id, int):
        row = conn.execute("SELECT id, isin FROM instruments WHERE id = ?", (inst_id,)).fetchone()
        if row is not None:
            canon = canonical_instrument_id(conn, int(row["id"]))
            canon_row = conn.execute("SELECT isin FROM instruments WHERE id = ?", (canon,)).fetchone()
            if canon_row is not None and canon_row["isin"]:
                return f"ISIN:{str(canon_row['isin']).upper()}"
            return f"ID:{canon}"
        return f"ID:{inst_id}"
    if isinstance(isin, str) and isin:
        cleaned = clean_isin(isin)
        row = resolve_isin_row(conn, cleaned)
        if row is not None:
            canon = canonical_instrument_id(conn, int(row["id"]))
            canon_row = conn.execute("SELECT isin FROM instruments WHERE id = ?", (canon,)).fetchone()
            if canon_row is not None and canon_row["isin"]:
                return f"ISIN:{str(canon_row['isin']).upper()}"
            return f"ID:{canon}"
        return f"ISIN:{cleaned}"
    return "UNKNOWN"


def change_set_dedup_key(conn: sqlite3.Connection, ops: Sequence[Mapping[str, Any]]) -> str:
    """Compute an accurate dedup key for a corporate-action change set or informational notice."""
    if len(ops) == 1 and str(ops[0].get("op") or "") == "corporate_action_notice":
        op = ops[0]
        inst_tok = _canonical_instrument_token(conn, op)
        nkind = str(op.get("notice_kind") or "OTHER").upper()
        ex_date = str(op.get("ex_date") or "")
        purpose_norm = " ".join(str(op.get("purpose_text") or "").upper().split())
        phash = hashlib.sha256(purpose_norm.encode("utf-8")).hexdigest()[:8]
        return f"ca-notice:{inst_tok}:{nkind}:{ex_date}:{phash}"
    if len(ops) == 1:
        op = ops[0]
        inst_tok = _canonical_instrument_token(conn, op)
        kind = str(op.get("action_kind") or "").upper()
        ex_date = str(op.get("ex_date") or "")
        key = f"ca:{inst_tok}:{kind}:{ex_date}"
        if kind in ("DEMERGER", "MERGER"):
            target = (
                str(op.get("new_isin") or "").upper()
                or (f"ID:{op['new_instrument_id']}" if op.get("new_instrument_id") else "")
                or str(op.get("new_name") or "").strip().upper()
            )
            if target:
                key = f"{key}:{target}"
        return key
    primary = _canonical_instrument_token(conn, ops[0])
    kinds = "+".join(sorted(str(op.get("action_kind") or "").upper() for op in ops))
    ex_date = str(ops[0].get("ex_date") or "")
    return f"ca-set:{primary}:{kinds}:{ex_date}"


def _resolve_op_instrument_id(conn: sqlite3.Connection, op: Mapping[str, Any]) -> int | None:
    inst_id = op.get("instrument_id")
    if isinstance(inst_id, int):
        row = conn.execute("SELECT id FROM instruments WHERE id = ?", (inst_id,)).fetchone()
        return int(row["id"]) if row is not None else None
    isin = op.get("isin")
    if isinstance(isin, str) and isin:
        cleaned = clean_isin(isin)
        row = stored_instrument_row_by_isin(conn, cleaned) or resolve_isin_row(conn, cleaned)
        return int(row["id"]) if row is not None else None
    return None


def all_ops_already_recorded(conn: sqlite3.Connection, ops: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if every corporate action op in `ops` is already live in `corporate_actions`."""
    if not ops:
        return False
    for op in ops:
        if str(op.get("op") or "corporate_action") != "corporate_action":
            return False
        inst_id = _resolve_op_instrument_id(conn, op)
        if inst_id is None:
            return False
        canon_id = canonical_instrument_id(conn, inst_id)
        kind = str(op.get("action_kind") or "").upper()
        ex_date = str(op.get("ex_date") or "")
        rows = conn.execute(
            """
            SELECT * FROM corporate_actions
            WHERE retired_at IS NULL
              AND action_kind = ?
              AND ex_date = ?
              AND instrument_id IN (?, ?)
            """,
            (kind, ex_date, inst_id, canon_id),
        ).fetchall()
        matched = False
        for row in rows:
            if kind in ("SPLIT", "BONUS"):
                if _normalized_ratio_pair(row["ratio_num"], row["ratio_den"]) != _normalized_ratio_pair(
                    op.get("ratio_num", "1"), op.get("ratio_den", "1")
                ):
                    continue
            else:
                if Decimal(str(row["ratio_num"])) != Decimal(str(op.get("ratio_num", "1"))):
                    continue
                if Decimal(str(row["ratio_den"])) != Decimal(str(op.get("ratio_den", "1"))):
                    continue
            row_allot = str(row["allotment_date"] or "") or None
            op_allot = str(op.get("allotment_date") or "") or None
            if row_allot != op_allot:
                continue
            detail = json.loads(row["detail"] or "{}")
            if kind in ("DEMERGER", "MERGER", "ISIN_CHANGE"):
                target_isin = str(op.get("new_isin") or "").upper() or None
                target_id = op.get("new_instrument_id")
                row_new_id = row["new_instrument_id"]
                if target_id is not None and row_new_id != target_id:
                    continue
                if target_isin is not None:
                    row_new_isin: str | None = None
                    if row_new_id is not None:
                        trow = conn.execute(
                            "SELECT isin FROM instruments WHERE id = ?", (int(row_new_id),)
                        ).fetchone()
                        if trow is not None and trow["isin"]:
                            row_new_isin = str(trow["isin"]).upper()
                    if row_new_isin is None and detail.get("new_isin"):
                        row_new_isin = str(detail["new_isin"]).upper()
                    if row_new_isin != target_isin:
                        continue
            if kind == "DEMERGER":
                row_pct = detail.get("retained_cost_pct")
                op_pct = op.get("retained_cost_pct")
                if (row_pct is None) != (op_pct is None):
                    continue
                if row_pct is not None and Decimal(str(row_pct)) != Decimal(str(op_pct)):
                    continue
            matched = True
            break
        if not matched:
            return False
    return True


def _build_draft_for_op(conn: sqlite3.Connection, op: Mapping[str, Any]) -> corp_actions.ActionDraft:
    inst_id = _resolve_op_instrument_id(conn, op)
    if inst_id is None:
        target = op.get("isin") or f"instrument #{op.get('instrument_id')}"
        raise corp_actions.CorporateActionNotFound(
            f"Instrument {target} is not in your portfolio yet."
        )
    return corp_actions.parse_draft(
        instrument_id=inst_id,
        action_kind=str(op["action_kind"]),
        ex_date=op["ex_date"],
        record_date=op.get("record_date"),
        allotment_date=op.get("allotment_date"),
        ratio_num=op.get("ratio_num", "1"),
        ratio_den=op.get("ratio_den", "1"),
        retained_cost_pct=op.get("retained_cost_pct"),
        new_instrument_id=op.get("new_instrument_id"),
        new_isin=op.get("new_isin"),
        new_name=op.get("new_name"),
    )


def _fetch_active_event_row(conn: sqlite3.Connection, event_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT le.*, a.institution, a.external_id, a.kind AS account_kind, a.owner_pan,
               i.name AS instrument_name, i.kind AS instrument_kind, i.isin AS instrument_isin
        FROM ledger_events le
        JOIN accounts a ON a.id = le.account_id
        JOIN instruments i ON i.id = le.instrument_id
        WHERE le.id = ?
          AND le.event_type != 'REVERSAL'
          AND NOT EXISTS (
              SELECT 1 FROM ledger_events rev
              WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
          )
        """,
        (event_id,),
    ).fetchone()


def _detail_decimal_str(detail: Mapping[str, Any], key: str) -> str | None:
    raw = detail.get(key)
    if raw is None or raw == "":
        return None
    try:
        return plain_units(Decimal(str(raw)))
    except InvalidOperation:
        return str(raw)


def _row_snapshot_values(row: sqlite3.Row) -> dict[str, Any]:
    detail = _detail_dict(row["detail"])
    ev_type = str(row["event_type"])
    facts = _stored_facts(row, detail)
    acq_on = detail.get(ACQUIRED_ON_KEY) if ev_type in ACQUIRED_ON_EVENT_TYPES else None
    return {
        "event_type": ev_type,
        "trade_date": str(row["trade_date"]),
        "quantity": plain_units(Decimal(str(row["quantity"]))),
        "price": plain_units(Decimal(str(row["price"]))),
        "amount": plain_units(Decimal(str(row["amount"]))),
        "fees": plain_units(Decimal(str(row["fees"]))),
        "cost_known": facts.cost_known,
        "acquired_on": str(acq_on) if acq_on else None,
        "employee_amount": _detail_decimal_str(detail, EPF_EMPLOYEE_KEY),
        "employer_amount": _detail_decimal_str(detail, EPF_EMPLOYER_KEY),
        "voluntary_amount": _detail_decimal_str(detail, "voluntary_amount"),
        "taxable_corpus": _detail_decimal_str(detail, EPF_TAXABLE_CORPUS_KEY),
    }


def _check_expected_match(row: sqlite3.Row, expected: Mapping[str, Any]) -> list[str]:
    """Compare stored DB row against `expected`. Return list of mismatched field names."""
    snap = _row_snapshot_values(row)
    mismatches: list[str] = []
    if str(snap["event_type"]).upper() != str(expected["event_type"]).upper():
        mismatches.append("event_type")
    if str(snap["trade_date"]) != str(expected["trade_date"]):
        mismatches.append("trade_date")
    for dec_f in ("quantity", "price", "amount", "fees"):
        if Decimal(str(snap[dec_f])) != Decimal(str(expected[dec_f])):
            mismatches.append(dec_f)
    if "cost_known" in expected and expected["cost_known"] is not None:
        if snap["cost_known"] != expected["cost_known"]:
            mismatches.append("cost_known")
    if "acquired_on" in expected:
        if (snap["acquired_on"] or None) != (expected["acquired_on"] or None):
            mismatches.append("acquired_on")
    for opt_dec in ("employee_amount", "employer_amount", "voluntary_amount", "taxable_corpus"):
        if opt_dec in expected:
            s_val = snap[opt_dec]
            e_val = expected[opt_dec]
            if (s_val is None) != (e_val is None):
                mismatches.append(opt_dec)
            elif s_val is not None and e_val is not None:
                if Decimal(str(s_val)) != Decimal(str(e_val)):
                    mismatches.append(opt_dec)
    return mismatches


def _compute_field_diffs(
    before_snap: Mapping[str, Any],
    after_row: sqlite3.Row,
    requested_changes: Mapping[str, Any],
) -> list[dict[str, Any]]:
    after_snap = _row_snapshot_values(after_row)
    diffs: list[dict[str, Any]] = []
    for fld in _EDITABLE_FIELDS:
        b_val = before_snap.get(fld)
        a_val = after_snap.get(fld)
        if fld in _DECIMAL_CHANGE_FIELDS:
            same = (b_val is None and a_val is None) or (
                b_val is not None
                and a_val is not None
                and Decimal(str(b_val)) == Decimal(str(a_val))
            )
        else:
            same = b_val == a_val
        if same:
            continue
        diffs.append(
            {
                "field": fld,
                "before": "" if b_val is None else (str(b_val).lower() if isinstance(b_val, bool) else str(b_val)),
                "after": "" if a_val is None else (str(a_val).lower() if isinstance(a_val, bool) else str(a_val)),
                "derived": fld not in requested_changes,
            }
        )
    return diffs


def _summarize_holdings_by_account(
    ledger: Any, replay: Any
) -> dict[tuple[int, int], dict[str, Any]]:
    """Map `(account_id, canonical_instrument_id)` -> units, cost, value, kind across ALL accounts."""
    totals: dict[tuple[int, int], dict[str, Any]] = {}
    for lot in replay.open_lots:
        key = (lot.account_id, lot.instrument_id)
        entry = totals.get(key)
        if entry is None:
            inst = ledger.instruments.get(lot.instrument_id)
            kind = "custom" if inst is not None and inst.kind == "custom" else "units"
            entry = {"units": ZERO, "cost": ZERO, "value": None, "kind": kind}
            totals[key] = entry
        entry["units"] += lot.remaining_units
        entry["cost"] += lot.remaining_cost

    # Attach stated market value for custom assets so VALUATION edits show exact before -> after!
    for (acc_id, inst_id), entry in totals.items():
        if entry["kind"] == "custom":
            px = latest_price(ledger, inst_id, max_step_back_days=None, account_id=acc_id)
            entry["value"] = (entry["units"] * px.price) if px is not None else None

    # Include cash-balance holdings (FD, EPF, PPF).
    for (acc_id, inst_id), state in replay.cash_balances.items():
        totals[(acc_id, inst_id)] = {
            "units": state.balance,
            "cost": state.invested,
            "value": state.balance,
            "kind": "cash",
        }
    return totals


def _build_account_impacts(
    before_ledger: Any,
    before_replay: Any,
    after_ledger: Any,
    after_replay: Any,
) -> list[dict[str, Any]]:
    before_map = _summarize_holdings_by_account(before_ledger, before_replay)
    after_map = _summarize_holdings_by_account(after_ledger, after_replay)
    all_keys = sorted(set(before_map.keys()) | set(after_map.keys()))
    account_impacts: list[dict[str, Any]] = []
    for acc_id, inst_id in all_keys:
        b = before_map.get((acc_id, inst_id))
        a = after_map.get((acc_id, inst_id))
        kind = (a or b)["kind"]  # type: ignore[index]
        b_units = b["units"] if b is not None else ZERO
        a_units = a["units"] if a is not None else ZERO
        b_cost = b["cost"] if b is not None else ZERO
        a_cost = a["cost"] if a is not None else ZERO
        b_val = b["value"] if b is not None else None
        a_val = a["value"] if a is not None else None
        if b_units == a_units and b_cost == a_cost and b_val == a_val:
            continue
        acc = after_ledger.accounts.get(acc_id) or before_ledger.accounts.get(acc_id)
        inst = after_ledger.instruments.get(inst_id) or before_ledger.instruments.get(inst_id)
        acc_label = (
            format_account_label(acc.institution, acc.external_id, acc.kind)
            if acc is not None
            else f"Account #{acc_id}"
        )
        owner_pan_masked = mask_pan(acc.owner_pan) if acc is not None and acc.owner_pan else None
        if kind == "cash":
            b_u_txt = f"{to_paisa(b_units):.2f}"
            a_u_txt = f"{to_paisa(a_units):.2f}"
            d_u_txt = f"{to_paisa(a_units - b_units):.2f}"
        else:
            b_u_txt = corp_actions.units_text(b_units)
            a_u_txt = corp_actions.units_text(a_units)
            d_u_txt = corp_actions.units_text(a_units - b_units)
        b_v_txt = f"{to_paisa(b_val):.2f}" if b_val is not None else None
        a_v_txt = f"{to_paisa(a_val):.2f}" if a_val is not None else None
        d_v_txt = (
            f"{to_paisa((a_val or ZERO) - (b_val or ZERO)):.2f}"
            if (b_val is not None or a_val is not None)
            else None
        )
        account_impacts.append(
            {
                "account_id": acc_id,
                "account_label": acc_label,
                "owner_pan_masked": owner_pan_masked,
                "instrument_id": inst_id,
                "instrument_name": inst.name if inst is not None else f"Instrument #{inst_id}",
                "isin": inst.isin if inst is not None else None,
                "impact_kind": kind,
                "before_units": b_u_txt,
                "after_units": a_u_txt,
                "delta_units": d_u_txt,
                "before_cost": f"{to_paisa(b_cost):.2f}",
                "after_cost": f"{to_paisa(a_cost):.2f}",
                "before_value": b_v_txt,
                "after_value": a_v_txt,
                "delta_value": d_v_txt,
            }
        )
    return account_impacts


def _total_realized_gain(rep: Any) -> Decimal:
    return (
        rep.ltcg_112a_gain
        + rep.stcg_111a_gain
        + rep.stcg_slab_gain
        + rep.ltcg_112_gain
        + rep.exempt_gain
    )


def _build_gains_and_overall_impact(
    before_ledger: Any,
    before_replay: Any,
    after_ledger: Any,
    after_replay: Any,
    account_impacts: Sequence[Mapping[str, Any]],
    *,
    touched_fys: set[str],
    touched_pans: set[str],
    effective_as_of: date,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    fys = set(touched_fys)
    fys.add(indian_fy(effective_as_of))
    pans = set(touched_pans)
    for led, rep in ((before_ledger, before_replay), (after_ledger, after_replay)):
        for m in rep.closed_matches:
            if m.owner_pan:
                pans.add(m.owner_pan)
            fys.add(indian_fy(m.sell_date))
        for ud in rep.unmatched_disposals:
            acc = led.accounts.get(ud.account_id)
            if acc is not None and acc.owner_pan:
                pans.add(acc.owner_pan)
            fys.add(indian_fy(ud.date))

    gains_impacts: list[dict[str, Any]] = []
    tot_b_gain = ZERO
    tot_a_gain = ZERO
    tot_b_tax = ZERO
    tot_a_tax = ZERO
    has_incomplete = False

    for fy in sorted(fys):
        for pan in sorted(pans):
            if pan not in before_ledger.pans and pan not in after_ledger.pans:
                continue
            b_rep = realized_gains(before_ledger, fy, pan, before_replay)
            a_rep = realized_gains(after_ledger, fy, pan, after_replay)
            b_gain = _total_realized_gain(b_rep)
            a_gain = _total_realized_gain(a_rep)
            b_tax = b_rep.estimated_total_tax
            a_tax = a_rep.estimated_total_tax
            if (
                b_gain == a_gain
                and b_tax == a_tax
                and b_rep.excluded_sales_count == a_rep.excluded_sales_count
                and b_rep.totals_complete == a_rep.totals_complete
            ):
                continue
            tot_b_gain += b_gain
            tot_a_gain += a_gain
            tot_b_tax += b_tax
            tot_a_tax += a_tax
            if not a_rep.totals_complete or a_rep.excluded_sales_count > 0:
                has_incomplete = True
            gains_impacts.append(
                {
                    "fy": fy,
                    "owner_pan_masked": mask_pan(pan),
                    "before_realized_gain": f"{to_paisa(b_gain):.2f}",
                    "after_realized_gain": f"{to_paisa(a_gain):.2f}",
                    "delta_realized_gain": f"{to_paisa(a_gain - b_gain):.2f}",
                    "before_estimated_tax": f"{to_paisa(b_tax):.2f}",
                    "after_estimated_tax": f"{to_paisa(a_tax):.2f}",
                    "delta_estimated_tax": f"{to_paisa(a_tax - b_tax):.2f}",
                    "before_excluded_sales_count": b_rep.excluded_sales_count,
                    "after_excluded_sales_count": a_rep.excluded_sales_count,
                    "totals_complete": a_rep.totals_complete,
                    "estimate_note": a_rep.estimate_note,
                }
            )

    tot_b_cost = sum((Decimal(str(i["before_cost"])) for i in account_impacts), ZERO)
    tot_a_cost = sum((Decimal(str(i["after_cost"])) for i in account_impacts), ZERO)
    overall_impact = {
        "holdings_affected": len(account_impacts),
        "before_cost": f"{to_paisa(tot_b_cost):.2f}",
        "after_cost": f"{to_paisa(tot_a_cost):.2f}",
        "delta_cost": f"{to_paisa(tot_a_cost - tot_b_cost):.2f}",
        "before_realized_gain": f"{to_paisa(tot_b_gain):.2f}",
        "after_realized_gain": f"{to_paisa(tot_a_gain):.2f}",
        "delta_realized_gain": f"{to_paisa(tot_a_gain - tot_b_gain):.2f}",
        "before_estimated_tax": f"{to_paisa(tot_b_tax):.2f}",
        "after_estimated_tax": f"{to_paisa(tot_a_tax):.2f}",
        "delta_estimated_tax": f"{to_paisa(tot_a_tax - tot_b_tax):.2f}",
        "affected_fys": sorted({g["fy"] for g in gains_impacts}),
        "has_incomplete_gains": has_incomplete,
    }
    return gains_impacts, overall_impact


def _shortfalls_payload(exc: ShortfallRequiredError) -> list[dict[str, Any]]:
    return [
        {
            "instrument_id": s.instrument_id,
            "instrument_name": s.instrument_name,
            "account_id": s.account_id,
            "account_label": s.account_label,
            "trade_date": s.trade_date.isoformat(),
            "units_short": format_event_decimal(s.units, 4),
        }
        for s in exc.shortfalls
    ]


def _shortfalls_signature(shortfalls: Sequence[Mapping[str, Any]]) -> str:
    if not shortfalls:
        return ""
    raw = json.dumps(list(shortfalls), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _preview_transaction_change_set(
    conn: sqlite3.Connection,
    ops: Sequence[Mapping[str, Any]],
    *,
    excluded_indices: Sequence[int] = (),
    confirm_shortfall: bool = False,
    frozen_nps_expansions: Mapping[str, Any] | None = None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Preview a transaction edit/delete batch inside a rolled-back SAVEPOINT."""
    effective_as_of = as_of or today_ist()
    excluded_set = {int(i) for i in excluded_indices if 0 <= int(i) < len(ops)}
    frozen_map = frozen_nps_expansions or {}

    before_ledger = load_ledger(conn, as_of=effective_as_of)
    before_replay = replay_lots(before_ledger)

    op_effects: list[dict[str, Any]] = []
    warnings: list[str] = []
    blocking_errors: list[str] = []
    shortfalls: list[dict[str, Any]] = []
    shortfall_message: str | None = None

    touched_inst_ids: set[int] = set()
    touched_fys: set[str] = set()
    touched_pans: set[str] = set()
    group_tick_states: dict[str, set[bool]] = {}
    row_by_idx: dict[int, sqlite3.Row | None] = {}
    pre_status: dict[int, tuple[str, str]] = {}
    linked_meta: dict[int, tuple[str | None, list[int]]] = {}

    # Phase 1: Evaluate expected values and NPS group links on ALL rows (ticked and unticked).
    for idx, op in enumerate(ops):
        eid = int(op["event_id"])
        row = _fetch_active_event_row(conn, eid)
        row_by_idx[idx] = row
        cid: str | None = None
        sibling_ids: list[int] = []
        if row is not None:
            from chavanni.core.pans import decrypt_pan_value

            touched_inst_ids.add(int(row["instrument_id"]))
            touched_fys.add(indian_fy(date.fromisoformat(str(row["trade_date"]))))
            if row["owner_pan"]:
                touched_pans.add(str(decrypt_pan_value(conn, row["owner_pan"])))
            det = _detail_dict(row["detail"])
            if det.get("nps_scheme_change") and det.get("change_id"):
                cid = str(det["change_id"]).strip()
                exp_rows, _ = _expanded_change_deletion(conn, [eid])
                sibling_ids = sorted(int(r["id"]) for r in exp_rows if int(r["id"]) != eid)
                for r in exp_rows:
                    touched_inst_ids.add(int(r["instrument_id"]))
                if op.get("op") == "transaction_delete":
                    group_tick_states.setdefault(cid, set()).add(idx not in excluded_set)
        linked_meta[idx] = (cid, sibling_ids)

        if row is None:
            pre_status[idx] = (
                "stale",
                "Changed since proposed: transaction is no longer active.",
            )
            continue
        mismatches = _check_expected_match(row, op["expected"])
        if mismatches:
            pre_status[idx] = (
                "stale",
                f"Changed since proposed ({', '.join(mismatches)} changed).",
            )
            continue
        if op.get("op") == "transaction_delete" and str(eid) in frozen_map:
            frozen_entry = frozen_map[str(eid)]
            expected_sibs = sorted(int(x) for x in (frozen_entry.get("sibling_ids") or []))
            expected_cid = frozen_entry.get("change_id")
            if expected_cid != cid or expected_sibs != sibling_ids:
                pre_status[idx] = (
                    "stale",
                    "Changed since proposed: linked NPS scheme-change legs changed.",
                )
                continue

    for cid, states in sorted(group_tick_states.items()):
        if len(states) > 1:
            blocking_errors.append(
                f"Linked NPS scheme-change legs ({cid}) must be ticked or unticked together."
            )

    # Phase 2: Simulate ticked ready rows inside a rolled-back SAVEPOINT.
    sp_name = "chavanni_cs_preview"
    started_tx = not conn.in_transaction
    if started_tx:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute(f"SAVEPOINT {sp_name}")
    try:
        before_unmatched = (
            unmatched_units_by_key(conn, sorted(touched_inst_ids))
            if touched_inst_ids
            else {}
        )
        already_deleted_ids: set[int] = set()

        for idx, op in enumerate(ops):
            eid = int(op["event_id"])
            op_kind = str(op["op"])
            row = row_by_idx[idx]
            is_excluded = idx in excluded_set
            cid, sibling_ids = linked_meta[idx]
            acc_label = (
                format_account_label(row["institution"], row["external_id"], row["account_kind"])
                if row is not None
                else None
            )
            owner_pan_masked = None
            if row is not None and row["owner_pan"]:
                from chavanni.core.pans import decrypt_pan_value

                owner_pan_masked = mask_pan(decrypt_pan_value(conn, row["owner_pan"]))
            before_snap = _row_snapshot_values(row) if row is not None else None

            base_effect: dict[str, Any] = {
                "index": idx,
                "op": op_kind,
                "action_kind": op_kind.upper(),
                "event_id": eid,
                "description": describe_operation(op),
                "trade_date": str(row["trade_date"]) if row is not None else str(op["expected"]["trade_date"]),
                "event_type": str(row["event_type"]) if row is not None else str(op["expected"]["event_type"]),
                "instrument_id": int(row["instrument_id"]) if row is not None else None,
                "instrument_name": str(row["instrument_name"]) if row is not None else None,
                "instrument_kind": str(row["instrument_kind"]) if row is not None else None,
                "account_label": acc_label,
                "owner_pan_masked": owner_pan_masked,
                "reason": op.get("reason"),
                "excluded": is_excluded,
                "linked_group_id": cid if op_kind == "transaction_delete" else None,
                "linked_event_ids": sibling_ids if op_kind == "transaction_delete" else [],
                "current_values": before_snap,
                "field_diffs": [],
            }

            if idx in pre_status:
                st, msg = pre_status[idx]
                base_effect["status"] = st
                base_effect["message"] = msg
                op_effects.append(base_effect)
                continue

            if is_excluded:
                base_effect["status"] = "skipped"
                base_effect["message"] = "Skipped by reviewer."
                op_effects.append(base_effect)
                continue

            assert row is not None and before_snap is not None
            try:
                if op_kind == "transaction_edit":
                    changes = op["changes"]
                    if "trade_date" in changes:
                        touched_fys.add(indian_fy(date.fromisoformat(str(changes["trade_date"]))))
                    res = edit_event(
                        conn,
                        eid,
                        event_type=changes.get("event_type"),
                        trade_date=changes.get("trade_date"),
                        quantity=changes.get("quantity"),
                        price=changes.get("price"),
                        amount=changes.get("amount"),
                        fees=changes.get("fees"),
                        cost_known=changes.get("cost_known"),
                        acquired_on=changes.get("acquired_on"),
                        employee_amount=changes.get("employee_amount"),
                        employer_amount=changes.get("employer_amount"),
                        voluntary_amount=changes.get("voluntary_amount"),
                        taxable_corpus=changes.get("taxable_corpus"),
                        confirm_shortfall=True,
                    )
                    new_id = int(res["id"])
                    if new_id == eid:
                        msg = "No-op edit: proposed values match the current transaction."
                        blocking_errors.append(f"Transaction #{eid}: {msg}")
                        base_effect["status"] = "blocked"
                        base_effect["message"] = msg
                    else:
                        after_row = _fetch_active_event_row(conn, new_id)
                        assert after_row is not None
                        base_effect["field_diffs"] = _compute_field_diffs(
                            before_snap, after_row, changes
                        )
                        base_effect["status"] = "ready"
                        base_effect["message"] = "Ready"
                else:
                    if eid in already_deleted_ids:
                        base_effect["status"] = "ready"
                        base_effect["message"] = "Ready (linked NPS scheme-change leg)"
                    else:
                        del_recs, _ = delete_events_detailed(
                            conn,
                            [eid],
                            reason=str(op.get("reason") or "Deleted via review queue"),
                            confirm_shortfall=True,
                            record=True,
                        )
                        for rec in del_recs:
                            already_deleted_ids.add(int(rec["orig_id"]))
                            touched_inst_ids.add(int(rec["instrument_id"]))
                        extra_note = (
                            f" (also deletes linked NPS leg #{', #'.join(str(s) for s in sibling_ids)})"
                            if sibling_ids
                            else ""
                        )
                        base_effect["status"] = "ready"
                        base_effect["message"] = f"Ready to delete{extra_note}"
            except (ValueError, KeyError) as exc:
                msg = redact_text_keep_example(str(exc))
                blocking_errors.append(f"Transaction #{eid}: {msg}")
                base_effect["status"] = "blocked"
                base_effect["message"] = msg
            op_effects.append(base_effect)

        if touched_inst_ids:
            try:
                check_new_shortfalls(
                    conn,
                    sorted(touched_inst_ids),
                    before_unmatched,
                    verb="Applying these changes",
                    confirm_word="apply",
                )
            except ShortfallRequiredError as exc:
                shortfalls = _shortfalls_payload(exc)
                shortfall_message = redact_text_keep_example(str(exc))

        after_ledger = load_ledger(conn, as_of=effective_as_of)
        after_replay = replay_lots(after_ledger)
    finally:
        conn.execute(f"ROLLBACK TO {sp_name}")
        conn.execute(f"RELEASE {sp_name}")
        if started_tx and conn.in_transaction:
            conn.execute("ROLLBACK")

    account_impacts = _build_account_impacts(
        before_ledger, before_replay, after_ledger, after_replay
    )
    gains_impacts, overall_impact = _build_gains_and_overall_impact(
        before_ledger,
        before_replay,
        after_ledger,
        after_replay,
        account_impacts,
        touched_fys=touched_fys,
        touched_pans=touched_pans,
        effective_as_of=effective_as_of,
    )

    ticked_effects = [e for e in op_effects if not e["excluded"]]
    ticked_stale = sum(1 for e in ticked_effects if e["status"] == "stale")
    ticked_blocked = sum(1 for e in ticked_effects if e["status"] == "blocked")
    if ticked_stale:
        warnings.append(
            f"{ticked_stale} selected transaction{'s' if ticked_stale != 1 else ''} changed "
            "since proposed. Untick changed rows or reject this proposal."
        )
    if not ticked_effects:
        warnings.append("Select at least one transaction to apply.")

    requires_shortfall_confirmation = len(shortfalls) > 0
    can_apply = (
        len(ticked_effects) >= 1
        and ticked_stale == 0
        and ticked_blocked == 0
        and len(blocking_errors) == 0
        and (not requires_shortfall_confirmation or bool(confirm_shortfall))
    )

    return {
        "as_of": effective_as_of.isoformat(),
        "can_apply": can_apply,
        "blocking_errors": blocking_errors,
        "warnings": warnings,
        "operations": op_effects,
        "account_impacts": account_impacts,
        "gains_impacts": gains_impacts,
        "overall_impact": overall_impact,
        "shortfalls": shortfalls,
        "shortfall_message": shortfall_message,
        "requires_shortfall_confirmation": requires_shortfall_confirmation,
        "shortfalls_signature": _shortfalls_signature(shortfalls),
        "selected_count": len(ticked_effects),
        "stale_count": sum(1 for e in op_effects if e["status"] == "stale"),
    }


def preview_change_set(
    conn: sqlite3.Connection,
    ops: Sequence[Mapping[str, Any]],
    *,
    as_of: date | None = None,
    excluded_indices: Sequence[int] = (),
    confirm_shortfall: bool = False,
    frozen_nps_expansions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Preview a change set inside a rolled-back SAVEPOINT and return combined before -> after rows."""
    if is_transaction_change_set(ops):
        return _preview_transaction_change_set(
            conn,
            ops,
            excluded_indices=excluded_indices,
            confirm_shortfall=confirm_shortfall,
            frozen_nps_expansions=frozen_nps_expansions,
            as_of=as_of,
        )

    if is_notice_change_set(ops):
        effective_as_of = as_of or today_ist()
        op = ops[0]
        target_inst_id = _resolve_op_instrument_id(conn, op)
        canon_inst_id = (
            canonical_instrument_id(conn, target_inst_id) if target_inst_id is not None else None
        )
        ledger = load_ledger(conn, as_of=effective_as_of)
        replay = replay_lots(ledger)
        account_impacts: list[dict[str, Any]] = []
        if canon_inst_id is not None:
            by_acc = _summarize_holdings_by_account(ledger, replay)
            for (acc_id, inst_id), entry in sorted(by_acc.items()):
                if inst_id != canon_inst_id or entry["units"] <= ZERO:
                    continue
                acc = ledger.accounts.get(acc_id)
                inst = ledger.instruments.get(inst_id)
                acc_label = (
                    format_account_label(acc.institution, acc.external_id, acc.kind)
                    if acc is not None
                    else f"Account #{acc_id}"
                )
                u_txt = corp_actions.units_text(entry["units"])
                c_txt = f"{to_paisa(entry['cost']):.2f}"
                account_impacts.append(
                    {
                        "account_id": acc_id,
                        "account_label": acc_label,
                        "owner_pan_masked": mask_pan(acc.owner_pan)
                        if acc is not None and acc.owner_pan
                        else None,
                        "instrument_id": inst_id,
                        "instrument_name": inst.name if inst is not None else f"Instrument #{inst_id}",
                        "isin": inst.isin if inst is not None else None,
                        "impact_kind": entry["kind"],
                        "before_units": u_txt,
                        "after_units": u_txt,
                        "delta_units": "0",
                        "before_cost": c_txt,
                        "after_cost": c_txt,
                        "before_value": None,
                        "after_value": None,
                        "delta_value": None,
                    }
                )
        return {
            "as_of": effective_as_of.isoformat(),
            "can_apply": False,
            "needs_details": True,
            "target_instrument_id": canon_inst_id,
            "blocking_errors": [],
            "warnings": [],
            "operations": [
                {
                    "index": 0,
                    "op": "corporate_action_notice",
                    "action_kind": str(op.get("notice_kind") or "OTHER"),
                    "description": describe_operation(op),
                    "status": "needs_details",
                    "message": str(op.get("guidance") or op.get("purpose_text") or ""),
                }
            ],
            "account_impacts": account_impacts,
            "gains_impacts": [],
            "overall_impact": None,
            "shortfalls": [],
            "shortfall_message": None,
            "requires_shortfall_confirmation": False,
            "shortfalls_signature": "",
            "selected_count": 0,
            "excluded_count": 0,
            "transaction_rows": [],
            "touched_instrument_ids": [canon_inst_id] if canon_inst_id is not None else [],
        }

    effective_as_of = as_of or today_ist()
    before_ledger = load_ledger(conn, as_of=effective_as_of)
    before_replay = replay_lots(before_ledger)

    op_effects: list[dict[str, Any]] = []
    warnings: list[str] = []
    blocking_errors: list[str] = []
    created_ids: list[int] = []

    sp_name = "chavanni_cs_preview"
    started_tx = not conn.in_transaction
    if started_tx:
        conn.execute("BEGIN IMMEDIATE")
    conn.execute(f"SAVEPOINT {sp_name}")
    try:
        for idx, op in enumerate(ops):
            desc = describe_operation(op)
            try:
                draft = _build_draft_for_op(conn, op)
                aid = corp_actions.create_action(conn, draft)
                created_ids.append(aid)
                op_effects.append(
                    {
                        "index": idx,
                        "op": "corporate_action",
                        "action_kind": str(op.get("action_kind") or ""),
                        "description": desc,
                        "status": "ready",
                        "message": "Will be recorded as a user-approved corporate action.",
                    }
                )
            except (
                corp_actions.CorporateActionNotFound,
                corp_actions.CorporateActionError,
                corp_actions.CorporateActionConflict,
            ) as exc:
                msg = redact_text_keep_example(str(exc))
                if isinstance(exc, corp_actions.CorporateActionNotFound):
                    warnings.append(msg)
                blocking_errors.append(msg)
                op_effects.append(
                    {
                        "index": idx,
                        "op": "corporate_action",
                        "action_kind": str(op.get("action_kind") or ""),
                        "description": desc,
                        "status": "blocked",
                        "message": msg,
                    }
                )

        after_ledger = load_ledger(conn, as_of=effective_as_of)
        after_replay = replay_lots(after_ledger)
    finally:
        conn.execute(f"ROLLBACK TO {sp_name}")
        conn.execute(f"RELEASE {sp_name}")
        if started_tx and conn.in_transaction:
            conn.execute("ROLLBACK")

    account_impacts = _build_account_impacts(
        before_ledger, before_replay, after_ledger, after_replay
    )

    if not blocking_errors and not account_impacts:
        warnings.append(
            "This change set has no unit or cost-basis impact on your current open holdings as of "
            f"{effective_as_of.isoformat()}."
        )

    return {
        "as_of": effective_as_of.isoformat(),
        "can_apply": len(blocking_errors) == 0 and len(created_ids) == len(ops),
        "blocking_errors": blocking_errors,
        "warnings": warnings,
        "operations": op_effects,
        "account_impacts": account_impacts,
        "gains_impacts": [],
        "overall_impact": None,
        "shortfalls": [],
        "shortfall_message": None,
        "requires_shortfall_confirmation": False,
        "shortfalls_signature": "",
        "selected_count": len(ops),
        "stale_count": 0,
    }


def _import_commit_seq_for_file(conn: sqlite3.Connection, import_file_id: int | None) -> int | None:
    if import_file_id is None:
        return None
    r = conn.execute(
        "SELECT MAX(seq) AS max_seq FROM import_commits WHERE import_file_id = ?",
        (import_file_id,),
    ).fetchone()
    return int(r["max_seq"]) if r is not None and r["max_seq"] is not None else None


def _apply_transaction_change_set(
    conn: sqlite3.Connection,
    ops: Sequence[Mapping[str, Any]],
    *,
    excluded_indices: Sequence[int] = (),
    confirm_shortfall: bool = False,
    expected_shortfalls_signature: str | None = None,
    frozen_nps_expansions: Mapping[str, Any] | None = None,
    review_item_id: int | None = None,
    producer_label: str | None = None,
) -> dict[str, Any]:
    """Atomically apply ticked transaction edits/deletes inside caller's `write_tx`."""
    excluded_set = {int(i) for i in excluded_indices if 0 <= int(i) < len(ops)}
    frozen_map = frozen_nps_expansions or {}
    ticked_indices = [i for i in range(len(ops)) if i not in excluded_set]
    if not ticked_indices:
        raise ChangeSetValidationError("Select at least one transaction to apply.")

    # Pre-verify NPS group consistency, active status, expected match, and frozen NPS expansion.
    group_tick_states: dict[str, set[bool]] = {}
    pre_rows: dict[int, sqlite3.Row] = {}
    touched_inst_ids: set[int] = set()
    for idx, op in enumerate(ops):
        eid = int(op["event_id"])
        row = _fetch_active_event_row(conn, eid)
        if row is not None:
            det = _detail_dict(row["detail"])
            if det.get("nps_scheme_change") and det.get("change_id") and op.get("op") == "transaction_delete":
                cid = str(det["change_id"]).strip()
                group_tick_states.setdefault(cid, set()).add(idx not in excluded_set)
        if idx in excluded_set:
            continue
        if row is None:
            raise ChangeSetValidationError(
                f"Transaction #{eid} is no longer active. Refresh preview."
            )
        mismatches = _check_expected_match(row, op["expected"])
        if mismatches:
            raise ChangeSetValidationError(
                f"Transaction #{eid} changed since proposed ({', '.join(mismatches)}). Refresh preview."
            )
        if op.get("op") == "transaction_delete" and str(eid) in frozen_map:
            frozen_entry = frozen_map[str(eid)]
            exp_rows, _ = _expanded_change_deletion(conn, [eid])
            cur_sibs = sorted(int(r["id"]) for r in exp_rows if int(r["id"]) != eid)
            det = _detail_dict(row["detail"])
            cur_cid = (
                str(det.get("change_id")).strip()
                if det.get("nps_scheme_change") and det.get("change_id")
                else None
            )
            if cur_cid != frozen_entry.get("change_id") or cur_sibs != sorted(
                int(x) for x in (frozen_entry.get("sibling_ids") or [])
            ):
                raise ChangeSetValidationError(
                    f"Linked NPS scheme-change legs for transaction #{eid} changed since proposed. Refresh preview."
                )
            for r in exp_rows:
                touched_inst_ids.add(int(r["instrument_id"]))
        touched_inst_ids.add(int(row["instrument_id"]))
        pre_rows[idx] = row

    for cid, states in sorted(group_tick_states.items()):
        if len(states) > 1:
            raise ChangeSetValidationError(
                f"Linked NPS scheme-change legs ({cid}) must be ticked or unticked together."
            )

    after_commit_at_apply = commits_so_far(conn)
    before_unmatched = (
        unmatched_units_by_key(conn, sorted(touched_inst_ids)) if touched_inst_ids else {}
    )
    action_metadata: dict[str, Any] = {}
    if review_item_id is not None:
        action_metadata["review_item_id"] = review_item_id
    if producer_label:
        action_metadata["proposed_by"] = producer_label

    edited_records: list[dict[str, Any]] = []
    deleted_records: list[dict[str, Any]] = []
    already_deleted_ids: set[int] = set()
    all_action_seqs: list[int] = []

    for idx in ticked_indices:
        op = ops[idx]
        eid = int(op["event_id"])
        row = pre_rows[idx]
        if op["op"] == "transaction_edit":
            changes = op["changes"]
            try:
                res = edit_event(
                    conn,
                    eid,
                    event_type=changes.get("event_type"),
                    trade_date=changes.get("trade_date"),
                    quantity=changes.get("quantity"),
                    price=changes.get("price"),
                    amount=changes.get("amount"),
                    fees=changes.get("fees"),
                    cost_known=changes.get("cost_known"),
                    acquired_on=changes.get("acquired_on"),
                    employee_amount=changes.get("employee_amount"),
                    employer_amount=changes.get("employer_amount"),
                    voluntary_amount=changes.get("voluntary_amount"),
                    taxable_corpus=changes.get("taxable_corpus"),
                    confirm_shortfall=True,
                    action_metadata=action_metadata or None,
                )
            except (ValueError, KeyError) as exc:
                raise ChangeSetValidationError(f"Transaction #{eid}: {exc}") from exc
            new_id = int(res["id"])
            if new_id == eid:
                raise ChangeSetValidationError(
                    f"Transaction #{eid}: proposed edit makes no changes."
                )
            new_row = conn.execute(
                "SELECT origin, instrument_id FROM ledger_events WHERE id = ?", (new_id,)
            ).fetchone()
            assert new_row is not None
            new_origin = str(new_row["origin"])
            assert new_origin.startswith("e")
            action_seq = int(new_origin[1:])
            all_action_seqs.append(action_seq)
            fid = int(row["import_file_id"]) if row["import_file_id"] is not None else None
            edited_records.append(
                {
                    "orig_id": eid,
                    "new_id": new_id,
                    "action_seq": action_seq,
                    "instrument_id": int(row["instrument_id"]),
                    "orig_origin": row["origin"],
                    "new_origin": new_origin,
                    "import_file_id": fid,
                    "import_commit_seq": _import_commit_seq_for_file(conn, fid),
                }
            )
            touched_inst_ids.add(int(row["instrument_id"]))
        else:
            if eid in already_deleted_ids:
                continue
            del_recs, _ = delete_events_detailed(
                conn,
                [eid],
                reason=str(op.get("reason") or "Deleted via review queue"),
                confirm_shortfall=True,
                record=True,
                action_metadata=action_metadata or None,
            )
            for rec in del_recs:
                already_deleted_ids.add(int(rec["orig_id"]))
                if rec["action_seq"] is not None:
                    all_action_seqs.append(int(rec["action_seq"]))
                fid = rec["import_file_id"]
                deleted_records.append(
                    {
                        "orig_id": int(rec["orig_id"]),
                        "rev_id": int(rec["rev_id"]),
                        "action_seq": rec["action_seq"],
                        "instrument_id": int(rec["instrument_id"]),
                        "orig_origin": rec["origin"],
                        "import_file_id": fid,
                        "import_commit_seq": _import_commit_seq_for_file(conn, fid),
                        "nps_change_id": rec["nps_change_id"],
                    }
                )
                touched_inst_ids.add(int(rec["instrument_id"]))

    # Combined shortfall verification across all touched instruments.
    if touched_inst_ids:
        try:
            check_new_shortfalls(
                conn,
                sorted(touched_inst_ids),
                before_unmatched,
                verb="Applying these changes",
                confirm_word="apply",
            )
        except ShortfallRequiredError as exc:
            if not confirm_shortfall:
                raise
            actual_sig = _shortfalls_signature(_shortfalls_payload(exc))
            if (
                expected_shortfalls_signature is not None
                and actual_sig != expected_shortfalls_signature
            ):
                raise ChangeSetValidationError(
                    "Simulated shortfalls changed since preview. Refresh preview and re-confirm."
                ) from exc

    return {
        "kind": "transaction_change_set",
        "edited": edited_records,
        "deleted": deleted_records,
        "edited_count": len(edited_records),
        "deleted_count": len(deleted_records),
        "skipped_indices": sorted(excluded_set),
        "skipped_count": len(excluded_set),
        "after_commit_at_apply": after_commit_at_apply,
        "min_action_seq": min(all_action_seqs) if all_action_seqs else None,
        "max_action_seq": max(all_action_seqs) if all_action_seqs else None,
        "touched_instrument_ids": sorted(touched_inst_ids),
    }


def apply_change_set(
    conn: sqlite3.Connection,
    ops: Sequence[Mapping[str, Any]],
    *,
    excluded_indices: Sequence[int] = (),
    confirm_shortfall: bool = False,
    expected_shortfalls_signature: str | None = None,
    frozen_nps_expansions: Mapping[str, Any] | None = None,
    review_item_id: int | None = None,
    producer_label: str | None = None,
) -> dict[str, Any]:
    """Atomically apply all operations in `ops` inside the caller's `write_tx`."""
    if is_transaction_change_set(ops):
        return _apply_transaction_change_set(
            conn,
            ops,
            excluded_indices=excluded_indices,
            confirm_shortfall=confirm_shortfall,
            expected_shortfalls_signature=expected_shortfalls_signature,
            frozen_nps_expansions=frozen_nps_expansions,
            review_item_id=review_item_id,
            producer_label=producer_label,
        )
    if is_notice_change_set(ops):
        raise ChangeSetValidationError(
            "Informational corporate_action_notice items need full details and cannot be applied directly."
        )
    action_ids: list[int] = []
    for op in ops:
        draft = _build_draft_for_op(conn, op)
        aid = corp_actions.create_action(conn, draft)
        action_ids.append(aid)
    return {"corporate_action_ids": action_ids}


def _undo_transaction_change_set(
    conn: sqlite3.Connection,
    applied_result: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically undo an applied transaction change set inside the caller's `write_tx`."""
    edited = list(applied_result.get("edited") or [])
    deleted = list(applied_result.get("deleted") or [])
    if not edited and not deleted:
        raise ChangeSetUndoBlockedError("No recorded transaction edits or deletions found to undo.")

    # Pre-check 1: Saved record integrity (both import_commits and user_actions + saved_records).
    try:
        _check_saved_records(conn)
    except IngestionError as exc:
        raise ChangeSetUndoBlockedError(str(exc)) from exc

    action_seqs = sorted(
        {
            int(rec["action_seq"])
            for rec in (*edited, *deleted)
            if rec.get("action_seq") is not None
        }
    )
    if not action_seqs:
        raise ChangeSetUndoBlockedError("Missing user_actions provenance for this batch; cannot undo.")

    marks = ",".join("?" for _ in action_seqs)
    ua_rows = conn.execute(
        f"SELECT seq, after_commit, kind, instrument_id, content, content_sha, checksum "
        f"FROM user_actions WHERE seq IN ({marks})",
        tuple(action_seqs),
    ).fetchall()
    if len(ua_rows) != len(action_seqs):
        raise ChangeSetUndoBlockedError(
            "Some saved action records for this batch are missing; cannot undo safely."
        )
    for r in ua_rows:
        if content_checksum(str(r["content"])) != str(r["content_sha"]) or str(
            r["checksum"]
        ) != action_checksum(
            int(r["seq"]),
            int(r["after_commit"]),
            str(r["kind"]),
            r["instrument_id"],
            str(r["content_sha"]),
        ):
            raise ChangeSetUndoBlockedError(
                "A saved action record for this batch is damaged; cannot undo safely."
            )

    # Pre-check 2: Prevent resurrecting reversed or re-read source imports!
    checked_files: set[tuple[int, int | None]] = set()
    for rec in (*edited, *deleted):
        fid = rec.get("import_file_id")
        if fid is None:
            continue
        fid_int = int(fid)
        expected_cseq = (
            int(rec["import_commit_seq"]) if rec.get("import_commit_seq") is not None else None
        )
        key = (fid_int, expected_cseq)
        if key in checked_files:
            continue
        checked_files.add(key)
        f_row = conn.execute(
            "SELECT status FROM import_files WHERE id = ?", (fid_int,)
        ).fetchone()
        if f_row is None or str(f_row["status"]) != "committed":
            raise ChangeSetUndoBlockedError(
                f"Source import #{fid_int} was reversed or re-read after this batch was approved."
            )
        cur_cseq = _import_commit_seq_for_file(conn, fid_int)
        if expected_cseq is not None and cur_cseq != expected_cseq:
            raise ChangeSetUndoBlockedError(
                f"Source import #{fid_int} was reversed or re-read after this batch was approved."
            )

    # Pre-check 3: Conservative dependency blocking on touched instruments (expanded across linked ISINs).
    base_touched = {int(x) for x in (applied_result.get("touched_instrument_ids") or [])}
    for rec in (*edited, *deleted):
        base_touched.add(int(rec["instrument_id"]))
    touched: set[int] = set()
    for iid in base_touched:
        touched.update(instrument_group_ids(conn, iid))
    after_commit_at_apply = int(applied_result.get("after_commit_at_apply") or 0)
    max_action_seq = int(applied_result.get("max_action_seq") or max(action_seqs))

    for ic in conn.execute(
        "SELECT seq, import_file_id, instruments FROM import_commits WHERE seq > ?",
        (after_commit_at_apply,),
    ):
        ic_insts = {int(x) for x in json.loads(str(ic["instruments"] or "[]"))}
        if ic_insts & touched:
            raise ChangeSetUndoBlockedError(
                f"A later import (#{ic['import_file_id']}) touched an affected instrument after "
                "this batch was approved, so it cannot be undone safely."
            )

    for ua in conn.execute(
        "SELECT seq, kind, instrument_id FROM user_actions WHERE seq > ?",
        (max_action_seq,),
    ):
        ua_inst = ua["instrument_id"]
        if ua_inst is None or int(ua_inst) in touched:
            raise ChangeSetUndoBlockedError(
                "A later manual edit, deletion, or entry touched an affected instrument after "
                "this batch was approved, so it cannot be undone safely."
            )

    # Pre-check 4: Verify every edited new_id is still active and every deleted orig_id is still reversed.
    for rec in edited:
        new_id = int(rec["new_id"])
        if not _is_active(conn, new_id):
            raise ChangeSetUndoBlockedError(
                f"Edited transaction #{new_id} was later modified or reversed; cannot undo safely."
            )
    for rec in deleted:
        orig_id = int(rec["orig_id"])
        rev_id = int(rec["rev_id"])
        if _is_active(conn, orig_id):
            raise ChangeSetUndoBlockedError(
                f"Deleted transaction #{orig_id} is already active again; cannot undo."
            )
        rev_row = conn.execute(
            "SELECT 1 FROM ledger_events WHERE id = ? AND event_type = 'REVERSAL' AND related_event_id = ?",
            (rev_id, orig_id),
        ).fetchone()
        if rev_row is None:
            raise ChangeSetUndoBlockedError(
                f"Expected reversal #{rev_id} for transaction #{orig_id} is missing; cannot undo."
            )

    # Append-only restoration.
    before_unmatched = unmatched_units_by_key(conn, sorted(touched))
    now = datetime.now(UTC).isoformat()
    released_by_file: dict[int, set[int]] = {}
    affected_days: set[tuple[int, str]] = set()
    restored_orig_for_new_id: dict[int, int] = {}

    is_custom_by_inst: dict[int, bool] = {}

    def _is_custom_inst(iid: int) -> bool:
        cached = is_custom_by_inst.get(iid)
        if cached is not None:
            return cached
        irow = conn.execute("SELECT kind FROM instruments WHERE id = ?", (iid,)).fetchone()
        res = bool(irow is not None and str(irow["kind"] or "").lower() == "custom")
        is_custom_by_inst[iid] = res
        return res

    for rec in edited:
        orig_id = int(rec["orig_id"])
        new_id = int(rec["new_id"])
        new_row = conn.execute("SELECT * FROM ledger_events WHERE id = ?", (new_id,)).fetchone()
        orig_row = conn.execute("SELECT * FROM ledger_events WHERE id = ?", (orig_id,)).fetchone()
        assert new_row is not None and orig_row is not None
        _append_user_reversal(
            conn, new_row, now=now, reason="change_set_undone", user_deleted=False, user_edited=False
        )
        restored_detail = _detail_dict(orig_row["detail"])
        if _is_custom_inst(int(orig_row["instrument_id"])):
            restored_detail.setdefault(CUSTOM_VALUE_ORDER_KEY, orig_id)
        restored_id = _insert_row_copy(
            conn,
            orig_row,
            related_event_id=orig_row["related_event_id"],
            detail=restored_detail,
        )
        restored_orig_for_new_id[restored_id] = orig_id
        affected_days.add((int(orig_row["instrument_id"]), str(orig_row["trade_date"])))
        if orig_row["import_file_id"] is not None:
            released_by_file.setdefault(int(orig_row["import_file_id"]), set()).add(orig_id)

    for rec in deleted:
        orig_id = int(rec["orig_id"])
        orig_row = conn.execute("SELECT * FROM ledger_events WHERE id = ?", (orig_id,)).fetchone()
        assert orig_row is not None
        restored_detail = _detail_dict(orig_row["detail"])
        if _is_custom_inst(int(orig_row["instrument_id"])):
            restored_detail.setdefault(CUSTOM_VALUE_ORDER_KEY, orig_id)
        restored_id = _insert_row_copy(
            conn,
            orig_row,
            related_event_id=orig_row["related_event_id"],
            detail=restored_detail,
        )
        restored_orig_for_new_id[restored_id] = orig_id
        affected_days.add((int(orig_row["instrument_id"]), str(orig_row["trade_date"])))
        if orig_row["import_file_id"] is not None:
            released_by_file.setdefault(int(orig_row["import_file_id"]), set()).add(orig_id)

    # Restore same-day ordering on affected (instrument_id, trade_date) groups.
    for inst_id, tdate in sorted(affected_days):
        active_day_rows = conn.execute(
            """
            SELECT * FROM ledger_events le
            WHERE le.instrument_id = ? AND le.trade_date = ?
              AND le.event_type != 'REVERSAL'
              AND NOT EXISTS (
                  SELECT 1 FROM ledger_events rev
                  WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
              )
            ORDER BY le.id ASC
            """,
            (inst_id, tdate),
        ).fetchall()
        is_custom = _is_custom_inst(inst_id)

        def _day_sort_key(r: sqlite3.Row, *, custom_flag: bool = is_custom) -> tuple[int, int]:
            eff_orig = restored_orig_for_new_id.get(int(r["id"]), int(r["id"]))
            if custom_flag:
                det = _detail_dict(r["detail"])
                raw_order = det.get(CUSTOM_VALUE_ORDER_KEY)
                if raw_order is not None:
                    try:
                        return (int(raw_order), eff_orig)
                    except (TypeError, ValueError):
                        pass
            return (eff_orig, eff_orig)

        desired = sorted(active_day_rows, key=_day_sort_key)
        cur_ids = [int(r["id"]) for r in active_day_rows]
        des_ids = [int(r["id"]) for r in desired]
        if cur_ids != des_ids:
            # Find the first position where order diverges; re-append from there in desired order.
            first_diff = 0
            while first_diff < len(cur_ids) and cur_ids[first_diff] == des_ids[first_diff]:
                first_diff += 1
            for r in desired[first_diff:]:
                _append_user_reversal(
                    conn,
                    r,
                    now=now,
                    reason="change_set_undone_reorder",
                    user_deleted=False,
                    user_edited=False,
                )
                re_detail = _detail_dict(r["detail"])
                if is_custom:
                    eff_orig = restored_orig_for_new_id.get(int(r["id"]), int(r["id"]))
                    re_detail.setdefault(CUSTOM_VALUE_ORDER_KEY, eff_orig)
                _insert_row_copy(
                    conn,
                    r,
                    related_event_id=r["related_event_id"],
                    detail=re_detail,
                )

    # Verify undoing does not create new unmatched disposals (e.g. a later sale depending on added units).
    try:
        check_new_shortfalls(
            conn,
            sorted(touched),
            before_unmatched,
            verb="Undoing this batch",
            confirm_word="undo",
        )
    except ShortfallRequiredError as exc:
        raise ChangeSetUndoBlockedError(str(exc)) from exc

    # Release ONLY the restored imported orig_ids into import_files.summary["ledger_released"].
    for fid_int, orig_ids in sorted(released_by_file.items()):
        f_row = conn.execute(
            "SELECT summary FROM import_files WHERE id = ?", (fid_int,)
        ).fetchone()
        if f_row is None:
            continue
        summary = _detail_dict(f_row["summary"])
        existing_rel = {int(i) for i in summary.get("ledger_released", ())}
        summary["ledger_released"] = sorted(existing_rel | orig_ids)
        conn.execute(
            "UPDATE import_files SET summary = ? WHERE id = ?",
            (json.dumps(summary), fid_int),
        )

    # Delete ONLY the verified batch action_seqs (preserving sqlite_sequence) and recount saved_records.
    conn.execute(f"DELETE FROM user_actions WHERE seq IN ({marks})", tuple(action_seqs))
    recount_saved_actions(conn)

    return {
        "restored_edits": len(edited),
        "restored_deletes": len(deleted),
    }


def undo_change_set(
    conn: sqlite3.Connection,
    applied_result: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically undo an applied change set inside the caller's `write_tx`."""
    if applied_result.get("kind") == "transaction_change_set":
        return _undo_transaction_change_set(conn, applied_result)

    raw_ids = applied_result.get("corporate_action_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ChangeSetUndoBlockedError("No recorded corporate actions found to undo.")
    action_ids = [int(x) for x in raw_ids]

    for aid in action_ids:
        row = conn.execute(
            "SELECT id, retired_at, retired_reason FROM corporate_actions WHERE id = ?",
            (aid,),
        ).fetchone()
        if row is None:
            raise ChangeSetUndoBlockedError(
                f"Corporate action #{aid} no longer exists and cannot be undone."
            )
        if row["retired_at"] is not None:
            reason = str(row["retired_reason"] or "retired")
            raise ChangeSetUndoBlockedError(
                f"Corporate action #{aid} was already {reason} and cannot be undone from Inbox."
            )
        replacement = conn.execute(
            "SELECT id FROM corporate_actions WHERE replaces_id = ? LIMIT 1",
            (aid,),
        ).fetchone()
        if replacement is not None:
            raise ChangeSetUndoBlockedError(
                f"Corporate action #{aid} was later edited (replaced by #{replacement['id']}) and "
                "cannot be undone from Inbox."
            )

    for aid in reversed(action_ids):
        try:
            corp_actions.delete_action(conn, aid)
        except (
            corp_actions.CorporateActionError,
            corp_actions.CorporateActionNotFound,
        ) as exc:
            raise ChangeSetUndoBlockedError(str(exc)) from exc

    return {"undone_corporate_action_ids": list(reversed(action_ids))}
