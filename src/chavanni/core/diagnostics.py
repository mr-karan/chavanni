"""Diagnostics collection, in-memory log ring buffer, and defense-in-depth redaction (#228)."""

from __future__ import annotations

import logging
import os
import platform
import re
import threading
from collections import deque
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chavanni import __version__
from chavanni.core.config import Config
from chavanni.core.db.connect import SCHEMA_VERSION, connect_ro
from chavanni.core.log_redaction import (
    PanRedactingFilter,
    mask_pans_in_text,
    masking_known_pans,
    redact_prans,
    redact_text,
    register_known_prans,
)

RING_BUFFER_MAXLEN = 1500
LOG_FILE_TAIL_BYTES = 256 * 1024
DIAGNOSTICS_JOB_RUNS_LIMIT = 15

# Sensitive header patterns (handles plain HTTP headers and quoted JSON/Python dict representations)
_AUTH_BEARER_RE = re.compile(
    r"""(?i)(['"]?authorization['"]?\s*[:=]\s*['"]?bearer\s+)[^\s,;\"'<>}\]]+"""
)
_COOKIE_HEADER_RE = re.compile(r"(?i)\b((?:set-)?cookie\s*:\s*)[^\r\n]+")
_SESSION_COOKIE_RE = re.compile(
    r"(?i)\b((?:__Host-)?chavanni_session\s*(?:=|%3d)\s*)[^;\s,\"'&<>]+"
)

# Sensitive key-value / JSON / Python dict / query-string secrets
_SECRET_KEYS = (
    "passphrase|password|passwd|secret|recovery_key|bootstrap_token|access_token|api_key"
)
_DOUBLE_QUOTED_SECRET_RE = re.compile(
    rf'(?i)("?(?:{_SECRET_KEYS})"?\s*[:=]\s*)"(?:\\.|[^"\\])*"'
)
_SINGLE_QUOTED_SECRET_RE = re.compile(
    rf"(?i)('?(?:{_SECRET_KEYS})'?\s*[:=]\s*)'(?:\\.|[^'\\])*'"
)
_KV_SECRET_RE = re.compile(
    rf"(?i)((?:^|[\s?&;,{{(\[])(?:{_SECRET_KEYS})\s*(?:=|%3d|:)\s*)([^\s&;,\"'}}\])<>]+)"
)

# 128-bit base32 recovery key: 26 base32 chars (A-Z, 2-7), formatted 4-4-4-4-4-4-2
_RECOVERY_KEY_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])[A-Z2-7]{4}(?:[\s-][A-Z2-7]{4}){5}[\s-][A-Z2-7]{2}(?![A-Za-z0-9])"
)

# Home directory paths (macOS, Linux, Windows)
_UNIX_HOME_RE = re.compile(r"(/(?:Users|home)/)[^/\s\"'<>:,;)]+")
_WIN_HOME_RE = re.compile(r"([A-Za-z]:\\Users\\)[^\\/\s\"'<>:,;)]+")

# Control characters (keep tab \x09; strip NUL, ESC, CR, etc.)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _scrub_home_paths(text: str) -> str:
    try:
        home_str = str(Path.home())
    except Exception:
        home_str = ""
    if home_str and len(home_str) > 3 and home_str not in ("/", "\\"):
        text = text.replace(home_str, "~")
    text = _UNIX_HOME_RE.sub(r"\1[user]", text)
    text = _WIN_HOME_RE.sub(r"\1[user]", text)
    return text


def scrub_diagnostic_line(
    line: str,
    *,
    known_pans: Iterable[str] = (),
    known_prans: Iterable[str] = (),
) -> str:
    """Apply defense-in-depth redaction to one diagnostic log line or error string."""
    text = "" if line is None else str(line)
    # Strip control chars first (replace CR/LF if any stray ones appear inside a single line)
    text = text.replace("\r", " ").replace("\n", " ")
    text = _CTRL_CHARS_RE.sub("", text)

    pans_tuple = tuple(known_pans)
    with masking_known_pans(pans_tuple):
        text = mask_pans_in_text(text)
    text = redact_text(text)
    if known_prans:
        text = redact_prans(text, known_prans=known_prans)

    # Headers & session cookies
    text = _AUTH_BEARER_RE.sub(r"\1[redacted]", text)
    text = _COOKIE_HEADER_RE.sub(r"\1[redacted]", text)
    text = _SESSION_COOKIE_RE.sub(r"\1[redacted]", text)

    # JSON, Python dict, quoted assignments & query/kv secrets (including percent-encoded values)
    text = _DOUBLE_QUOTED_SECRET_RE.sub(r'\1"[redacted]"', text)
    text = _SINGLE_QUOTED_SECRET_RE.sub(r"\1'[redacted]'", text)
    text = _KV_SECRET_RE.sub(r"\1[redacted]", text)

    # 128-bit recovery keys
    text = _RECOVERY_KEY_RE.sub("[redacted-recovery-key]", text)

    # Home paths
    text = _scrub_home_paths(text)

    # Final pass to guarantee no PAN/PRAN/token survived any replacement
    text = redact_text(text)
    if known_prans:
        text = redact_prans(text, known_prans=known_prans)
    return text


class DiagnosticsRingHandler(logging.Handler):
    """Thread-safe bounded in-memory log handler storing redacted diagnostic lines."""

    def __init__(self, maxlen: int = RING_BUFFER_MAXLEN) -> None:
        super().__init__(level=logging.INFO)
        self._buf: deque[str] = deque(maxlen=maxlen)
        self._buf_lock = threading.Lock()
        self.addFilter(PanRedactingFilter())
        self.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            formatted = self.format(record)
            raw_lines = formatted.splitlines() or [""]
            scrubbed = [scrub_diagnostic_line(ln) for ln in raw_lines]
            with self._buf_lock:
                self._buf.extend(scrubbed)
        except Exception:
            self.handleError(record)

    def snapshot(self) -> list[str]:
        with self._buf_lock:
            return list(self._buf)

    def clear(self) -> None:
        with self._buf_lock:
            self._buf.clear()


_RING_HANDLER_LOCK = threading.Lock()
_RING_HANDLER_SINGLETON: DiagnosticsRingHandler | None = None


def get_diagnostics_ring_handler(*_args: Any, **_kwargs: Any) -> DiagnosticsRingHandler:
    """Return the process-wide singleton `DiagnosticsRingHandler`."""
    global _RING_HANDLER_SINGLETON
    with _RING_HANDLER_LOCK:
        if _RING_HANDLER_SINGLETON is None:
            _RING_HANDLER_SINGLETON = DiagnosticsRingHandler(maxlen=RING_BUFFER_MAXLEN)
        return _RING_HANDLER_SINGLETON


def ensure_ring_handler_attached() -> DiagnosticsRingHandler:
    """Ensure the ring handler is attached to root, uvicorn, and scheduler loggers."""
    handler = get_diagnostics_ring_handler()
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "chavanni.scheduler"):
        logger = logging.getLogger(name)
        if handler not in logger.handlers:
            logger.addHandler(handler)
    sched_logger = logging.getLogger("chavanni.scheduler")
    if sched_logger.level == logging.NOTSET or sched_logger.level > logging.INFO:
        sched_logger.setLevel(logging.INFO)
    return handler


def _load_known_identifiers(real_config: Config) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read PANs and NPS PRANs from the real DB read-only for defense-in-depth scrubbing."""
    try:
        conn = connect_ro(real_config.db_path, check_version=False)
    except Exception:
        return (), ()
    try:
        pans: list[str] = []
        prans: list[str] = []
        try:
            from chavanni.core.pans import pan_rows

            for row in pan_rows(conn):
                if row["pan"]:
                    val = str(row["pan"]).strip().upper()
                    if val:
                        pans.append(val)
        except Exception:
            pass
        try:
            for row in conn.execute(
                "SELECT DISTINCT external_id FROM accounts WHERE kind = 'nps' AND external_id IS NOT NULL"
            ):
                val = str(row[0]).strip().upper()
                if val:
                    prans.append(val)
        except Exception:
            pass
        if prans:
            register_known_prans(prans)
        return tuple(pans), tuple(prans)
    finally:
        conn.close()


def _tail_log_file(log_file: Path, *, max_bytes: int = LOG_FILE_TAIL_BYTES) -> list[str] | None:
    """Tail up to `max_bytes` from EOF of a regular non-symlink log file.

    Always discards the first partial line when seeking past byte 0 so a cut boundary never breaks
    a credential prefix (e.g. `Authorization: Bearer ...` or `chv_...`).
    """
    try:
        if log_file.is_symlink() or not log_file.is_file():
            return None
        with log_file.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 0:
                return []
            start_pos = max(0, size - max_bytes)
            fh.seek(start_pos, os.SEEK_SET)
            raw = fh.read()
    except OSError:
        return None
    if start_pos > 0:
        nl = raw.find(b"\n")
        raw = raw[nl + 1 :] if nl != -1 else b""
    if not raw:
        return []
    return raw.decode("utf-8", errors="replace").splitlines()


def read_diagnostic_logs(
    real_config: Config,
    *,
    log_file: Path | None = None,
    max_lines: int = 200,
) -> tuple[list[str], int, bool, str, str]:
    """Read and scrub recent log lines from `log_file` (preferred) or the in-memory ring buffer.

    Returns `(lines, total_available, truncated, log_source, log_source_label)`.
    """
    limit = max(1, min(int(max_lines), RING_BUFFER_MAXLEN))
    known_pans, known_prans = _load_known_identifiers(real_config)

    raw_lines: list[str] | None = None
    source = "memory"
    source_label = "In-memory log buffer"
    if log_file is not None:
        tailed = _tail_log_file(log_file)
        if tailed:
            raw_lines = tailed
            source = "file"
            source_label = "Log file"

    if raw_lines is None:
        raw_lines = get_diagnostics_ring_handler().snapshot()

    total_available = len(raw_lines)
    truncated = total_available > limit
    selected = raw_lines[-limit:] if truncated else raw_lines
    scrubbed = [
        scrub_diagnostic_line(ln, known_pans=known_pans, known_prans=known_prans)
        for ln in selected
    ]
    return scrubbed, total_available, truncated, source, source_label


def _is_in_docker() -> bool:
    if os.environ.get("CHAVANNI_IN_DOCKER", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        return Path("/.dockerenv").exists()
    except OSError:
        return False


def _read_db_schema_version(real_config: Config) -> int | None:
    try:
        conn = connect_ro(real_config.db_path, check_version=False)
    except Exception:
        return None
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row is not None else None
    except Exception:
        return None
    finally:
        conn.close()


def collect_environment_metadata(
    real_config: Config,
    *,
    launch_mode: str,
    data_mode: str,
) -> dict[str, Any]:
    """Return ONLY non-sensitive environment metadata (no hostnames, usernames, paths, or PANs)."""
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "app_version": __version__,
        "schema_version": SCHEMA_VERSION,
        "db_schema_version": _read_db_schema_version(real_config),
        "python_version": platform.python_version(),
        "os": platform.system(),
        "os_release": platform.release(),
        "arch": platform.machine(),
        "launch_mode": launch_mode,
        "data_mode": data_mode,
        "in_docker": _is_in_docker(),
    }


def _recent_job_runs_for_diagnostics(
    real_config: Config,
    *,
    known_pans: tuple[str, ...],
    known_prans: tuple[str, ...],
    limit: int = DIAGNOSTICS_JOB_RUNS_LIMIT,
) -> list[dict[str, str | None]]:
    """Return last `limit` job runs with scrubbed errors only (never summary JSON)."""
    try:
        conn = connect_ro(real_config.db_path, check_version=False)
    except Exception:
        return []
    try:
        rows = conn.execute(
            """
            SELECT job_name, status, started_at, finished_at, error
            FROM job_runs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    except Exception:
        return []
    finally:
        conn.close()

    out: list[dict[str, str | None]] = []
    for row in rows:
        raw_err = row["error"]
        scrubbed_err: str | None = None
        if raw_err:
            err_lines = [
                scrub_diagnostic_line(ln, known_pans=known_pans, known_prans=known_prans)
                for ln in str(raw_err).splitlines()
            ]
            scrubbed_err = " | ".join(ln for ln in err_lines if ln.strip()) or None
        out.append(
            {
                "job_name": str(row["job_name"]),
                "status": str(row["status"]),
                "started_at": str(row["started_at"]) if row["started_at"] else None,
                "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
                "error": scrubbed_err,
            }
        )
    return out


def build_diagnostics_payload(
    real_config: Config,
    *,
    launch_mode: str,
    data_mode: str,
    log_file: Path | None = None,
    lines: int = 200,
) -> dict[str, Any]:
    env = collect_environment_metadata(
        real_config,
        launch_mode=launch_mode,
        data_mode=data_mode,
    )
    log_lines, total_available, truncated, log_source, log_source_label = read_diagnostic_logs(
        real_config,
        log_file=log_file,
        max_lines=lines,
    )
    return {
        **env,
        "log_source": log_source,
        "log_source_label": log_source_label,
        "lines": log_lines,
        "total_available": total_available,
        "truncated": truncated,
    }


def build_diagnostics_text(
    real_config: Config,
    *,
    launch_mode: str,
    data_mode: str,
    log_file: Path | None = None,
    lines: int = 1000,
) -> str:
    """Format a plain-text diagnostics report suitable for sharing in a bug report."""
    env = collect_environment_metadata(
        real_config,
        launch_mode=launch_mode,
        data_mode=data_mode,
    )
    known_pans, known_prans = _load_known_identifiers(real_config)
    log_lines, total_available, truncated, _log_source, log_source_label = read_diagnostic_logs(
        real_config,
        log_file=log_file,
        max_lines=lines,
    )
    job_runs = _recent_job_runs_for_diagnostics(
        real_config,
        known_pans=known_pans,
        known_prans=known_prans,
        limit=DIAGNOSTICS_JOB_RUNS_LIMIT,
    )

    out: list[str] = [
        "=== Chavanni Diagnostics ===",
        f"Generated at: {env['generated_at']}",
        f"App version: {env['app_version']}",
        f"Schema version: {env['schema_version']} (DB: {env['db_schema_version']})",
        f"Python: {env['python_version']}",
        f"OS: {env['os']} {env['os_release']} ({env['arch']})",
        f"Launch mode: {env['launch_mode']}",
        f"Data mode: {env['data_mode']}",
        f"In Docker: {env['in_docker']}",
        "",
        f"=== Recent Job Runs (last {DIAGNOSTICS_JOB_RUNS_LIMIT}) ===",
    ]
    if not job_runs:
        out.append("(no job runs recorded)")
    else:
        for jr in job_runs:
            err_part = f" error={jr['error']}" if jr["error"] else ""
            out.append(
                f"{jr['started_at'] or '-'}  {jr['job_name']}  status={jr['status']}"
                f"  finished={jr['finished_at'] or '-'}{err_part}"
            )
    out.append("")
    out.append(
        f"=== Recent Logs ({log_source_label}; showing {len(log_lines)} of {total_available}"
        + (", truncated" if truncated else "")
        + ") ==="
    )
    if not log_lines:
        out.append("(no log lines captured yet)")
    else:
        out.extend(log_lines)
    return "\n".join(out) + "\n"
