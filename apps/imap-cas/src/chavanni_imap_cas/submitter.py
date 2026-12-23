"""HTTP submitter for Chavanni `/api/ext/submit/file` and `/api/ext/app-runs`."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from chavanni_imap_cas import __version__
from chavanni_imap_cas.config import ImapCasConfig

_MAX_ATTEMPTS = 3
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


class SubmitError(RuntimeError):
    """Structured submission failure with a predefined error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class SubmitReceipt:
    submission_id: int
    state: str
    deduplicated: bool


def deterministic_retry_key(attachment_bytes: bytes) -> str:
    """Deterministic idempotent retry key across reruns, restarts, and UIDVALIDITY changes."""
    return f"imap-cas:sha256:{hashlib.sha256(attachment_bytes).hexdigest()}"


class ChavanniSubmitter:
    """Strict httpx client: refuses redirects, bounded retries on transient errors only."""

    def __init__(
        self,
        config: ImapCasConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._sleep = sleep_fn
        self._client = httpx.Client(
            base_url=config.chavanni_url,
            headers={"Authorization": f"Bearer {config.chavanni_token}"},
            follow_redirects=False,
            timeout=config.request_timeout_seconds,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ChavanniSubmitter:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _request_with_retry(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        last_code = "submit_network_error"
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                resp = self._client.request(method, path, **kwargs)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_code = "submit_network_error"
                if attempt < _MAX_ATTEMPTS:
                    self._sleep(float(attempt))
                    continue
                raise SubmitError(last_code, "Network error reaching Chavanni.") from exc

            if 300 <= resp.status_code < 400:
                raise SubmitError("submit_http_error", "Unexpected HTTP redirect refused.")
            if resp.status_code in (401, 403):
                raise SubmitError("submit_auth_failed", "Chavanni token rejected or paused.")
            if resp.status_code in _RETRYABLE_STATUSES:
                last_code = "submit_rate_limited" if resp.status_code == 429 else "submit_http_error"
                if attempt < _MAX_ATTEMPTS:
                    self._sleep(float(attempt))
                    continue
                raise SubmitError(last_code, f"Chavanni returned HTTP {resp.status_code}.")
            if resp.status_code >= 400:
                raise SubmitError("submit_http_error", f"Chavanni returned HTTP {resp.status_code}.")
            return resp
        raise SubmitError(last_code, "Request failed after bounded retries.")

    def submit_attachment(
        self,
        *,
        filename: str,
        media_type: str,
        content: bytes,
        email_dkim_passed: bool,
        email_from_domain: str | None,
        email_sender_domain: str | None,
    ) -> SubmitReceipt:
        retry_key = deterministic_retry_key(content)
        data: dict[str, str] = {
            "channel": "email",
            "email_dkim_passed": "true" if email_dkim_passed else "false",
            "retry_key": retry_key,
        }
        if email_from_domain:
            data["email_from_domain"] = email_from_domain
        if email_sender_domain:
            data["email_sender_domain"] = email_sender_domain

        resp = self._request_with_retry(
            "POST",
            "/api/ext/submit/file",
            data=data,
            files={"file": (filename, content, media_type)},
        )
        body = resp.json()
        return SubmitReceipt(
            submission_id=int(body["submission_id"]),
            state=str(body.get("state") or "queued"),
            deduplicated=bool(body.get("deduplicated", False)),
        )

    def report_app_run(
        self,
        *,
        coverage: str,
        stats: Mapping[str, int | float | bool | str],
        errors: Sequence[str],
    ) -> None:
        self._request_with_retry(
            "POST",
            "/api/ext/app-runs",
            json={
                "app_name": "chavanni-imap-cas",
                "app_version": __version__,
                "coverage": coverage,
                "stats": dict(stats),
                "errors": list(errors),
            },
        )
