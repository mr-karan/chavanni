"""Core Inbox alerts persistence, outbound privacy guard, webhook presets, and delivery worker (#214).

Delivery guarantees:
- Alerts are always committed to Inbox (`alerts` table) BEFORE any outbound network call.
- Zero SQLite write locks are held during DNS resolution, TLS handshakes, or HTTP requests.
- Every outbound delivery (including `Send test`) passes through `assert_outbound_privacy()`
  before DNS/HTTP, refusing any PAN or 12-digit/known PRAN pattern conservatively.
- Per-delivery claiming with `claim_token` + `config_revision` prevents stale config/dismissal
  races. (Note: as with any arbitrary HTTP webhook, an unavoidable crash window exists after a
  remote provider accepts a message and before SQLite records `delivered`.)
"""

from __future__ import annotations

import base64
import fcntl
import json
import logging
import re
import secrets as py_secrets
import sqlite3
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote, urlsplit

from cryptography.exceptions import InvalidTag

from chavanni.core.config import Config
from chavanni.core.data_mode import read_active_mode
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.egress import (
    SafeEgressError,
    SafeEgressPolicyError,
    SafeHttpPolicy,
    parse_and_validate_egress_url,
    safe_request,
)
from chavanni.core.log_redaction import (
    _CONTEXT_PRAN,
    redact_text,
    snapshot_known_prans,
)
from chavanni.core.permissions import ensure_private_dir, open_private_lock_file
from chavanni.core.secrets import (
    SecretKeyError,
    delete_secret,
    get_secret,
    set_secret,
)

log = logging.getLogger(__name__)

BUILTIN_SOURCE = "builtin:alert_rules"
DEFAULT_CHANNEL = "core:webhook"

SEVERITIES: tuple[str, ...] = ("info", "warning", "action")
SEVERITY_RANK: dict[str, int] = {"info": 0, "warning": 1, "action": 2}
ALERT_STATES: tuple[str, ...] = ("active", "snoozed", "dismissed", "resolved")
WEBHOOK_PRESETS: tuple[str, ...] = ("telegram", "ntfy", "discord", "slack", "custom")

MAX_DELIVERY_ATTEMPTS = 4
BACKOFF_SECONDS: tuple[int, ...] = (60, 300, 900)
CLAIM_STALE_SECONDS = 300

SECRET_TELEGRAM_BOT_TOKEN = "alert_webhook.telegram_bot_token"
SECRET_NTFY_TOPIC = "alert_webhook.ntfy_topic"
SECRET_NTFY_TOKEN = "alert_webhook.ntfy_token"
SECRET_DISCORD_URL = "alert_webhook.discord_url"
SECRET_SLACK_URL = "alert_webhook.slack_url"
SECRET_CUSTOM_URL = "alert_webhook.custom_url"
SECRET_CUSTOM_AUTH_HEADER = "alert_webhook.custom_auth_header"

ALL_WEBHOOK_SECRET_KEYS: tuple[str, ...] = (
    SECRET_TELEGRAM_BOT_TOKEN,
    SECRET_NTFY_TOPIC,
    SECRET_NTFY_TOKEN,
    SECRET_DISCORD_URL,
    SECRET_SLACK_URL,
    SECRET_CUSTOM_URL,
    SECRET_CUSTOM_AUTH_HEADER,
)

_SOURCE_RE = re.compile(r"^(builtin:[a-z0-9_]+|plugin:[a-z0-9._-]+@[0-9A-Za-z._+-]+)$")
_TELEGRAM_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
_TELEGRAM_CHAT_ID_RE = re.compile(r"^(-?\d+|@[A-Za-z0-9_]{5,})$")
_NTFY_TOPIC_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DISCORD_HOSTS = frozenset({"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"})
_DISCORD_PATH_RE = re.compile(r"^/api/webhooks/\d+/[A-Za-z0-9_-]+/?$")
_SLACK_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com"})
_SLACK_PATH_RE = re.compile(r"^/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9]+/?$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_FORBIDDEN_AUTH_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
        "content-type",
    }
)

_ALLOWED_PLACEHOLDERS = frozenset({"title", "body", "link"})
_MAX_TEMPLATE_CHARS = 8_192
_MAX_TEMPLATE_DEPTH = 16
_MAX_RENDERED_BYTES = 32_768

_SAFE_LINK_PREFIXES = (
    "/overview",
    "/holdings",
    "/health",
    "/tax",
    "/inbox",
    "/reconcile",
    "/overlap",
    "/settings",
)

# Outbound privacy guard regexes
_COMPACT_PAN_RE = re.compile(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]")
_SEPARATED_PAN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{5}[ .\-+/]+[0-9]{4}[ .\-+/]+[A-Za-z](?![A-Za-z0-9])"
)
_SPACED_CHAR_PAN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z][ .\-+/]+){5}(?:[0-9][ .\-+/]+){4}[A-Za-z](?![A-Za-z0-9])"
)
_BARE_12_DIGITS_RE = re.compile(r"(?<![0-9])\d{12}(?![0-9])")
_GROUPED_12_DIGITS_RE = re.compile(r"(?<![0-9])\d{4}[ .\-]+\d{4}[ .\-]+\d{4}(?![0-9])")
_OPAQUE_PAN_ID_RE = re.compile(r"^p\d{12}$")


class AlertValidationError(ValueError):
    """Raised when alert rule, webhook config, or template input is invalid."""


class PrivacyGuardError(RuntimeError):
    """Raised when outbound alert content matches a PAN or PRAN pattern."""

    def __init__(self, reason: str = "Blocked by outbound privacy guard: payload matched a PAN or PRAN pattern.") -> None:
        super().__init__(reason)
        self.code = "blocked_privacy"
        self.safe_message = reason


class WebhookConfigError(RuntimeError):
    """Raised when webhook configuration or credentials are incomplete or unreadable."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.safe_message = message


@dataclass(frozen=True, slots=True)
class AlertInput:
    source: str
    dedup_key: str
    rule_id: str | None
    severity: str
    title: str
    body: str
    link: str | None = None
    figure_unknown: bool = False


@dataclass(frozen=True, slots=True)
class IngestAlertsResult:
    created: int = 0
    updated: int = 0
    reopened: int = 0
    skipped_dismissed: int = 0
    enqueued_deliveries: int = 0


@dataclass(frozen=True, slots=True)
class PrivacySnapshot:
    known_pans: frozenset[str] = field(default_factory=frozenset)
    known_prans: frozenset[str] = field(default_factory=frozenset)
    allowed_pan_ids: frozenset[str] = field(default_factory=frozenset)


def _now_utc_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def validate_alert_link(link: str | None) -> str | None:
    if link is None:
        return None
    cleaned = link.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise AlertValidationError("Alert link contains control characters.")
    if not cleaned.startswith("/"):
        raise AlertValidationError("Alert link must be a relative in-app path starting with '/'.")
    path_only = cleaned.split("?", 1)[0].split("#", 1)[0]
    if path_only not in _SAFE_LINK_PREFIXES:
        raise AlertValidationError(f"Unsupported alert link target '{path_only}'.")
    return cleaned


def mask_account_external_id(external_id: str | None) -> str:
    """Mask any account external_id (NPS PRAN, demat BO ID, folio, etc.) for alert copy."""
    if not external_id:
        return ""
    cleaned = "".join(str(external_id).split())
    if len(cleaned) <= 4:
        return "****"
    return f"******{cleaned[-4:]}"


def load_privacy_snapshot(conn: sqlite3.Connection) -> PrivacySnapshot:
    """Capture a thread-safe snapshot of known PANs, PRANs, and opaque pan_ids."""
    known_pans: set[str] = set()
    allowed_pan_ids: set[str] = set()
    from chavanni.core.pans import pan_rows

    for row in pan_rows(conn):
        pan = str(row["pan"] or "").strip().upper()
        if pan:
            known_pans.add(pan)
        pid = str(row["pan_id"] or "").strip()
        if pid and _OPAQUE_PAN_ID_RE.fullmatch(pid):
            allowed_pan_ids.add(pid)

    known_prans = set(snapshot_known_prans())
    for row in conn.execute(
        "SELECT external_id FROM accounts WHERE kind = 'nps' AND external_id IS NOT NULL"
    ).fetchall():
        ext = "".join(str(row["external_id"] or "").split()).upper()
        if len(ext) == 12 and ext.isascii() and ext.isalnum():
            known_prans.add(ext)

    return PrivacySnapshot(
        known_pans=frozenset(known_pans),
        known_prans=frozenset(known_prans),
        allowed_pan_ids=frozenset(allowed_pan_ids),
    )


def _strip_allowed_pan_ids(text: str, allowed_pan_ids: frozenset[str]) -> str:
    if not allowed_pan_ids or "p" not in text:
        return text
    out = text
    for pid in allowed_pan_ids:
        if pid in out:
            out = re.sub(rf"(?<![A-Za-z0-9]){re.escape(pid)}(?![A-Za-z0-9])", "pan_opaque", out)
    return out


def _iter_decoded_variants(text: str) -> Iterable[str]:
    seen: set[str] = set()
    cur = text
    for _ in range(4):
        for candidate in (cur, unicodedata.normalize("NFKC", cur)):
            if candidate not in seen:
                seen.add(candidate)
                yield candidate
        if "%" not in cur:
            break
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt


def _check_text_for_pii(text: str, snapshot: PrivacySnapshot) -> None:
    if not text:
        return
    for variant in _iter_decoded_variants(text):
        cleaned = _strip_allowed_pan_ids(variant, snapshot.allowed_pan_ids)

        # 1. Known PANs from DB (compact or separator-joined).
        for pan in snapshot.known_pans:
            sep_pat = r"[^A-Za-z0-9]{0,3}".join(re.escape(ch) for ch in pan)
            if re.search(sep_pat, cleaned, re.IGNORECASE):
                raise PrivacyGuardError()

        # 2. Compact PAN-shaped token.
        if _COMPACT_PAN_RE.search(cleaned):
            raise PrivacyGuardError()

        # 3. Separated PAN-shaped tokens (`abcde 1234 f`, `ABCDE-1234 F`, `A B C D E 1 2 3 4 F`).
        if _SEPARATED_PAN_RE.search(cleaned) or _SPACED_CHAR_PAN_RE.search(cleaned):
            raise PrivacyGuardError()

        # 4. Known PRANs (including alphanumeric PRANs) in compact or separated form.
        for pran in snapshot.known_prans:
            sep_pat = r"[ .\-]{0,2}".join(re.escape(ch) for ch in pran)
            if re.search(sep_pat, cleaned, re.IGNORECASE):
                raise PrivacyGuardError()

        # 5. Contextual PRAN (`PRAN: ...`).
        if _CONTEXT_PRAN.search(cleaned):
            raise PrivacyGuardError()

        # 6. Conservative bare or grouped 12-digit numbers (PRAN shape).
        if _BARE_12_DIGITS_RE.search(cleaned) or _GROUPED_12_DIGITS_RE.search(cleaned):
            raise PrivacyGuardError()


def _iter_json_strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _iter_json_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_json_strings(item)


def assert_outbound_privacy(
    *,
    snapshot: PrivacySnapshot,
    fields: Mapping[str, str | None],
    rendered_body: bytes,
    content_type: str,
    dynamic_headers: Mapping[str, str] | None = None,
) -> None:
    """Mandatory outbound privacy gate executed before DNS/HTTP on all alert deliveries."""
    for val in fields.values():
        if val:
            _check_text_for_pii(val, snapshot)

    if dynamic_headers:
        for val in dynamic_headers.values():
            if val:
                _check_text_for_pii(val, snapshot)

    body_text = rendered_body.decode("utf-8", errors="replace")
    _check_text_for_pii(body_text, snapshot)

    if "json" in content_type.lower():
        try:
            parsed = json.loads(body_text)
        except ValueError:
            parsed = None
        if parsed is not None:
            for s in _iter_json_strings(parsed):
                _check_text_for_pii(s, snapshot)


# ---------------------------------------------------------------------------
# Strict Custom Template Validator & Single-Pass Renderer
# ---------------------------------------------------------------------------


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise AlertValidationError(f"Duplicate JSON key '{k}' in body template.")
        out[k] = v
    return out


def _reject_nonfinite(token: str) -> Any:
    raise AlertValidationError(f"Non-finite JSON number '{token}' is not allowed in body template.")


def _validate_and_substitute_text(text: str, values: Mapping[str, str] | None) -> str:
    """Single-pass strict brace parser: only `{title}`, `{body}`, `{link}`; no unmatched/nested braces."""
    out_parts: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            end = text.find("}", i + 1)
            if end == -1:
                raise AlertValidationError("Unmatched '{' in body template.")
            inner = text[i + 1 : end]
            if "{" in inner or "}" in inner:
                raise AlertValidationError("Nested braces are not allowed in body template.")
            if inner not in _ALLOWED_PLACEHOLDERS:
                raise AlertValidationError(
                    f"Unsupported template placeholder '{{{inner}}}'. Allowed: {{title}}, {{body}}, {{link}}."
                )
            if values is not None:
                out_parts.append(values[inner])
            else:
                out_parts.append("{" + inner + "}")
            i = end + 1
        elif ch == "}":
            raise AlertValidationError("Unmatched '}' in body template.")
        else:
            out_parts.append(ch)
            i += 1
    return "".join(out_parts)


def _walk_template_ast(node: Any, values: Mapping[str, str] | None, depth: int) -> Any:
    if depth > _MAX_TEMPLATE_DEPTH:
        raise AlertValidationError(f"Body template exceeds maximum nesting depth ({_MAX_TEMPLATE_DEPTH}).")
    if isinstance(node, str):
        return _validate_and_substitute_text(node, values)
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if not isinstance(k, str):
                raise AlertValidationError("JSON object keys must be strings.")
            if "{" in k or "}" in k:
                raise AlertValidationError("Template placeholders are not allowed in JSON keys.")
            out[k] = _walk_template_ast(v, values, depth + 1)
        return out
    if isinstance(node, list):
        return [_walk_template_ast(item, values, depth + 1) for item in node]
    if isinstance(node, (int, float, bool)) or node is None:
        return node
    raise AlertValidationError("Unsupported value type in body template.")


def validate_custom_template(template: str | None, content_type: str) -> str | None:
    """Validate a custom webhook body template at save time."""
    if template is None or not template.strip():
        return None
    if len(template) > _MAX_TEMPLATE_CHARS:
        raise AlertValidationError(f"Body template exceeds maximum length ({_MAX_TEMPLATE_CHARS} characters).")
    try:
        template.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AlertValidationError("Body template contains invalid Unicode characters.") from exc

    if content_type == "application/json":
        try:
            ast = json.loads(
                template,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_nonfinite,
            )
        except RecursionError as exc:
            raise AlertValidationError("Body template is too deeply nested.") from exc
        except ValueError as exc:
            raise AlertValidationError("Body template must be valid JSON.") from exc
        _walk_template_ast(ast, None, 0)
        return template

    if content_type == "text/plain":
        _validate_and_substitute_text(template, None)
        return template

    raise AlertValidationError("Content-Type must be 'application/json' or 'text/plain'.")


def render_custom_template(
    template: str | None,
    content_type: str,
    *,
    title: str,
    body: str,
    link: str,
) -> bytes:
    """Render a custom webhook template in a single pass with strict escaping and size limits."""
    values = {"title": title, "body": body, "link": link}
    if template is None or not template.strip():
        if content_type == "application/json":
            rendered = json.dumps(values, ensure_ascii=False, allow_nan=False).encode("utf-8")
        else:
            rendered = f"{title}\n\n{body}".encode()
    elif content_type == "application/json":
        try:
            ast = json.loads(
                template,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_nonfinite,
            )
        except RecursionError as exc:
            raise AlertValidationError("Body template is too deeply nested.") from exc
        except ValueError as exc:
            raise AlertValidationError("Body template must be valid JSON.") from exc
        substituted = _walk_template_ast(ast, values, 0)
        rendered = json.dumps(substituted, ensure_ascii=False, allow_nan=False).encode("utf-8")
    elif content_type == "text/plain":
        rendered = _validate_and_substitute_text(template, values).encode("utf-8")
    else:
        raise AlertValidationError("Unsupported Content-Type.")

    if len(rendered) > _MAX_RENDERED_BYTES:
        raise AlertValidationError(
            f"Rendered webhook payload exceeds maximum size ({_MAX_RENDERED_BYTES} bytes)."
        )
    return rendered


# ---------------------------------------------------------------------------
# Preset Validators & Serializers
# ---------------------------------------------------------------------------


def _escape_slack_mrkdwn(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _encode_rfc2047_header(value: str) -> str:
    """Encode an HTTP header value safely for ntfy `Title` (ASCII or single-line RFC 2047 UTF-8)."""
    cleaned = " ".join(ch if (ord(ch) >= 0x20 and ord(ch) != 0x7F) else " " for ch in value)
    cleaned = " ".join(cleaned.split())[:250]
    try:
        cleaned.encode("ascii")
        return cleaned
    except UnicodeEncodeError:
        b64 = base64.b64encode(cleaned.encode("utf-8")).decode("ascii")
        return f"=?utf-8?b?{b64}?="


def _validate_egress_url_for_config(raw: str):
    try:
        return parse_and_validate_egress_url(raw)
    except SafeEgressPolicyError as exc:
        raise AlertValidationError(exc.safe_message) from exc


def _validate_ntfy_server_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    validated = _validate_egress_url_for_config(cleaned)
    parsed = urlsplit(cleaned)
    if parsed.query or parsed.fragment:
        raise AlertValidationError("ntfy server URL must not include a query string or fragment.")
    base_path = parsed.path.rstrip("/")
    host_part = f"[{validated.ascii_host}]" if validated.is_ipv6_literal else validated.ascii_host
    port_part = "" if validated.port == 443 else f":{validated.port}"
    return f"https://{host_part}{port_part}{base_path}"


def _validate_discord_url(raw: str) -> str:
    cleaned = raw.strip()
    validated = _validate_egress_url_for_config(cleaned)
    parsed = urlsplit(cleaned)
    if validated.ascii_host not in _DISCORD_HOSTS:
        raise AlertValidationError("Discord webhook URL must use a discord.com host.")
    if parsed.query or parsed.fragment:
        raise AlertValidationError("Discord webhook URL must not include a query string or fragment.")
    if not _DISCORD_PATH_RE.fullmatch(parsed.path):
        raise AlertValidationError("Discord webhook URL path must match /api/webhooks/<id>/<token>.")
    return cleaned


def _validate_slack_url(raw: str) -> str:
    cleaned = raw.strip()
    validated = _validate_egress_url_for_config(cleaned)
    parsed = urlsplit(cleaned)
    if validated.ascii_host not in _SLACK_HOSTS:
        raise AlertValidationError("Slack webhook URL must use hooks.slack.com.")
    if parsed.query or parsed.fragment:
        raise AlertValidationError("Slack webhook URL must not include a query string or fragment.")
    if not _SLACK_PATH_RE.fullmatch(parsed.path):
        raise AlertValidationError("Slack webhook URL path must match /services/<T>/<B>/<token>.")
    return cleaned


def _validate_custom_auth_header_name(raw: str | None) -> str:
    name = (raw or "Authorization").strip() or "Authorization"
    if len(name) > 64 or not _HEADER_NAME_RE.fullmatch(name):
        raise AlertValidationError("Custom auth header name contains invalid characters.")
    if name.lower() in _FORBIDDEN_AUTH_HEADERS:
        raise AlertValidationError(f"Header '{name}' cannot be used as an authentication header.")
    return name


def _build_preset_request(
    *,
    preset: str,
    config_json: Mapping[str, Any],
    secrets_map: Mapping[str, str | None],
    body_template: str | None,
    content_type: str,
    title: str,
    body: str,
    link: str,
    severity: str,
) -> tuple[str, dict[str, str], bytes, str, dict[str, str]]:
    """Return (url, headers, content_bytes, effective_content_type, dynamic_headers_for_privacy)."""
    if preset == "telegram":
        chat_id = str(config_json.get("chat_id") or "").strip()
        token = (secrets_map.get(SECRET_TELEGRAM_BOT_TOKEN) or "").strip()
        if not chat_id or not _TELEGRAM_CHAT_ID_RE.fullmatch(chat_id):
            raise WebhookConfigError("Telegram chat ID is not configured.")
        if not token or not _TELEGRAM_TOKEN_RE.fullmatch(token):
            raise WebhookConfigError("Telegram bot token is not configured.")
        text = f"{title}\n\n{body}"
        if len(text) > 4096:
            text = text[:4093] + "..."
        payload = json.dumps(
            {
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        return (
            f"https://api.telegram.org/bot{token}/sendMessage",
            {"Content-Type": "application/json; charset=utf-8"},
            payload,
            "application/json",
            {},
        )

    if preset == "ntfy":
        server_url = str(config_json.get("server_url") or "https://ntfy.sh").strip()
        server_url = _validate_ntfy_server_url(server_url)
        topic = (secrets_map.get(SECRET_NTFY_TOPIC) or "").strip()
        token = (secrets_map.get(SECRET_NTFY_TOKEN) or "").strip()
        if not topic or not _NTFY_TOPIC_RE.fullmatch(topic) or ".." in topic:
            raise WebhookConfigError("ntfy topic is not configured.")
        priority = {"info": "3", "warning": "4", "action": "5"}.get(severity, "3")
        encoded_title = _encode_rfc2047_header(title)
        headers: dict[str, str] = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": encoded_title,
            "Priority": priority,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload_bytes = body.encode("utf-8")
        if len(payload_bytes) > 4096:
            payload_bytes = body[:4000].encode("utf-8")
        return (
            f"{server_url}/{topic}",
            headers,
            payload_bytes,
            "text/plain",
            {"Title_raw": title, "Title": encoded_title},
        )

    if preset == "discord":
        url = (secrets_map.get(SECRET_DISCORD_URL) or "").strip()
        if not url:
            raise WebhookConfigError("Discord webhook URL is not configured.")
        url = _validate_discord_url(url)
        text = f"**{title}**\n{body}"
        if len(text) > 2000:
            text = text[:1997] + "..."
        payload = json.dumps(
            {
                "content": text,
                "allowed_mentions": {"parse": []},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        return (
            url,
            {"Content-Type": "application/json; charset=utf-8"},
            payload,
            "application/json",
            {},
        )

    if preset == "slack":
        url = (secrets_map.get(SECRET_SLACK_URL) or "").strip()
        if not url:
            raise WebhookConfigError("Slack webhook URL is not configured.")
        url = _validate_slack_url(url)
        text = f"*{_escape_slack_mrkdwn(title)}*\n{_escape_slack_mrkdwn(body)}"
        if len(text) > 3000:
            text = text[:2997] + "..."
        payload = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
        return (
            url,
            {"Content-Type": "application/json; charset=utf-8"},
            payload,
            "application/json",
            {},
        )

    if preset == "custom":
        url = (secrets_map.get(SECRET_CUSTOM_URL) or "").strip()
        if not url:
            raise WebhookConfigError("Custom webhook URL is not configured.")
        parse_and_validate_egress_url(url)
        auth_name = _validate_custom_auth_header_name(config_json.get("custom_auth_header_name"))
        auth_val = (secrets_map.get(SECRET_CUSTOM_AUTH_HEADER) or "").strip()
        ct = content_type if content_type in ("application/json", "text/plain") else "application/json"
        payload = render_custom_template(
            body_template,
            ct,
            title=title,
            body=body,
            link=link,
        )
        headers = {
            "Content-Type": (
                "application/json; charset=utf-8" if ct == "application/json" else "text/plain; charset=utf-8"
            )
        }
        if auth_val:
            headers[auth_name] = auth_val
        return (url, headers, payload, ct, {})

    raise WebhookConfigError(f"Unsupported webhook preset '{preset}'.")


def _load_webhook_secrets(
    conn: sqlite3.Connection,
    config: Config,
    preset: str,
) -> dict[str, str | None]:
    keys_by_preset: dict[str, tuple[str, ...]] = {
        "telegram": (SECRET_TELEGRAM_BOT_TOKEN,),
        "ntfy": (SECRET_NTFY_TOPIC, SECRET_NTFY_TOKEN),
        "discord": (SECRET_DISCORD_URL,),
        "slack": (SECRET_SLACK_URL,),
        "custom": (SECRET_CUSTOM_URL, SECRET_CUSTOM_AUTH_HEADER),
    }
    keys = keys_by_preset.get(preset, ())
    out: dict[str, str | None] = {}
    for k in keys:
        try:
            out[k] = get_secret(conn, config, k)
        except (SecretKeyError, InvalidTag, ValueError) as exc:
            raise WebhookConfigError(
                "Webhook credentials could not be decrypted. Re-save webhook settings."
            ) from exc
    return out


# ---------------------------------------------------------------------------
# Alerts Status, Querying, State Transitions & Ingestion
# ---------------------------------------------------------------------------


def alerts_status(conn: sqlite3.Connection) -> tuple[int, str]:
    """Return `(active_alert_count, alerts_version)` using one consistent `state = 'active'` definition."""
    try:
        row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN state = 'active' THEN 1 ELSE 0 END) AS active_count,
                COUNT(*) AS total_count,
                MAX(updated_at) AS max_updated,
                MAX(id) AS max_id
            FROM alerts
            """
        ).fetchone()
        deliv = conn.execute(
            """
            SELECT COUNT(*) AS cnt, MAX(updated_at) AS max_updated, MAX(id) AS max_id
            FROM alert_deliveries
            """
        ).fetchone()
        wh = conn.execute(
            "SELECT enabled, paused_at, config_revision, last_test_at FROM alert_webhook_config WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return 0, ""

    active_count = int(row["active_count"] or 0) if row is not None else 0
    version = (
        f"a:{row['total_count']}:{row['max_id'] or 0}:{row['max_updated'] or ''}"
        f"|d:{deliv['cnt']}:{deliv['max_id'] or 0}:{deliv['max_updated'] or ''}"
        f"|w:{wh['enabled'] if wh else 0}:{wh['paused_at'] or '' if wh else ''}"
        f":{wh['config_revision'] if wh else 0}:{wh['last_test_at'] or '' if wh else ''}"
    )
    return active_count, version


def _get_webhook_row(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM alert_webhook_config WHERE id = 1").fetchone()
    if row is None:
        now = _now_utc_iso()
        with write_tx(conn):
            conn.execute(
                """
                INSERT OR IGNORE INTO alert_webhook_config (
                    id, enabled, preset, min_severity, config_json, content_type,
                    allow_local_address, config_revision, updated_at
                ) VALUES (1, 0, 'custom', 'warning', '{}', 'application/json', 0, 1, ?)
                """,
                (now,),
            )
        row = conn.execute("SELECT * FROM alert_webhook_config WHERE id = 1").fetchone()
    assert row is not None
    return row


def _enqueue_delivery_tx(
    conn: sqlite3.Connection,
    *,
    alert_id: int,
    severity: str,
    sample_mode: bool,
    webhook_row: sqlite3.Row,
    now_iso: str,
) -> bool:
    """Enqueue a webhook delivery row inside an already-open write transaction. Returns True if pending."""
    if sample_mode or not int(webhook_row["enabled"]):
        return False

    # Avoid violating uq_alert_deliveries_active if an active delivery already exists.
    existing = conn.execute(
        """
        SELECT id FROM alert_deliveries
        WHERE alert_id = ? AND channel = ? AND status IN ('pending', 'claimed')
        LIMIT 1
        """,
        (alert_id, DEFAULT_CHANNEL),
    ).fetchone()
    if existing is not None:
        return False

    rev = int(webhook_row["config_revision"])
    if webhook_row["paused_at"]:
        conn.execute(
            """
            INSERT INTO alert_deliveries (
                alert_id, channel, status, attempt_count, max_attempts,
                next_attempt_at, last_error, config_revision, created_at, updated_at
            ) VALUES (?, ?, 'skipped_paused', 0, ?, NULL, ?, ?, ?, ?)
            """,
            (
                alert_id,
                DEFAULT_CHANNEL,
                MAX_DELIVERY_ATTEMPTS,
                "Webhook delivery is paused after backup restore.",
                rev,
                now_iso,
                now_iso,
            ),
        )
        return False

    min_sev = str(webhook_row["min_severity"])
    if SEVERITY_RANK.get(severity, 0) < SEVERITY_RANK.get(min_sev, 1):
        conn.execute(
            """
            INSERT INTO alert_deliveries (
                alert_id, channel, status, attempt_count, max_attempts,
                next_attempt_at, last_error, config_revision, created_at, updated_at
            ) VALUES (?, ?, 'skipped_severity', 0, ?, NULL, NULL, ?, ?, ?)
            """,
            (alert_id, DEFAULT_CHANNEL, MAX_DELIVERY_ATTEMPTS, rev, now_iso, now_iso),
        )
        return False

    conn.execute(
        """
        INSERT INTO alert_deliveries (
            alert_id, channel, status, attempt_count, max_attempts,
            next_attempt_at, last_error, config_revision, created_at, updated_at
        ) VALUES (?, ?, 'pending', 0, ?, ?, NULL, ?, ?, ?)
        """,
        (alert_id, DEFAULT_CHANNEL, MAX_DELIVERY_ATTEMPTS, now_iso, rev, now_iso, now_iso),
    )
    return True


def ingest_alerts(
    conn: sqlite3.Connection,
    config: Config,
    items: Sequence[AlertInput],
    *,
    now: datetime | None = None,
    deliver_webhook: bool = True,
) -> IngestAlertsResult:
    """Persist alerts to Inbox and enqueue webhook deliveries atomically (ready for #213 plugins)."""
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    now_iso = now_dt.isoformat()
    sample_mode = bool(config.sample_mode) or read_active_mode(config) == "sample"
    suppress_delivery = sample_mode or not deliver_webhook

    created = 0
    updated = 0
    reopened = 0
    skipped_dismissed = 0
    enqueued = 0

    with write_tx(conn):
        webhook_row = _get_webhook_row(conn)
        for item in items:
            if not _SOURCE_RE.fullmatch(item.source):
                raise AlertValidationError(f"Invalid alert source '{item.source}'.")
            if item.severity not in SEVERITIES:
                raise AlertValidationError(f"Invalid alert severity '{item.severity}'.")
            dedup_key = item.dedup_key.strip()
            if not dedup_key or len(dedup_key) > 256:
                raise AlertValidationError("Alert dedup_key must be 1..256 characters.")
            title = redact_text(item.title.strip())[:240]
            body = redact_text(item.body.strip())[:2000]
            link = validate_alert_link(item.link)
            fig_unk = 1 if item.figure_unknown else 0

            existing = conn.execute(
                "SELECT * FROM alerts WHERE source = ? AND dedup_key = ?",
                (item.source, dedup_key),
            ).fetchone()

            if existing is None:
                cur = conn.execute(
                    """
                    INSERT INTO alerts (
                        source, dedup_key, rule_id, severity, title, body, link,
                        state, figure_unknown, first_seen_at, last_seen_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                    """,
                    (
                        item.source,
                        dedup_key,
                        item.rule_id,
                        item.severity,
                        title,
                        body,
                        link,
                        fig_unk,
                        now_iso,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )
                alert_id = int(cur.lastrowid)
                created += 1
                if _enqueue_delivery_tx(
                    conn,
                    alert_id=alert_id,
                    severity=item.severity,
                    sample_mode=suppress_delivery,
                    webhook_row=webhook_row,
                    now_iso=now_iso,
                ):
                    enqueued += 1
                continue

            alert_id = int(existing["id"])
            state = str(existing["state"])

            if state == "dismissed":
                conn.execute(
                    "UPDATE alerts SET last_seen_at = ? WHERE id = ?",
                    (now_iso, alert_id),
                )
                skipped_dismissed += 1
                continue

            if state == "snoozed":
                until_dt = _parse_iso_utc(existing["snoozed_until"])
                if until_dt is not None and until_dt > now_dt:
                    conn.execute(
                        """
                        UPDATE alerts
                        SET severity = ?, title = ?, body = ?, link = ?, figure_unknown = ?,
                            last_seen_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (item.severity, title, body, link, fig_unk, now_iso, now_iso, alert_id),
                    )
                    updated += 1
                    continue
                # Snooze expired and condition still holds -> wake to active & enqueue delivery.
                conn.execute(
                    """
                    UPDATE alerts
                    SET state = 'active', snoozed_until = NULL,
                        severity = ?, title = ?, body = ?, link = ?, figure_unknown = ?,
                        last_seen_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (item.severity, title, body, link, fig_unk, now_iso, now_iso, alert_id),
                )
                reopened += 1
                if _enqueue_delivery_tx(
                    conn,
                    alert_id=alert_id,
                    severity=item.severity,
                    sample_mode=suppress_delivery,
                    webhook_row=webhook_row,
                    now_iso=now_iso,
                ):
                    enqueued += 1
                continue

            if state == "resolved":
                conn.execute(
                    """
                    UPDATE alerts
                    SET state = 'active', resolved_at = NULL,
                        severity = ?, title = ?, body = ?, link = ?, figure_unknown = ?,
                        last_seen_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (item.severity, title, body, link, fig_unk, now_iso, now_iso, alert_id),
                )
                reopened += 1
                if _enqueue_delivery_tx(
                    conn,
                    alert_id=alert_id,
                    severity=item.severity,
                    sample_mode=suppress_delivery,
                    webhook_row=webhook_row,
                    now_iso=now_iso,
                ):
                    enqueued += 1
                continue

            # Existing active: update content in place, do NOT enqueue duplicate delivery.
            conn.execute(
                """
                UPDATE alerts
                SET severity = ?, title = ?, body = ?, link = ?, figure_unknown = ?,
                    last_seen_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (item.severity, title, body, link, fig_unk, now_iso, now_iso, alert_id),
            )
            updated += 1

    return IngestAlertsResult(
        created=created,
        updated=updated,
        reopened=reopened,
        skipped_dismissed=skipped_dismissed,
        enqueued_deliveries=enqueued,
    )


def resolve_missing_builtin_alerts(
    conn: sqlite3.Connection,
    *,
    evaluated_rule_ids: Iterable[str],
    active_dedup_keys_by_rule: Mapping[str, set[str]],
    now: datetime | None = None,
) -> int:
    """Resolve active or snooze-expired built-in alerts whose condition cleared.

    Only touches rules in `evaluated_rule_ids` so a rule that failed during evaluation keeps its
    existing alerts untouched. Dismissed alerts stay dismissed.
    """
    rule_ids = list(evaluated_rule_ids)
    if not rule_ids:
        return 0
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    now_iso = now_dt.isoformat()
    resolved = 0

    with write_tx(conn):
        placeholders = ",".join("?" for _ in rule_ids)
        rows = conn.execute(
            f"""
            SELECT id, rule_id, dedup_key, state, snoozed_until
            FROM alerts
            WHERE source = ?
              AND rule_id IN ({placeholders})
              AND state IN ('active', 'snoozed')
            """,
            (BUILTIN_SOURCE, *rule_ids),
        ).fetchall()
        for row in rows:
            rule_id = str(row["rule_id"])
            dedup_key = str(row["dedup_key"])
            if dedup_key in active_dedup_keys_by_rule.get(rule_id, set()):
                continue
            if str(row["state"]) == "snoozed":
                until_dt = _parse_iso_utc(row["snoozed_until"])
                if until_dt is not None and until_dt > now_dt:
                    # Keep snoozed until snooze expires? Or resolve immediately since cleared?
                    # Resolving when snooze expires (or immediately) prevents waking a fixed alert.
                    pass
            alert_id = int(row["id"])
            conn.execute(
                """
                UPDATE alerts
                SET state = 'resolved', snoozed_until = NULL, resolved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, now_iso, alert_id),
            )
            conn.execute(
                """
                UPDATE alert_deliveries
                SET status = 'cancelled', next_attempt_at = NULL, updated_at = ?
                WHERE alert_id = ? AND status = 'pending'
                """,
                (now_iso, alert_id),
            )
            resolved += 1
    return resolved


def dismiss_alert(conn: sqlite3.Connection, alert_id: int) -> dict[str, Any] | None:
    now_iso = _now_utc_iso()
    with write_tx(conn):
        row = conn.execute("SELECT id FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if row is None:
            return None
        conn.execute(
            """
            UPDATE alerts
            SET state = 'dismissed', snoozed_until = NULL, dismissed_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now_iso, now_iso, alert_id),
        )
        conn.execute(
            """
            UPDATE alert_deliveries
            SET status = 'cancelled', next_attempt_at = NULL, updated_at = ?
            WHERE alert_id = ? AND status = 'pending'
            """,
            (now_iso, alert_id),
        )
    return get_alert(conn, alert_id)


def snooze_alert(
    conn: sqlite3.Connection,
    alert_id: int,
    *,
    days: int | None = None,
    until: str | None = None,
) -> dict[str, Any] | None:
    now_dt = datetime.now(UTC)
    if until is not None and until.strip():
        raw = until.strip()
        if len(raw) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            until_dt = datetime.fromisoformat(raw + "T00:00:00+00:00") + timedelta(days=1)
        else:
            parsed = _parse_iso_utc(raw)
            if parsed is None:
                raise AlertValidationError("Invalid snooze 'until' timestamp.")
            until_dt = parsed
        if until_dt <= now_dt:
            raise AlertValidationError("Snooze time must be in the future.")
        if until_dt > now_dt + timedelta(days=366):
            raise AlertValidationError("Alerts can be snoozed for at most 365 days.")
    else:
        n_days = 7 if days is None else int(days)
        if not (1 <= n_days <= 365):
            raise AlertValidationError("Snooze days must be between 1 and 365.")
        until_dt = now_dt + timedelta(days=n_days)

    now_iso = now_dt.isoformat()
    until_iso = until_dt.isoformat()
    with write_tx(conn):
        row = conn.execute("SELECT id FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if row is None:
            return None
        conn.execute(
            """
            UPDATE alerts
            SET state = 'snoozed', snoozed_until = ?, dismissed_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (until_iso, now_iso, alert_id),
        )
        conn.execute(
            """
            UPDATE alert_deliveries
            SET status = 'cancelled', next_attempt_at = NULL, updated_at = ?
            WHERE alert_id = ? AND status = 'pending'
            """,
            (now_iso, alert_id),
        )
    return get_alert(conn, alert_id)


def reopen_alert(conn: sqlite3.Connection, alert_id: int) -> dict[str, Any] | None:
    now_iso = _now_utc_iso()
    with write_tx(conn):
        row = conn.execute("SELECT id, state FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if row is None:
            return None
        conn.execute(
            """
            UPDATE alerts
            SET state = 'active', snoozed_until = NULL, dismissed_at = NULL,
                resolved_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (now_iso, alert_id),
        )
    return get_alert(conn, alert_id)


def retry_alert_delivery(
    conn: sqlite3.Connection,
    config: Config,
    alert_id: int,
) -> dict[str, Any]:
    """Re-enqueue a failed webhook delivery for an active alert."""
    if config.sample_mode or read_active_mode(config) == "sample":
        raise AlertValidationError(
            "Webhook delivery is disabled in sample mode; sample mode makes no network requests."
        )
    now_iso = _now_utc_iso()
    with write_tx(conn):
        alert = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if alert is None:
            raise KeyError(alert_id)
        if str(alert["state"]) != "active":
            raise AlertValidationError("Only active alerts can retry webhook delivery.")
        wh = _get_webhook_row(conn)
        if not int(wh["enabled"]):
            raise AlertValidationError("Phone webhook is disabled.")
        if wh["paused_at"]:
            raise AlertValidationError("Phone webhook is paused after backup restore. Resume it first.")

        latest = conn.execute(
            """
            SELECT * FROM alert_deliveries
            WHERE alert_id = ? AND channel = ?
            ORDER BY id DESC LIMIT 1
            """,
            (alert_id, DEFAULT_CHANNEL),
        ).fetchone()
        if latest is not None:
            st = str(latest["status"])
            if st == "blocked_privacy":
                raise AlertValidationError(
                    "Deliveries blocked by the privacy guard cannot be retried."
                )
            if st in ("pending", "claimed"):
                raise AlertValidationError("A delivery attempt is already queued for this alert.")
            if st != "failed":
                raise AlertValidationError("Only failed deliveries can be retried.")
        else:
            raise AlertValidationError("This alert has no failed webhook delivery to retry.")

        conn.execute(
            """
            INSERT INTO alert_deliveries (
                alert_id, channel, status, attempt_count, max_attempts,
                next_attempt_at, last_error, config_revision, created_at, updated_at
            ) VALUES (?, ?, 'pending', 0, ?, ?, NULL, ?, ?, ?)
            """,
            (
                alert_id,
                DEFAULT_CHANNEL,
                MAX_DELIVERY_ATTEMPTS,
                now_iso,
                int(wh["config_revision"]),
                now_iso,
                now_iso,
            ),
        )
    out = get_alert(conn, alert_id)
    assert out is not None
    return out


def _serialize_alert_row(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    deliv = conn.execute(
        """
        SELECT id, channel, status, attempt_count, max_attempts, next_attempt_at,
               last_attempt_at, delivered_at, http_status, last_error, updated_at
        FROM alert_deliveries
        WHERE alert_id = ? AND channel = ?
        ORDER BY id DESC LIMIT 1
        """,
        (int(row["id"]), DEFAULT_CHANNEL),
    ).fetchone()
    delivery_dto: dict[str, Any] | None = None
    if deliv is not None:
        delivery_dto = {
            "id": int(deliv["id"]),
            "channel": str(deliv["channel"]),
            "status": str(deliv["status"]),
            "attempt_count": int(deliv["attempt_count"]),
            "max_attempts": int(deliv["max_attempts"]),
            "next_attempt_at": deliv["next_attempt_at"],
            "last_attempt_at": deliv["last_attempt_at"],
            "delivered_at": deliv["delivered_at"],
            "http_status": deliv["http_status"],
            "last_error": deliv["last_error"],
            "updated_at": str(deliv["updated_at"]),
        }
    return {
        "id": int(row["id"]),
        "source": str(row["source"]),
        "dedup_key": str(row["dedup_key"]),
        "rule_id": row["rule_id"],
        "severity": str(row["severity"]),
        "title": str(row["title"]),
        "body": str(row["body"]),
        "link": row["link"],
        "state": str(row["state"]),
        "figure_unknown": bool(row["figure_unknown"]),
        "snoozed_until": row["snoozed_until"],
        "dismissed_at": row["dismissed_at"],
        "resolved_at": row["resolved_at"],
        "first_seen_at": str(row["first_seen_at"]),
        "last_seen_at": str(row["last_seen_at"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "delivery": delivery_dto,
    }


def get_alert(conn: sqlite3.Connection, alert_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
    if row is None:
        return None
    return _serialize_alert_row(conn, row)


def list_alerts(conn: sqlite3.Connection, *, state: str = "active") -> dict[str, Any]:
    if state not in (*ALERT_STATES, "all"):
        raise AlertValidationError(f"Unsupported alert state filter '{state}'.")
    if state == "all":
        rows = conn.execute(
            "SELECT * FROM alerts ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'snoozed' THEN 1 WHEN 'dismissed' THEN 2 ELSE 3 END, updated_at DESC, id DESC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM alerts WHERE state = ? ORDER BY updated_at DESC, id DESC",
            (state,),
        ).fetchall()

    counts = {s: 0 for s in ALERT_STATES}
    for crow in conn.execute("SELECT state, COUNT(*) AS cnt FROM alerts GROUP BY state").fetchall():
        st = str(crow["state"])
        if st in counts:
            counts[st] = int(crow["cnt"])

    wh = _get_webhook_row(conn)
    last_eval_row = conn.execute(
        """
        SELECT finished_at FROM job_runs
        WHERE job_name = 'evaluate-alerts' AND status = 'ok'
        ORDER BY id DESC LIMIT 1
        """
    ).fetchone()
    active_count, version = alerts_status(conn)
    return {
        "alerts": [_serialize_alert_row(conn, r) for r in rows],
        "counts": counts,
        "active_alert_count": active_count,
        "alerts_version": version,
        "webhook_enabled": bool(wh["enabled"]),
        "webhook_paused": bool(wh["paused_at"]),
        "webhook_pause_reason": wh["pause_reason"],
        "webhook_preset": str(wh["preset"]),
        "last_evaluated_at": str(last_eval_row["finished_at"]) if last_eval_row and last_eval_row["finished_at"] else None,
    }


# ---------------------------------------------------------------------------
# Webhook Config Read / Update / Resume / Test
# ---------------------------------------------------------------------------


def get_webhook_config_dto(conn: sqlite3.Connection) -> dict[str, Any]:
    row = _get_webhook_row(conn)
    try:
        cfg_json = json.loads(str(row["config_json"] or "{}"))
        if not isinstance(cfg_json, dict):
            cfg_json = {}
    except ValueError:
        cfg_json = {}

    secret_rows = {
        str(r["name"])
        for r in conn.execute(
            "SELECT name FROM secrets WHERE name LIKE 'alert_webhook.%'"
        ).fetchall()
    }
    return {
        "enabled": bool(row["enabled"]),
        "paused": bool(row["paused_at"]),
        "paused_at": row["paused_at"],
        "pause_reason": row["pause_reason"],
        "preset": str(row["preset"]),
        "min_severity": str(row["min_severity"]),
        "chat_id": str(cfg_json.get("chat_id") or ""),
        "server_url": str(cfg_json.get("server_url") or "https://ntfy.sh"),
        "custom_auth_header_name": str(cfg_json.get("custom_auth_header_name") or "Authorization"),
        "body_template": row["body_template"],
        "content_type": str(row["content_type"]),
        "allow_local_address": bool(row["allow_local_address"]),
        "has_telegram_bot_token": SECRET_TELEGRAM_BOT_TOKEN in secret_rows,
        "has_ntfy_topic": SECRET_NTFY_TOPIC in secret_rows,
        "has_ntfy_token": SECRET_NTFY_TOKEN in secret_rows,
        "has_discord_url": SECRET_DISCORD_URL in secret_rows,
        "has_slack_url": SECRET_SLACK_URL in secret_rows,
        "has_custom_url": SECRET_CUSTOM_URL in secret_rows,
        "has_custom_auth_header": SECRET_CUSTOM_AUTH_HEADER in secret_rows,
        "last_test_at": row["last_test_at"],
        "last_test_status": row["last_test_status"],
        "last_test_error": row["last_test_error"],
        "updated_at": str(row["updated_at"]),
    }


def save_webhook_config(
    conn: sqlite3.Connection,
    config: Config,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and atomically save webhook config + encrypted secrets in one outer transaction."""
    if config.sample_mode or read_active_mode(config) == "sample":
        raise AlertValidationError(
            "Webhook settings cannot be changed in sample mode; sample mode makes no network requests."
        )

    preset = str(payload.get("preset") or "custom").strip()
    if preset not in WEBHOOK_PRESETS:
        raise AlertValidationError(f"Unsupported webhook preset '{preset}'.")
    min_severity = str(payload.get("min_severity") or "warning").strip()
    if min_severity not in SEVERITIES:
        raise AlertValidationError(f"Unsupported minimum severity '{min_severity}'.")
    enabled = bool(payload.get("enabled", False))
    content_type = str(payload.get("content_type") or "application/json").strip()
    if content_type not in ("application/json", "text/plain"):
        raise AlertValidationError("Content-Type must be 'application/json' or 'text/plain'.")
    reconfirm_credentials = bool(payload.get("reconfirm_credentials", False))
    resume = bool(payload.get("resume", False))

    now_iso = _now_utc_iso()

    with write_tx(conn):
        prev = _get_webhook_row(conn)
        prev_preset = str(prev["preset"])
        try:
            prev_cfg = json.loads(str(prev["config_json"] or "{}"))
            if not isinstance(prev_cfg, dict):
                prev_cfg = {}
        except ValueError:
            prev_cfg = {}

        existing_secrets = {
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM secrets WHERE name LIKE 'alert_webhook.%'"
            ).fetchall()
        }

        new_cfg: dict[str, Any] = {}
        secret_updates: dict[str, str] = {}
        secret_deletes: list[str] = []
        destination_changed = preset != prev_preset
        body_template: str | None = None

        if preset == "telegram":
            chat_id = str(payload.get("chat_id") or "").strip()
            if chat_id and not _TELEGRAM_CHAT_ID_RE.fullmatch(chat_id):
                raise AlertValidationError("Telegram chat ID must be a numeric ID or @channel username.")
            if enabled and not chat_id:
                raise AlertValidationError("Telegram chat ID is required when webhook is enabled.")
            new_cfg["chat_id"] = chat_id
            prev_chat_id = str(prev_cfg.get("chat_id") or "")
            chat_changed = chat_id != prev_chat_id
            if chat_changed:
                destination_changed = True
            replacing_tok = bool(payload.get("telegram_bot_token")) or bool(
                payload.get("clear_telegram_bot_token")
            )
            if (chat_changed or preset != prev_preset) and not reconfirm_credentials:
                if SECRET_TELEGRAM_BOT_TOKEN in existing_secrets and not replacing_tok:
                    raise AlertValidationError(
                        "Changing the Telegram chat ID or preset requires replacing, clearing, or reconfirming the saved bot token."
                    )
            if payload.get("clear_telegram_bot_token"):
                secret_deletes.append(SECRET_TELEGRAM_BOT_TOKEN)
            elif payload.get("telegram_bot_token"):
                tok = str(payload["telegram_bot_token"]).strip()
                if not _TELEGRAM_TOKEN_RE.fullmatch(tok):
                    raise AlertValidationError("Telegram bot token format is invalid.")
                secret_updates[SECRET_TELEGRAM_BOT_TOKEN] = tok
            will_have_tok = (
                SECRET_TELEGRAM_BOT_TOKEN in secret_updates
                or (
                    SECRET_TELEGRAM_BOT_TOKEN in existing_secrets
                    and SECRET_TELEGRAM_BOT_TOKEN not in secret_deletes
                )
            )
            if enabled and not will_have_tok:
                raise AlertValidationError("Telegram bot token is required when webhook is enabled.")

        elif preset == "ntfy":
            raw_server = str(payload.get("server_url") or "https://ntfy.sh").strip() or "https://ntfy.sh"
            server_url = _validate_ntfy_server_url(raw_server)
            new_cfg["server_url"] = server_url
            prev_server = str(prev_cfg.get("server_url") or "https://ntfy.sh").strip().rstrip("/")
            server_changed = server_url != prev_server
            if server_changed:
                destination_changed = True

            replacing_topic = bool(payload.get("ntfy_topic")) or bool(payload.get("clear_ntfy_topic"))
            replacing_token = bool(payload.get("ntfy_token")) or bool(payload.get("clear_ntfy_token"))
            if (server_changed or preset != prev_preset) and not reconfirm_credentials:
                if (SECRET_NTFY_TOKEN in existing_secrets and not replacing_token) or (
                    SECRET_NTFY_TOPIC in existing_secrets and not replacing_topic
                ):
                    raise AlertValidationError(
                        "Changing the ntfy server requires replacing, clearing, or reconfirming saved ntfy credentials."
                    )

            if payload.get("clear_ntfy_topic"):
                secret_deletes.append(SECRET_NTFY_TOPIC)
            elif payload.get("ntfy_topic"):
                topic = str(payload["ntfy_topic"]).strip()
                if not _NTFY_TOPIC_RE.fullmatch(topic) or ".." in topic:
                    raise AlertValidationError(
                        "ntfy topic must be a single path segment (letters, digits, '.', '_', '-')."
                    )
                secret_updates[SECRET_NTFY_TOPIC] = topic

            if payload.get("clear_ntfy_token"):
                secret_deletes.append(SECRET_NTFY_TOKEN)
            elif payload.get("ntfy_token"):
                tok = str(payload["ntfy_token"]).strip()
                if not tok.isascii() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in tok):
                    raise AlertValidationError("ntfy token must contain printable ASCII characters only.")
                secret_updates[SECRET_NTFY_TOKEN] = tok

            will_have_topic = (
                SECRET_NTFY_TOPIC in secret_updates
                or (SECRET_NTFY_TOPIC in existing_secrets and SECRET_NTFY_TOPIC not in secret_deletes)
            )
            if enabled and not will_have_topic:
                raise AlertValidationError("ntfy topic is required when webhook is enabled.")

        elif preset == "discord":
            replacing_url = bool(payload.get("discord_url")) or bool(payload.get("clear_discord_url"))
            if preset != prev_preset and not reconfirm_credentials:
                if SECRET_DISCORD_URL in existing_secrets and not replacing_url:
                    raise AlertValidationError(
                        "Switching to Discord requires replacing, clearing, or reconfirming the saved Discord webhook URL."
                    )
            if payload.get("clear_discord_url"):
                secret_deletes.append(SECRET_DISCORD_URL)
                destination_changed = True
            elif payload.get("discord_url"):
                url = _validate_discord_url(str(payload["discord_url"]))
                secret_updates[SECRET_DISCORD_URL] = url
                destination_changed = True
            will_have_url = (
                SECRET_DISCORD_URL in secret_updates
                or (SECRET_DISCORD_URL in existing_secrets and SECRET_DISCORD_URL not in secret_deletes)
            )
            if enabled and not will_have_url:
                raise AlertValidationError("Discord webhook URL is required when webhook is enabled.")

        elif preset == "slack":
            replacing_url = bool(payload.get("slack_url")) or bool(payload.get("clear_slack_url"))
            if preset != prev_preset and not reconfirm_credentials:
                if SECRET_SLACK_URL in existing_secrets and not replacing_url:
                    raise AlertValidationError(
                        "Switching to Slack requires replacing, clearing, or reconfirming the saved Slack webhook URL."
                    )
            if payload.get("clear_slack_url"):
                secret_deletes.append(SECRET_SLACK_URL)
                destination_changed = True
            elif payload.get("slack_url"):
                url = _validate_slack_url(str(payload["slack_url"]))
                secret_updates[SECRET_SLACK_URL] = url
                destination_changed = True
            will_have_url = (
                SECRET_SLACK_URL in secret_updates
                or (SECRET_SLACK_URL in existing_secrets and SECRET_SLACK_URL not in secret_deletes)
            )
            if enabled and not will_have_url:
                raise AlertValidationError("Slack webhook URL is required when webhook is enabled.")

        elif preset == "custom":
            auth_name = _validate_custom_auth_header_name(payload.get("custom_auth_header_name"))
            new_cfg["custom_auth_header_name"] = auth_name
            prev_auth_name = str(prev_cfg.get("custom_auth_header_name") or "Authorization")
            url_changed = bool(payload.get("custom_url")) or bool(payload.get("clear_custom_url"))
            auth_name_changed = auth_name != prev_auth_name
            if url_changed:
                destination_changed = True

            replacing_auth = bool(payload.get("custom_auth_header")) or bool(
                payload.get("clear_custom_auth_header")
            )
            if (url_changed or auth_name_changed or preset != prev_preset) and not reconfirm_credentials:
                if SECRET_CUSTOM_AUTH_HEADER in existing_secrets and not replacing_auth:
                    raise AlertValidationError(
                        "Changing the custom webhook URL or auth header name requires replacing, clearing, or reconfirming the saved auth header."
                    )

            if payload.get("clear_custom_url"):
                secret_deletes.append(SECRET_CUSTOM_URL)
            elif payload.get("custom_url"):
                url = str(payload["custom_url"]).strip()
                _validate_egress_url_for_config(url)
                secret_updates[SECRET_CUSTOM_URL] = url

            if payload.get("clear_custom_auth_header"):
                secret_deletes.append(SECRET_CUSTOM_AUTH_HEADER)
            elif payload.get("custom_auth_header"):
                val = str(payload["custom_auth_header"]).strip()
                if not val.isascii() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
                    raise AlertValidationError(
                        "Custom auth header value must contain printable ASCII characters only."
                    )
                secret_updates[SECRET_CUSTOM_AUTH_HEADER] = val

            body_template = validate_custom_template(payload.get("body_template"), content_type)

            will_have_url = (
                SECRET_CUSTOM_URL in secret_updates
                or (SECRET_CUSTOM_URL in existing_secrets and SECRET_CUSTOM_URL not in secret_deletes)
            )
            if enabled and not will_have_url:
                raise AlertValidationError("Custom webhook URL is required when webhook is enabled.")

        # Bind allow_local_address consent to the destination:
        # - Always 0 for cloud-only presets (telegram, discord, slack).
        # - When destination changes while previously enabled, reset to 0 unless explicitly reconfirmed.
        if preset in ("telegram", "discord", "slack"):
            allow_local = 0
        else:
            prev_local = bool(prev["allow_local_address"])
            requested_local = (
                bool(payload["allow_local_address"])
                if ("allow_local_address" in payload and payload["allow_local_address"] is not None)
                else prev_local
            )
            if destination_changed and prev_local and not reconfirm_credentials:
                if payload.get("allow_local_address") is True:
                    raise AlertValidationError(
                        "Changing destination with local-address access enabled requires "
                        "reconfirm_credentials=true or clearing allow_local_address."
                    )
                allow_local = 0
            elif destination_changed and not payload.get("allow_local_address"):
                allow_local = 0
            else:
                allow_local = 1 if requested_local else 0

        # Apply secret updates & deletes inside the same outer write_tx (nested savepoints).
        for k in secret_deletes:
            delete_secret(conn, k)
        for k, v in secret_updates.items():
            set_secret(conn, config, k, v)

        paused_at = None if resume else prev["paused_at"]
        pause_reason = None if resume else prev["pause_reason"]

        conn.execute(
            """
            UPDATE alert_webhook_config
            SET enabled = ?,
                paused_at = ?,
                pause_reason = ?,
                preset = ?,
                min_severity = ?,
                config_json = ?,
                body_template = ?,
                content_type = ?,
                allow_local_address = ?,
                config_revision = config_revision + 1,
                updated_at = ?
            WHERE id = 1
            """,
            (
                1 if enabled else 0,
                paused_at,
                pause_reason,
                preset,
                min_severity,
                json.dumps(new_cfg, sort_keys=True),
                body_template,
                content_type,
                allow_local,
                now_iso,
            ),
        )

        # Cancel pending deliveries if disabled, paused, or destination/severity changed.
        if (not enabled) or paused_at or destination_changed or min_severity != str(prev["min_severity"]):
            conn.execute(
                """
                UPDATE alert_deliveries
                SET status = 'cancelled', next_attempt_at = NULL, updated_at = ?
                WHERE status = 'pending'
                """,
                (now_iso,),
            )

    return get_webhook_config_dto(conn)


def resume_webhook(conn: sqlite3.Connection, config: Config) -> dict[str, Any]:
    if config.sample_mode or read_active_mode(config) == "sample":
        raise AlertValidationError(
            "Webhook delivery is disabled in sample mode; sample mode makes no network requests."
        )
    now_iso = _now_utc_iso()
    with write_tx(conn):
        conn.execute(
            """
            UPDATE alert_webhook_config
            SET paused_at = NULL,
                pause_reason = NULL,
                config_revision = config_revision + 1,
                updated_at = ?
            WHERE id = 1
            """,
            (now_iso,),
        )
    return get_webhook_config_dto(conn)


def _classify_http_failure(status_code: int) -> tuple[bool, str]:
    """Return (is_transient, fixed_safe_message) for a non-2xx HTTP status code."""
    if status_code == 429:
        return True, "Webhook endpoint rate-limited the request (HTTP 429)."
    if status_code == 408:
        return True, "Webhook endpoint timed out (HTTP 408)."
    if 500 <= status_code <= 599:
        return True, f"Webhook endpoint returned server error (HTTP {status_code})."
    if status_code in (401, 403):
        return False, f"Webhook authentication failed (HTTP {status_code})."
    if status_code == 404:
        return False, "Webhook endpoint was not found (HTTP 404)."
    return False, f"Webhook endpoint rejected the request (HTTP {status_code})."


def _parse_retry_after_seconds(headers: Mapping[str, str]) -> int | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    raw = raw.strip()
    if raw.isdigit():
        val = int(raw)
        return max(30, min(1800, val))
    return None


def send_test_webhook(conn: sqlite3.Connection, config: Config) -> dict[str, Any]:
    """Send a synthetic test alert through the exact same privacy guard and safe-egress path."""
    if config.sample_mode or read_active_mode(config) == "sample":
        raise AlertValidationError(
            "Webhook delivery is disabled in sample mode; sample mode makes no network requests."
        )

    # Read config, secrets, and privacy snapshot in a short read (no write lock during HTTP).
    wh = _get_webhook_row(conn)
    preset = str(wh["preset"])
    try:
        cfg_json = json.loads(str(wh["config_json"] or "{}"))
        if not isinstance(cfg_json, dict):
            cfg_json = {}
    except ValueError:
        cfg_json = {}
    allow_local = bool(wh["allow_local_address"])
    body_template = wh["body_template"]
    content_type = str(wh["content_type"])
    snapshot = load_privacy_snapshot(conn)

    title = "Chavanni test alert"
    body = "Your phone webhook is connected. Alerts from Inbox will be delivered here."
    link = "/inbox?tab=alerts"

    delivered = False
    status_code: int | None = None
    error_msg: str | None = None

    try:
        secrets_map = _load_webhook_secrets(conn, config, preset)
        url, headers, payload_bytes, eff_ct, dyn_headers = _build_preset_request(
            preset=preset,
            config_json=cfg_json,
            secrets_map=secrets_map,
            body_template=body_template,
            content_type=content_type,
            title=title,
            body=body,
            link=link,
            severity="info",
        )
        assert_outbound_privacy(
            snapshot=snapshot,
            fields={"title": title, "body": body, "link": link},
            rendered_body=payload_bytes,
            content_type=eff_ct,
            dynamic_headers=dyn_headers,
        )
        if config.sample_mode or read_active_mode(config) == "sample":
            raise AlertValidationError("Webhook delivery is disabled in sample mode.")
        resp = safe_request(
            "POST",
            url,
            headers=headers,
            content=payload_bytes,
            policy=SafeHttpPolicy(allow_local_address=allow_local),
        )
        status_code = resp.status_code
        if 200 <= resp.status_code < 300:
            delivered = True
        else:
            _transient, error_msg = _classify_http_failure(resp.status_code)
    except (WebhookConfigError, AlertValidationError) as exc:
        error_msg = getattr(exc, "safe_message", str(exc))
    except PrivacyGuardError as exc:
        log.warning("Outbound privacy guard blocked test webhook delivery.")
        error_msg = exc.safe_message
    except SafeEgressError as exc:
        error_msg = exc.safe_message

    tested_at = _now_utc_iso()
    with write_tx(conn):
        conn.execute(
            """
            UPDATE alert_webhook_config
            SET last_test_at = ?,
                last_test_status = ?,
                last_test_error = ?,
                updated_at = ?
            WHERE id = 1
            """,
            (tested_at, "ok" if delivered else "failed", error_msg, tested_at),
        )

    return {
        "delivered": delivered,
        "status_code": status_code,
        "error": error_msg,
        "tested_at": tested_at,
    }


# ---------------------------------------------------------------------------
# Per-Delivery Race-Free Worker (`deliver-alerts`)
# ---------------------------------------------------------------------------


def has_due_alert_deliveries(conn: sqlite3.Connection, now_iso: str | None = None) -> bool:
    """Fast indexed check used by SchedulerLoop.tick() before returning early."""
    ts = now_iso or _now_utc_iso()
    try:
        wh = conn.execute(
            "SELECT enabled, paused_at FROM alert_webhook_config WHERE id = 1"
        ).fetchone()
        if wh is None or not int(wh["enabled"]) or wh["paused_at"]:
            return False
        row = conn.execute(
            """
            SELECT 1 FROM alert_deliveries d
            JOIN alerts a ON a.id = d.alert_id
            WHERE d.status = 'pending'
              AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)
              AND a.state = 'active'
            LIMIT 1
            """,
            (ts,),
        ).fetchone()
        return row is not None
    except sqlite3.OperationalError:
        return False


def _reclaim_stale_claims(conn: sqlite3.Connection, now_dt: datetime) -> None:
    """Reclaim orphaned 'claimed' rows left behind by a hard process crash."""
    cutoff = (now_dt - timedelta(seconds=CLAIM_STALE_SECONDS)).isoformat()
    now_iso = now_dt.isoformat()
    conn.execute(
        """
        UPDATE alert_deliveries
        SET status = CASE WHEN attempt_count >= max_attempts THEN 'failed' ELSE 'pending' END,
            next_attempt_at = CASE WHEN attempt_count >= max_attempts THEN NULL ELSE ? END,
            claim_token = NULL,
            claimed_at = NULL,
            last_error = CASE
                WHEN attempt_count >= max_attempts THEN 'Delivery interrupted after maximum attempts.'
                ELSE last_error
            END,
            updated_at = ?
        WHERE status = 'claimed' AND claimed_at IS NOT NULL AND claimed_at <= ?
        """,
        (now_iso, now_iso, cutoff),
    )


def _claim_one_delivery(
    conn: sqlite3.Connection,
    config: Config,
) -> dict[str, Any] | None:
    """Claim one due delivery in a short write tx. Returns work item dict or None if queue empty."""
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()

    with write_tx(conn):
        _reclaim_stale_claims(conn, now_dt)
        wh = _get_webhook_row(conn)
        if not int(wh["enabled"]):
            conn.execute(
                """
                UPDATE alert_deliveries
                SET status = 'cancelled', next_attempt_at = NULL, updated_at = ?
                WHERE status = 'pending'
                """,
                (now_iso,),
            )
            return None
        if wh["paused_at"]:
            conn.execute(
                """
                UPDATE alert_deliveries
                SET status = 'skipped_paused', next_attempt_at = NULL,
                    last_error = 'Webhook delivery is paused after backup restore.', updated_at = ?
                WHERE status = 'pending'
                """,
                (now_iso,),
            )
            return None

        while True:
            row = conn.execute(
                """
                SELECT d.id AS delivery_id, d.alert_id, d.attempt_count, d.max_attempts,
                       a.state AS alert_state, a.severity, a.title, a.body, a.link
                FROM alert_deliveries d
                JOIN alerts a ON a.id = d.alert_id
                WHERE d.status = 'pending'
                  AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)
                ORDER BY d.next_attempt_at ASC, d.id ASC
                LIMIT 1
                """,
                (now_iso,),
            ).fetchone()
            if row is None:
                return None

            delivery_id = int(row["delivery_id"])
            if str(row["alert_state"]) != "active":
                conn.execute(
                    """
                    UPDATE alert_deliveries
                    SET status = 'cancelled', next_attempt_at = NULL, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (now_iso, delivery_id),
                )
                continue

            min_sev = str(wh["min_severity"])
            if SEVERITY_RANK.get(str(row["severity"]), 0) < SEVERITY_RANK.get(min_sev, 1):
                conn.execute(
                    """
                    UPDATE alert_deliveries
                    SET status = 'skipped_severity', next_attempt_at = NULL, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (now_iso, delivery_id),
                )
                continue

            claim_token = py_secrets.token_hex(16)
            rev = int(wh["config_revision"])
            next_attempt_num = int(row["attempt_count"]) + 1
            cur = conn.execute(
                """
                UPDATE alert_deliveries
                SET status = 'claimed',
                    claim_token = ?,
                    claimed_at = ?,
                    attempt_count = ?,
                    last_attempt_at = ?,
                    next_attempt_at = NULL,
                    config_revision = ?,
                    updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (claim_token, now_iso, next_attempt_num, now_iso, rev, now_iso, delivery_id),
            )
            if cur.rowcount == 0:
                continue

            preset = str(wh["preset"])
            try:
                cfg_json = json.loads(str(wh["config_json"] or "{}"))
                if not isinstance(cfg_json, dict):
                    cfg_json = {}
            except ValueError:
                cfg_json = {}

            snapshot = load_privacy_snapshot(conn)
            secrets_error: str | None = None
            secrets_map: dict[str, str | None] = {}
            try:
                secrets_map = _load_webhook_secrets(conn, config, preset)
            except WebhookConfigError as exc:
                secrets_error = exc.safe_message

            return {
                "delivery_id": delivery_id,
                "claim_token": claim_token,
                "config_revision": rev,
                "attempt_count": next_attempt_num,
                "max_attempts": int(row["max_attempts"]),
                "severity": str(row["severity"]),
                "title": str(row["title"]),
                "body": str(row["body"]),
                "link": str(row["link"] or ""),
                "preset": preset,
                "config_json": cfg_json,
                "body_template": wh["body_template"],
                "content_type": str(wh["content_type"]),
                "allow_local_address": bool(wh["allow_local_address"]),
                "snapshot": snapshot,
                "secrets_map": secrets_map,
                "secrets_error": secrets_error,
            }


def _finalize_claimed_delivery(
    conn: sqlite3.Connection,
    *,
    delivery_id: int,
    claim_token: str,
    config_revision: int,
    status: str,
    http_status: int | None = None,
    last_error: str | None = None,
    next_attempt_at: str | None = None,
) -> bool:
    now_iso = _now_utc_iso()
    final_status = status
    final_error = last_error
    final_next = next_attempt_at

    with write_tx(conn):
        if final_status == "pending":
            live_wh = _get_webhook_row(conn)
            live_alert = conn.execute(
                """
                SELECT a.state FROM alerts a
                JOIN alert_deliveries d ON d.alert_id = a.id
                WHERE d.id = ?
                """,
                (delivery_id,),
            ).fetchone()
            alert_state = str(live_alert["state"]) if live_alert is not None else "resolved"
            if live_wh["paused_at"]:
                final_status = "skipped_paused"
                final_next = None
                final_error = "Webhook delivery is paused after backup restore."
            elif (
                int(live_wh["config_revision"]) != config_revision
                or not int(live_wh["enabled"])
                or alert_state != "active"
            ):
                final_status = "cancelled"
                final_next = None
                final_error = "Cancelled: alert or webhook settings changed during delivery."

        delivered_at = now_iso if final_status == "delivered" else None
        cur = conn.execute(
            """
            UPDATE alert_deliveries
            SET status = ?,
                http_status = ?,
                last_error = ?,
                next_attempt_at = ?,
                delivered_at = COALESCE(?, delivered_at),
                claim_token = NULL,
                claimed_at = NULL,
                updated_at = ?
            WHERE id = ?
              AND status = 'claimed'
              AND claim_token = ?
              AND config_revision = ?
            """,
            (
                final_status,
                http_status,
                final_error,
                final_next,
                delivered_at,
                now_iso,
                delivery_id,
                claim_token,
                config_revision,
            ),
        )
        return cur.rowcount > 0


def deliver_due_alerts(
    config: Config,
    *,
    max_batch: int = 20,
    already_locked: bool = False,
) -> dict[str, int]:
    """Process due alert deliveries one by one with zero SQLite locks held during network I/O."""
    summary = {"attempted": 0, "delivered": 0, "failed": 0, "retried": 0, "blocked_privacy": 0}
    if config.sample_mode or read_active_mode(config) == "sample":
        return summary

    lock_fh = None
    if not already_locked:
        ensure_private_dir(config.locks_dir)
        lock_fh = open_private_lock_file(config.locks_dir / "deliver-alerts.lock", "w")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            return summary

    try:
        for _ in range(max_batch):
            if config.sample_mode or read_active_mode(config) == "sample":
                break

            conn = connect_rw(config.db_path)
            try:
                item = _claim_one_delivery(conn, config)
            finally:
                conn.close()

            if item is None:
                break

            summary["attempted"] += 1
            delivery_id = int(item["delivery_id"])
            claim_token = str(item["claim_token"])
            rev = int(item["config_revision"])
            attempt = int(item["attempt_count"])
            max_attempts = int(item["max_attempts"])

            # Sample-mode double-check immediately before any network call.
            if config.sample_mode or read_active_mode(config) == "sample":
                conn = connect_rw(config.db_path)
                try:
                    _finalize_claimed_delivery(
                        conn,
                        delivery_id=delivery_id,
                        claim_token=claim_token,
                        config_revision=rev,
                        status="cancelled",
                        last_error="Cancelled: entered sample mode.",
                    )
                finally:
                    conn.close()
                break

            outcome_status = "failed"
            outcome_http: int | None = None
            outcome_error: str | None = None
            outcome_next: str | None = None

            if item["secrets_error"]:
                outcome_status = "failed"
                outcome_error = str(item["secrets_error"])
            else:
                try:
                    url, headers, payload_bytes, eff_ct, dyn_headers = _build_preset_request(
                        preset=str(item["preset"]),
                        config_json=item["config_json"],
                        secrets_map=item["secrets_map"],
                        body_template=item["body_template"],
                        content_type=str(item["content_type"]),
                        title=str(item["title"]),
                        body=str(item["body"]),
                        link=str(item["link"]),
                        severity=str(item["severity"]),
                    )
                    assert_outbound_privacy(
                        snapshot=item["snapshot"],
                        fields={
                            "title": str(item["title"]),
                            "body": str(item["body"]),
                            "link": str(item["link"]),
                        },
                        rendered_body=payload_bytes,
                        content_type=eff_ct,
                        dynamic_headers=dyn_headers,
                    )
                    resp = safe_request(
                        "POST",
                        url,
                        headers=headers,
                        content=payload_bytes,
                        policy=SafeHttpPolicy(allow_local_address=bool(item["allow_local_address"])),
                    )
                    outcome_http = resp.status_code
                    if 200 <= resp.status_code < 300:
                        outcome_status = "delivered"
                    else:
                        is_transient, safe_err = _classify_http_failure(resp.status_code)
                        outcome_error = safe_err
                        if is_transient and attempt < max_attempts:
                            delay = _parse_retry_after_seconds(resp.headers) or BACKOFF_SECONDS[
                                min(attempt - 1, len(BACKOFF_SECONDS) - 1)
                            ]
                            outcome_status = "pending"
                            outcome_next = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                        else:
                            outcome_status = "failed"
                except PrivacyGuardError as exc:
                    log.warning("Outbound privacy guard blocked alert delivery #%d.", delivery_id)
                    outcome_status = "blocked_privacy"
                    outcome_error = exc.safe_message
                except (WebhookConfigError, AlertValidationError) as exc:
                    outcome_status = "failed"
                    outcome_error = getattr(exc, "safe_message", str(exc))
                except SafeEgressError as exc:
                    outcome_error = exc.safe_message
                    if exc.transient and attempt < max_attempts:
                        delay = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
                        outcome_status = "pending"
                        outcome_next = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()
                    else:
                        outcome_status = "failed"

            conn = connect_rw(config.db_path)
            try:
                _finalize_claimed_delivery(
                    conn,
                    delivery_id=delivery_id,
                    claim_token=claim_token,
                    config_revision=rev,
                    status=outcome_status,
                    http_status=outcome_http,
                    last_error=outcome_error,
                    next_attempt_at=outcome_next,
                )
            finally:
                conn.close()

            if outcome_status == "delivered":
                summary["delivered"] += 1
            elif outcome_status == "pending":
                summary["retried"] += 1
            elif outcome_status == "blocked_privacy":
                summary["blocked_privacy"] += 1
            else:
                summary["failed"] += 1
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fh.close()

    return summary
