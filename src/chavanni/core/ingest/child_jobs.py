"""JSON codec and the jobs run inside the limited child process (#168 review)."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from chavanni.core.ingest.models import (
    IngestionError,
    ParsedAccount,
    ParsedEvent,
    ParsedInstrument,
    ParsedSnapshot,
    ParsedStatement,
    PasswordRequiredError,
)


def encode_scalar(value: Any) -> Any:
    """Plain JSON data with explicit tags for Decimal, dates and tuples (never pickle)."""
    if isinstance(value, Decimal):
        return {"__chv_type__": "decimal", "value": str(value)}
    if isinstance(value, datetime):
        return {"__chv_type__": "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {"__chv_type__": "date", "value": value.isoformat()}
    if isinstance(value, tuple):
        return {"__chv_type__": "tuple", "value": [encode_scalar(v) for v in value]}
    if isinstance(value, list):
        return [encode_scalar(v) for v in value]
    if isinstance(value, dict):
        return {
            str(k): encode_scalar(v)
            for k, v in value.items()
        }
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def decode_scalar(value: Any) -> Any:
    if isinstance(value, list):
        return [decode_scalar(v) for v in value]
    if isinstance(value, dict):
        kind = value.get("__chv_type__")
        if kind and set(value) == {"__chv_type__", "value"}:
            raw = value.get("value")
            if kind == "decimal":
                return Decimal(str(raw))
            if kind == "date":
                return date.fromisoformat(str(raw))
            if kind == "datetime":
                return datetime.fromisoformat(str(raw))
            if kind == "tuple":
                return tuple(decode_scalar(v) for v in (raw or []))
        return {str(k): decode_scalar(v) for k, v in value.items()}
    return value


def _encode_dataclass(obj: Any) -> dict[str, Any]:
    return {
        field.name: encode_scalar(getattr(obj, field.name))
        for field in dataclasses.fields(obj)
    }


def _decode_dataclass(cls: Any, data: dict[str, Any]) -> Any:
    return cls(
        **{
            field.name: decode_scalar(data.get(field.name))
            for field in dataclasses.fields(cls)
        }
    )


def statement_to_jsonable(statement: ParsedStatement) -> dict[str, Any]:
    return {
        "source_kind": statement.source_kind,
        "parser_version": statement.parser_version,
        "accounts": [_encode_dataclass(a) for a in statement.accounts],
        "instruments": {
            k: _encode_dataclass(v) for k, v in statement.instruments.items()
        },
        "events": [_encode_dataclass(e) for e in statement.events],
        "snapshots": [_encode_dataclass(s) for s in statement.snapshots],
        "warnings": list(statement.warnings),
        "column_mapping": encode_scalar(statement.column_mapping),
        "transcribed_by_agent": bool(statement.transcribed_by_agent),
        "password_protected": bool(statement.password_protected),
    }


def statement_from_jsonable(data: dict[str, Any]) -> ParsedStatement:
    return ParsedStatement(
        source_kind=str(data.get("source_kind") or ""),
        parser_version=str(data.get("parser_version") or ""),
        accounts=[
            _decode_dataclass(ParsedAccount, a) for a in (data.get("accounts") or [])
        ],
        instruments={
            str(k): _decode_dataclass(ParsedInstrument, v)
            for k, v in (data.get("instruments") or {}).items()
        },
        events=[_decode_dataclass(ParsedEvent, e) for e in (data.get("events") or [])],
        snapshots=[
            _decode_dataclass(ParsedSnapshot, s) for s in (data.get("snapshots") or [])
        ],
        warnings=[str(w) for w in (data.get("warnings") or [])],
        column_mapping=decode_scalar(data.get("column_mapping")),
        transcribed_by_agent=bool(data.get("transcribed_by_agent", False)),
        # Fail closed if missing or malformed (must be an explicit boolean True).
        password_protected=(data.get("password_protected") is True),
    )


def table_to_jsonable(table: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field in dataclasses.fields(table):
        value = getattr(table, field.name)
        if field.name == "rows":
            out[field.name] = [_encode_dataclass(row) for row in value]
        else:
            out[field.name] = encode_scalar(value)
    return out


def table_from_jsonable(data: dict[str, Any], cls: Any, row_cls: Any) -> Any:
    kwargs: dict[str, Any] = {}
    for field in dataclasses.fields(cls):
        value = data.get(field.name)
        if field.name == "rows":
            kwargs[field.name] = [_decode_dataclass(row_cls, r) for r in (value or [])]
        else:
            kwargs[field.name] = decode_scalar(value)
    return cls(**kwargs)


def pack_result_strings(payload: dict[str, Any]) -> dict[str, Any]:
    """Write repeated long strings once in a child reply (keeps big workbooks small)."""
    if not payload.get("ok"):
        return payload
    counts: dict[str, int] = {}

    def count(value: Any) -> None:
        if isinstance(value, str):
            if len(value) >= 32:
                counts[value] = counts.get(value, 0) + 1
        elif isinstance(value, dict):
            for item in value.values():
                count(item)
        elif isinstance(value, list):
            for item in value:
                count(item)

    count(payload.get("value"))
    shared = [text for text, n in counts.items() if n > 1]
    if not shared:
        return payload
    index = {text: i for i, text in enumerate(shared)}

    def replace(value: Any) -> Any:
        if isinstance(value, str) and value in index:
            return {"__chv_shared_string__": index[value]}
        if isinstance(value, dict):
            return {k: replace(v) for k, v in value.items()}
        if isinstance(value, list):
            return [replace(v) for v in value]
        return value

    out = dict(payload)
    out["value"] = replace(payload.get("value"))
    out["strings"] = shared
    return out


def unpack_result_strings(payload: dict[str, Any]) -> dict[str, Any]:
    """Put shared strings back as references to one string object in the parent."""
    strings = payload.get("strings")
    if not isinstance(strings, list):
        return payload

    def replace(value: Any) -> Any:
        if isinstance(value, dict):
            if len(value) == 1 and "__chv_shared_string__" in value:
                idx = value["__chv_shared_string__"]
                if isinstance(idx, int) and 0 <= idx < len(strings):
                    return strings[idx]
                return ""
            return {k: replace(v) for k, v in value.items()}
        if isinstance(value, list):
            return [replace(v) for v in value]
        return value

    out = dict(payload)
    out["value"] = replace(payload.get("value"))
    return out


# Excel itself allows no more text in one cell; only a damaged or hostile file has more.
MAX_CELL_CHARS = 32_767
_MAX_NOTE_CHARS = 4_000
# A workbook stores equal texts once, so a few KB can put one long text in every row, and the
# server then holds it once per row. Names, symbols and remarks stay far below this in total.
LONG_CELL_CHARS = 200
MAX_LONG_TEXT_CHARS = 20_000_000


def _refuse_oversized_cells(rows: Iterable[Iterable[Any]]) -> None:
    long_text = 0
    for row in rows:
        for cell in row:
            if not isinstance(cell, str) or len(cell) <= LONG_CELL_CHARS:
                continue
            long_text += len(cell)
            if long_text > MAX_LONG_TEXT_CHARS:
                raise IngestionError(
                    f"This Excel file has more than {MAX_LONG_TEXT_CHARS:,} characters in cells "
                    "with very long text. Shorten or delete the column with long text and try "
                    "again."
                )
            if len(cell) > MAX_CELL_CHARS:
                raise IngestionError(
                    f"A cell in this Excel file has more than {MAX_CELL_CHARS:,} characters, "
                    "which Excel doesn't allow. The file was refused."
                )


def run_child_job(header: dict[str, Any], data: bytes) -> dict[str, Any]:
    """Execute one job in the child and return a plain JSON-ready envelope."""
    job = str(header.get("job") or "")
    options = header.get("options") or {}
    password = header.get("password") or None
    try:
        if job == "cas_pdf":
            from chavanni.core.ingest.parsers.cas_pdf import _parse_cas_pdf_local

            value = _parse_cas_pdf_local(data, password=password)
            return {"ok": True, "value": statement_to_jsonable(value)}
        if job == "xlsx_mapped":
            from chavanni.core.ingest.parsers import mapped_columns

            value = mapped_columns._read_xlsx_local(data, options.get("sheet"))
            _refuse_oversized_cells(row.cells for row in value.rows)
            return {"ok": True, "value": table_to_jsonable(value)}
        if job == "xlsx_zerodha":
            from chavanni.core.ingest.parsers import zerodha

            sections, client_id, found, notes = zerodha._rows_from_xlsx_local(data)
            _refuse_oversized_cells(
                cells
                for _headers, records in sections
                for _line, cells in records
            )
            notes = [note[:_MAX_NOTE_CHARS] for note in notes]
            return {"ok": True, "value": encode_scalar((sections, client_id, found, notes))}
        if job == "inspect_file":
            from chavanni.core.ingest.file_guidance import inspect_in_child

            found_kind = inspect_in_child(
                str(options.get("kind") or ""), data, str(options.get("filename") or "")
            )
            return {"ok": True, "value": _encode_dataclass(found_kind)}
    except PasswordRequiredError as exc:
        return {"ok": False, "kind": "password", "message": str(exc)}
    except IngestionError as exc:
        return {"ok": False, "kind": "ingestion", "message": str(exc)}
    return {"ok": False, "kind": "refused", "message": ""}


__all__ = [
    "decode_scalar",
    "encode_scalar",
    "pack_result_strings",
    "run_child_job",
    "statement_from_jsonable",
    "statement_to_jsonable",
    "table_from_jsonable",
    "table_to_jsonable",
    "unpack_result_strings",
]
