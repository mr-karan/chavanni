"""Parent-side runner for isolated Pulley64 WASM plugin execution.

CRITICAL INVARIANT: This module MUST NEVER import `wasmtime`.
All Wasmtime execution happens inside `chavanni.core.extensions._wasm_child` in a fresh
isolated subprocess with minimal environment variables and strict resource limits.
"""

from __future__ import annotations

import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chavanni.core.log_redaction import redact_text

WASM_MAGIC = b"\x00asm"
MAX_WASM_BYTES = 2 * 1024 * 1024
MAX_PLUGIN_STDIN_BYTES = 8 * 1024 * 1024
MAX_PLUGIN_STDOUT_BYTES = 2 * 1024 * 1024
MAX_CONTROL_STDOUT_BYTES = 64 * 1024
MAX_JSON_DEPTH = 32

DEFAULT_FUEL_LIMIT = 1_500_000_000
DEFAULT_LINEAR_MEMORY_BYTES = 64 * 1024 * 1024
DEFAULT_RLIMIT_AS_BYTES = 1024 * 1024 * 1024
MIN_RLIMIT_AS_BYTES = 256 * 1024 * 1024
DEFAULT_RLIMIT_FSIZE_BYTES = 4 * 1024 * 1024
DEFAULT_WALL_TIMEOUT_SECONDS = 15.0
MAX_WALL_TIMEOUT_SECONDS = 30.0
DEFAULT_RSS_LIMIT_BYTES = 512 * 1024 * 1024


def _adaptive_rlimit_as_bytes(requested: int) -> int:
    """Adapt RLIMIT_AS on low-RAM Linux hosts: min(requested, max(256 MiB, available - 256 MiB))."""
    if not sys.platform.startswith("linux"):
        return requested
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        avail_bytes = int(parts[1]) * 1024
                        return min(requested, max(MIN_RLIMIT_AS_BYTES, avail_bytes - MIN_RLIMIT_AS_BYTES))
    except OSError:
        pass
    return requested

_WASM_CHILD_LOCK = threading.Lock()


class WasmSandboxError(RuntimeError):
    """Raised when a WASM plugin fails sandbox validation or execution."""

    def __init__(
        self,
        message: str,
        *,
        error_kind: str = "runtime_error",
        fuel_consumed: int = 0,
        duration_ms: int = 0,
        peak_rss_bytes: int = 0,
        stdout_bytes: int = 0,
        stderr_excerpt: str = "",
    ) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.fuel_consumed = fuel_consumed
        self.duration_ms = duration_ms
        self.peak_rss_bytes = peak_rss_bytes
        self.stdout_bytes = stdout_bytes
        self.stderr_excerpt = stderr_excerpt


@dataclass(frozen=True, slots=True)
class WasmExecutionResult:
    output: dict[str, Any]
    fuel_consumed: int
    duration_ms: int
    peak_rss_bytes: int
    stdout_bytes: int
    stderr_excerpt: str


def _check_json_depth(value: Any, *, max_depth: int = MAX_JSON_DEPTH, _depth: int = 0) -> None:
    if _depth > max_depth:
        raise ValueError(f"JSON nesting exceeds maximum depth ({max_depth}).")
    if isinstance(value, dict):
        for v in value.values():
            _check_json_depth(v, max_depth=max_depth, _depth=_depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_json_depth(item, max_depth=max_depth, _depth=_depth + 1)


def _read_process_rss_bytes(pid: int) -> int | None:
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return int(parts[1]) * 1024
        except OSError:
            return None
        return None
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["/bin/ps", "-o", "rss=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            text = proc.stdout.strip()
            if text.isdigit():
                return int(text) * 1024
        except Exception:
            return None
    return None


def _kill_process(proc: subprocess.Popen[bytes]) -> None:
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5.0)
    except Exception:
        pass


def run_wasm_plugin(
    *,
    plugin_id: str,
    wasm_bytes: bytes,
    input_payload: dict[str, Any],
    fuel_limit: int = DEFAULT_FUEL_LIMIT,
    linear_memory_bytes: int = DEFAULT_LINEAR_MEMORY_BYTES,
    wall_timeout_seconds: float = DEFAULT_WALL_TIMEOUT_SECONDS,
    memory_bytes: int = DEFAULT_RLIMIT_AS_BYTES,
    fsize_bytes: int = DEFAULT_RLIMIT_FSIZE_BYTES,
    rss_limit_bytes: int = DEFAULT_RSS_LIMIT_BYTES,
) -> WasmExecutionResult:
    """Execute a raw validated WASM module in an isolated Pulley64 child process."""
    if not wasm_bytes.startswith(WASM_MAGIC):
        raise WasmSandboxError("Invalid WASM module: missing '\\x00asm' header.", error_kind="invalid_wasm")
    if len(wasm_bytes) > MAX_WASM_BYTES:
        raise WasmSandboxError(
            f"WASM module exceeds maximum size ({MAX_WASM_BYTES // (1024 * 1024)} MiB).",
            error_kind="invalid_wasm",
        )

    timeout = max(1.0, min(float(wall_timeout_seconds), MAX_WALL_TIMEOUT_SECONDS))
    cpu_seconds = max(2, int(timeout) + 1)

    encoded_input = json.dumps(input_payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded_input) > MAX_PLUGIN_STDIN_BYTES:
        raise WasmSandboxError(
            f"Plugin input exceeds {MAX_PLUGIN_STDIN_BYTES // (1024 * 1024)} MiB limit.",
            error_kind="input_limit",
        )

    started = time.monotonic()
    with _WASM_CHILD_LOCK:
        with tempfile.TemporaryDirectory(prefix="chavanni-wasm-") as tmpdir:
            os.chmod(tmpdir, 0o700)
            tmp_path = Path(tmpdir)
            in_path = tmp_path / "in.json"
            out_path = tmp_path / "out.json"
            err_path = tmp_path / "err.log"

            fd = os.open(in_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(encoded_input)

            header = {
                "plugin_id": plugin_id,
                "in_path": str(in_path),
                "out_path": str(out_path),
                "err_path": str(err_path),
                "memory_bytes": int(_adaptive_rlimit_as_bytes(int(memory_bytes))),
                "cpu_seconds": cpu_seconds,
                "fsize_bytes": int(fsize_bytes),
                "linear_memory_bytes": int(linear_memory_bytes),
                "fuel_limit": int(fuel_limit),
            }
            header_bytes = json.dumps(header, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            stdin_frame = (
                struct.pack(">I", len(header_bytes))
                + header_bytes
                + struct.pack(">I", len(wasm_bytes))
                + wasm_bytes
            )

            # Minimal environment ONLY — never inherit parent os.environ.
            child_env = {
                "PATH": "",
                "LANG": "C.UTF-8",
                "TOKIO_WORKER_THREADS": "1",
                "RAYON_NUM_THREADS": "1",
            }
            cmd = [sys.executable, "-I", "-B", "-m", "chavanni.core.extensions._wasm_child"]

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env,
                close_fds=True,
                start_new_session=True,
            )

            killed_reason: list[str] = []
            stop_watchdog = threading.Event()
            peak_rss_observed = [0]

            def _watchdog() -> None:
                deadline = started + timeout
                while not stop_watchdog.wait(0.05):
                    if proc.poll() is not None:
                        return
                    if time.monotonic() >= deadline:
                        killed_reason.append("timeout")
                        _kill_process(proc)
                        return
                    rss = _read_process_rss_bytes(proc.pid)
                    if rss is not None:
                        if rss > peak_rss_observed[0]:
                            peak_rss_observed[0] = rss
                        if rss > rss_limit_bytes:
                            killed_reason.append("rss_limit")
                            _kill_process(proc)
                            return

            wd = threading.Thread(target=_watchdog, name="wasm-watchdog", daemon=True)
            wd.start()
            try:
                assert proc.stdin is not None
                assert proc.stdout is not None
                assert proc.stderr is not None
                try:
                    proc.stdin.write(stdin_frame)
                    proc.stdin.flush()
                except BrokenPipeError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

                raw_stdout = proc.stdout.read(MAX_CONTROL_STDOUT_BYTES + 1)
                raw_stderr = proc.stderr.read(4096)
                proc.wait(timeout=timeout + 2.0)
            except subprocess.TimeoutExpired:
                killed_reason.append("timeout")
                _kill_process(proc)
                raw_stdout = b""
                raw_stderr = b""
            finally:
                stop_watchdog.set()
                wd.join(timeout=1.0)

            elapsed_ms = int((time.monotonic() - started) * 1000)

            if "timeout" in killed_reason:
                raise WasmSandboxError(
                    f"Plugin exceeded wall timeout ({timeout:.0f}s).",
                    error_kind="timeout",
                    duration_ms=elapsed_ms,
                    peak_rss_bytes=peak_rss_observed[0],
                )
            if "rss_limit" in killed_reason:
                raise WasmSandboxError(
                    "Plugin exceeded sandbox memory limit.",
                    error_kind="memory_limit",
                    duration_ms=elapsed_ms,
                    peak_rss_bytes=peak_rss_observed[0],
                )
            if proc.returncode == -signal.SIGXFSZ:
                raise WasmSandboxError(
                    "Plugin exceeded output file size limit.",
                    error_kind="output_limit",
                    duration_ms=elapsed_ms,
                    peak_rss_bytes=peak_rss_observed[0],
                )
            if proc.returncode == -signal.SIGXCPU:
                raise WasmSandboxError(
                    "Plugin exceeded CPU time limit.",
                    error_kind="timeout",
                    duration_ms=elapsed_ms,
                    peak_rss_bytes=peak_rss_observed[0],
                )
            if len(raw_stdout) > MAX_CONTROL_STDOUT_BYTES:
                raise WasmSandboxError(
                    "Plugin runner returned oversized control response.",
                    error_kind="protocol_error",
                    duration_ms=elapsed_ms,
                )

            envelope: dict[str, Any] | None = None
            if raw_stdout:
                try:
                    parsed_env = json.loads(raw_stdout.decode("utf-8"))
                    if isinstance(parsed_env, dict):
                        envelope = parsed_env
                except Exception:
                    envelope = None

            if envelope is None:
                err_hint = redact_text(raw_stderr.decode("utf-8", errors="replace").strip())[:300]
                if proc.returncode is not None and proc.returncode < 0:
                    msg = f"Plugin sandbox terminated by signal {-proc.returncode}."
                else:
                    msg = f"Plugin sandbox exited unexpectedly (code {proc.returncode})."
                if err_hint:
                    msg = f"{msg} {err_hint}"
                raise WasmSandboxError(
                    msg,
                    error_kind="crash",
                    duration_ms=elapsed_ms,
                    peak_rss_bytes=peak_rss_observed[0],
                    stderr_excerpt=err_hint,
                )

            fuel_consumed = int(envelope.get("fuel_consumed") or 0)
            duration_ms = int(envelope.get("duration_ms") or elapsed_ms)
            peak_rss = max(int(envelope.get("peak_rss_bytes") or 0), peak_rss_observed[0])
            stdout_bytes = int(envelope.get("stdout_bytes") or 0)
            stderr_excerpt = redact_text(str(envelope.get("stderr_excerpt") or ""))[:500]

            if not envelope.get("ok"):
                err_kind = str(envelope.get("error_kind") or "runtime_error")
                err_msg = redact_text(str(envelope.get("error_message") or "Plugin execution failed."))[:500]
                raise WasmSandboxError(
                    err_msg,
                    error_kind=err_kind,
                    fuel_consumed=fuel_consumed,
                    duration_ms=duration_ms,
                    peak_rss_bytes=peak_rss,
                    stdout_bytes=stdout_bytes,
                    stderr_excerpt=stderr_excerpt,
                )

            if not out_path.exists():
                raise WasmSandboxError(
                    "Plugin produced no output on stdout.",
                    error_kind="invalid_output",
                    fuel_consumed=fuel_consumed,
                    duration_ms=duration_ms,
                    peak_rss_bytes=peak_rss,
                )
            actual_stdout_bytes = out_path.stat().st_size
            if actual_stdout_bytes > MAX_PLUGIN_STDOUT_BYTES:
                raise WasmSandboxError(
                    f"Plugin output exceeds {MAX_PLUGIN_STDOUT_BYTES // (1024 * 1024)} MiB limit.",
                    error_kind="output_limit",
                    fuel_consumed=fuel_consumed,
                    duration_ms=duration_ms,
                    peak_rss_bytes=peak_rss,
                    stdout_bytes=actual_stdout_bytes,
                )
            if actual_stdout_bytes == 0:
                raise WasmSandboxError(
                    "Plugin produced empty stdout.",
                    error_kind="invalid_output",
                    fuel_consumed=fuel_consumed,
                    duration_ms=duration_ms,
                    peak_rss_bytes=peak_rss,
                )

            raw_plugin_out = out_path.read_bytes()
            try:
                parsed_output = json.loads(raw_plugin_out.decode("utf-8"))
                _check_json_depth(parsed_output, max_depth=MAX_JSON_DEPTH)
            except Exception as exc:
                raise WasmSandboxError(
                    f"Plugin stdout is not valid JSON: {redact_text(str(exc))[:200]}",
                    error_kind="invalid_output",
                    fuel_consumed=fuel_consumed,
                    duration_ms=duration_ms,
                    peak_rss_bytes=peak_rss,
                    stdout_bytes=actual_stdout_bytes,
                ) from exc

            if not isinstance(parsed_output, dict):
                raise WasmSandboxError(
                    "Plugin stdout JSON must be an object.",
                    error_kind="invalid_output",
                    fuel_consumed=fuel_consumed,
                    duration_ms=duration_ms,
                    peak_rss_bytes=peak_rss,
                    stdout_bytes=actual_stdout_bytes,
                )

            return WasmExecutionResult(
                output=parsed_output,
                fuel_consumed=fuel_consumed,
                duration_ms=duration_ms,
                peak_rss_bytes=peak_rss,
                stdout_bytes=actual_stdout_bytes,
                stderr_excerpt=stderr_excerpt,
            )
