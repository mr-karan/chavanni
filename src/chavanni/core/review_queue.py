"""Lean Inbox review queue for agent-submitted statements and change sets (issue #212)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from chavanni.core.change_sets import (
    CORPORATE_ACTION_OP_KINDS,
    INTERNAL_CORPORATE_ACTION_OP_KINDS,
    MAX_BULK_CHANGE_ROWS,
    MAX_OPS_PER_OPTION,
    TRANSACTION_OP_KINDS,
    ChangeSetUndoBlockedError,
    all_ops_already_recorded,
    apply_change_set,
    canonical_ops_fingerprint,
    change_set_dedup_key,
    describe_operation,
    is_notice_change_set,
    is_transaction_change_set,
    preview_change_set,
    undo_change_set,
    validate_change_set_payload,
)
from chavanni.core.clock import today_ist
from chavanni.core.config import Config
from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.models import (
    ImportPreview,
    IngestionError,
    ParsedStatement,
    PasswordRequiredError,
)
from chavanni.core.ingest.parsers.cas_pdf import (
    CORE_CAS_PARSER_VERSIONS,
    CORE_CAS_SOURCE_KINDS,
)
from chavanni.core.ingest.parsers.standard_statement import parse_standard_statement_dict
from chavanni.core.ingest.pipeline.commit import _import_transaction, prepare_commit
from chavanni.core.ingest.pipeline.common import _detail_dict, pan_confirmation_required
from chavanni.core.ingest.pipeline.preview import (
    parse_import_with_auto_unlock,
    preview_statement,
)
from chavanni.core.ingest.pipeline.undo import reverse_import_in_transaction
from chavanni.core.ledger.cache import instruments_fingerprint, ledger_fingerprint
from chavanni.core.ledger.mutations import ShortfallRequiredError, _expanded_change_deletion
from chavanni.core.log_redaction import redact_text_keep_example
from chavanni.core.pans import pan_by_db_value, pan_rows
from chavanni.core.storage_crypto import (
    require_storage_key_for_conn,
    storage_key_for_conn,
    write_encrypted_raw_file,
)

MAX_REVIEW_PAYLOAD_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_REVIEW_FILE_BYTES = 20 * 1024 * 1024  # 20 MiB per uploaded file
MAX_RETAINED_REVIEW_FILES_BYTES = 250 * 1024 * 1024  # 250 MiB across all retained review_item_files

VERIFIED_CAS_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "camsonline.com",
        "kfintech.com",
        "mfcentral.com",
        "nsdl.co.in",
        "nsdl.com",
        "cdslindia.com",
        "cdslindia.co.in",
    }
)
_VALID_SUBMIT_CHANNELS: frozenset[str] = frozenset({"email", "direct"})
_ALLOWED_UPLOAD_EXTS: frozenset[str] = frozenset({".pdf", ".csv", ".xlsx"})
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


class ReviewQueueError(ValueError):
    """Bad review queue request (HTTP 400)."""

    def __init__(self, message: str) -> None:
        super().__init__(redact_text_keep_example(message))


class ReviewItemNotFoundError(LookupError):
    """Review item does not exist (HTTP 404)."""


class ReviewPayloadTooLargeError(ValueError):
    """Submitted review payload exceeds MAX_REVIEW_PAYLOAD_BYTES (HTTP 413)."""


class ReviewConflictError(ValueError):
    """State, retry-key, preview-staleness, or undo conflict (HTTP 409)."""

    def __init__(self, message: str, *, code: str = "conflict") -> None:
        self.code = code
        super().__init__(redact_text_keep_example(message))


@dataclass(frozen=True, slots=True)
class SubmissionReceipt:
    """Strictly opaque receipt returned to external producers (never leaks portfolio/queue state)."""

    submission_id: int
    state: str  # always "queued"
    deduplicated: bool


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _store_json(conn: sqlite3.Connection, obj: Any) -> str:
    key = require_storage_key_for_conn(conn, create=True)
    return _canonical_json(key.protect_obj(obj))


def load_review_json(conn: sqlite3.Connection, text: Any, default: Any = None) -> Any:
    return _load_json(conn, text, default)


def _load_json(conn: sqlite3.Connection, text: Any, default: Any = None) -> Any:
    if text is None or text == "":
        return default
    value = json.loads(str(text))
    key = storage_key_for_conn(conn, create=False)
    if key is not None:
        return key.unprotect_obj(value)
    if "enc:v1:" in str(text):
        raise ReviewQueueError("Encrypted review data needs the installation master key.")
    return value


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _enforce_size_limit(obj: Any) -> str:
    serialized = _canonical_json(obj)
    if len(serialized.encode("utf-8")) > MAX_REVIEW_PAYLOAD_BYTES:
        raise ReviewPayloadTooLargeError(
            f"Submitted payload exceeds the {MAX_REVIEW_PAYLOAD_BYTES // (1024 * 1024)} MiB limit."
        )
    return serialized


def _clean_retry_key(retry_key: str | None) -> str | None:
    if retry_key is None:
        return None
    if not isinstance(retry_key, str):
        raise ReviewQueueError("retry_key must be a string.")
    cleaned = retry_key.strip()
    if not cleaned:
        return None
    if len(cleaned) > 200:
        raise ReviewQueueError("retry_key must be at most 200 characters.")
    return cleaned


def _clean_title(title: str | None, fallback: str) -> str:
    if title is not None:
        if not isinstance(title, str):
            raise ReviewQueueError("title must be a string.")
        cleaned = title.strip()
        if cleaned:
            return redact_text_keep_example(cleaned)[:200]
    return redact_text_keep_example(fallback)[:200]


def queue_status(conn: sqlite3.Connection) -> tuple[int, str]:
    """Return `(pending_count, review_queue_version)` for `/api/meta` and `/api/data-mode`."""
    row = conn.execute(
        """
        SELECT
            SUM(CASE WHEN state = 'pending' THEN 1 ELSE 0 END) AS pending_cnt,
            COUNT(*) AS total_cnt,
            COALESCE(MAX(id), 0) AS max_id,
            COALESCE(MAX(updated_at), '') AS max_updated
        FROM review_items
        """
    ).fetchone()
    pending = int(row["pending_cnt"] or 0) if row is not None else 0
    total = int(row["total_cnt"] or 0) if row is not None else 0
    max_id = int(row["max_id"] or 0) if row is not None else 0
    max_updated = str(row["max_updated"] or "") if row is not None else ""
    state_rows = conn.execute(
        "SELECT state, COUNT(*) FROM review_items GROUP BY state ORDER BY state"
    ).fetchall()
    state_sig = ",".join(f"{r[0]}:{r[1]}" for r in state_rows)
    version = hashlib.sha256(
        f"{pending}|{total}|{max_id}|{max_updated}|{state_sig}".encode()
    ).hexdigest()[:16]
    return pending, version


def _check_existing_retry(
    conn: sqlite3.Connection,
    *,
    producer: str,
    retry_key: str | None,
    content_sha256: str,
) -> SubmissionReceipt | None:
    if retry_key is None:
        return None
    existing = conn.execute(
        """
        SELECT id, content_sha256 FROM review_submissions
        WHERE producer = ? AND retry_key = ?
        """,
        (producer, retry_key),
    ).fetchone()
    if existing is None:
        return None
    if str(existing["content_sha256"]) == content_sha256:
        return SubmissionReceipt(
            submission_id=int(existing["id"]),
            state="queued",
            deduplicated=True,
        )
    raise ReviewConflictError(
        "This retry_key was already used for a different submission payload.",
        code="retry_key_conflict",
    )


def enqueue_statement(
    conn: sqlite3.Connection,
    *,
    statement: Mapping[str, Any],
    producer: str,
    producer_label: str,
    retry_key: str | None = None,
    title: str | None = None,
    allowed_pan_ids: Sequence[str] | None = None,
    transcribed_by_agent: bool = True,
    token_id: int | None = None,
) -> SubmissionReceipt:
    """Validate and queue a `statement-v1` payload for owner review in Inbox."""
    clean_retry = _clean_retry_key(retry_key)
    serialized = _enforce_size_limit(statement)
    content_sha256 = _sha256_text(serialized)

    # Validate statement-v1 strictly (row + field errors, redacted).
    parsed = parse_standard_statement_dict(statement, transcribed_by_agent=transcribed_by_agent)

    ev_count = len(parsed.events)
    sn_count = len(parsed.snapshots)
    default_title = str(statement.get("title") or "").strip() or (
        f"Statement ({ev_count} event{'s' if ev_count != 1 else ''}"
        + (f", {sn_count} snapshot{'s' if sn_count != 1 else ''}" if sn_count else "")
        + ")"
    )
    clean_title = _clean_title(title, default_title)
    summary = (
        f"{ev_count} event{'s' if ev_count != 1 else ''}"
        + (f", {sn_count} closing balance{'s' if sn_count != 1 else ''}" if sn_count else "")
    )
    now = datetime.now(UTC).isoformat()

    with write_tx(conn):
        if token_id is not None:
            from chavanni.core.settings import recheck_mcp_token_write_permission

            fresh = recheck_mcp_token_write_permission(conn, token_id, "submit")
            if fresh is None:
                raise PermissionError(
                    "This MCP token is no longer active, has been paused, or lacks the "
                    "'submit' permission."
                )
            allowed_pan_ids = fresh.allowed_pan_ids
            producer_label = fresh.label

        existing = _check_existing_retry(
            conn, producer=producer, retry_key=clean_retry, content_sha256=content_sha256
        )
        if existing is not None:
            return existing

        # Silently record out-of-scope PAN for the owner without rejecting or disclosing to token!
        out_of_scope_pan = False
        if allowed_pan_ids is not None:
            allowed_set = set(str(x) for x in allowed_pan_ids)
            allowed_pans = (
                {
                    str(r["pan"]).upper()
                    for r in pan_rows(conn)
                    if str(r["pan_id"]) in allowed_set
                }
                if allowed_pan_ids
                else set()
            )
            for acc in parsed.accounts:
                if acc.detected_pan and acc.detected_pan.upper() not in allowed_pans:
                    out_of_scope_pan = True
                    break

        payload = {
            "statement": dict(statement),
            "filename": f"{clean_title}.statement-v1.json",
            "transcribed_by_agent": bool(transcribed_by_agent),
            "out_of_scope_pan": out_of_scope_pan,
        }
        sources = [
            {
                "producer": producer,
                "producer_label": producer_label,
                "submitted_at": now,
                "content_sha256": content_sha256,
            }
        ]
        cur = conn.execute(
            """
            INSERT INTO review_items (
                kind, state, producer, producer_label, title, summary, content_sha256,
                payload_json, dedup_key, sources_json, owner_choices_json,
                preview_revision, applied_result_json, error, created_at, updated_at, resolved_at
            ) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, NULL, ?, '{}', NULL, NULL, NULL, ?, ?, NULL)
            """,
            (
                "statement",
                producer,
                producer_label,
                clean_title,
                summary,
                content_sha256,
                _store_json(conn, payload),
                _store_json(conn, sources),
                now,
                now,
            ),
        )
        item_id = int(cur.lastrowid)
        sub_cur = conn.execute(
            """
            INSERT INTO review_submissions (
                review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', ?)
            """,
            (item_id, producer, producer_label, clean_retry, content_sha256, now),
        )
        return SubmissionReceipt(
            submission_id=int(sub_cur.lastrowid),
            state="queued",
            deduplicated=False,
        )


def _write_import_file_atomically(
    config: Config, conn: sqlite3.Connection, file_sha: str, raw_bytes: bytes
) -> None:
    """Persist encrypted raw statement bytes to `config.imports_dir / file_sha` (0600)."""
    from chavanni.core.data_mode import guard_sample_write
    from chavanni.core.storage_crypto import read_raw_file, validate_or_create_key_for_config

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != file_sha:
        raise IngestionError("File integrity check failed before persisting raw statement.")
    config.ensure_dirs()
    dest = guard_sample_write(config, config.imports_dir / file_sha)
    key = validate_or_create_key_for_config(config, conn)
    if dest.exists() and not dest.is_symlink():
        try:
            if hashlib.sha256(read_raw_file(dest, key)).hexdigest() == file_sha:
                return
        except Exception:
            pass
    write_encrypted_raw_file(dest, raw_bytes, key)


def _clean_upload_filename(filename: str) -> tuple[str, str]:
    base = Path(filename or "statement.pdf").name.strip()
    if not base or base in (".", ".."):
        base = "statement.pdf"
    base = redact_text_keep_example(base)[:180]
    ext = Path(base).suffix.lower()
    if ext not in _ALLOWED_UPLOAD_EXTS:
        raise ReviewQueueError(
            "Unsupported file type. Upload a .pdf, .csv, or .xlsx statement file."
        )
    return base, ext


def _validate_upload_bytes(raw_bytes: bytes, ext: str) -> None:
    if not raw_bytes:
        raise ReviewQueueError("Uploaded file is empty.")
    if len(raw_bytes) > MAX_REVIEW_FILE_BYTES:
        raise ReviewPayloadTooLargeError(
            f"Uploaded file exceeds the {MAX_REVIEW_FILE_BYTES // (1024 * 1024)} MiB limit."
        )
    if ext == ".pdf":
        if raw_bytes.lstrip()[:5] != b"%PDF-":
            raise ReviewQueueError("File does not look like a valid PDF.")
    elif ext == ".xlsx":
        if raw_bytes[:4] != b"PK\x03\x04":
            raise ReviewQueueError("File does not look like a valid XLSX workbook.")
    elif ext == ".csv":
        head = raw_bytes[:8192]
        if b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff")):
            raise ReviewQueueError("CSV file contains binary NUL bytes.")
        try:
            if head.startswith((b"\xff\xfe", b"\xfe\xff")):
                head.decode("utf-16")
            else:
                head.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ReviewQueueError("CSV file must be valid UTF-8 or UTF-16 text.") from exc


def _clean_domain(raw: str | None, field_name: str) -> str | None:
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip().lower().rstrip(".")
    if len(cleaned) > 253 or not _DOMAIN_RE.match(cleaned):
        raise ReviewQueueError(f"{field_name} must be a valid domain name.")
    return cleaned


def _domain_matches_verified(domain: str, verified: frozenset[str]) -> bool:
    return domain in verified or any(domain.endswith("." + v) for v in verified)


def _domain_aligned(from_domain: str, sender_domain: str) -> bool:
    return from_domain == sender_domain or from_domain.endswith("." + sender_domain)


def _check_accounts_pan_scope(
    conn: sqlite3.Connection,
    accounts: Sequence[Any],
    allowed_pan_ids: Sequence[str] | None,
) -> bool:
    """Return True if ANY parsed account has a detected or holder PAN outside `allowed_pan_ids`."""
    if allowed_pan_ids is None:
        return False
    if not allowed_pan_ids:
        return bool(accounts)
    allowed_set = set(str(x) for x in allowed_pan_ids)
    allowed_pans = {
        str(r["pan"]).upper() for r in pan_rows(conn) if str(r["pan_id"]) in allowed_set
    }
    for acc in accounts:
        if acc.detected_pan and acc.detected_pan.upper() not in allowed_pans:
            return True
        for hp in getattr(acc, "holder_pans", ()) or ():
            if hp and str(hp).upper() not in allowed_pans:
                return True
    return False


_AUTO_APPLY_REASON_TEXT: dict[str, str] = {
    "auto_apply_disabled": "Auto-apply CAS is turned off for this token.",
    "channel_not_email": "Only DKIM-verified email submissions (channel='email') can auto-apply.",
    "not_core_cas_pdf": "Only CAMS, KFintech, MFCentral, NSDL, and CDSL CAS PDFs can auto-apply.",
    "parse_failed": "The PDF could not be parsed automatically.",
    "password_required": "No saved CAS password in Settings unlocked this PDF.",
    "not_password_protected": "PDF was not password-protected; only encrypted CAS PDFs unlocked by a saved secret can auto-apply.",
    "not_unlocked_by_saved_secret": "PDF was not unlocked using a saved CAS password in Chavanni Settings.",
    "email_dkim_failed": "Email DKIM verification did not pass.",
    "email_domain_unaligned": "Email From domain and DKIM signing domain did not align.",
    "email_domain_unverified": "Email sender domain is not in the verified CAS issuer list.",
    "previously_undone": "This exact statement was previously undone by the owner.",
    "no_accounts": "Statement contained no accounts.",
    "unknown_account": "Statement includes a new or unrecognized account.",
    "account_needs_confirmation": "One or more accounts need PAN confirmation or have conflicting ownership.",
    "joint_account_ambiguous": "Joint-holder account ownership requires manual review.",
    "pan_unknown_or_out_of_scope": "One or more PANs in the statement are missing, unknown, or outside this token's PAN scope.",
    "non_new_transactions": "Statement contains duplicate, conflicting, problem, settlement, or question rows.",
    "depository_questions": "Statement has depository settlement questions that require your answer.",
    "blocking_warnings": "Statement produced parser or opening-balance warnings that require review.",
    "commit_unexpected_skip": "Commit result skipped or settled rows unexpectedly; rolled back for manual review.",
    "file_persist_failed": "Could not durably store the raw statement file; rolled back for manual review.",
}


def evaluate_cas_auto_apply(
    conn: sqlite3.Connection,
    *,
    parsed: ParsedStatement | None,
    preview: ImportPreview | None,
    unlocked_by_saved_secret: bool,
    unlocked_secret_name: str | None,
    allowed_pan_ids: Sequence[str] | None,
    channel: str,
    email_dkim_passed: bool | None,
    email_from_domain: str | None,
    email_sender_domain: str | None,
    previously_undone: bool,
    parse_error_code: str | None = None,
) -> tuple[bool, bool, list[str]]:
    """Evaluate all 6 CAS auto-apply invariants in one place.

    Returns `(can_auto_apply, is_already_imported_noop, reason_codes)`.
    """
    reasons: list[str] = []

    if parse_error_code:
        reasons.append(parse_error_code)
    if previously_undone:
        reasons.append("previously_undone")

    # Invariant 6: Email DKIM & verified aligned sender domain (required for auto-apply).
    if channel != "email":
        reasons.append("channel_not_email")
    else:
        if email_dkim_passed is not True:
            reasons.append("email_dkim_failed")
        if not email_from_domain or not email_sender_domain:
            reasons.append("email_domain_unaligned")
        else:
            if not _domain_aligned(email_from_domain, email_sender_domain):
                reasons.append("email_domain_unaligned")
            if not (
                _domain_matches_verified(email_sender_domain, VERIFIED_CAS_EMAIL_DOMAINS)
                and _domain_matches_verified(email_from_domain, VERIFIED_CAS_EMAIL_DOMAINS)
            ):
                reasons.append("email_domain_unverified")

    if parsed is None or preview is None:
        return False, False, list(dict.fromkeys(reasons or ["parse_failed"]))

    # Invariant 1: Core CAS PDF parser only.
    if (
        parsed.source_kind not in CORE_CAS_SOURCE_KINDS
        or parsed.parser_version not in CORE_CAS_PARSER_VERSIONS
    ):
        reasons.append("not_core_cas_pdf")

    # Invariant 2: Password-protected AND unlocked by Chavanni saved secret.
    if not parsed.password_protected:
        reasons.append("not_password_protected")
    elif not unlocked_by_saved_secret or not unlocked_secret_name:
        reasons.append("not_unlocked_by_saved_secret")

    # Invariant 3 & 4 (accounts, joint holders, and full PAN scope).
    if not preview.accounts:
        reasons.append("no_accounts")

    all_pan_rows = pan_rows(conn)
    known_pans = {str(r["pan"]).upper() for r in all_pan_rows}
    pan_map = pan_by_db_value(conn)
    allowed_pans: set[str] | None = None
    if allowed_pan_ids is not None:
        if allowed_pan_ids:
            allowed_set = set(str(x) for x in allowed_pan_ids)
            allowed_pans = {
                str(r["pan"]).upper() for r in all_pan_rows if str(r["pan_id"]) in allowed_set
            }
        else:
            allowed_pans = set()

    for acc in preview.accounts:
        acc_id = preview.existing_account_ids.get(acc.account_key)
        if acc_id is None:
            reasons.append("unknown_account")
            continue
        db_row = conn.execute(
            "SELECT owner_pan FROM accounts WHERE id = ? AND status = 'active'",
            (int(acc_id),),
        ).fetchone()
        raw_owner = db_row["owner_pan"] if db_row and db_row["owner_pan"] else None
        db_owner = pan_map.get(str(raw_owner), str(raw_owner)).upper() if raw_owner else None
        if not db_owner or db_owner not in known_pans:
            reasons.append("pan_unknown_or_out_of_scope")
        if allowed_pans is not None and (not db_owner or db_owner not in allowed_pans):
            reasons.append("pan_unknown_or_out_of_scope")

        holder_pans = tuple(str(p).upper() for p in (acc.holder_pans or ()) if p)
        if len(holder_pans) > 1 or acc.holding_pattern == "joint":
            reasons.append("joint_account_ambiguous")
        all_parsed_pans: set[str] = set(holder_pans)
        if acc.detected_pan:
            all_parsed_pans.add(acc.detected_pan.upper())
        if not all_parsed_pans:
            reasons.append("pan_unknown_or_out_of_scope")
        elif db_owner and all_parsed_pans != {db_owner}:
            reasons.append("pan_unknown_or_out_of_scope")
        for p in all_parsed_pans:
            if p not in known_pans:
                reasons.append("pan_unknown_or_out_of_scope")
            if allowed_pans is not None and p not in allowed_pans:
                reasons.append("pan_unknown_or_out_of_scope")

    for u in preview.unconfirmed_accounts:
        if u.is_secondary_joint_copy or u.holding_pattern == "joint":
            reasons.append("joint_account_ambiguous")
        if (
            u.needs_confirmation
            or u.owner_conflict is not None
            or u.owner_choice_required
            or u.linked_account_without_pan
            or pan_confirmation_required(u)
            or u.detected_pan is None
            or u.existing_pan is None
            or u.detected_pan.upper() != u.existing_pan.upper()
        ):
            reasons.append("account_needs_confirmation")

    # Already-imported exact file no-op MUST be evaluated BEFORE transaction duplicate checks!
    if preview.already_imported and not reasons:
        return False, True, []

    # Invariant 3 (complete transaction state & blocking warnings check).
    if any(d.status != "new" or d.skipped_before for d in preview.diff_events):
        reasons.append("non_new_transactions")
    if preview.depository_groups or preview.settled_depository:
        reasons.append("depository_questions")
    if preview.blocking_warnings:
        reasons.append("blocking_warnings")

    deduped = list(dict.fromkeys(reasons))
    return (len(deduped) == 0), False, deduped


def _format_auto_apply_reasons(codes: Sequence[str]) -> list[str]:
    return [_AUTO_APPLY_REASON_TEXT.get(c, c) for c in codes]


def submit_external_file(
    conn: sqlite3.Connection,
    config: Config,
    *,
    raw_bytes: bytes,
    filename: str,
    media_type: str = "application/octet-stream",
    producer: str,
    producer_label: str,
    token_id: int,
    retry_key: str | None = None,
    title: str | None = None,
    channel: str | None = None,
    email_dkim_passed: bool | None = None,
    email_from_domain: str | None = None,
    email_sender_domain: str | None = None,
) -> SubmissionReceipt:
    """Accept an external PDF/CSV/XLSX file, optionally auto-apply verified CAS, or queue to Inbox.

    Always returns the uniform opaque `{submission_id, state: "queued", deduplicated}` receipt.
    """
    from chavanni.core.ingest.limited_child import ChildBusyError
    from chavanni.core.settings import get_app_settings, recheck_mcp_token_write_permission

    safe_filename, ext = _clean_upload_filename(filename)
    _validate_upload_bytes(raw_bytes, ext)
    clean_retry = _clean_retry_key(retry_key)

    has_email_meta = any(
        x is not None
        for x in (email_dkim_passed, email_from_domain, email_sender_domain)
    )
    eff_channel = (channel or "").strip().lower()
    if not eff_channel:
        raise ReviewQueueError("channel is required and must be 'email' or 'direct'.")
    if eff_channel not in _VALID_SUBMIT_CHANNELS:
        raise ReviewQueueError("channel must be 'email' or 'direct'.")
    if eff_channel == "direct" and has_email_meta:
        raise ReviewQueueError("Email metadata cannot be sent with channel='direct'.")

    clean_from_domain = _clean_domain(email_from_domain, "email_from_domain")
    clean_sender_domain = _clean_domain(email_sender_domain, "email_sender_domain")
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    clean_title = _clean_title(title, safe_filename)
    safe_media_type = (media_type or "application/octet-stream").split(";", 1)[0].strip()[:100]

    # Quick pre-check for retry-key dedup before spawning any child parser.
    early_retry = _check_existing_retry(
        conn, producer=producer, retry_key=clean_retry, content_sha256=file_sha256
    )
    if early_retry is not None:
        return early_retry

    # Check whether auto-apply is currently enabled before spawning a PDF child outside write_tx.
    pre_check = recheck_mcp_token_write_permission(conn, token_id, "submit")
    if pre_check is None:
        raise PermissionError(
            "This token is no longer active, has been paused, or lacks the 'submit' permission."
        )

    parsed: ParsedStatement | None = None
    unlocked_by_saved = False
    unlocked_secret_name: str | None = None
    parse_error_code: str | None = None

    if pre_check.auto_apply_cas and ext == ".pdf":
        try:
            parsed, unlocked_by_saved, unlocked_secret_name = parse_import_with_auto_unlock(
                conn, config, raw_bytes, safe_filename
            )
        except PasswordRequiredError:
            parse_error_code = "password_required"
        except (IngestionError, ChildBusyError, ValueError, RuntimeError):
            parse_error_code = "parse_failed"
    elif pre_check.auto_apply_cas and ext != ".pdf":
        parse_error_code = "not_core_cas_pdf"

    now = datetime.now(UTC).isoformat()

    with write_tx(conn):
        if get_app_settings(conn).get("mcp_http_enabled", "true") != "true":
            raise PermissionError("Connected apps HTTP access is disabled in Settings.")
        fresh = recheck_mcp_token_write_permission(conn, token_id, "submit")
        if fresh is None:
            raise PermissionError(
                "This token is no longer active, has been paused, or lacks the 'submit' permission."
            )
        producer_label = fresh.label

        existing = _check_existing_retry(
            conn, producer=producer, retry_key=clean_retry, content_sha256=file_sha256
        )
        if existing is not None:
            return existing

        # Enforce global retained-file admission cap uniformly BEFORE auto-apply evaluation
        # so a near-full queue cannot act as a 413-vs-200 oracle for submit-only tokens.
        total_retained = int(
            conn.execute("SELECT COALESCE(SUM(raw_size_bytes), 0) FROM review_item_files").fetchone()[0]
        )
        if total_retained + len(raw_bytes) > MAX_RETAINED_REVIEW_FILES_BYTES:
            raise ReviewPayloadTooLargeError(
                "Inbox file storage limit (250 MiB) reached. Resolve or clear existing review items."
            )

        # Check if ANY earlier import of this exact file (manual, Inbox-approved, or auto-applied)
        # was reversed/undone by the owner so repeated scans never silently re-auto-apply it.
        undone_row = conn.execute(
            """
            SELECT id FROM import_files
            WHERE sha256 = ? AND status = 'reversed'
            LIMIT 1
            """,
            (file_sha256,),
        ).fetchone()
        previously_undone = undone_row is not None

        auto_apply_attempted = bool(fresh.auto_apply_cas)
        auto_apply_reason_codes: list[str] = [] if fresh.auto_apply_cas else ["auto_apply_disabled"]

        if fresh.auto_apply_cas:
            tx_preview: ImportPreview | None = None
            if parsed is not None:
                try:
                    tx_preview = preview_statement(conn, parsed, file_sha256, safe_filename)
                except (IngestionError, ValueError):
                    tx_preview = None
                    parse_error_code = parse_error_code or "parse_failed"

            can_apply, is_noop, reason_codes = evaluate_cas_auto_apply(
                conn,
                parsed=parsed,
                preview=tx_preview,
                unlocked_by_saved_secret=unlocked_by_saved,
                unlocked_secret_name=unlocked_secret_name,
                allowed_pan_ids=fresh.allowed_pan_ids,
                channel=eff_channel,
                email_dkim_passed=email_dkim_passed,
                email_from_domain=clean_from_domain,
                email_sender_domain=clean_sender_domain,
                previously_undone=previously_undone,
                parse_error_code=parse_error_code,
            )
            if is_noop and tx_preview is not None:
                sub_cur = conn.execute(
                    """
                    INSERT INTO review_submissions (
                        review_item_id, import_file_id, producer, producer_label,
                        retry_key, content_sha256, status, submitted_at
                    ) VALUES (NULL, ?, ?, ?, ?, ?, 'already_imported', ?)
                    """,
                    (
                        tx_preview.existing_import_id,
                        producer,
                        producer_label,
                        clean_retry,
                        file_sha256,
                        now,
                    ),
                )
                return SubmissionReceipt(
                    submission_id=int(sub_cur.lastrowid),
                    state="queued",
                    deduplicated=False,
                )

            if can_apply and tx_preview is not None:
                committed_import_id: int | None = None
                try:
                    with write_tx(conn):
                        resolutions, group_answers, overrides, confirmations = prepare_commit(
                            conn, tx_preview
                        )
                        # Portable summary only: never store auth IDs, email metadata, or secret names!
                        outcome = _import_transaction(
                            conn,
                            tx_preview,
                            now=now,
                            pan_confirmations=confirmations,
                            include_conflicts=False,
                            resolutions=resolutions,
                            group_answers=group_answers,
                            account_overrides=overrides,
                            force_reparse=False,
                            extra_summary={
                                "auto_applied": True,
                                "producer_label": producer_label,
                            },
                        )
                        res = outcome.result
                        if (
                            res.skipped_duplicates > 0
                            or res.settled_events > 0
                            or res.settled_stored_rows > 0
                            or res.inserted_events < tx_preview.new_count
                        ):
                            raise _AutoApplyRollbackError("commit_unexpected_skip")
                        try:
                            _write_import_file_atomically(config, conn, file_sha256, raw_bytes)
                        except Exception as exc:  # noqa: BLE001
                            raise _AutoApplyRollbackError("file_persist_failed") from exc
                        committed_import_id = res.import_file_id
                except _AutoApplyRollbackError as exc:
                    auto_apply_reason_codes = [exc.code]
                except (IngestionError, ValueError):
                    auto_apply_reason_codes = ["parse_failed"]

                if committed_import_id is not None:
                    sub_cur = conn.execute(
                        """
                        INSERT INTO review_submissions (
                            review_item_id, import_file_id, producer, producer_label,
                            retry_key, content_sha256, status, submitted_at
                        ) VALUES (NULL, ?, ?, ?, ?, ?, 'auto_applied', ?)
                        """,
                        (
                            committed_import_id,
                            producer,
                            producer_label,
                            clean_retry,
                            file_sha256,
                            now,
                        ),
                    )
                    return SubmissionReceipt(
                        submission_id=int(sub_cur.lastrowid),
                        state="queued",
                        deduplicated=False,
                    )
            else:
                auto_apply_reason_codes = reason_codes

        # Queue to Inbox -> To review.
        out_of_scope_pan = (
            _check_accounts_pan_scope(conn, parsed.accounts, fresh.allowed_pan_ids)
            if parsed is not None
            else False
        )
        auto_apply_reasons = _format_auto_apply_reasons(auto_apply_reason_codes)
        size_kb = max(1, (len(raw_bytes) + 1023) // 1024)
        summary = f"{ext.lstrip('.').upper()} file ({size_kb} KB)"
        payload = {
            "storage": "file",
            "filename": safe_filename,
            "media_type": safe_media_type,
            "file_sha256": file_sha256,
            "channel": eff_channel,
            "token_id": token_id,
            "transcribed_by_agent": False,
            "out_of_scope_pan": out_of_scope_pan,
            "out_of_scope_checked": parsed is not None,
            "auto_apply_attempted": auto_apply_attempted,
            "auto_apply_reason_codes": auto_apply_reason_codes,
            "auto_apply_reasons": auto_apply_reasons,
        }
        sources = [
            {
                "producer": producer,
                "producer_label": producer_label,
                "submitted_at": now,
                "content_sha256": file_sha256,
            }
        ]
        cur = conn.execute(
            """
            INSERT INTO review_items (
                kind, state, producer, producer_label, title, summary, content_sha256,
                payload_json, dedup_key, sources_json, owner_choices_json,
                preview_revision, applied_result_json, error, created_at, updated_at, resolved_at
            ) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, NULL, ?, '{}', NULL, NULL, NULL, ?, ?, NULL)
            """,
            (
                "statement",
                producer,
                producer_label,
                clean_title,
                summary,
                file_sha256,
                _store_json(conn, payload),
                _store_json(conn, sources),
                now,
                now,
            ),
        )
        item_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO review_item_files (
                review_item_id, filename, media_type, raw_size_bytes,
                content_blob, content_sha256, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                safe_filename,
                safe_media_type,
                len(raw_bytes),
                require_storage_key_for_conn(conn, create=True).encrypt_blob(raw_bytes),
                file_sha256,
                now,
            ),
        )
        sub_cur = conn.execute(
            """
            INSERT INTO review_submissions (
                review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', ?)
            """,
            (item_id, producer, producer_label, clean_retry, file_sha256, now),
        )
        return SubmissionReceipt(
            submission_id=int(sub_cur.lastrowid),
            state="queued",
            deduplicated=False,
        )


class _AutoApplyRollbackError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _sanitize_proposal_meta(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if not raw or not isinstance(raw, Mapping):
        return {"inferred_from_prices": False, "warnings": [], "target_instrument_id": None}
    inferred = bool(raw.get("inferred_from_prices", False))
    warnings: list[str] = []
    raw_warnings = raw.get("warnings")
    if isinstance(raw_warnings, Sequence) and not isinstance(raw_warnings, (str, bytes)):
        for w in raw_warnings:
            if isinstance(w, str) and w.strip():
                warnings.append(redact_text_keep_example(w.strip())[:500])
    target_id = raw.get("target_instrument_id")
    if isinstance(target_id, bool) or not isinstance(target_id, int) or target_id <= 0:
        target_id = None
    return {
        "inferred_from_prices": inferred,
        "warnings": list(dict.fromkeys(warnings)),
        "target_instrument_id": target_id,
    }


_TARGET_STOPWORDS = frozenset(
    {"LTD", "LIMITED", "THE", "OF", "AND", "FOR", "CO", "INC", "PVT", "PRIVATE", "CORP", "PLC"}
)


def _significant_name_tokens(text: str | None) -> set[str]:
    if not text:
        return set()
    cleaned = "".join(ch.upper() if ch.isalnum() else " " for ch in text)
    return {
        tok
        for tok in cleaned.split()
        if len(tok) >= 3 and tok not in _TARGET_STOPWORDS
    }


def _notice_matches_target_company(
    purpose_text: str,
    target_isin: str | None,
    target_name: str | None,
) -> bool:
    upper_purpose = purpose_text.upper()
    if target_isin and target_isin.upper() in upper_purpose:
        return True
    name_tokens = _significant_name_tokens(target_name)
    if not name_tokens:
        return False
    purpose_tokens = _significant_name_tokens(purpose_text)
    return bool(name_tokens & purpose_tokens)


def _notice_already_recorded(conn: sqlite3.Connection, notice_op: Mapping[str, Any]) -> bool:
    """Suppress a redundant DEMERGER/MERGER notice when a matching live action is already recorded."""
    from chavanni.core.ledger.isin_history import canonical_instrument_id, instrument_group_ids

    nkind = str(notice_op.get("notice_kind") or "").upper()
    if nkind not in ("DEMERGER", "MERGER"):
        return False
    ex_date = str(notice_op.get("ex_date") or "")
    purpose_text = str(notice_op.get("purpose_text") or "")

    op_iid = notice_op.get("instrument_id")
    if op_iid is None and notice_op.get("isin"):
        irow = conn.execute(
            "SELECT id FROM instruments WHERE upper(isin) = ?",
            (str(notice_op["isin"]).upper(),),
        ).fetchone()
        if irow is not None:
            op_iid = int(irow["id"])
    if op_iid is None:
        return False
    canon_id = canonical_instrument_id(conn, int(op_iid))
    group_ids = instrument_group_ids(conn, canon_id) or (canon_id,)
    ph = ",".join("?" for _ in group_ids)
    live_rows = conn.execute(
        f"""
        SELECT ca.new_instrument_id, ca.detail, i.isin AS target_isin, i.name AS target_name
        FROM corporate_actions ca
        LEFT JOIN instruments i ON i.id = ca.new_instrument_id
        WHERE ca.retired_at IS NULL
          AND ca.action_kind = ?
          AND ca.ex_date = ?
          AND ca.instrument_id IN ({ph})
        """,
        (nkind, ex_date, *group_ids),
    ).fetchall()
    if not live_rows:
        return False

    for lr in live_rows:
        detail = json.loads(lr["detail"] or "{}")
        t_isin = str(lr["target_isin"] or detail.get("new_isin") or "") or None
        t_name = str(lr["target_name"] or detail.get("new_name") or "") or None
        if _notice_matches_target_company(purpose_text, t_isin, t_name):
            return True

    # If there are multiple distinct feed notices on the same (instrument, ex_date, category),
    # do NOT suppress an unmatched notice solely by date and source instrument.
    isin_vals = [
        str(r["isin"]).upper()
        for r in conn.execute(
            f"SELECT isin FROM instruments WHERE id IN ({ph}) AND isin IS NOT NULL",
            tuple(group_ids),
        )
    ]
    if isin_vals:
        iph = ",".join("?" for _ in isin_vals)
        distinct_feed_cnt = int(
            conn.execute(
                f"""
                SELECT COUNT(DISTINCT upper(trim(raw_purpose)))
                FROM corporate_action_feed
                WHERE upper(isin) IN ({iph}) AND ex_date = ? AND event_category = ?
                """,
                (*isin_vals, ex_date, nkind.lower()),
            ).fetchone()[0]
        )
        if distinct_feed_cnt > 1:
            return False
    return True


def resolve_pending_notices_for_action(
    conn: sqlite3.Connection,
    *,
    instrument_id: int,
    action_kind: str,
    ex_date: str,
    new_instrument_id: int | None = None,
    new_isin: str | None = None,
    new_name: str | None = None,
) -> int:
    """Resolve matching pending `corporate_action_notice` items once the action is recorded."""
    from chavanni.core.ledger.isin_history import canonical_instrument_id

    canon_id = canonical_instrument_id(conn, instrument_id)
    kind_upper = action_kind.strip().upper()
    rows = conn.execute(
        "SELECT id, payload_json FROM review_items WHERE kind = 'change_set' AND state = 'pending'"
    ).fetchall()
    candidates: list[tuple[int, str]] = []
    for row in rows:
        payload = _load_json(conn, row["payload_json"])
        ops = payload.get("operations") or []
        if not is_notice_change_set(ops):
            continue
        op = ops[0]
        if str(op.get("ex_date") or "") != ex_date:
            continue
        nkind = str(op.get("notice_kind") or "").upper()
        if nkind != kind_upper and nkind != "UNPARSEABLE":
            continue
        op_iid = payload.get("target_instrument_id") or op.get("instrument_id")
        if op_iid is None and op.get("isin"):
            irow = conn.execute(
                "SELECT id FROM instruments WHERE upper(isin) = ?",
                (str(op["isin"]).upper(),),
            ).fetchone()
            if irow is not None:
                op_iid = int(irow["id"])
        if op_iid is None:
            continue
        if canonical_instrument_id(conn, int(op_iid)) != canon_id:
            continue
        candidates.append((int(row["id"]), str(op.get("purpose_text") or "")))

    if not candidates:
        return 0

    target_isin = new_isin
    target_name = new_name
    if new_instrument_id is not None and (not target_isin or not target_name):
        trow = conn.execute(
            "SELECT isin, name FROM instruments WHERE id = ?", (int(new_instrument_id),)
        ).fetchone()
        if trow is not None:
            target_isin = target_isin or (str(trow["isin"]) if trow["isin"] else None)
            target_name = target_name or (str(trow["name"]) if trow["name"] else None)

    if len(candidates) == 1:
        to_resolve = [candidates[0][0]]
    else:
        # Multiple distinct same-day notices: resolve ONLY those matching this target company!
        to_resolve = [
            rid
            for rid, purpose_text in candidates
            if _notice_matches_target_company(purpose_text, target_isin, target_name)
        ]

    now = datetime.now(UTC).isoformat()
    resolved = 0
    for rid in to_resolve:
        conn.execute(
            """
            UPDATE review_items
            SET state = 'rejected', error = ?, updated_at = ?, resolved_at = ?
            WHERE id = ? AND state = 'pending'
            """,
            (f"Resolved: {kind_upper.lower()} recorded in ledger", now, now, rid),
        )
        resolved += 1
    return resolved


def enqueue_change_set(
    conn: sqlite3.Connection,
    *,
    operations: Any,
    producer: str,
    producer_label: str,
    evidence: Any = None,
    choices: Any = None,
    retry_key: str | None = None,
    title: str | None = None,
    token_id: int | None = None,
    proposal_meta: Mapping[str, Any] | None = None,
    allow_internal_ops: bool = False,
) -> SubmissionReceipt:
    """Validate and queue a change set (corporate actions) with privacy-preserving dedup/merge."""
    clean_retry = _clean_retry_key(retry_key)
    raw_envelope = {"operations": operations, "evidence": evidence, "choices": choices}
    _enforce_size_limit(raw_envelope)

    allowed_ops = (
        INTERNAL_CORPORATE_ACTION_OP_KINDS if allow_internal_ops else CORPORATE_ACTION_OP_KINDS
    )
    validated = validate_change_set_payload(
        operations=operations,
        evidence=evidence,
        choices=choices,
        default_op="corporate_action",
        allowed_ops=allowed_ops,
        max_ops=MAX_OPS_PER_OPTION,
    )
    norm_ops: list[dict[str, Any]] = validated["operations"]
    norm_evidence: list[dict[str, str]] = validated["evidence"]
    options: list[dict[str, Any]] = validated["options"]
    meta = _sanitize_proposal_meta(proposal_meta)
    needs_details = is_notice_change_set(norm_ops)

    content_sha256 = _sha256_text(_canonical_json(validated))

    default_title = " + ".join(describe_operation(op) for op in norm_ops)
    clean_title = _clean_title(title, default_title)
    summary = (
        "Needs details"
        if needs_details
        else (
            f"{len(norm_ops)} operation{'s' if len(norm_ops) != 1 else ''}"
            + (f" ({len(options)} options)" if len(options) > 1 else "")
        )
    )
    now = datetime.now(UTC).isoformat()

    with write_tx(conn):
        if token_id is not None:
            from chavanni.core.settings import recheck_mcp_token_write_permission

            fresh = recheck_mcp_token_write_permission(conn, token_id, "propose")
            if fresh is None:
                raise PermissionError(
                    "This MCP token is no longer active, has been paused, or lacks the "
                    "'propose' permission."
                )
            producer_label = fresh.label

        existing = _check_existing_retry(
            conn, producer=producer, retry_key=clean_retry, content_sha256=content_sha256
        )
        if existing is not None:
            return existing

        # Canonicalize instrument_id <-> isin inside the tx so both spellings share one fingerprint.
        ops_fp = canonical_ops_fingerprint(norm_ops, conn=conn)
        for opt in options:
            opt["ops_fingerprint"] = canonical_ops_fingerprint(opt["operations"], conn=conn)
            opt["inferred_from_prices"] = meta["inferred_from_prices"]
            opt["warnings"] = list(meta["warnings"])
        sub_fps = {str(opt["ops_fingerprint"]) for opt in options}

        # If any option is already completely recorded in the live DB, suppress re-queueing
        # (works for single-option, inferred multi-option choices, AND matching recorded demergers/mergers!).
        already_recorded = (
            _notice_already_recorded(conn, norm_ops[0])
            if needs_details
            else any(all_ops_already_recorded(conn, opt["operations"]) for opt in options)
        )
        if already_recorded:
            sub_cur = conn.execute(
                """
                INSERT INTO review_submissions (
                    review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
                ) VALUES (NULL, ?, ?, ?, ?, 'already_recorded', ?)
                """,
                (producer, producer_label, clean_retry, content_sha256, now),
            )
            return SubmissionReceipt(
                submission_id=int(sub_cur.lastrowid),
                state="queued",
                deduplicated=False,
            )

        dedup_key = change_set_dedup_key(conn, norm_ops)
        source_entry = {
            "producer": producer,
            "producer_label": producer_label,
            "submitted_at": now,
            "content_sha256": content_sha256,
            "ops_fingerprint": ops_fp,
            "ops_fingerprints": sorted(sub_fps),
            "evidence": norm_evidence,
            "inferred_from_prices": meta["inferred_from_prices"],
            "warnings": list(meta["warnings"]),
        }

        # Check for matching pending item first (exact dedup_key, or single-op matching an option
        # inside an existing pending multi-option owner-choice item).
        pending_row = conn.execute(
            """
            SELECT * FROM review_items
            WHERE kind = 'change_set' AND dedup_key = ? AND state = 'pending'
            ORDER BY id DESC LIMIT 1
            """,
            (dedup_key,),
        ).fetchone()
        if pending_row is None and not needs_details and len(options) == 1:
            candidate_rows = conn.execute(
                """
                SELECT * FROM review_items
                WHERE kind = 'change_set' AND state = 'pending' AND dedup_key IS NOT NULL
                ORDER BY id DESC
                """
            ).fetchall()
            for cand in candidate_rows:
                cand_payload = _load_json(conn, cand["payload_json"])
                cand_opts = cand_payload.get("options") or []
                if len(cand_opts) <= 1:
                    continue
                cand_fps = {
                    canonical_ops_fingerprint(opt["operations"], conn=conn)
                    for opt in cand_opts
                    if opt.get("operations")
                }
                if ops_fp in cand_fps:
                    pending_row = cand
                    break

        if pending_row is not None:
            item_id = int(pending_row["id"])
            payload = _load_json(conn, pending_row["payload_json"])
            sources = _load_json(conn, pending_row["sources_json"], [])
            existing_options: list[dict[str, Any]] = list(payload.get("options") or [])
            existing_by_fp: dict[str, dict[str, Any]] = {}
            for opt in existing_options:
                if opt.get("operations"):
                    fp = canonical_ops_fingerprint(opt["operations"], conn=conn)
                    existing_by_fp[fp] = opt

            # Check if this producer already submitted identical content/options/evidence:
            # if nothing changed, do NOT append a duplicate source or clear preview_revision!
            unchanged_same_producer = any(
                s.get("producer") == producer
                and (
                    s.get("content_sha256") == content_sha256
                    or (
                        set(s.get("ops_fingerprints") or [s.get("ops_fingerprint")]) == sub_fps
                        and _canonical_json(s.get("evidence") or []) == _canonical_json(norm_evidence)
                        and list(s.get("warnings") or []) == list(meta["warnings"])
                    )
                )
                for s in sources
            )
            if unchanged_same_producer and sub_fps.issubset(existing_by_fp.keys()):
                sub_cur = conn.execute(
                    """
                    INSERT INTO review_submissions (
                        review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
                    ) VALUES (?, ?, ?, ?, ?, 'merged', ?)
                    """,
                    (item_id, producer, producer_label, clean_retry, content_sha256, now),
                )
                return SubmissionReceipt(
                    submission_id=int(sub_cur.lastrowid),
                    state="queued",
                    deduplicated=True,
                )

            sources.append(source_entry)
            for opt in options:
                fp = str(opt.get("ops_fingerprint") or "")
                if fp not in existing_by_fp:
                    new_id = f"option-{len(existing_options) + 1}"
                    new_opt = {
                        "id": new_id,
                        "label": str(opt["label"])[:200],
                        "operations": opt["operations"],
                        "evidence": opt.get("evidence") or norm_evidence,
                        "ops_fingerprint": fp,
                        "producer_label": producer_label,
                        "inferred_from_prices": bool(opt.get("inferred_from_prices", False)),
                        "warnings": list(opt.get("warnings") or []),
                    }
                    existing_options.append(new_opt)
                    existing_by_fp[fp] = new_opt
                else:
                    # Existing matching option: if an official (non-inferred) source corroborates
                    # an inferred option, clear inferred_from_prices on that option only.
                    matched_opt = existing_by_fp[fp]
                    if not opt.get("inferred_from_prices", False):
                        matched_opt["inferred_from_prices"] = False
                    if opt.get("warnings"):
                        merged_w = list(matched_opt.get("warnings") or [])
                        for w in opt["warnings"]:
                            if w not in merged_w:
                                merged_w.append(w)
                        matched_opt["warnings"] = merged_w

            if norm_evidence:
                merged_ev = list(payload.get("evidence") or [])
                seen_ev = {_canonical_json(e) for e in merged_ev}
                for ev in norm_evidence:
                    ev_key = _canonical_json(ev)
                    if ev_key not in seen_ev:
                        merged_ev.append(ev)
                        seen_ev.add(ev_key)
                payload["evidence"] = merged_ev
            payload["options"] = existing_options
            new_summary = (
                "Needs details"
                if needs_details
                else (
                    f"{len(existing_options[0]['operations'])} operation"
                    f"{'s' if len(existing_options[0]['operations']) != 1 else ''}"
                    + (
                        f" ({len(existing_options)} options from {len({s['producer'] for s in sources})} sources)"
                        if len(existing_options) > 1
                        else (
                            f" ({len({s['producer'] for s in sources})} sources)"
                            if len({s["producer"] for s in sources}) > 1
                            else ""
                        )
                    )
                )
            )
            conn.execute(
                """
                UPDATE review_items
                SET payload_json = ?, sources_json = ?, summary = ?,
                    preview_revision = NULL, updated_at = ?
                WHERE id = ?
                """,
                (_store_json(conn, payload), _store_json(conn, sources), new_summary, now, item_id),
            )
            sub_cur = conn.execute(
                """
                INSERT INTO review_submissions (
                    review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
                ) VALUES (?, ?, ?, ?, ?, 'merged', ?)
                """,
                (item_id, producer, producer_label, clean_retry, content_sha256, now),
            )
            return SubmissionReceipt(
                submission_id=int(sub_cur.lastrowid),
                state="queued",
                deduplicated=False,
            )

        # Check ALL matching rejected items: suppress re-queueing for both single-option AND
        # multi-option submissions when the submitted option fingerprint set is a subset of the
        # rejected item's option fingerprints (including rejected multi-option items whose primary
        # dedup_key differed from a subsequent single-option or reordered multi-option submission!).
        rejected_rows = list(
            conn.execute(
                """
                SELECT * FROM review_items
                WHERE kind = 'change_set' AND dedup_key = ? AND state = 'rejected'
                ORDER BY id DESC
                """,
                (dedup_key,),
            ).fetchall()
        )
        if not needs_details:
            seen_rej_ids = {int(r["id"]) for r in rejected_rows}
            extra_rej = conn.execute(
                """
                SELECT * FROM review_items
                WHERE kind = 'change_set' AND state = 'rejected' AND dedup_key IS NOT NULL
                ORDER BY id DESC
                """
            ).fetchall()
            for cand in extra_rej:
                if int(cand["id"]) in seen_rej_ids:
                    continue
                cand_payload = _load_json(conn, cand["payload_json"])
                if len(cand_payload.get("options") or []) > 1:
                    rejected_rows.append(cand)
        for rejected_row in rejected_rows:
            rej_payload = _load_json(conn, rejected_row["payload_json"])
            rej_fps = {
                canonical_ops_fingerprint(opt["operations"], conn=conn)
                for opt in (rej_payload.get("options") or [])
                if opt.get("operations")
            }
            if sub_fps and sub_fps.issubset(rej_fps):
                sources = _load_json(conn, rejected_row["sources_json"], [])
                already_in_rej = any(
                    s.get("producer") == producer and s.get("content_sha256") == content_sha256
                    for s in sources
                )
                if not already_in_rej:
                    sources.append(source_entry)
                    conn.execute(
                        "UPDATE review_items SET sources_json = ?, updated_at = ? WHERE id = ?",
                        (_store_json(conn, sources), now, int(rejected_row["id"])),
                    )
                sub_cur = conn.execute(
                    """
                    INSERT INTO review_submissions (
                        review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
                    ) VALUES (?, ?, ?, ?, ?, 'suppressed_rejected', ?)
                    """,
                    (
                        int(rejected_row["id"]),
                        producer,
                        producer_label,
                        clean_retry,
                        content_sha256,
                        now,
                    ),
                )
                return SubmissionReceipt(
                    submission_id=int(sub_cur.lastrowid),
                    state="queued",
                    deduplicated=False,
                )

        # Create a new pending review item.
        for opt in options:
            opt.setdefault("producer_label", producer_label)
        payload = {
            "operations": norm_ops,
            "evidence": norm_evidence,
            "options": options,
            "needs_details": needs_details,
            "target_instrument_id": meta["target_instrument_id"],
        }
        cur = conn.execute(
            """
            INSERT INTO review_items (
                kind, state, producer, producer_label, title, summary, content_sha256,
                payload_json, dedup_key, sources_json, owner_choices_json,
                preview_revision, applied_result_json, error, created_at, updated_at, resolved_at
            ) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, '{}', NULL, NULL, NULL, ?, ?, NULL)
            """,
            (
                "change_set",
                producer,
                producer_label,
                clean_title,
                summary,
                content_sha256,
                _store_json(conn, payload),
                dedup_key,
                _store_json(conn, [source_entry]),
                now,
                now,
            ),
        )
        item_id = int(cur.lastrowid)
        sub_cur = conn.execute(
            """
            INSERT INTO review_submissions (
                review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', ?)
            """,
            (item_id, producer, producer_label, clean_retry, content_sha256, now),
        )
        return SubmissionReceipt(
            submission_id=int(sub_cur.lastrowid),
            state="queued",
            deduplicated=False,
        )


def enqueue_transaction_change_set(
    conn: sqlite3.Connection,
    *,
    changes: Any,
    producer: str,
    producer_label: str,
    evidence: Any = None,
    retry_key: str | None = None,
    title: str | None = None,
    allowed_pan_ids: Sequence[str] | None = None,
    token_id: int | None = None,
) -> SubmissionReceipt:
    """Validate, authorize (zero-oracle), and queue a transaction edit/delete change set."""
    clean_retry = _clean_retry_key(retry_key)
    raw_envelope = {"changes": changes, "evidence": evidence}
    _enforce_size_limit(raw_envelope)

    validated = validate_change_set_payload(
        operations=changes,
        evidence=evidence,
        choices=None,
        default_op="",
        allowed_ops=TRANSACTION_OP_KINDS,
        max_ops=MAX_BULK_CHANGE_ROWS,
    )
    norm_ops: list[dict[str, Any]] = validated["operations"]
    norm_evidence: list[dict[str, str]] = validated["evidence"]
    options: list[dict[str, Any]] = validated["options"]

    # Content hash ONLY over submitted content (never incorporating resolved siblings or stored values).
    content_sha256 = _sha256_text(_canonical_json(validated))

    edit_cnt = sum(1 for o in norm_ops if o.get("op") == "transaction_edit")
    del_cnt = sum(1 for o in norm_ops if o.get("op") == "transaction_delete")
    parts: list[str] = []
    if edit_cnt:
        parts.append(f"{edit_cnt} edit{'s' if edit_cnt != 1 else ''}")
    if del_cnt:
        parts.append(f"{del_cnt} deletion{'s' if del_cnt != 1 else ''}")
    summary = ", ".join(parts)
    default_title = f"Transaction changes ({summary})"
    clean_title = _clean_title(title, default_title)
    now = datetime.now(UTC).isoformat()

    with write_tx(conn):
        if token_id is not None:
            from chavanni.core.settings import recheck_mcp_token_write_permission

            fresh = recheck_mcp_token_write_permission(conn, token_id, "propose")
            if fresh is None:
                raise PermissionError(
                    "This MCP token is no longer active, has been paused, or lacks the "
                    "'propose' permission."
                )
            allowed_pan_ids = fresh.allowed_pan_ids
            producer_label = fresh.label

        existing = _check_existing_retry(
            conn, producer=producer, retry_key=clean_retry, content_sha256=content_sha256
        )
        if existing is not None:
            return existing

        allowed_pans: set[str] | None = None
        pan_map = pan_by_db_value(conn)
        if allowed_pan_ids is not None:
            if allowed_pan_ids:
                allowed_set = set(str(x) for x in allowed_pan_ids)
                allowed_pans = {
                    str(r["pan"]).upper()
                    for r in pan_rows(conn)
                    if str(r["pan_id"]) in allowed_set
                }
            else:
                allowed_pans = set()

        # Zero-oracle PAN authorization: verify EVERY requested event_id BEFORE NPS expansion.
        active_rows_by_id: dict[int, sqlite3.Row] = {}
        for op in norm_ops:
            eid = int(op["event_id"])
            row = conn.execute(
                """
                SELECT le.*, a.owner_pan
                FROM ledger_events le
                JOIN accounts a ON a.id = le.account_id
                WHERE le.id = ?
                  AND le.event_type != 'REVERSAL'
                  AND NOT EXISTS (
                      SELECT 1 FROM ledger_events rev
                      WHERE rev.event_type = 'REVERSAL' AND rev.related_event_id = le.id
                  )
                """,
                (eid,),
            ).fetchone()
            if row is None:
                raise ReviewQueueError(f"Transaction #{eid} not found.")
            if allowed_pans is not None:
                raw_owner = row["owner_pan"]
                owner = (
                    pan_map.get(str(raw_owner), str(raw_owner)).upper() if raw_owner else None
                )
                if owner is None or owner not in allowed_pans:
                    raise ReviewQueueError(f"Transaction #{eid} not found.")
            active_rows_by_id[eid] = row

        # Freeze authorized NPS scheme-change sibling expansion metadata.
        frozen_nps_expansions: dict[str, dict[str, Any]] = {}
        for op in norm_ops:
            if op.get("op") != "transaction_delete":
                continue
            eid = int(op["event_id"])
            row = active_rows_by_id[eid]
            detail = _detail_dict(row["detail"])
            if detail.get("nps_scheme_change") and detail.get("change_id"):
                cid = str(detail["change_id"]).strip()
                exp_rows, _ = _expanded_change_deletion(conn, [eid])
                if not exp_rows:
                    raise ReviewQueueError(f"Transaction #{eid} not found.")
                for sib in exp_rows:
                    if allowed_pans is not None:
                        raw_sib = sib["owner_pan"]
                        sib_owner = (
                            pan_map.get(str(raw_sib), str(raw_sib)).upper()
                            if raw_sib
                            else None
                        )
                        if sib_owner is None or sib_owner not in allowed_pans:
                            # Zero-oracle: reject using ONLY caller-supplied event_id!
                            raise ReviewQueueError(f"Transaction #{eid} not found.")
                sib_ids = sorted(int(r["id"]) for r in exp_rows if int(r["id"]) != eid)
                frozen_nps_expansions[str(eid)] = {
                    "change_id": cid,
                    "sibling_ids": sib_ids,
                }

        ops_fp = canonical_ops_fingerprint(norm_ops)
        for opt in options:
            opt["ops_fingerprint"] = ops_fp
            opt.setdefault("producer_label", producer_label)
        source_entry = {
            "producer": producer,
            "producer_label": producer_label,
            "submitted_at": now,
            "content_sha256": content_sha256,
            "ops_fingerprint": ops_fp,
            "evidence": norm_evidence,
        }
        payload = {
            "operations": norm_ops,
            "evidence": norm_evidence,
            "options": options,
            "change_set_kind": "transaction",
            "frozen_nps_expansions": frozen_nps_expansions,
        }
        cur = conn.execute(
            """
            INSERT INTO review_items (
                kind, state, producer, producer_label, title, summary, content_sha256,
                payload_json, dedup_key, sources_json, owner_choices_json,
                preview_revision, applied_result_json, error, created_at, updated_at, resolved_at
            ) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, NULL, ?, '{}', NULL, NULL, NULL, ?, ?, NULL)
            """,
            (
                "change_set",
                producer,
                producer_label,
                clean_title,
                summary,
                content_sha256,
                _store_json(conn, payload),
                _store_json(conn, [source_entry]),
                now,
                now,
            ),
        )
        item_id = int(cur.lastrowid)
        sub_cur = conn.execute(
            """
            INSERT INTO review_submissions (
                review_item_id, producer, producer_label, retry_key, content_sha256, status, submitted_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', ?)
            """,
            (item_id, producer, producer_label, clean_retry, content_sha256, now),
        )
        return SubmissionReceipt(
            submission_id=int(sub_cur.lastrowid),
            state="queued",
            deduplicated=False,
        )


def compute_preview_revision(
    conn: sqlite3.Connection,
    *,
    item_id: int,
    content_sha256: str,
    sources_json: str,
    owner_choices: Mapping[str, Any],
    as_of: date,
    data_mode_generation: str = "real",
) -> str:
    """Compute the tamper-evident `preview_revision` bound to ledger + catalogue + choices + mode."""
    parts = [
        str(item_id),
        content_sha256,
        _sha256_text(sources_json),
        _canonical_json(owner_choices),
        as_of.isoformat(),
        ledger_fingerprint(conn),
        instruments_fingerprint(conn),
        str(data_mode_generation),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _get_item_row(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM review_items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise ReviewItemNotFoundError(f"Review item #{item_id} not found.")
    return row


def _row_to_summary(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    payload = _load_json(conn, row["payload_json"])
    sources = _load_json(conn, row["sources_json"], [])
    applied = _load_json(conn, row["applied_result_json"]) if row["applied_result_json"] else None
    change_set_kind: str | None = None
    if row["kind"] == "change_set":
        change_set_kind = str(
            payload.get("change_set_kind")
            or (
                "transaction"
                if is_transaction_change_set(payload.get("operations") or [])
                else "corporate_action"
            )
        )
    options = payload.get("options") or []
    ops = payload.get("operations") or []
    needs_details = row["kind"] == "change_set" and is_notice_change_set(ops)
    inferred_from_prices = (
        row["kind"] == "change_set"
        and bool(options)
        and all(bool(opt.get("inferred_from_prices", False)) for opt in options)
    )
    proposal_warnings: list[str] = []
    if row["kind"] == "change_set":
        for opt in options:
            for w in opt.get("warnings") or []:
                if isinstance(w, str) and w not in proposal_warnings:
                    proposal_warnings.append(w)
    target_inst_id = payload.get("target_instrument_id")
    if isinstance(target_inst_id, bool) or not isinstance(target_inst_id, int):
        target_inst_id = None
    return {
        "id": int(row["id"]),
        "kind": str(row["kind"]),
        "change_set_kind": change_set_kind,
        "state": str(row["state"]),
        "producer": str(row["producer"]),
        "producer_label": str(row["producer_label"]),
        "title": str(row["title"]),
        "summary": str(row["summary"]),
        "source_count": len(sources),
        "transcribed_by_agent": bool(payload.get("transcribed_by_agent", False))
        if row["kind"] == "statement"
        else False,
        "out_of_scope_pan": bool(payload.get("out_of_scope_pan", False))
        if row["kind"] == "statement"
        else False,
        "storage": str(payload.get("storage") or "json")
        if row["kind"] == "statement"
        else None,
        "auto_apply_attempted": bool(payload.get("auto_apply_attempted", False))
        if row["kind"] == "statement"
        else False,
        "auto_apply_reasons": list(payload.get("auto_apply_reasons") or [])
        if row["kind"] == "statement"
        else [],
        "option_count": len(options) if row["kind"] == "change_set" else 0,
        "inferred_from_prices": inferred_from_prices,
        "needs_details": needs_details,
        "proposal_warnings": proposal_warnings,
        "target_instrument_id": target_inst_id,
        "applied_result": applied,
        "error": row["error"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "resolved_at": row["resolved_at"],
    }


def list_review_items(
    conn: sqlite3.Connection,
    *,
    state: str = "all",
) -> dict[str, Any]:
    """List review item summaries along with `pending_count` and `review_queue_version`."""
    if state == "pending":
        rows = conn.execute(
            "SELECT * FROM review_items WHERE state = 'pending' ORDER BY created_at DESC, id DESC"
        ).fetchall()
    elif state == "resolved":
        rows = conn.execute(
            "SELECT * FROM review_items WHERE state != 'pending' ORDER BY COALESCE(resolved_at, updated_at) DESC, id DESC"
        ).fetchall()
    elif state == "all":
        rows = conn.execute(
            "SELECT * FROM review_items ORDER BY (state != 'pending') ASC, created_at DESC, id DESC"
        ).fetchall()
    else:
        raise ReviewQueueError(f"Invalid state filter '{state}'. Use 'pending', 'resolved', or 'all'.")
    pending_count, version = queue_status(conn)
    return {
        "items": [_row_to_summary(conn, r) for r in rows],
        "pending_count": pending_count,
        "review_queue_version": version,
    }


def get_review_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    """Return full details of one review item (without leaking raw PANs in summaries)."""
    row = _get_item_row(conn, item_id)
    payload = _load_json(conn, row["payload_json"])
    sources = _load_json(conn, row["sources_json"], [])
    owner_choices = _load_json(conn, row["owner_choices_json"], {})
    detail = _row_to_summary(conn, row)
    detail["sources"] = [
        {
            "producer": s.get("producer"),
            "producer_label": s.get("producer_label"),
            "submitted_at": s.get("submitted_at"),
            "evidence": s.get("evidence") or [],
            "inferred_from_prices": bool(s.get("inferred_from_prices", False)),
            "warnings": list(s.get("warnings") or []),
        }
        for s in sources
    ]
    detail["owner_choices"] = owner_choices
    detail["preview_revision"] = row["preview_revision"]
    if row["kind"] == "change_set":
        detail["evidence"] = payload.get("evidence") or []
        detail["options"] = [
            {
                "id": opt["id"],
                "label": opt["label"],
                "operations": opt["operations"],
                "evidence": opt.get("evidence") or [],
                "producer_label": opt.get("producer_label"),
                "inferred_from_prices": bool(opt.get("inferred_from_prices", False)),
                "warnings": list(opt.get("warnings") or []),
            }
            for opt in (payload.get("options") or [])
        ]
    else:
        detail["filename"] = payload.get("filename") or f"review-{item_id}.statement-v1.json"
    return detail


def _normalize_owner_choices(
    kind: str,
    existing: Mapping[str, Any],
    updates: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(existing)
    if updates is not None:
        merged.update(updates)
    if kind == "change_set":
        options = payload.get("options") or []
        valid_ids = [str(opt["id"]) for opt in options]
        selected = str(merged.get("selected_option_id") or "")
        if selected not in valid_ids and valid_ids:
            selected = valid_ids[0]
        chosen_opt = next((o for o in options if str(o["id"]) == selected), options[0] if options else None)
        ops = (chosen_opt or {}).get("operations") or payload.get("operations") or []
        if is_transaction_change_set(ops):
            raw_excl = merged.get("excluded_indices")
            if raw_excl is None:
                norm_excl: list[int] = []
            elif isinstance(raw_excl, list):
                norm_set: set[int] = set()
                for item in raw_excl:
                    if isinstance(item, bool) or not isinstance(item, int):
                        raise ReviewQueueError("excluded_indices must be an array of integers.")
                    if item < 0 or item >= len(ops):
                        raise ReviewQueueError(
                            f"excluded_indices contains out-of-range index {item}."
                        )
                    norm_set.add(item)
                norm_excl = sorted(norm_set)
            else:
                raise ReviewQueueError("excluded_indices must be an array of integers.")

            prev_excl_raw = existing.get("excluded_indices") or []
            prev_excl = sorted(
                {int(i) for i in prev_excl_raw if isinstance(i, int) and not isinstance(i, bool)}
            )
            if norm_excl != prev_excl:
                confirm_shortfall = False
                confirmed_sig = ""
            else:
                confirm_shortfall = bool(merged.get("confirm_shortfall", False))
                confirmed_sig = (
                    str(merged.get("confirmed_shortfalls_signature") or "")
                    if confirm_shortfall
                    else ""
                )
            return {
                "selected_option_id": selected,
                "excluded_indices": norm_excl,
                "confirm_shortfall": confirm_shortfall,
                "confirmed_shortfalls_signature": confirmed_sig,
            }
        return {"selected_option_id": selected}
    # Statement choices: keep only stable keys (never ephemeral per-process masked keys).
    out: dict[str, Any] = {}
    if isinstance(merged.get("pan_confirmations"), Mapping):
        out["pan_confirmations"] = {
            str(k): str(v) for k, v in merged["pan_confirmations"].items()
        }
    if isinstance(merged.get("conflict_resolutions"), Mapping):
        out["conflict_resolutions"] = {
            str(k): str(v) for k, v in merged["conflict_resolutions"].items()
        }
    if isinstance(merged.get("depository_answers"), Mapping):
        out["depository_answers"] = {
            str(k): str(v) for k, v in merged["depository_answers"].items()
        }
    if isinstance(merged.get("account_overrides"), Mapping):
        out["account_overrides"] = {
            str(k): int(v) for k, v in merged["account_overrides"].items()
        }
    if "include_conflicts" in merged:
        out["include_conflicts"] = bool(merged["include_conflicts"])
    if isinstance(merged.get("mapping"), Mapping):
        out["mapping"] = dict(merged["mapping"])
    return out


def _load_review_file_bytes(conn: sqlite3.Connection, item_id: int) -> tuple[bytes, str, str]:
    """Load raw uploaded bytes from `review_item_files` and verify their SHA-256."""
    frow = conn.execute(
        """
        SELECT filename, content_blob, content_sha256
        FROM review_item_files
        WHERE review_item_id = ?
        """,
        (item_id,),
    ).fetchone()
    if frow is None:
        raise ReviewQueueError(f"Stored file for review item #{item_id} is missing.")
    key = storage_key_for_conn(conn, create=False)
    blob = bytes(frow["content_blob"])
    if blob.startswith(b"CHAVANNI-BLOB-V1\n"):
        if key is None:
            raise ReviewQueueError("Stored encrypted review file needs the installation master key.")
        raw = key.decrypt_blob(blob)
    else:
        raw = blob
    expected_sha = str(frow["content_sha256"])
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ReviewQueueError(f"Stored file integrity check failed for review item #{item_id}.")
    return raw, str(frow["filename"]), expected_sha


def _build_statement_preview(
    conn: sqlite3.Connection,
    payload: Mapping[str, Any],
    owner_choices: Mapping[str, Any],
    *,
    preparsed: tuple[ParsedStatement, bytes, str, bool, str | None] | None = None,
) -> tuple[ImportPreview, bytes]:
    if preparsed is not None:
        parsed, raw_bytes, filename, unlocked_by_saved, secret_name = preparsed
        pan_conf = owner_choices.get("pan_confirmations") or None
        acc_over = owner_choices.get("account_overrides") or None
        preview = preview_statement(
            conn,
            parsed,
            hashlib.sha256(raw_bytes).hexdigest(),
            filename,
            pan_confirmations=pan_conf,
            account_overrides=acc_over,
        )
        if unlocked_by_saved and secret_name:
            preview.unlocked_by_saved_secret = True
            note = f"Unlocked using saved secret '{secret_name}'."
            preview.warnings.append(note)
            preview.info_notes.append(note)
        return preview, raw_bytes

    transcribed = bool(payload.get("transcribed_by_agent", True))
    statement = dict(payload["statement"])
    if transcribed:
        # Embed provenance into the stored statement bytes so Re-read preserves it natively.
        statement["transcribed_by_agent"] = True
    raw_bytes = _canonical_json(statement).encode("utf-8")
    filename = str(payload.get("filename") or "agent-statement.statement-v1.json")
    parsed = parse_standard_statement_dict(statement, transcribed_by_agent=transcribed)
    pan_conf = owner_choices.get("pan_confirmations") or None
    acc_over = owner_choices.get("account_overrides") or None
    preview = preview_statement(
        conn,
        parsed,
        hashlib.sha256(raw_bytes).hexdigest(),
        filename,
        pan_confirmations=pan_conf,
        account_overrides=acc_over,
    )
    return preview, raw_bytes


def _preparse_file_item_outside_tx(
    conn: sqlite3.Connection,
    config: Config,
    item_id: int,
    *,
    owner_choices: Mapping[str, Any] | None,
    password: str | None,
) -> tuple[ParsedStatement, bytes, str, bool, str | None] | None:
    """For `storage == 'file'` statement items, parse raw bytes OUTSIDE `write_tx`."""
    row = _get_item_row(conn, item_id)
    if str(row["state"]) != "pending":
        raise ReviewConflictError(
            f"Review item #{item_id} is '{row['state']}' and cannot be previewed or approved.",
            code="invalid_state",
        )
    if str(row["kind"]) != "statement":
        return None
    payload = _load_json(conn, row["payload_json"])
    if payload.get("storage") != "file":
        return None
    raw_bytes, filename, expected_sha = _load_review_file_bytes(conn, item_id)
    if str(row["content_sha256"]) != expected_sha:
        raise ReviewQueueError("Stored file hash does not match review item.")
    existing_choices = _load_json(conn, row["owner_choices_json"], {})
    merged = dict(existing_choices)
    if owner_choices is not None:
        merged.update(owner_choices)
    mapping = merged.get("mapping") if isinstance(merged.get("mapping"), Mapping) else None
    parsed, unlocked_by_saved, secret_name = parse_import_with_auto_unlock(
        conn,
        config,
        raw_bytes,
        filename,
        password=password,
        mapping=mapping,
    )
    return parsed, raw_bytes, filename, unlocked_by_saved, secret_name


def preview_review_item(
    conn: sqlite3.Connection,
    config: Config,
    item_id: int,
    *,
    owner_choices: Mapping[str, Any] | None = None,
    password: str | None = None,
    as_of: date | None = None,
    data_mode_generation: str = "real",
) -> dict[str, Any]:
    """Build a fresh preview for a pending review item and persist its `preview_revision` + choices.

    For `storage == 'file'` statement items, PDF/CSV/XLSX parsing runs OUTSIDE `write_tx` so
    SQLite's write lock is never held while a child parser runs.
    """
    effective_as_of = as_of or today_ist()
    preparsed = _preparse_file_item_outside_tx(
        conn, config, item_id, owner_choices=owner_choices, password=password
    )

    with write_tx(conn):
        row = _get_item_row(conn, item_id)
        if str(row["state"]) != "pending":
            raise ReviewConflictError(
                f"Review item #{item_id} is '{row['state']}' and cannot be previewed.",
                code="invalid_state",
            )
        kind = str(row["kind"])
        payload = _load_json(conn, row["payload_json"])
        if preparsed is not None:
            if hashlib.sha256(preparsed[1]).hexdigest() != str(row["content_sha256"]):
                raise ReviewConflictError("Review item file changed during preview.", code="preview_stale")
        existing_choices_json = str(row["owner_choices_json"] or "{}")
        existing_choices = _load_json(conn, existing_choices_json, {})
        stable_choices = _normalize_owner_choices(kind, existing_choices, owner_choices, payload)

        result: dict[str, Any] = {
            "item_id": item_id,
            "kind": kind,
            "state": str(row["state"]),
            "owner_choices": stable_choices,
        }

        if kind == "statement":
            imp_preview, _raw = _build_statement_preview(
                conn, payload, stable_choices, preparsed=preparsed
            )
            out_of_scope_pan = bool(payload.get("out_of_scope_pan", False))
            if payload.get("storage") == "file":
                payload_dirty = False
                if not payload.get("out_of_scope_checked", False) and payload.get("token_id") is not None:
                    from chavanni.core.settings import parse_allowed_pan_ids

                    trow = conn.execute(
                        "SELECT allowed_pan_ids FROM mcp_tokens WHERE id = ?",
                        (int(payload["token_id"]),),
                    ).fetchone()
                    if trow is not None:
                        allowed_ids = parse_allowed_pan_ids(trow["allowed_pan_ids"])
                        out_of_scope_pan = _check_accounts_pan_scope(
                            conn, imp_preview.accounts, allowed_ids
                        )
                        payload["out_of_scope_pan"] = out_of_scope_pan
                        payload["out_of_scope_checked"] = True
                        payload_dirty = True
                acc_keys = sorted({a.account_key for a in imp_preview.accounts})
                grp_keys = sorted({g.group_key for g in imp_preview.depository_groups})
                if payload.get("known_account_keys") != acc_keys or payload.get("known_group_keys") != grp_keys:
                    payload["known_account_keys"] = acc_keys
                    payload["known_group_keys"] = grp_keys
                    payload_dirty = True
                if payload_dirty:
                    conn.execute(
                        "UPDATE review_items SET payload_json = ? WHERE id = ?",
                        (_store_json(conn, payload), item_id),
                    )
            result["statement_preview"] = imp_preview
            result["out_of_scope_pan"] = out_of_scope_pan
            result["transcribed_by_agent"] = bool(
                payload.get("transcribed_by_agent", payload.get("storage") != "file")
            )
            result["auto_apply_reasons"] = list(payload.get("auto_apply_reasons") or [])
        else:
            options = payload.get("options") or []
            selected_id = stable_choices.get("selected_option_id")
            chosen = next((o for o in options if o["id"] == selected_id), options[0])
            ops = chosen["operations"]
            is_txn = is_transaction_change_set(ops)
            cs_preview = preview_change_set(
                conn,
                ops,
                as_of=effective_as_of,
                excluded_indices=stable_choices.get("excluded_indices") or (),
                confirm_shortfall=bool(stable_choices.get("confirm_shortfall", False)),
                frozen_nps_expansions=payload.get("frozen_nps_expansions") or {},
            )
            if is_txn:
                sim_sig = str(cs_preview.get("shortfalls_signature") or "")
                req_conf = bool(cs_preview.get("requires_shortfall_confirmation"))
                if stable_choices.get("confirm_shortfall"):
                    prev_sig = str(stable_choices.get("confirmed_shortfalls_signature") or "")
                    if not req_conf:
                        stable_choices["confirm_shortfall"] = False
                        stable_choices["confirmed_shortfalls_signature"] = ""
                    elif prev_sig and prev_sig != sim_sig:
                        # Shortfalls changed since consent: reset confirmation!
                        stable_choices["confirm_shortfall"] = False
                        stable_choices["confirmed_shortfalls_signature"] = ""
                        cs_preview["can_apply"] = False
                    else:
                        stable_choices["confirmed_shortfalls_signature"] = sim_sig
                else:
                    stable_choices["confirmed_shortfalls_signature"] = ""
                result["owner_choices"] = stable_choices
            result["change_set_preview"] = cs_preview
            result["selected_option_id"] = chosen["id"]

        rev = compute_preview_revision(
            conn,
            item_id=item_id,
            content_sha256=str(row["content_sha256"]),
            sources_json=str(row["sources_json"] or "[]"),
            owner_choices=stable_choices,
            as_of=effective_as_of,
            data_mode_generation=data_mode_generation,
        )
        choices_changed = _canonical_json(stable_choices) != _canonical_json(existing_choices)
        if choices_changed or row["preview_revision"] != rev:
            if choices_changed:
                conn.execute(
                    """
                    UPDATE review_items
                    SET owner_choices_json = ?, preview_revision = ?, updated_at = ?
                    WHERE id = ? AND state = 'pending'
                    """,
                    (_store_json(conn, stable_choices), rev, datetime.now(UTC).isoformat(), item_id),
                )
            else:
                # Passive preview: never bump updated_at so review_queue_version does not churn.
                conn.execute(
                    """
                    UPDATE review_items
                    SET preview_revision = ?
                    WHERE id = ? AND state = 'pending'
                    """,
                    (rev, item_id),
                )
    result["preview_revision"] = rev
    return result


def approve_review_item(
    conn: sqlite3.Connection,
    config: Config,
    item_id: int,
    *,
    preview_revision: str,
    owner_choices: Mapping[str, Any] | None = None,
    password: str | None = None,
    as_of: date | None = None,
    data_mode_generation: str = "real",
) -> dict[str, Any]:
    """Approve and apply a pending review item inside a single `write_tx`.

    For `storage == 'file'` statement items, parsing runs OUTSIDE `write_tx` and content hash +
    `preview_revision` are revalidated inside `write_tx`.
    """
    if not preview_revision or not isinstance(preview_revision, str):
        raise ReviewQueueError("preview_revision is required to approve a review item.")
    effective_as_of = as_of or today_ist()
    now = datetime.now(UTC).isoformat()
    preparsed = _preparse_file_item_outside_tx(
        conn, config, item_id, owner_choices=owner_choices, password=password
    )

    with write_tx(conn):
        row = _get_item_row(conn, item_id)
        if str(row["state"]) != "pending":
            raise ReviewConflictError(
                f"Review item #{item_id} is '{row['state']}' and cannot be approved.",
                code="invalid_state",
            )
        kind = str(row["kind"])
        payload = _load_json(conn, row["payload_json"])
        if preparsed is not None:
            if hashlib.sha256(preparsed[1]).hexdigest() != str(row["content_sha256"]):
                raise ReviewConflictError(
                    "Review item file changed before approval; refresh preview.",
                    code="preview_stale",
                )
        existing_choices = _load_json(conn, row["owner_choices_json"], {})
        stable_choices = _normalize_owner_choices(kind, existing_choices, owner_choices, payload)

        expected_rev = compute_preview_revision(
            conn,
            item_id=item_id,
            content_sha256=str(row["content_sha256"]),
            sources_json=str(row["sources_json"] or "[]"),
            owner_choices=stable_choices,
            as_of=effective_as_of,
            data_mode_generation=data_mode_generation,
        )
        if preview_revision != expected_rev:
            raise ReviewConflictError(
                "This preview is out of date because the ledger, instruments, or item changed. "
                "Refresh preview to verify the latest impact before approving.",
                code="preview_stale",
            )

        if kind == "statement":
            imp_preview, raw_bytes = _build_statement_preview(
                conn, payload, stable_choices, preparsed=preparsed
            )
            if imp_preview.already_imported and imp_preview.existing_import_id is not None:
                applied_result = {
                    "import_file_id": imp_preview.existing_import_id,
                    "commit_seq": None,
                    "inserted_events": 0,
                    "inserted_snapshots": 0,
                    "skipped_duplicates": imp_preview.duplicate_count,
                    "already_imported": True,
                }
            else:
                conflict_res = {
                    int(k): str(v)
                    for k, v in (stable_choices.get("conflict_resolutions") or {}).items()
                }
                resolutions, group_answers, overrides, confirmations = prepare_commit(
                    conn,
                    imp_preview,
                    pan_confirmations=stable_choices.get("pan_confirmations") or None,
                    include_conflicts=bool(stable_choices.get("include_conflicts", False)),
                    conflict_resolutions=conflict_res or None,
                    depository_answers=stable_choices.get("depository_answers") or None,
                    account_overrides=stable_choices.get("account_overrides") or None,
                )
                outcome = _import_transaction(
                    conn,
                    imp_preview,
                    now=now,
                    pan_confirmations=confirmations,
                    include_conflicts=bool(stable_choices.get("include_conflicts", False)),
                    resolutions=resolutions,
                    group_answers=group_answers,
                    account_overrides=overrides,
                    force_reparse=False,
                    extra_summary={
                        "transcribed_by_agent": bool(
                            payload.get("transcribed_by_agent", payload.get("storage") != "file")
                        ),
                        "review_item_id": item_id,
                        "producer_label": str(row["producer_label"]),
                    },
                )
                _write_import_file_atomically(config, conn, imp_preview.file_sha256, raw_bytes)
                conn.execute(
                    "UPDATE review_submissions SET import_file_id = ? WHERE review_item_id = ?",
                    (outcome.result.import_file_id, item_id),
                )
                seq_row = conn.execute(
                    "SELECT MAX(seq) AS max_seq FROM import_commits WHERE import_file_id = ?",
                    (outcome.result.import_file_id,),
                ).fetchone()
                commit_seq = int(seq_row["max_seq"]) if seq_row and seq_row["max_seq"] is not None else None
                applied_result = {
                    "import_file_id": outcome.result.import_file_id,
                    "commit_seq": commit_seq,
                    "inserted_events": outcome.result.inserted_events,
                    "inserted_snapshots": outcome.result.inserted_snapshots,
                    "skipped_duplicates": outcome.result.skipped_duplicates,
                    "already_imported": outcome.result.already_imported,
                }
        else:
            options = payload.get("options") or []
            selected_id = stable_choices.get("selected_option_id")
            chosen = next((o for o in options if o["id"] == selected_id), options[0])
            if is_notice_change_set(chosen["operations"]):
                raise ReviewConflictError(
                    "This item needs details before it can be recorded. Open the holding or ask "
                    "an AI agent to propose the full details.",
                    code="needs_details",
                )
            try:
                applied_result = apply_change_set(
                    conn,
                    chosen["operations"],
                    excluded_indices=stable_choices.get("excluded_indices") or (),
                    confirm_shortfall=bool(stable_choices.get("confirm_shortfall", False)),
                    expected_shortfalls_signature=(
                        str(stable_choices.get("confirmed_shortfalls_signature") or "")
                        if stable_choices.get("confirm_shortfall")
                        else None
                    ),
                    frozen_nps_expansions=payload.get("frozen_nps_expansions") or {},
                    review_item_id=item_id,
                    producer_label=str(row["producer_label"]),
                )
            except ShortfallRequiredError as exc:
                raise ReviewConflictError(str(exc), code="shortfall_required") from exc
            # Resolve any matching pending corporate_action_notice items for recorded actions.
            for op in chosen["operations"]:
                if str(op.get("op") or "corporate_action") != "corporate_action":
                    continue
                op_iid = op.get("instrument_id")
                if op_iid is None and op.get("isin"):
                    irow = conn.execute(
                        "SELECT id FROM instruments WHERE upper(isin) = ?",
                        (str(op["isin"]).upper(),),
                    ).fetchone()
                    if irow is not None:
                        op_iid = int(irow["id"])
                if op_iid is not None and op.get("action_kind") and op.get("ex_date"):
                    resolve_pending_notices_for_action(
                        conn,
                        instrument_id=int(op_iid),
                        action_kind=str(op["action_kind"]),
                        ex_date=str(op["ex_date"]),
                        new_instrument_id=op.get("new_instrument_id"),
                        new_isin=op.get("new_isin"),
                        new_name=op.get("new_name"),
                    )
            applied_result["selected_option_id"] = chosen["id"]

        conn.execute(
            """
            UPDATE review_items
            SET state = 'applied',
                owner_choices_json = ?,
                applied_result_json = ?,
                error = NULL,
                updated_at = ?,
                resolved_at = ?
            WHERE id = ?
            """,
            (
                _store_json(conn, stable_choices),
                _store_json(conn, applied_result),
                now,
                now,
                item_id,
            ),
        )

    return get_review_item(conn, item_id)


def reject_review_item(
    conn: sqlite3.Connection,
    item_id: int,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Mark a pending review item as rejected."""
    now = datetime.now(UTC).isoformat()
    safe_reason = redact_text_keep_example(reason.strip())[:500] if reason and reason.strip() else None
    with write_tx(conn):
        row = _get_item_row(conn, item_id)
        if str(row["state"]) != "pending":
            raise ReviewConflictError(
                f"Review item #{item_id} is '{row['state']}' and cannot be rejected.",
                code="invalid_state",
            )
        conn.execute(
            """
            UPDATE review_items
            SET state = 'rejected', error = ?, updated_at = ?, resolved_at = ?
            WHERE id = ?
            """,
            (safe_reason, now, now, item_id),
        )
    return get_review_item(conn, item_id)


def reopen_review_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    """Reopen a rejected, failed, or undone review item back to pending."""
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        row = _get_item_row(conn, item_id)
        if str(row["state"]) not in ("rejected", "failed", "undone"):
            raise ReviewConflictError(
                f"Review item #{item_id} is '{row['state']}' and cannot be reopened.",
                code="invalid_state",
            )
        conn.execute(
            """
            UPDATE review_items
            SET state = 'pending', preview_revision = NULL, error = NULL,
                updated_at = ?, resolved_at = NULL
            WHERE id = ?
            """,
            (now, item_id),
        )
    return get_review_item(conn, item_id)


def undo_review_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    """Atomically undo an applied review item inside a single `write_tx`."""
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        row = _get_item_row(conn, item_id)
        if str(row["state"]) != "applied":
            raise ReviewConflictError(
                f"Review item #{item_id} is '{row['state']}' and cannot be undone.",
                code="invalid_state",
            )
        applied = _load_json(conn, row["applied_result_json"], {})
        kind = str(row["kind"])

        if kind == "statement":
            if applied.get("already_imported"):
                raise ReviewConflictError(
                    "This statement was already imported before approval; nothing new was added to undo.",
                    code="undo_blocked",
                )
            inserted_events = int(applied.get("inserted_events") or 0)
            inserted_snapshots = int(applied.get("inserted_snapshots") or 0)
            if inserted_events == 0 and inserted_snapshots == 0:
                raise ReviewConflictError(
                    "Approving this statement added no new events or closing balances to undo.",
                    code="undo_blocked",
                )
            import_file_id = applied.get("import_file_id")
            commit_seq = applied.get("commit_seq")
            if not isinstance(import_file_id, int):
                raise ReviewConflictError(
                    "Missing import record for this statement; cannot undo.",
                    code="undo_blocked",
                )
            imp_row = conn.execute(
                "SELECT status FROM import_files WHERE id = ?", (import_file_id,)
            ).fetchone()
            if imp_row is None or str(imp_row["status"]) != "committed":
                raise ReviewConflictError(
                    "This import has already been reversed or removed.",
                    code="undo_blocked",
                )
            latest_seq_row = conn.execute(
                "SELECT MAX(seq) AS max_seq FROM import_commits WHERE import_file_id = ?",
                (import_file_id,),
            ).fetchone()
            latest_seq = (
                int(latest_seq_row["max_seq"])
                if latest_seq_row and latest_seq_row["max_seq"] is not None
                else None
            )
            if commit_seq is not None and latest_seq != int(commit_seq):
                raise ReviewConflictError(
                    "This import was modified or re-read after approval and cannot be undone from Inbox.",
                    code="undo_blocked",
                )
            try:
                rev_res = reverse_import_in_transaction(conn, import_file_id)
            except IngestionError as exc:
                raise ReviewConflictError(str(exc), code="undo_blocked") from exc
            undo_info = {
                "reversed_events": rev_res.reversed_events,
                "restored_events": rev_res.restored_events,
            }
        else:
            try:
                undo_info = undo_change_set(conn, applied)
            except ChangeSetUndoBlockedError as exc:
                raise ReviewConflictError(str(exc), code="undo_blocked") from exc

        updated_applied = {**applied, "undo": undo_info}
        conn.execute(
            """
            UPDATE review_items
            SET state = 'undone', applied_result_json = ?, updated_at = ?, resolved_at = ?
            WHERE id = ?
            """,
            (_store_json(conn, updated_applied), now, now, item_id),
        )
    return get_review_item(conn, item_id)
