"""Configuration, secret loading, file permission checks, and log redaction."""

from __future__ import annotations

import logging
import os
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_ALLOWED_SENDERS: tuple[str, ...] = (
    "@camsonline.com",
    "@kfintech.com",
    "@mfcentral.com",
    "@nsdl.co.in",
    "@nsdl.com",
    "@cdslindia.com",
    "@cdslindia.co.in",
)
DEFAULT_ALLOWED_EXTENSIONS: tuple[str, ...] = (".pdf",)
DEFAULT_LOOKBACK_DAYS = 14
MAX_LOOKBACK_DAYS = 90
DEFAULT_POLL_SECONDS = 900
MAX_MESSAGE_BYTES = 25 * 1024 * 1024  # 25 MiB raw RFC822 message cap
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MiB decoded attachment cap
MAX_ATTACHMENTS_PER_MESSAGE = 10

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_TOKEN_RE = re.compile(r"chv_[A-Za-z0-9_-]{8,}")


class ConfigError(ValueError):
    """Raised when configuration or secret file permissions are invalid."""


@dataclass(frozen=True, slots=True)
class ImapCasConfig:
    chavanni_url: str
    chavanni_token: str
    imap_host: str
    imap_port: int
    imap_username: str
    imap_password: str
    imap_folder: str = "INBOX"
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    allowed_senders: tuple[str, ...] = DEFAULT_ALLOWED_SENDERS
    allowed_extensions: tuple[str, ...] = DEFAULT_ALLOWED_EXTENSIONS
    submit_on_dkim_failure: bool = False
    allow_insecure_http: bool = False
    max_message_bytes: int = MAX_MESSAGE_BYTES
    max_attachment_bytes: int = MAX_ATTACHMENT_BYTES
    max_attachments_per_message: int = MAX_ATTACHMENTS_PER_MESSAGE
    request_timeout_seconds: float = 30.0
    imap_timeout_seconds: float = 30.0


def check_private_file_permissions(path: Path, *, allow_group_read: bool = False) -> None:
    """Refuse world-readable (and by default group-readable) secret/config files on POSIX."""
    if os.name != "posix":
        return
    try:
        st = path.stat()
    except OSError as exc:
        raise ConfigError(f"Cannot read secret/config file {path}: {exc}") from exc
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o007:
        raise ConfigError(
            f"Refusing to read {path}: permissions {oct(mode)} are world-accessible. Run `chmod 600 {path}`."
        )
    if not allow_group_read and (mode & 0o070):
        raise ConfigError(
            f"Refusing to read {path}: permissions {oct(mode)} are group-accessible. Run `chmod 600 {path}`."
        )


def validate_chavanni_url(url: str, *, allow_insecure_http: bool = False) -> str:
    """Validate Chavanni base URL: no credentials, no query string, HTTPS for non-loopback."""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        raise ConfigError("chavanni_url is required.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ConfigError("chavanni_url must use https:// (or http:// for localhost).")
    if not parsed.hostname:
        raise ConfigError("chavanni_url must include a hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError("chavanni_url must not contain embedded credentials.")
    if parsed.query or parsed.fragment:
        raise ConfigError("chavanni_url must not contain query parameters or fragments.")
    host = parsed.hostname.lower()
    if parsed.scheme == "http" and host not in _LOOPBACK_HOSTS and not allow_insecure_http:
        raise ConfigError(
            "Refusing plain http:// for non-loopback chavanni_url. Use https:// or set allow_insecure_http = true."
        )
    return cleaned


def _read_secret_value(
    direct: Any,
    file_path: Any,
    env_var: str,
    env_file_var: str,
    *,
    label: str,
    allow_group_read: bool = False,
) -> str:
    path_str = str(file_path).strip() if file_path else os.environ.get(env_file_var, "").strip()
    if path_str:
        p = Path(path_str).expanduser()
        check_private_file_permissions(p, allow_group_read=allow_group_read)
        val = p.read_text(encoding="utf-8").strip()
        if not val:
            raise ConfigError(f"{label} file {p} is empty.")
        return val
    raw = str(direct).strip() if direct else os.environ.get(env_var, "").strip()
    if not raw:
        raise ConfigError(f"{label} is required (set in 0600 config file or {env_var}/{env_file_var}).")
    return raw


def load_config(
    config_path: Path | None = None,
    *,
    allow_group_read: bool = False,
) -> ImapCasConfig:
    """Load configuration from a private TOML file and/or environment variables."""
    data: dict[str, Any] = {}
    if config_path is not None:
        p = config_path.expanduser()
        check_private_file_permissions(p, allow_group_read=allow_group_read)
        try:
            data = tomllib.loads(p.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"Invalid TOML config file {p}: {exc}") from exc

    chavanni_sec = data.get("chavanni") if isinstance(data.get("chavanni"), dict) else {}
    imap_sec = data.get("imap") if isinstance(data.get("imap"), dict) else {}
    filter_sec = data.get("filter") if isinstance(data.get("filter"), dict) else {}

    allow_insecure = bool(
        chavanni_sec.get(
            "allow_insecure_http",
            os.environ.get("CHAVANNI_ALLOW_INSECURE_HTTP", "").lower() in ("1", "true", "yes"),
        )
    )
    url = validate_chavanni_url(
        str(chavanni_sec.get("url") or os.environ.get("CHAVANNI_URL") or ""),
        allow_insecure_http=allow_insecure,
    )
    token = _read_secret_value(
        chavanni_sec.get("token"),
        chavanni_sec.get("token_file"),
        "CHAVANNI_TOKEN",
        "CHAVANNI_TOKEN_FILE",
        label="chavanni_token",
        allow_group_read=allow_group_read,
    )
    imap_host = str(imap_sec.get("host") or os.environ.get("IMAP_HOST") or "").strip()
    if not imap_host:
        raise ConfigError("imap.host (or IMAP_HOST) is required.")
    imap_port = int(imap_sec.get("port") or os.environ.get("IMAP_PORT") or 993)
    if not 1 <= imap_port <= 65535:
        raise ConfigError("imap.port must be between 1 and 65535.")
    imap_user = str(imap_sec.get("username") or os.environ.get("IMAP_USERNAME") or "").strip()
    if not imap_user:
        raise ConfigError("imap.username (or IMAP_USERNAME) is required.")
    imap_password = _read_secret_value(
        imap_sec.get("password"),
        imap_sec.get("password_file"),
        "IMAP_PASSWORD",
        "IMAP_PASSWORD_FILE",
        label="imap_password",
        allow_group_read=allow_group_read,
    )
    folder = str(imap_sec.get("folder") or os.environ.get("IMAP_FOLDER") or "INBOX").strip() or "INBOX"
    lookback = int(
        filter_sec.get("lookback_days")
        or os.environ.get("IMAP_LOOKBACK_DAYS")
        or DEFAULT_LOOKBACK_DAYS
    )
    if not 1 <= lookback <= MAX_LOOKBACK_DAYS:
        raise ConfigError(f"lookback_days must be between 1 and {MAX_LOOKBACK_DAYS}.")

    raw_senders = filter_sec.get("allowed_senders")
    if isinstance(raw_senders, list) and raw_senders:
        senders = tuple(str(s).strip().lower() for s in raw_senders if str(s).strip())
    else:
        senders = DEFAULT_ALLOWED_SENDERS
    if not senders:
        raise ConfigError("allowed_senders cannot be empty.")

    raw_exts = filter_sec.get("allowed_extensions")
    if isinstance(raw_exts, list) and raw_exts:
        exts = tuple(
            (s if s.startswith(".") else f".{s}").lower()
            for s in (str(x).strip() for x in raw_exts)
            if s
        )
    else:
        exts = DEFAULT_ALLOWED_EXTENSIONS

    submit_on_dkim_failure = bool(filter_sec.get("submit_on_dkim_failure", False))
    return ImapCasConfig(
        chavanni_url=url,
        chavanni_token=token,
        imap_host=imap_host,
        imap_port=imap_port,
        imap_username=imap_user,
        imap_password=imap_password,
        imap_folder=folder,
        lookback_days=lookback,
        allowed_senders=senders,
        allowed_extensions=exts,
        submit_on_dkim_failure=submit_on_dkim_failure,
        allow_insecure_http=allow_insecure,
    )


class RedactingFilter(logging.Filter):
    """Scrub Chavanni tokens, PAN shapes, and configured secrets from log messages."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def redact(self, text: str) -> str:
        out = _TOKEN_RE.sub("chv_[REDACTED]", text)
        out = _PAN_RE.sub("[PAN_REDACTED]", out)
        for sec in self._secrets:
            if sec in out:
                out = out.replace(sec, "[SECRET_REDACTED]")
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    self.redact(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (self.redact(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True
