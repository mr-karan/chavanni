"""Persistent application settings and MCP Bearer token management."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from chavanni.core.config import DEFAULT_STALENESS_DAYS
from chavanni.core.db.connect import write_tx
from chavanni.core.feeds.lookups import PER_HOLDING_LOOKUPS_KEY
from chavanni.core.ingest.accounts import normalize_account_name
from chavanni.core.ledger.mutations import IGNORED_INSTRUMENTS_KEY
from chavanni.core.scheduler import SCHEDULED_JOBS, scheduler_setting_keys, validate_cron

if TYPE_CHECKING:
    from chavanni.core.config import Config

DISABLED_BROKER_RECIPES_KEY = "disabled_broker_recipes"
_RECIPE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

DEFAULT_SETTINGS: dict[str, str] = {
    "mcp_http_enabled": "true",
    "staleness_cas_days": "35",
    "staleness_broker_days": "35",
    "staleness_nav_days": "3",
    "staleness_bhavcopy_days": "4",
    "staleness_corporate_actions_days": "4",
    "staleness_chavanni_csv_days": "90",
    "staleness_mf_portfolios_days": "40",
    "builtin_ca_proposer_enabled": "true",
    "plugins_enabled": "true",
    IGNORED_INSTRUMENTS_KEY: "[]",
    DISABLED_BROKER_RECIPES_KEY: "[]",
    # When "false", feeds never send a request that names a held fund or ticker (mfapi.in per
    # scheme, Yahoo per ticker); only bulk files that are the same for everyone are downloaded.
    PER_HOLDING_LOOKUPS_KEY: "true",
    # Off by default: the Protean CRA terms do not clearly permit a networked server to fetch it.
    "nps_nav_feed_enabled": "false",
    "backup_second_dir": "",
}
for _spec in SCHEDULED_JOBS:
    _en_k, _cron_k = scheduler_setting_keys(_spec)
    DEFAULT_SETTINGS[_en_k] = _spec.default_enabled
    DEFAULT_SETTINGS[_cron_k] = _spec.default_cron

ALLOWED_SETTING_KEYS = frozenset(DEFAULT_SETTINGS.keys())

# Live Settings keys that override one or more config.toml staleness_days keys. A saved
# Settings value wins over config.toml; when none is saved, config.toml wins over defaults.
STALENESS_SETTING_CONFIG_KEYS: dict[str, tuple[str, ...]] = {
    "staleness_cas_days": ("cas_cams", "cas_kfintech", "cas_mfcentral"),
    "staleness_broker_days": ("zerodha_tradebook", "cdsl_dpc9"),
    "staleness_nav_days": ("amfi_nav",),
    "staleness_bhavcopy_days": ("nse_bhavcopy",),
    "staleness_corporate_actions_days": ("corporate_actions",),
    "staleness_chavanni_csv_days": ("chavanni_csv",),
    "staleness_mf_portfolios_days": ("mf_portfolios",),
}


def _hash_mcp_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def get_app_settings(conn: sqlite3.Connection) -> dict[str, str]:
    """Return all application settings merged with defaults.

    Rows that are not settings (internal feed state such as known market holidays) are left out.
    """
    out = dict(DEFAULT_SETTINGS)
    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    for r in rows:
        key = str(r["key"])
        if key in ALLOWED_SETTING_KEYS:
            out[key] = str(r["value"])
    return out


def effective_staleness_days(conn: sqlite3.Connection, cfg: Config) -> dict[str, int]:
    """Effective per-source staleness limits: saved Settings > config.toml > defaults."""
    limits = dict(DEFAULT_STALENESS_DAYS)
    limits.update({str(k): max(1, int(v)) for k, v in cfg.staleness_days.items()})
    keys = tuple(STALENESS_SETTING_CONFIG_KEYS)
    placeholders = ",".join("?" for _ in keys)
    stored: dict[str, int] = {}
    for row in conn.execute(
        f"SELECT key, value, updated_at FROM app_settings WHERE key IN ({placeholders})", keys
    ):
        key, value, updated_at = str(row[0]), int(row[1]), str(row[2])
        # 001_initial.sql seeds the original four settings with default values. Those rows mean
        # "never changed in Settings", so config.toml still wins until the user saves a value.
        if (
            updated_at == "2026-01-01T00:00:00+00:00"
            and str(value) == DEFAULT_SETTINGS.get(key)
        ):
            continue
        stored[key] = max(1, value)
    for setting_key, config_keys in STALENESS_SETTING_CONFIG_KEYS.items():
        if setting_key in stored:
            days = stored[setting_key]
            for config_key in config_keys:
                limits[config_key] = days
    return limits


def get_effective_app_settings(conn: sqlite3.Connection, cfg: Config) -> dict[str, str]:
    """App settings for display, with staleness values showing effective config fallbacks."""
    prefs = get_app_settings(conn)
    limits = effective_staleness_days(conn, cfg)
    for setting_key, config_keys in STALENESS_SETTING_CONFIG_KEYS.items():
        prefs[setting_key] = str(limits[config_keys[0]])
    return prefs


def source_staleness_limit(source_kind: str, limits: Mapping[str, int]) -> int:
    """One source's effective limit, with grouped CAS/broker fallbacks for other variants."""
    if source_kind.startswith("cas_"):
        return int(limits.get(source_kind, limits.get("cas_cams", limits.get("cas", 35))))
    if source_kind in ("zerodha_tradebook", "cdsl_dpc9"):
        return int(
            limits.get(source_kind, limits.get("zerodha_tradebook", limits.get("broker", 35)))
        )
    return int(limits.get(source_kind, 35))


def normalize_setting_value(key: str, value: object) -> str:
    """Check and normalize one setting value; shared by saving and ledger export import."""
    if key not in ALLOWED_SETTING_KEYS:
        raise ValueError(f"Unsupported setting key '{key}'.")
    clean = str(value).strip()
    if key == "mcp_http_enabled" or key.endswith("_enabled"):
        low = clean.lower()
        if low in ("1", "true", "yes", "on"):
            return "true"
        if low in ("0", "false", "no", "off"):
            return "false"
        raise ValueError(f"Setting '{key}' must be boolean ('true' or 'false').")
    if key.endswith("_cron"):
        return validate_cron(clean)
    if key == IGNORED_INSTRUMENTS_KEY:
        try:
            parsed_ign = json.loads(clean or "[]")
        except json.JSONDecodeError as exc:
            raise ValueError("Setting 'ignored_instruments' must be a JSON array.") from exc
        if not isinstance(parsed_ign, list):
            raise ValueError("Setting 'ignored_instruments' must be a JSON array.")
        return json.dumps(parsed_ign)
    if key == DISABLED_BROKER_RECIPES_KEY:
        try:
            parsed_disabled = json.loads(clean or "[]")
        except json.JSONDecodeError as exc:
            raise ValueError("Setting 'disabled_broker_recipes' must be a JSON array.") from exc
        if not isinstance(parsed_disabled, list):
            raise ValueError("Setting 'disabled_broker_recipes' must be a JSON array.")
        slugs: set[str] = set()
        for item in parsed_disabled:
            if not isinstance(item, str) or not _RECIPE_SLUG_RE.fullmatch(item):
                raise ValueError(
                    "Setting 'disabled_broker_recipes' must contain valid recipe id strings."
                )
            slugs.add(item)
        return json.dumps(sorted(slugs))
    if key == "backup_second_dir":
        if not clean:
            return ""
        if "\x00" in clean or "\n" in clean or "\r" in clean:
            raise ValueError("The second backup folder must be a single folder path.")
        path = Path(clean).expanduser()
        if not path.is_absolute():
            raise ValueError("The second backup folder must be an absolute path.")
        return str(path)
    days = int(clean)
    if days < 1 or days > 3650:
        raise ValueError(f"Setting '{key}' must be between 1 and 3650 days.")
    return str(days)


def set_app_settings(
    conn: sqlite3.Connection,
    updates: Mapping[str, str],
    *,
    config: Config | None = None,
) -> dict[str, str]:
    """Validate and upsert application settings (second-folder marking is a Settings confirmation)."""
    now = datetime.now(UTC).isoformat()
    normalized = {k: normalize_setting_value(k, v) for k, v in updates.items()}
    with write_tx(conn):
        for k, clean in normalized.items():
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (k, clean, now),
            )
    return get_app_settings(conn)


MCP_PERMISSIONS = frozenset({"read", "submit", "propose"})
MCP_PERMISSION_ORDER: tuple[str, ...] = ("read", "submit", "propose")
MCP_PERMISSION_PRESETS: dict[str, tuple[str, ...]] = {
    "read_only": ("read",),
    "submit_only": ("submit",),
    "ai_agent": ("read", "submit", "propose"),
}


def normalize_mcp_permissions(
    permissions: Sequence[str] | None = None,
    *,
    preset: str | None = None,
) -> tuple[str, ...]:
    """Validate and canonically order MCP token permissions."""
    if preset is not None and permissions is not None:
        raise ValueError("Specify either preset or permissions, not both.")
    if preset is not None:
        key = str(preset).strip().lower().replace("-", "_")
        if key not in MCP_PERMISSION_PRESETS:
            raise ValueError(
                f"Unknown permission preset '{preset}'. "
                f"Use one of: {', '.join(sorted(MCP_PERMISSION_PRESETS))}."
            )
        return MCP_PERMISSION_PRESETS[key]
    if permissions is None:
        return MCP_PERMISSION_PRESETS["read_only"]
    cleaned: set[str] = set()
    for p in permissions:
        name = str(p).strip().lower()
        if name not in MCP_PERMISSIONS:
            raise ValueError(
                f"Unknown MCP permission '{p}'. Use one of: {', '.join(MCP_PERMISSION_ORDER)}."
            )
        cleaned.add(name)
    if not cleaned:
        raise ValueError("An MCP token must have at least one permission.")
    return tuple(p for p in MCP_PERMISSION_ORDER if p in cleaned)


def parse_mcp_permissions(raw: str | None) -> tuple[str, ...]:
    """Parse stored JSON permissions array; fails closed to empty tuple if damaged."""
    if raw is None:
        return ("read",)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    valid = {str(x).strip().lower() for x in parsed if str(x).strip().lower() in MCP_PERMISSIONS}
    return tuple(p for p in MCP_PERMISSION_ORDER if p in valid)


class McpTokenCheck(NamedTuple):
    """A Bearer token that passed lookup (known, not revoked, not expired)."""

    token_id: int
    needs_touch: bool
    # Opaque `pans.pan_id` values the token may read; None means every PAN.
    allowed_pan_ids: tuple[str, ...] | None
    label: str = "Remote AI Agent"
    permissions: tuple[str, ...] = ("read",)
    paused: bool = False
    auto_apply_cas: bool = False


def parse_allowed_pan_ids(raw: str | None) -> list[str] | None:
    """The stored JSON list of PAN ids. A damaged value fails closed: it allows no PAN at all."""
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed]


# The longest an MCP token may be made to live, from the API and the CLI alike.
MCP_TOKEN_MAX_DAYS = 3650
MCP_TOKEN_DEFAULT_DAYS = 365
TOKEN_EXPIRY_WARN_DAYS = 30
TOKEN_IN_USE_WINDOW_DAYS = 90

# Predefined error codes accepted in connected app run summaries (no raw stack traces or headers).
APP_RUN_ERROR_CODES: frozenset[str] = frozenset(
    {
        "imap_connect_failed",
        "imap_auth_failed",
        "imap_tls_error",
        "imap_folder_error",
        "imap_fetch_failed",
        "dkim_dns_error",
        "dkim_verify_failed",
        "attachment_too_large",
        "message_too_large",
        "submit_auth_failed",
        "submit_rate_limited",
        "submit_http_error",
        "submit_network_error",
        "config_error",
        "unknown_error",
    }
)


def parse_utc_timestamp(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime, or None if invalid."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def latest_token_activity(last_used_at: str | None, last_run_at: str | None) -> datetime | None:
    """Return the latest valid UTC timestamp across last_used_at and connected_app_runs.last_run_at."""
    candidates = [dt for dt in (parse_utc_timestamp(last_used_at), parse_utc_timestamp(last_run_at)) if dt is not None]
    return max(candidates) if candidates else None


def token_is_expiring_soon(
    expires_at: str | None,
    *,
    revoked_at: str | None = None,
    paused_at: str | None = None,
    now: datetime | None = None,
    warn_days: int = TOKEN_EXPIRY_WARN_DAYS,
) -> bool:
    """True when an active, unpaused token expires within `warn_days` (and has not yet expired)."""
    if revoked_at is not None or paused_at is not None or expires_at is None:
        return False
    exp_dt = parse_utc_timestamp(expires_at)
    if exp_dt is None:
        return False
    now_dt = now or datetime.now(UTC)
    return now_dt < exp_dt <= now_dt + timedelta(days=warn_days)


def create_mcp_token(
    conn: sqlite3.Connection,
    label: str,
    *,
    expires_at: datetime | None = None,
    allowed_pan_ids: Sequence[str] | None = None,
    permissions: Sequence[str] | None = None,
    preset: str | None = None,
    auto_apply_cas: bool = False,
) -> tuple[int, str, str]:
    """Generate a Bearer token (`chv_...`), store only its SHA-256 hash, and return (id, prefix, raw_token).

    `expires_at` (timezone-aware) makes the token stop working then. `allowed_pan_ids` limits it to
    those PANs (opaque `pan_id` values, which must exist); None means every PAN.
    `permissions` / `preset` control which MCP/REST endpoints the token may call (default: `("read",)`).
    `auto_apply_cas` may only be True when `"submit"` is in the token's permissions.
    """
    clean_label = normalize_account_name(label, field="Token label") or "Remote AI Agent"
    norm_perms = normalize_mcp_permissions(permissions, preset=preset)
    if auto_apply_cas and "submit" not in norm_perms:
        raise ValueError("Auto-apply CAS can only be enabled on tokens with the 'submit' permission.")
    allowed_json: str | None = None
    if allowed_pan_ids is not None:
        wanted = list(dict.fromkeys(str(p) for p in allowed_pan_ids))
        if not wanted:
            raise ValueError("A PAN limit must name at least one PAN; leave it out to allow all PANs.")
        known = {str(r["pan_id"]) for r in conn.execute("SELECT pan_id FROM pans")}
        unknown = [p for p in wanted if p not in known]
        if unknown:
            raise ValueError("Unknown PAN id in the token's PAN limit.")
        allowed_json = json.dumps(wanted)
    if expires_at is not None and expires_at.tzinfo is None:
        raise ValueError("expires_at must be timezone-aware.")
    raw = "chv_" + secrets.token_urlsafe(32)
    prefix = raw[:12]
    digest = _hash_mcp_token(raw)
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        cur = conn.execute(
            """
            INSERT INTO mcp_tokens (
                label, token_prefix, token_hash, created_at, expires_at,
                allowed_pan_ids, permissions, auto_apply_cas
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_label,
                prefix,
                digest,
                now,
                expires_at.astimezone(UTC).isoformat() if expires_at is not None else None,
                allowed_json,
                json.dumps(list(norm_perms)),
                1 if auto_apply_cas else 0,
            ),
        )
        tid = int(cur.lastrowid)
    return tid, prefix, raw


def check_mcp_token_ro(conn: sqlite3.Connection, raw_token: str) -> McpTokenCheck | None:
    """Verify a Bearer token read-only and report whether last_used_at should be refreshed.

    Returns None for an unknown, revoked or expired token. A paused token returns an
    `McpTokenCheck` with `paused=True` so callers can answer 403 clearly.
    """
    cleaned = raw_token.strip()
    if not cleaned:
        return None
    digest = _hash_mcp_token(cleaned)
    rows = conn.execute(
        """
        SELECT id, label, token_hash, revoked_at, last_used_at, expires_at, allowed_pan_ids,
               permissions, paused_at, auto_apply_cas
        FROM mcp_tokens WHERE token_prefix = ?
        """,
        (cleaned[:12],),
    ).fetchall()
    row = None
    for candidate in rows:
        if hmac.compare_digest(digest, str(candidate["token_hash"])):
            row = candidate
    if row is None or row["revoked_at"] is not None:
        return None
    if row["expires_at"] is not None and str(row["expires_at"]) <= datetime.now(UTC).isoformat():
        return None
    needs_touch = True
    if row["last_used_at"]:
        try:
            last_dt = datetime.fromisoformat(str(row["last_used_at"]))
            if (datetime.now(UTC) - last_dt) < timedelta(seconds=60):
                needs_touch = False
        except ValueError:
            needs_touch = True
    allowed = parse_allowed_pan_ids(row["allowed_pan_ids"])
    perms = parse_mcp_permissions(row["permissions"])
    return McpTokenCheck(
        token_id=int(row["id"]),
        needs_touch=needs_touch,
        allowed_pan_ids=tuple(allowed) if allowed is not None else None,
        label=str(row["label"]),
        permissions=perms,
        paused=row["paused_at"] is not None,
        auto_apply_cas=bool(row["auto_apply_cas"]) and "submit" in perms,
    )


def recheck_mcp_token_write_permission(
    conn: sqlite3.Connection, token_id: int, required_permission: str | None
) -> McpTokenCheck | None:
    """Recheck a token right before a write: must be active, unpaused, unexpired, and permitted.

    When `required_permission` is None, any active, unpaused, unexpired token is accepted (used for
    connected app run summaries).
    """
    row = conn.execute(
        """
        SELECT id, label, revoked_at, expires_at, allowed_pan_ids, permissions, paused_at, auto_apply_cas
        FROM mcp_tokens WHERE id = ?
        """,
        (token_id,),
    ).fetchone()
    if row is None or row["revoked_at"] is not None or row["paused_at"] is not None:
        return None
    if row["expires_at"] is not None and str(row["expires_at"]) <= datetime.now(UTC).isoformat():
        return None
    perms = parse_mcp_permissions(row["permissions"])
    if required_permission is not None and required_permission not in perms:
        return None
    allowed = parse_allowed_pan_ids(row["allowed_pan_ids"])
    return McpTokenCheck(
        token_id=int(row["id"]),
        needs_touch=False,
        allowed_pan_ids=tuple(allowed) if allowed is not None else None,
        label=str(row["label"]),
        permissions=perms,
        paused=False,
        auto_apply_cas=bool(row["auto_apply_cas"]) and "submit" in perms,
    )


def touch_mcp_token(conn: sqlite3.Connection, token_id: int) -> None:
    """Record token last_used_at timestamp."""
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        conn.execute("UPDATE mcp_tokens SET last_used_at = ? WHERE id = ?", (now, token_id))


def verify_mcp_token(conn: sqlite3.Connection, raw_token: str) -> int | None:
    """Verify a Bearer token against active, unpaused mcp_tokens rows and update last_used_at."""
    res = check_mcp_token_ro(conn, raw_token)
    if res is None or res.paused:
        return None
    if res.needs_touch:
        touch_mcp_token(conn, res.token_id)
    return res.token_id


def list_mcp_tokens(conn: sqlite3.Connection) -> list[dict]:
    """List stored MCP tokens (metadata only; never hashes or secrets).

    `expires_at` None means "no expiry" and `allowed_pan_ids` None means "all PANs".
    """
    rows = conn.execute(
        """
        SELECT t.id, t.label, t.token_prefix, t.created_at, t.last_used_at, t.revoked_at,
               t.expires_at, t.allowed_pan_ids, t.permissions, t.paused_at, t.auto_apply_cas,
               r.app_name AS run_app_name, r.app_version AS run_app_version,
               r.last_run_at AS run_last_run_at, r.last_success_at AS run_last_success_at,
               r.coverage AS run_coverage, r.stats_json AS run_stats_json,
               r.errors_json AS run_errors_json
        FROM mcp_tokens t
        LEFT JOIN connected_app_runs r ON r.token_id = t.id
        ORDER BY t.id DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        perms = list(parse_mcp_permissions(r["permissions"]))
        last_run = None
        if r["run_last_run_at"] is not None:
            try:
                stats_obj = json.loads(r["run_stats_json"] or "{}")
                if not isinstance(stats_obj, dict):
                    stats_obj = {}
            except json.JSONDecodeError:
                stats_obj = {}
            try:
                errors_obj = json.loads(r["run_errors_json"] or "[]")
                if not isinstance(errors_obj, list):
                    errors_obj = []
            except json.JSONDecodeError:
                errors_obj = []
            last_run = {
                "app_name": str(r["run_app_name"] or ""),
                "app_version": str(r["run_app_version"] or ""),
                "last_run_at": str(r["run_last_run_at"]),
                "last_success_at": r["run_last_success_at"],
                "coverage": str(r["run_coverage"] or ""),
                "stats": stats_obj,
                "errors": [str(e) for e in errors_obj],
            }
        out.append(
            {
                "id": int(r["id"]),
                "label": str(r["label"]),
                "token_prefix": str(r["token_prefix"]),
                "created_at": str(r["created_at"]),
                "last_used_at": r["last_used_at"],
                "revoked_at": r["revoked_at"],
                "expires_at": r["expires_at"],
                "allowed_pan_ids": parse_allowed_pan_ids(r["allowed_pan_ids"]),
                "permissions": perms,
                "paused_at": r["paused_at"],
                "auto_apply_cas": bool(r["auto_apply_cas"]) and "submit" in perms,
                "last_run": last_run,
            }
        )
    return out


def set_mcp_token_auto_apply(conn: sqlite3.Connection, token_id: int, enabled: bool) -> dict | None:
    """Toggle `auto_apply_cas` on an active, non-revoked token that has `submit` permission."""
    with write_tx(conn):
        row = conn.execute(
            "SELECT id, revoked_at, permissions FROM mcp_tokens WHERE id = ?",
            (token_id,),
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        perms = parse_mcp_permissions(row["permissions"])
        if enabled and "submit" not in perms:
            raise ValueError("Auto-apply CAS can only be enabled on tokens with the 'submit' permission.")
        conn.execute(
            "UPDATE mcp_tokens SET auto_apply_cas = ? WHERE id = ?",
            (1 if enabled else 0, token_id),
        )
    for item in list_mcp_tokens(conn):
        if item["id"] == token_id:
            return item
    return None


def _sanitize_run_text(value: object, *, max_len: int) -> str:
    from chavanni.core.log_redaction import redact_text_keep_example

    if value is None:
        return ""
    text = " ".join(str(value).replace("\r", " ").replace("\n", " ").split())
    return redact_text_keep_example(text)[:max_len]


def _sanitize_run_stats(stats: Mapping[str, Any] | None) -> dict[str, int | float | bool | str]:
    if not stats:
        return {}
    if not isinstance(stats, Mapping):
        raise ValueError("stats must be a JSON object.")
    out: dict[str, int | float | bool | str] = {}
    for idx, (k, v) in enumerate(stats.items()):
        if idx >= 20:
            break
        key = _sanitize_run_text(k, max_len=40)
        if not key:
            continue
        if isinstance(v, bool):
            out[key] = v
        elif isinstance(v, int):
            out[key] = max(-1_000_000_000, min(1_000_000_000, v))
        elif isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")):
                continue
            out[key] = round(v, 4)
        else:
            out[key] = _sanitize_run_text(v, max_len=80)
    return out


def _sanitize_run_errors(errors: Sequence[Any] | None) -> list[str]:
    if not errors:
        return []
    if isinstance(errors, (str, bytes)) or not isinstance(errors, Sequence):
        raise ValueError("errors must be a JSON array.")
    out: list[str] = []
    for raw in list(errors)[:10]:
        if isinstance(raw, Mapping):
            raw_code = str(raw.get("code") or "unknown_error").strip().lower()
            code = raw_code if raw_code in APP_RUN_ERROR_CODES else "unknown_error"
            msg = _sanitize_run_text(raw.get("message") or "", max_len=140)
            entry = f"{code}: {msg}" if msg else code
        else:
            text = _sanitize_run_text(raw, max_len=160)
            if not text:
                continue
            head = text.split(":", 1)[0].strip().lower()
            if head in APP_RUN_ERROR_CODES:
                entry = text
            else:
                entry = f"unknown_error: {text[:120]}"
        if entry not in out:
            out.append(entry)
    return out


def record_app_run(
    conn: sqlite3.Connection,
    token_id: int,
    *,
    app_name: str = "",
    app_version: str = "",
    coverage: str = "",
    stats: Mapping[str, Any] | None = None,
    errors: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Upsert the latest bounded run summary for a connected app token using server UTC timestamps."""
    clean_name = _sanitize_run_text(app_name, max_len=80)
    clean_version = _sanitize_run_text(app_version, max_len=40)
    clean_coverage = _sanitize_run_text(coverage, max_len=200)
    clean_stats = _sanitize_run_stats(stats)
    clean_errors = _sanitize_run_errors(errors)
    now = datetime.now(UTC).isoformat()

    with write_tx(conn):
        if get_app_settings(conn).get("mcp_http_enabled", "true") != "true":
            raise PermissionError("Connected apps HTTP access is disabled in Settings.")
        fresh = recheck_mcp_token_write_permission(conn, token_id, None)
        if fresh is None:
            raise PermissionError("This token is no longer active or has been paused.")
        prev = conn.execute(
            "SELECT last_success_at FROM connected_app_runs WHERE token_id = ?",
            (token_id,),
        ).fetchone()
        last_success_at = now if not clean_errors else (prev["last_success_at"] if prev else None)
        conn.execute(
            """
            INSERT INTO connected_app_runs (
                token_id, app_name, app_version, last_run_at, last_success_at,
                coverage, stats_json, errors_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(token_id) DO UPDATE SET
                app_name = excluded.app_name,
                app_version = excluded.app_version,
                last_run_at = excluded.last_run_at,
                last_success_at = excluded.last_success_at,
                coverage = excluded.coverage,
                stats_json = excluded.stats_json,
                errors_json = excluded.errors_json,
                updated_at = excluded.updated_at
            """,
            (
                token_id,
                clean_name,
                clean_version,
                now,
                last_success_at,
                clean_coverage,
                json.dumps(clean_stats, sort_keys=True, separators=(",", ":")),
                json.dumps(clean_errors, separators=(",", ":")),
                now,
            ),
        )
    return {
        "app_name": clean_name,
        "app_version": clean_version,
        "last_run_at": now,
        "last_success_at": last_success_at,
        "coverage": clean_coverage,
        "stats": clean_stats,
        "errors": clean_errors,
    }


def pause_mcp_token(conn: sqlite3.Connection, token_id: int) -> bool:
    """Pause an active, non-revoked MCP token by id."""
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        cur = conn.execute(
            """
            UPDATE mcp_tokens
            SET paused_at = ?
            WHERE id = ? AND revoked_at IS NULL AND paused_at IS NULL
            """,
            (now, token_id),
        )
    return cur.rowcount > 0


def resume_mcp_token(conn: sqlite3.Connection, token_id: int) -> bool:
    """Resume a paused, non-revoked MCP token by id."""
    with write_tx(conn):
        cur = conn.execute(
            """
            UPDATE mcp_tokens
            SET paused_at = NULL
            WHERE id = ? AND revoked_at IS NULL AND paused_at IS NOT NULL
            """,
            (token_id,),
        )
    return cur.rowcount > 0


def revoke_mcp_token(conn: sqlite3.Connection, token_id: int) -> bool:
    """Revoke an MCP token by id."""
    now = datetime.now(UTC).isoformat()
    with write_tx(conn):
        cur = conn.execute(
            "UPDATE mcp_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, token_id),
        )
    return cur.rowcount > 0
