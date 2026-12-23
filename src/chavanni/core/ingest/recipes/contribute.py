"""Zero-leak synthetic broker recipe & sample generator (issue #211)."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

import openpyxl

from chavanni.core.config import Config
from chavanni.core.ingest.file_guidance import decode_csv_text, detect_csv_delimiter
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.mapped import _evaluate, parse_with_recipe
from chavanni.core.ingest.parsers.mapped_columns import (
    ALLOWED_MEANINGS,
    FIELDS,
    SINGLE_FIELDS,
    TYPE_SOURCES,
    LoadedTable,
    _type_word_restricted,
    load_table,
)
from chavanni.core.ingest.parsers.status_columns import (
    status_word_suggestion as _status_word_suggestion,
)
from chavanni.core.ingest.recipes.schema import (
    PAN_SHAPED_RE,
    RECIPE_ID_RE,
    RECIPE_SCHEMA_VERSION,
    parse_recipe_toml,
)

GITHUB_RECIPE_ISSUE_URL = (
    "https://github.com/shantanugoel/chavanni/issues/new?template=broker-recipe.yml"
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_FOUR_DIGITS_RE = re.compile(r"\d{4,}")
_MASKED_TAIL_RE = re.compile(
    r"[•*]{2,}|(?:[•*X]{2,}|x{2,})\s*(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{2,}"
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SAFE_WORD_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z /_-]{0,39}$")
_SAFE_SHEET_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,59}$")

_INDIAN_GROUPING_RE = re.compile(r"\d{1,2},\d{2},\d{3}(?:\.\d+)?")
_WESTERN_GROUPING_RE = re.compile(r"\d{1,3},\d{3}(?:,\d{3})*(?:\.\d+)?")

# Closed allow-list of date patterns and their strftime templates.
_DATE_STYLE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"), "%Y-%m-%d %H:%M:%S"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"), "%Y-%m-%dT%H:%M:%S"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "%Y-%m-%d"),
    (re.compile(r"^\d{4}/\d{2}/\d{2}$"), "%Y/%m/%d"),
    (re.compile(r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}$"), "%d-%m-%Y %H:%M:%S"),
    (re.compile(r"^\d{2}-\d{2}-\d{4} \d{1,2}:\d{2} [AP]M$", re.IGNORECASE), "%d-%m-%Y %I:%M %p"),
    (re.compile(r"^\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}$"), "%d/%m/%Y %H:%M:%S"),
    (re.compile(r"^\d{2}-\d{2}-\d{4}$"), "%d-%m-%Y"),
    (re.compile(r"^\d{2}/\d{2}/\d{4}$"), "%d/%m/%Y"),
    (re.compile(r"^\d{2}\.\d{2}\.\d{4}$"), "%d.%m.%Y"),
    (re.compile(r"^\d{2}-[A-Za-z]{3}-\d{4}$"), "%d-%b-%Y"),
    (re.compile(r"^\d{2} [A-Za-z]{3} \d{4}$"), "%d %b %Y"),
)

_ALLOWED_DELIMITERS = frozenset({",", ";", "\t"})
_ALLOWED_GROUPINGS = frozenset({"none", "indian", "western"})
_ALLOWED_CURRENCY_PREFIXES = frozenset({"", "₹", "₹ ", "Rs.", "Rs. ", "INR "})
_ALLOWED_CURRENCY_SUFFIXES = frozenset({"", " INR"})
_ALLOWED_NEGATIVE_STYLES = frozenset({"minus", "parens"})


class ContributionUnsafeError(IngestionError):
    """Raised when a heading or word contains unsafe/personal data and cannot be exported."""


@dataclass(frozen=True, slots=True)
class DetectedStyle:
    """Closed-enum formatting style inferred from a file without copying any cell content."""

    file_kind: Literal["csv", "xlsx"]
    delimiter: Literal[",", ";", "\t"] = ","
    sheet_name: str | None = None
    date_format: str = "%d-%m-%Y"
    number_grouping: Literal["none", "indian", "western"] = "none"
    currency_prefix: Literal["", "₹", "₹ ", "Rs.", "Rs. ", "INR "] = ""
    currency_suffix: Literal["", " INR"] = ""
    negative_style: Literal["minus", "parens"] = "minus"


@dataclass(frozen=True, slots=True)
class SafeContributionSpec:
    """Validated privacy-safe specification — contains zero row values, accounts, or instruments."""

    file_kind: Literal["csv", "xlsx"]
    columns: tuple[str, ...]
    fields: tuple[str, ...]
    kind: Literal["shares_etf", "mutual_fund"]
    date_order: Literal["dmy", "mdy"] | None
    type_source: str
    amount_basis: Literal["before_charges", "after_charges"] | None
    charges_are_credits: bool
    words: dict[str, str]
    status_words: dict[str, dict[str, str]]
    style: DetectedStyle
    explicit_sheet: str | None = None


@dataclass(frozen=True, slots=True)
class GeneratedContribution:
    """Generated recipe TOML + synthetic sample ready for local preview and download."""

    recipe_id: str
    recipe_filename: str
    recipe_toml: str
    sample_filename: str
    sample_mime_type: str
    sample_bytes: bytes
    sample_base64: str
    sample_preview_text: str
    issue_url: str = GITHUB_RECIPE_ISSUE_URL


def _has_formula_prefix(text: str) -> bool:
    if not text:
        return False
    return text[0] in _FORMULA_PREFIXES or text.lstrip(" ").startswith(tuple("=+-@"))


def _is_unsafe_formula_cell(text: str) -> bool:
    if not text:
        return False
    stripped = text.lstrip(" ")
    if text[0] in ("\t", "\r") or stripped.startswith(("=", "+", "@")):
        return True
    if stripped.startswith("-"):
        # Allow plain negative numbers (e.g. -50, -1,250.50) for quantity_sign / credit charges.
        num_body = re.sub(r"^(?:₹|rs\.?|inr)\s*", "", stripped[1:].strip(), flags=re.IGNORECASE)
        num_body = re.sub(r"\s*(?:₹|rs\.?|inr)$", "", num_body, flags=re.IGNORECASE).strip()
        if re.fullmatch(r"[0-9,]+(?:\.[0-9]+)?", num_body):
            return False
        return True
    return False


def _validate_safe_heading(heading: str, idx: int) -> str:
    if not isinstance(heading, str):
        raise ContributionUnsafeError(f"Column #{idx + 1} heading is not text.")
    if "\x00" in heading or "\n" in heading or "\r" in heading or "\ufeff" in heading:
        raise ContributionUnsafeError(
            f"Column #{idx + 1} heading contains control characters or line breaks; "
            "clean the column header before contributing."
        )
    if not heading.strip() or len(heading) > 120:
        raise ContributionUnsafeError(
            f"Column #{idx + 1} heading is blank or longer than 120 characters; "
            "rename it before contributing."
        )
    if PAN_SHAPED_RE.search(heading):
        raise ContributionUnsafeError(
            f"Column #{idx + 1} heading looks like it contains a PAN; "
            "remove personal identifiers from column headers before contributing."
        )
    if _EMAIL_RE.search(heading):
        raise ContributionUnsafeError(
            f"Column #{idx + 1} heading looks like it contains an email address; "
            "remove personal identifiers before contributing."
        )
    if _has_formula_prefix(heading):
        raise ContributionUnsafeError(
            f"Column heading '{heading}' starts with a spreadsheet formula character (=, +, -, @); "
            "rename it before contributing."
        )
    if _FOUR_DIGITS_RE.search(heading) or _MASKED_TAIL_RE.search(heading):
        raise ContributionUnsafeError(
            f"Column #{idx + 1} heading contains an account/ID number; "
            "remove personal identifiers from column headers before contributing."
        )
    return heading


def _validate_safe_token(token: str, *, label: str) -> str:
    cleaned = token.strip()
    if not cleaned:
        raise ContributionUnsafeError(f"{label} cannot be blank.")
    if PAN_SHAPED_RE.search(cleaned) or _EMAIL_RE.search(cleaned):
        raise ContributionUnsafeError(
            f"{label} looks like personal data and cannot be exported in a shared recipe."
        )
    if _has_formula_prefix(cleaned):
        raise ContributionUnsafeError(
            f"{label} '{cleaned}' starts with a spreadsheet formula character and cannot be exported."
        )
    if not _SAFE_WORD_TOKEN_RE.fullmatch(cleaned):
        raise ContributionUnsafeError(
            f"{label} '{cleaned}' must be a short alphabetic word (no digits, folios, or free text) "
            "to be safely exported in a recipe."
        )
    return cleaned


def _validate_meta_text(value: str, *, label: str, max_len: int, required: bool = True) -> str:
    cleaned = " ".join(str(value or "").split()).strip()
    if not cleaned:
        if required:
            raise ContributionUnsafeError(f"{label} is required.")
        return ""
    if len(cleaned) > max_len:
        raise ContributionUnsafeError(f"{label} must be at most {max_len} characters.")
    if PAN_SHAPED_RE.search(cleaned) or _EMAIL_RE.search(cleaned):
        raise ContributionUnsafeError(
            f"{label} looks like it contains personal data (PAN or email). Remove it before exporting."
        )
    if _has_formula_prefix(cleaned):
        raise ContributionUnsafeError(f"{label} cannot start with a formula character (=, +, -, @).")
    return cleaned


def _sanitize_sheet_name(sheet: str | None) -> tuple[str | None, bool]:
    """Return (safe_name_or_default, kept_original)."""
    if not sheet or not sheet.strip():
        return None, False
    cleaned = sheet.strip()
    if (
        not _has_formula_prefix(cleaned)
        and not PAN_SHAPED_RE.search(cleaned)
        and not _EMAIL_RE.search(cleaned)
        and not _FOUR_DIGITS_RE.search(cleaned)
        and not _MASKED_TAIL_RE.search(cleaned)
        and _SAFE_SHEET_RE.fullmatch(cleaned)
    ):
        return cleaned, True
    return "Trades", False


def _detect_style_from_table(
    table: LoadedTable | None,
    raw_bytes: bytes | None,
    *,
    file_kind: Literal["csv", "xlsx"],
    fields: Sequence[str],
    date_order: Literal["dmy", "mdy"] | None,
    sheet_name: str | None,
) -> DetectedStyle:
    delimiter: Literal[",", ";", "\t"] = ","
    if file_kind == "csv" and raw_bytes:
        try:
            text = decode_csv_text(raw_bytes).replace("\r\n", "\n").replace("\r", "\n")
            detected = detect_csv_delimiter(text)
            if detected in _ALLOWED_DELIMITERS:
                delimiter = detected  # type: ignore[assignment]
        except Exception:  # noqa: BLE001
            delimiter = ","

    default_date_fmt = (
        "%m/%d/%Y" if date_order == "mdy" else ("%d-%m-%Y" if date_order == "dmy" else "%Y-%m-%d")
    )
    date_fmt = default_date_fmt
    grouping: Literal["none", "indian", "western"] = "none"
    currency_prefix: Literal["", "₹", "₹ ", "Rs.", "Rs. ", "INR "] = ""
    currency_suffix: Literal["", " INR"] = ""
    negative_style: Literal["minus", "parens"] = "minus"

    if table is not None and table.rows:
        date_idx = next((i for i, f in enumerate(fields) if f == "date"), None)
        if date_idx is not None:
            for row in table.rows[:25]:
                if date_idx >= len(row.cells):
                    continue
                val = row.cells[date_idx].strip()
                if not val:
                    continue
                for pat, fmt in _DATE_STYLE_PATTERNS:
                    if pat.fullmatch(val):
                        if (
                            date_order == "mdy"
                            and "%d" in fmt
                            and "%m" in fmt
                            and fmt.index("%d") < fmt.index("%m")
                        ):
                            date_fmt = (
                                fmt.replace("%d", "__D__")
                                .replace("%m", "%d")
                                .replace("__D__", "%m")
                            )
                        else:
                            date_fmt = fmt
                        break
                if date_fmt != default_date_fmt or any(
                    pat.fullmatch(val) for pat, _ in _DATE_STYLE_PATTERNS
                ):
                    break

        num_indices = [
            i for i, f in enumerate(fields) if f in ("amount", "price", "quantity", "fees", "stt")
        ]
        for row in table.rows[:30]:
            for idx in num_indices:
                if idx >= len(row.cells):
                    continue
                val = row.cells[idx].strip()
                if not val:
                    continue
                if val.startswith("(") and val.endswith(")"):
                    negative_style = "parens"
                if not currency_prefix:
                    for pref in ("₹ ", "₹", "Rs. ", "Rs.", "INR "):
                        if val.startswith(pref):
                            currency_prefix = pref  # type: ignore[assignment]
                            break
                if not currency_suffix and val.endswith(" INR"):
                    currency_suffix = " INR"
                if grouping == "none":
                    if _INDIAN_GROUPING_RE.search(val):
                        grouping = "indian"
                    elif _WESTERN_GROUPING_RE.search(val):
                        grouping = "western"

    safe_sheet = sheet_name if file_kind == "xlsx" else None
    return DetectedStyle(
        file_kind=file_kind,
        delimiter=delimiter,
        sheet_name=safe_sheet,
        date_format=date_fmt,
        number_grouping=grouping,
        currency_prefix=currency_prefix,
        currency_suffix=currency_suffix,
        negative_style=negative_style,
    )


def extract_safe_contribution_spec(
    stored_mapping: Mapping[str, Any],
    *,
    table: LoadedTable | None = None,
    raw_bytes: bytes | None = None,
) -> SafeContributionSpec:
    """Validate and extract a zero-leak SafeContributionSpec from a committed mapping."""
    internal_kind = str(stored_mapping.get("file_kind") or "csv").strip().lower()
    file_kind: Literal["csv", "xlsx"] = "xlsx" if internal_kind in ("excel", "xlsx") else "csv"

    raw_cols_src = (
        list(table.raw_columns)
        if table is not None and table.raw_columns
        else [str(c) for c in (stored_mapping.get("columns") or [])]
    )
    if not raw_cols_src:
        raise ContributionUnsafeError("This import has no column headings to build a recipe from.")
    columns = tuple(_validate_safe_heading(c, i) for i, c in enumerate(raw_cols_src))

    raw_fields = stored_mapping.get("fields")
    if not isinstance(raw_fields, list) or len(raw_fields) != len(columns):
        raise ContributionUnsafeError(
            "Stored column mapping does not match the number of columns in the file."
        )
    allowed_fields = frozenset(FIELDS) | {"ignore"}
    fields: list[str] = []
    seen_single: set[str] = set()
    for f in raw_fields:
        clean_f = str(f or "ignore").strip().lower()
        if clean_f in ("", "none", "not used"):
            clean_f = "ignore"
        if clean_f not in allowed_fields:
            raise ContributionUnsafeError(f"Unsupported column meaning '{clean_f}'.")
        if clean_f in SINGLE_FIELDS:
            if clean_f in seen_single:
                raise ContributionUnsafeError(f"Column meaning '{clean_f}' is mapped more than once.")
            seen_single.add(clean_f)
        fields.append(clean_f)

    kind_raw = str(stored_mapping.get("kind") or "").strip().lower()
    if kind_raw not in ("shares_etf", "mutual_fund"):
        raise ContributionUnsafeError("Holding kind must be 'shares_etf' or 'mutual_fund'.")
    kind: Literal["shares_etf", "mutual_fund"] = kind_raw  # type: ignore[assignment]

    date_order_raw = stored_mapping.get("date_order")
    date_order: Literal["dmy", "mdy"] | None = (
        str(date_order_raw).strip().lower()  # type: ignore[assignment]
        if str(date_order_raw or "").strip().lower() in ("dmy", "mdy")
        else None
    )

    type_source = str(stored_mapping.get("type_source") or "").strip().lower()
    if type_source not in TYPE_SOURCES:
        raise ContributionUnsafeError(f"Unsupported type_source '{type_source}'.")

    amount_basis_raw = str(stored_mapping.get("amount_basis") or "").strip().lower()
    amount_basis: Literal["before_charges", "after_charges"] | None = (
        amount_basis_raw  # type: ignore[assignment]
        if amount_basis_raw in ("before_charges", "after_charges")
        else None
    )
    charges_are_credits = bool(stored_mapping.get("charges_are_credits", False))

    words: dict[str, str] = {}
    raw_words = stored_mapping.get("words")
    if isinstance(raw_words, Mapping):
        for k, v in raw_words.items():
            clean_k = _validate_safe_token(str(k), label="Type word")
            clean_v = str(v or "").strip().lower()
            if clean_v not in ALLOWED_MEANINGS:
                raise ContributionUnsafeError(
                    f"Type word '{clean_k}' has invalid meaning '{clean_v}'."
                )
            if _type_word_restricted(clean_k) and clean_v != "leave_out":
                raise ContributionUnsafeError(
                    f"Restricted type word '{clean_k}' can only map to 'leave_out'."
                )
            words[clean_k] = clean_v

    # Map status_words keys from table.columns back to raw_columns if needed.
    table_cols = (
        list(table.columns)
        if table is not None and table.columns
        else [str(c) for c in (stored_mapping.get("columns") or [])]
    )
    status_words: dict[str, dict[str, str]] = {}
    raw_status_words = stored_mapping.get("status_words")
    if isinstance(raw_status_words, Mapping):
        for col_key, word_map in raw_status_words.items():
            if not isinstance(word_map, Mapping):
                continue
            target_col = str(col_key)
            if target_col not in columns and target_col in table_cols:
                idx = table_cols.index(target_col)
                if idx < len(columns):
                    target_col = columns[idx]
            if target_col not in columns:
                continue
            clean_map: dict[str, str] = {}
            for w, meaning in word_map.items():
                clean_w = _validate_safe_token(str(w), label=f"Status word in '{target_col}'")
                clean_m = str(meaning or "").strip().lower()
                if clean_m not in ("use", "leave_out"):
                    continue
                if _status_word_suggestion(clean_w) == "leave_out" and clean_m == "use":
                    raise ContributionUnsafeError(
                        f"Closed status word '{clean_w}' cannot be mapped to 'use'."
                    )
                clean_map[clean_w] = clean_m
            if clean_map:
                status_words.setdefault(target_col, {}).update(clean_map)

    raw_sheet = str(stored_mapping.get("sheet") or "").strip() or None
    safe_sheet, kept_original_sheet = _sanitize_sheet_name(raw_sheet)
    explicit_sheet = (
        safe_sheet
        if file_kind == "xlsx" and kept_original_sheet and table is not None and len(table.sheets) > 1
        else None
    )
    style = _detect_style_from_table(
        table,
        raw_bytes,
        file_kind=file_kind,
        fields=fields,
        date_order=date_order,
        sheet_name=(safe_sheet or "Trades") if file_kind == "xlsx" else None,
    )
    return SafeContributionSpec(
        file_kind=file_kind,
        columns=columns,
        fields=tuple(fields),
        kind=kind,
        date_order=date_order,
        type_source=type_source,
        amount_basis=amount_basis,
        charges_are_credits=charges_are_credits,
        words=words,
        status_words=status_words,
        style=style,
        explicit_sheet=explicit_sheet,
    )


def _slugify_recipe_id(broker: str, report_name: str) -> str:
    raw = f"{broker}_{report_name}".lower()
    slug = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    if len(slug) < 2:
        slug = f"recipe_{slug or 'custom'}"
    if not slug[0].isalnum():
        slug = "r_" + slug
    slug = slug[:64].rstrip("_")
    if not RECIPE_ID_RE.fullmatch(slug):
        slug = "custom_broker_recipe"
    return slug


def _toml_quote(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return _toml_quote(key)


def _render_recipe_toml(
    spec: SafeContributionSpec,
    *,
    recipe_id: str,
    broker: str,
    report_name: str,
    download_hint: str,
) -> str:
    lines: list[str] = [
        f"schema_version = {RECIPE_SCHEMA_VERSION}",
        f"id = {_toml_quote(recipe_id)}",
        f"name = {_toml_quote(f'{broker} — {report_name}')}",
        f"broker = {_toml_quote(broker)}",
        f"report_name = {_toml_quote(report_name)}",
        'status = "community"',
        f"file_kind = {_toml_quote(spec.file_kind)}",
    ]
    if spec.file_kind == "xlsx" and spec.explicit_sheet:
        lines.append(f"sheet = {_toml_quote(spec.explicit_sheet)}")
    lines.append(f"kind = {_toml_quote(spec.kind)}")
    if download_hint:
        lines.append(f"download_hint = {_toml_quote(download_hint)}")
    lines.append("columns = [")
    for col in spec.columns:
        lines.append(f"  {_toml_quote(col)},")
    lines.append("]")
    lines.append("fields = [")
    for fld in spec.fields:
        lines.append(f"  {_toml_quote(fld)},")
    lines.append("]")
    if spec.date_order is not None:
        lines.append(f"date_order = {_toml_quote(spec.date_order)}")
    lines.append(f"type_source = {_toml_quote(spec.type_source)}")
    if spec.amount_basis is not None:
        lines.append(f"amount_basis = {_toml_quote(spec.amount_basis)}")
    lines.append(f"charges_are_credits = {'true' if spec.charges_are_credits else 'false'}")

    if spec.words:
        lines.append("")
        lines.append("[words]")
        for word, meaning in sorted(spec.words.items()):
            lines.append(f"{_toml_key(word)} = {_toml_quote(meaning)}")

    for col_name in sorted(spec.status_words):
        lines.append("")
        lines.append(f"[status_words.{_toml_key(col_name)}]")
        for word, meaning in sorted(spec.status_words[col_name].items()):
            lines.append(f"{_toml_key(word)} = {_toml_quote(meaning)}")

    lines.append("")
    return "\n".join(lines)


def _format_grouped_int(digits: str, grouping: Literal["none", "indian", "western"]) -> str:
    if grouping == "none" or len(digits) <= 3:
        return digits
    if grouping == "western":
        parts: list[str] = []
        while len(digits) > 3:
            parts.append(digits[-3:])
            digits = digits[:-3]
        parts.append(digits)
        return ",".join(reversed(parts))
    # Indian grouping: last 3, then groups of 2.
    last3 = digits[-3:]
    rest = digits[:-3]
    parts = [last3]
    while len(rest) > 2:
        parts.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        parts.append(rest)
    return ",".join(reversed(parts))


def _format_number(
    value: Decimal,
    style: DetectedStyle,
    *,
    is_money: bool = False,
    decimals: int = 2,
) -> str:
    neg = value < 0
    abs_val = abs(value)
    if decimals > 0:
        q = Decimal("1." + "0" * decimals)
        text = format(abs_val.quantize(q), "f")
        int_part, frac_part = text.split(".", 1)
        formatted = f"{_format_grouped_int(int_part, style.number_grouping)}.{frac_part}"
    else:
        int_part = str(int(abs_val))
        formatted = _format_grouped_int(int_part, style.number_grouping)
    if is_money:
        formatted = f"{style.currency_prefix}{formatted}{style.currency_suffix}"
    if neg:
        if style.negative_style == "parens":
            return f"({formatted})"
        return f"-{formatted}"
    return formatted


def _format_synthetic_date(d: date, style: DetectedStyle) -> str:
    dt = datetime(d.year, d.month, d.day, 10, 30, 0)
    return dt.strftime(style.date_format)


def _build_synthetic_rows(spec: SafeContributionSpec) -> list[list[str]]:
    """Build 2–3 rows strictly from hardcoded safe synthetic catalog entries."""
    style = spec.style
    if spec.kind == "mutual_fund":
        catalog = [
            {
                "name": "Sample Flexi Cap Direct Growth",
                "ticker": "SAMPLEFC",
                "isin": "INF000A01017",
                "date": date(2025, 4, 15),
                "qty": Decimal("1000"),
                "price": Decimal("125.50"),
                "fees": Decimal("0.00"),
                "stt": Decimal("0.00"),
                "txn_id": "SYN-MF-1001",
                "account": "SAMPLE-FOLIO-01",
            },
            {
                "name": "Sample Index Nifty Direct Growth",
                "ticker": "SAMPLEIDX",
                "isin": "INF000A01025",
                "date": date(2025, 5, 20),
                "qty": Decimal("500"),
                "price": Decimal("240.00"),
                "fees": Decimal("0.00"),
                "stt": Decimal("0.00"),
                "txn_id": "SYN-MF-1002",
                "account": "SAMPLE-FOLIO-01",
            },
        ]
    else:
        catalog = [
            {
                "name": "Sample Alpha Motors Ltd",
                "ticker": "SAMPLEALPHA",
                "isin": "INE000A01018",
                "date": date(2025, 4, 15),
                "qty": Decimal("100"),
                "price": Decimal("1250.50"),
                "fees": Decimal("25.00"),
                "stt": Decimal("12.50"),
                "txn_id": "SYN-EQ-1001",
                "account": "SAMPLE-EQ-01",
            },
            {
                "name": "Sample Beta Energy Ltd",
                "ticker": "SAMPLEBETA",
                "isin": "INE000A01026",
                "date": date(2025, 5, 20),
                "qty": Decimal("50"),
                "price": Decimal("2400.00"),
                "fees": Decimal("18.00"),
                "stt": Decimal("12.00"),
                "txn_id": "SYN-EQ-1002",
                "account": "SAMPLE-EQ-01",
            },
        ]

    buy_word = next((w for w, m in spec.words.items() if m == "buy"), "BUY")
    sell_word = next((w for w, m in spec.words.items() if m == "sell"), "SELL")
    leave_out_type_word = next((w for w, m in spec.words.items() if m == "leave_out"), None)

    has_sell = spec.type_source != "all_purchases" and (
        spec.type_source != "column"
        or any(m == "sell" for m in spec.words.values())
        or not spec.words
    )

    row_specs: list[tuple[dict[str, Any], str, bool]] = [
        (catalog[0], "BUY", False),
        (catalog[1], "SELL" if has_sell else "BUY", False),
    ]

    # Add a 3rd row demonstrating leave_out if a status_word or type_word maps to leave_out.
    leave_out_status: tuple[str, str] | None = None
    for col_name, wmap in spec.status_words.items():
        found = next((w for w, m in wmap.items() if m == "leave_out"), None)
        if found:
            leave_out_status = (col_name, found)
            break

    if leave_out_status is not None or leave_out_type_word is not None:
        row_specs.append(
            (
                {
                    **catalog[0],
                    "date": date(2025, 6, 22),
                    "qty": Decimal("10"),
                    "txn_id": "SYN-LEAVE-1003",
                },
                "LEAVE_OUT" if leave_out_type_word is not None else "BUY",
                leave_out_status is not None,
            )
        )

    has_fees_col = any(f == "fees" for f in spec.fields)
    has_stt_col = any(f == "stt" for f in spec.fields)
    fee_col_count = sum(1 for f in spec.fields if f == "fees")

    rows: list[list[str]] = []
    for item, action, use_leave_out_status in row_specs:
        qty: Decimal = item["qty"]
        price: Decimal = item["price"]
        fees: Decimal = item["fees"] if has_fees_col else Decimal("0")
        stt: Decimal = item["stt"] if has_stt_col else Decimal("0")
        trade_val = (qty * price).quantize(Decimal("0.01"))
        charges = fees + stt
        if spec.amount_basis == "after_charges" and charges > 0:
            amount = trade_val + charges if action != "SELL" else trade_val - charges
        else:
            amount = trade_val

        per_fee_col = (fees / fee_col_count).quantize(Decimal("0.01")) if fee_col_count > 0 else Decimal("0")
        cells: list[str] = []
        for col_name, fld in zip(spec.columns, spec.fields, strict=True):
            if fld == "date":
                cells.append(_format_synthetic_date(item["date"], style))
            elif fld == "type":
                if action == "LEAVE_OUT" and leave_out_type_word is not None:
                    cells.append(leave_out_type_word)
                elif action == "SELL":
                    cells.append(sell_word)
                else:
                    cells.append(buy_word)
            elif fld == "name":
                cells.append(str(item["name"]))
            elif fld == "isin":
                cells.append(str(item["isin"]))
            elif fld == "ticker":
                cells.append(str(item["ticker"]))
            elif fld == "quantity":
                signed_qty = -qty if (spec.type_source == "quantity_sign" and action == "SELL") else qty
                cells.append(_format_number(signed_qty, style, is_money=False, decimals=0))
            elif fld == "buy_quantity":
                cells.append(
                    _format_number(qty, style, is_money=False, decimals=0)
                    if action != "SELL"
                    else "0"
                )
            elif fld == "sell_quantity":
                cells.append(
                    _format_number(qty, style, is_money=False, decimals=0)
                    if action == "SELL"
                    else "0"
                )
            elif fld == "price":
                cells.append(_format_number(price, style, is_money=True, decimals=2))
            elif fld == "amount":
                cells.append(_format_number(amount, style, is_money=True, decimals=2))
            elif fld == "fees":
                fee_val = -per_fee_col if spec.charges_are_credits and per_fee_col > 0 else per_fee_col
                cells.append(_format_number(fee_val, style, is_money=True, decimals=2))
            elif fld == "stt":
                stt_val = -stt if spec.charges_are_credits and stt > 0 else stt
                cells.append(_format_number(stt_val, style, is_money=True, decimals=2))
            elif fld == "transaction_id":
                cells.append(str(item["txn_id"]))
            elif fld == "account":
                cells.append(str(item["account"]))
            else:
                # Ignored column: check if it is a status column first.
                if col_name in spec.status_words:
                    wmap = spec.status_words[col_name]
                    if use_leave_out_status and leave_out_status and leave_out_status[0] == col_name:
                        cells.append(leave_out_status[1])
                    else:
                        use_word = next((w for w, m in wmap.items() if m == "use"), "Executed")
                        cells.append(use_word)
                elif "exchange" in col_name.lower():
                    cells.append("NSE")
                elif "segment" in col_name.lower():
                    cells.append("EQ")
                elif "time" in col_name.lower():
                    cells.append("10:30:00")
                else:
                    cells.append("SAMPLE")
        rows.append(cells)
    return rows


def _render_sample_csv(
    columns: Sequence[str],
    rows: Sequence[Sequence[str]],
    delimiter: str,
) -> tuple[bytes, str]:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow(row)
    text = buf.getvalue()
    return text.encode("utf-8"), text


def _render_sample_xlsx(
    columns: Sequence[str],
    rows: Sequence[Sequence[str]],
    sheet_name: str,
) -> tuple[bytes, str]:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    ws.append(list(columns))
    for row in rows:
        ws.append(list(row))
    out = io.BytesIO()
    wb.save(out)
    wb.close()
    # Preview text is a clean CSV-style table of every generated row.
    _, preview = _render_sample_csv(columns, rows, ",")
    return out.getvalue(), preview


def generate_contribution(
    spec: SafeContributionSpec,
    *,
    broker: str,
    report_name: str,
    download_hint: str = "",
) -> GeneratedContribution:
    """Generate a validated recipe .toml and 100% synthetic sample from a SafeContributionSpec."""
    clean_broker = _validate_meta_text(broker, label="Broker name", max_len=80, required=True)
    clean_report = _validate_meta_text(report_name, label="Report name", max_len=80, required=True)
    clean_hint = _validate_meta_text(download_hint, label="Download hint", max_len=240, required=False)

    recipe_id = _slugify_recipe_id(clean_broker, clean_report)
    recipe_toml = _render_recipe_toml(
        spec,
        recipe_id=recipe_id,
        broker=clean_broker,
        report_name=clean_report,
        download_hint=clean_hint,
    )
    rows = _build_synthetic_rows(spec)

    # Safety assertions on every generated cell.
    for row in rows:
        for cell in row:
            if _is_unsafe_formula_cell(cell):
                raise ContributionUnsafeError("Generated sample contained an unsafe formula cell.")
            if PAN_SHAPED_RE.search(cell) or _EMAIL_RE.search(cell):
                raise ContributionUnsafeError("Generated sample contained personal-looking text.")

    if spec.file_kind == "xlsx":
        sheet = spec.explicit_sheet or spec.style.sheet_name or "Trades"
        sample_bytes, preview_text = _render_sample_xlsx(spec.columns, rows, sheet)
        sample_filename = f"{recipe_id}_sample.xlsx"
        sample_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        sample_bytes, preview_text = _render_sample_csv(spec.columns, rows, spec.style.delimiter)
        sample_filename = f"{recipe_id}_sample.csv"
        sample_mime = "text/csv; charset=utf-8"

    # Self-verify: recipe TOML parses cleanly and parses the generated sample with zero errors.
    parsed_recipe = parse_recipe_toml(recipe_toml, source="bundled")
    if "isin" in spec.fields:
        stmt = parse_with_recipe(None, sample_bytes, sample_filename, parsed_recipe)
        if not stmt.events:
            raise IngestionError("Generated recipe self-check produced zero transactions.")
    else:
        # Recipes without an ISIN column legitimately ask the owner to resolve names/tickers;
        # verify zero row errors, only expected instrument questions, and clean parse once resolved.
        table = load_table(sample_bytes, sample_filename, sheet=parsed_recipe.sheet)
        recipe_mapping = parsed_recipe.to_mapping_dict(
            table.columns, selected_sheet=table.selected_sheet
        )
        plan, _ = _evaluate(None, table, recipe_mapping, from_saved=False, saved_fit=False)
        if plan["errors"]:
            raise IngestionError(
                "Generated recipe self-check had row errors: " + "; ".join(plan["errors"])
            )
        inst_qs = plan.get("questions", {}).get("instruments") or []
        if len(plan["missing"]) > len(inst_qs):
            raise IngestionError(
                "Generated recipe self-check had unexpected unanswered questions: "
                + "; ".join(plan["missing"])
            )
        syn_isins = (
            ("INF000A01017", "INF000A01025")
            if spec.kind == "mutual_fund"
            else ("INE000A01018", "INE000A01026")
        )
        resolved_instruments = {
            q["key"]: {
                "isin": syn_isins[idx % len(syn_isins)],
                "name": q["label"],
                "kind": "mutual_fund" if spec.kind == "mutual_fund" else "equity",
            }
            for idx, q in enumerate(inst_qs)
        }
        resolved_mapping = {**recipe_mapping, "instruments": resolved_instruments}
        plan2, stmt2 = _evaluate(None, table, resolved_mapping, from_saved=False, saved_fit=False)
        if plan2["errors"] or plan2["missing"] or not plan2["can_preview"] or stmt2 is None:
            raise IngestionError("Generated no-ISIN recipe self-check failed after instrument resolution.")
        if not stmt2.events:
            raise IngestionError("Generated recipe self-check produced zero transactions.")

    return GeneratedContribution(
        recipe_id=recipe_id,
        recipe_filename=f"{recipe_id}.toml",
        recipe_toml=recipe_toml,
        sample_filename=sample_filename,
        sample_mime_type=sample_mime,
        sample_bytes=sample_bytes,
        sample_base64=base64.b64encode(sample_bytes).decode("ascii"),
        sample_preview_text=preview_text,
        issue_url=GITHUB_RECIPE_ISSUE_URL,
    )


def build_contribution_for_import(
    conn: sqlite3.Connection,
    config: Config,
    import_file_id: int,
    *,
    broker: str,
    report_name: str,
    download_hint: str = "",
) -> GeneratedContribution:
    """Build a zero-leak recipe contribution from a committed column-mapped import."""
    from chavanni.core.ingest.pipeline.undo import _load_commit

    if config.sample_mode:
        raise IngestionError("Cannot contribute a broker recipe while in sample data mode.")

    row = conn.execute(
        "SELECT id, sha256, filename, source_kind, status FROM import_files WHERE id = ?",
        (int(import_file_id),),
    ).fetchone()
    if row is None:
        raise IngestionError(f"Import #{import_file_id} was not found.")
    if str(row["status"]) != "committed":
        raise IngestionError(
            "Only committed imports can be contributed as a broker recipe."
        )
    if str(row["source_kind"]) != "column_mapping":
        raise IngestionError(
            "Only files imported with column mapping can be contributed as a broker recipe."
        )
    commit_row = conn.execute(
        "SELECT * FROM import_commits WHERE import_file_id = ? ORDER BY seq DESC LIMIT 1",
        (int(import_file_id),),
    ).fetchone()
    commit = _load_commit(conn, commit_row) if commit_row is not None else None
    stored_mapping = commit.mapping if commit is not None and isinstance(commit.mapping, dict) else None
    if stored_mapping is None:
        # Fallback to column_mappings table if commit payload has no mapping.
        cm_row = conn.execute(
            "SELECT mapping_json FROM column_mappings WHERE import_file_id = ? ORDER BY id DESC LIMIT 1",
            (int(import_file_id),),
        ).fetchone()
        if cm_row is not None:
            import json

            parsed = json.loads(str(cm_row["mapping_json"]))
            if isinstance(parsed, dict):
                stored_mapping = parsed
    if stored_mapping is None:
        raise IngestionError(
            "No saved column mapping was found for this import; cannot generate a broker recipe."
        )

    raw_bytes: bytes | None = None
    table: LoadedTable | None = None
    saved_path = config.imports_dir / str(row["sha256"])
    if saved_path.is_symlink():
        raise IngestionError(
            f"The saved file for import #{import_file_id} is a symbolic link; it was not read."
        )
    if saved_path.is_file():
        from chavanni.core.storage_crypto import read_raw_file, storage_key_for_conn

        try:
            candidate_bytes = read_raw_file(saved_path, storage_key_for_conn(conn, create=False))
        except Exception as exc:
            raise IngestionError(
                f"The saved file for import #{import_file_id} has changed since it was imported "
                "(its hash differs or it could not be read). Upload the file again."
            ) from exc
        if hashlib.sha256(candidate_bytes).hexdigest() != str(row["sha256"]):
            raise IngestionError(
                f"The saved file for import #{import_file_id} has changed since it was imported "
                "(its hash differs)."
            )
        raw_bytes = candidate_bytes
        sheet = str(stored_mapping.get("sheet") or "").strip() or None
        table = load_table(raw_bytes, str(row["filename"]), sheet=sheet)

    spec = extract_safe_contribution_spec(
        stored_mapping,
        table=table,
        raw_bytes=raw_bytes,
    )
    return generate_contribution(
        spec,
        broker=broker,
        report_name=report_name,
        download_hint=download_hint,
    )
