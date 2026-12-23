"""Read-only IMAP4_SSL client using EXAMINE, UID commands, RFC822.SIZE caps, and BODY.PEEK[]."""

from __future__ import annotations

import email
import email.policy
import imaplib
import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from chavanni_imap_cas.config import ImapCasConfig
from chavanni_imap_cas.dkim_verify import extract_single_from_mailbox, sender_matches_allowlist

_SIZE_RE = re.compile(rb"RFC822\.SIZE\s+(\d+)", re.IGNORECASE)
_IMAP_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


class ImapFetchError(RuntimeError):
    """Structured IMAP failure with a predefined error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class FetchedAttachment:
    filename: str
    media_type: str
    content: bytes


@dataclass(frozen=True, slots=True)
class FetchedMessage:
    uid: str
    raw_bytes: bytes
    attachments: tuple[FetchedAttachment, ...]


@dataclass(frozen=True, slots=True)
class ImapScanResult:
    messages_checked: int
    messages: tuple[FetchedMessage, ...]
    skipped_too_large: int
    skipped_attachments_too_large: int


def _imap_since_date(lookback_days: int, *, now: datetime | None = None) -> str:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=lookback_days)
    return f"{cutoff.day:02d}-{_IMAP_MONTHS[cutoff.month - 1]}-{cutoff.year}"


def extract_attachments(
    raw_bytes: bytes,
    *,
    allowed_extensions: tuple[str, ...],
    max_attachment_bytes: int,
    max_attachments: int,
) -> tuple[tuple[FetchedAttachment, ...], int]:
    """Extract bounded matching attachments from raw RFC 5322 bytes."""
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    found: list[FetchedAttachment] = []
    skipped_large = 0

    for part in msg.walk():
        if part.is_multipart():
            continue
        raw_name = part.get_filename()
        if not raw_name:
            continue
        safe_name = Path(str(raw_name)).name.strip()
        if not safe_name:
            continue
        ext = Path(safe_name).suffix.lower()
        if ext not in allowed_extensions:
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        if len(payload) > max_attachment_bytes:
            skipped_large += 1
            continue
        found.append(
            FetchedAttachment(
                filename=safe_name[:180],
                media_type=str(part.get_content_type() or "application/octet-stream"),
                content=bytes(payload),
            )
        )
        if len(found) >= max_attachments:
            break
    return tuple(found), skipped_large


def _parse_header_fetch_response(data: list[Any]) -> tuple[int | None, bytes]:
    size: int | None = None
    header_bytes = b""
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2:
            meta = bytes(item[0]) if isinstance(item[0], (bytes, bytearray)) else str(item[0]).encode("latin1")
            m = _SIZE_RE.search(meta)
            if m:
                size = int(m.group(1))
            if isinstance(item[1], (bytes, bytearray)):
                header_bytes = bytes(item[1])
        elif isinstance(item, (bytes, bytearray)):
            m = _SIZE_RE.search(bytes(item))
            if m and size is None:
                size = int(m.group(1))
    return size, header_bytes


def _parse_body_fetch_response(data: list[Any]) -> bytes | None:
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


def fetch_matching_messages(
    config: ImapCasConfig,
    *,
    imap_factory: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> ImapScanResult:
    """Connect over IMAP4_SSL, EXAMINE folder read-only, and fetch bounded matching messages."""
    ctx = ssl.create_default_context()
    try:
        if imap_factory is not None:
            client = imap_factory(
                config.imap_host,
                config.imap_port,
                ssl_context=ctx,
                timeout=config.imap_timeout_seconds,
            )
        else:
            client = imaplib.IMAP4_SSL(
                config.imap_host,
                config.imap_port,
                ssl_context=ctx,
                timeout=config.imap_timeout_seconds,
            )
    except ssl.SSLError as exc:
        raise ImapFetchError("imap_tls_error", "IMAP TLS verification failed.") from exc
    except OSError as exc:
        raise ImapFetchError("imap_connect_failed", "Could not connect to IMAP server.") from exc

    try:
        try:
            typ, _ = client.login(config.imap_username, config.imap_password)
            if typ != "OK":
                raise ImapFetchError("imap_auth_failed", "IMAP authentication failed.")
        except ImapFetchError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ImapFetchError("imap_auth_failed", "IMAP authentication failed.") from exc

        # Strictly read-only EXAMINE (`readonly=True`); never modifies \Seen or deletes mail.
        try:
            typ, _ = client.select(config.imap_folder, readonly=True)
            if typ != "OK":
                raise ImapFetchError("imap_folder_error", "Could not open IMAP folder read-only.")
        except ImapFetchError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ImapFetchError("imap_folder_error", "Could not open IMAP folder read-only.") from exc

        since_str = _imap_since_date(config.lookback_days, now=now)
        try:
            typ, search_data = client.uid("SEARCH", None, "SINCE", since_str)
            if typ != "OK":
                raise ImapFetchError("imap_fetch_failed", "IMAP UID SEARCH failed.")
        except ImapFetchError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ImapFetchError("imap_fetch_failed", "IMAP UID SEARCH failed.") from exc

        raw_uids = search_data[0] if search_data and search_data[0] else b""
        if isinstance(raw_uids, str):
            uid_list = [u for u in raw_uids.split() if u]
        else:
            uid_list = [u.decode("ascii", errors="ignore") for u in bytes(raw_uids).split() if u]

        messages: list[FetchedMessage] = []
        skipped_too_large = 0
        skipped_att_large = 0

        for uid in uid_list:
            try:
                typ, hdr_data = client.uid(
                    "FETCH",
                    uid,
                    "(RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
                )
            except Exception as exc:  # noqa: BLE001
                raise ImapFetchError("imap_fetch_failed", "IMAP header fetch failed.") from exc
            if typ != "OK" or not hdr_data:
                continue

            msg_size, hdr_bytes = _parse_header_fetch_response(hdr_data)
            from_addr, from_dom, err = extract_single_from_mailbox(hdr_bytes)
            if err or not from_addr or not from_dom:
                continue
            matched, _ = sender_matches_allowlist(from_addr, from_dom, config.allowed_senders)
            if not matched:
                continue

            if msg_size is not None and msg_size > config.max_message_bytes:
                skipped_too_large += 1
                continue

            try:
                typ, body_data = client.uid("FETCH", uid, "(BODY.PEEK[])")
            except Exception as exc:  # noqa: BLE001
                raise ImapFetchError("imap_fetch_failed", "IMAP body fetch failed.") from exc
            if typ != "OK" or not body_data:
                continue

            raw_msg = _parse_body_fetch_response(body_data)
            if not raw_msg:
                continue
            if len(raw_msg) > config.max_message_bytes:
                skipped_too_large += 1
                continue

            atts, att_large = extract_attachments(
                raw_msg,
                allowed_extensions=config.allowed_extensions,
                max_attachment_bytes=config.max_attachment_bytes,
                max_attachments=config.max_attachments_per_message,
            )
            skipped_att_large += att_large
            if atts:
                messages.append(FetchedMessage(uid=uid, raw_bytes=raw_msg, attachments=atts))

        return ImapScanResult(
            messages_checked=len(uid_list),
            messages=tuple(messages),
            skipped_too_large=skipped_too_large,
            skipped_attachments_too_large=skipped_att_large,
        )
    finally:
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass
