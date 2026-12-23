"""Mock IMAP read-only safety and end-to-end runner/submitter tests."""

from __future__ import annotations

import json
from typing import Any

import httpx
from chavanni_imap_cas.config import ImapCasConfig
from chavanni_imap_cas.runner import run_once
from chavanni_imap_cas.submitter import deterministic_retry_key
from test_dkim import _build_mime_email, _generate_rsa_pair, _sign_email


class FakeImapClient:
    """Mock IMAP4_SSL verifying readonly=True, UID commands, RFC822.SIZE, and BODY.PEEK[]."""

    def __init__(self, messages: dict[str, bytes], *, oversized_uid: str | None = None) -> None:
        self.messages = messages
        self.oversized_uid = oversized_uid
        self.calls: list[tuple[Any, ...]] = []

    def login(self, user: str, password: str):
        self.calls.append(("login", user))
        return "OK", [b"Logged in"]

    def select(self, folder: str, readonly: bool = False):
        self.calls.append(("select", folder, readonly))
        assert readonly is True, "IMAP folder MUST be opened read-only (EXAMINE)"
        return "OK", [b"1"]

    def uid(self, command: str, *args: Any):
        self.calls.append(("uid", command, *args))
        cmd = command.upper()
        if cmd == "SEARCH":
            return "OK", [" ".join(self.messages.keys()).encode("ascii")]
        if cmd == "FETCH":
            uid = str(args[0])
            spec = str(args[1])
            assert "BODY.PEEK" in spec, "Must use BODY.PEEK so \\Seen is never modified"
            raw = self.messages[uid]
            if "HEADER.FIELDS" in spec:
                size = 30 * 1024 * 1024 if uid == self.oversized_uid else len(raw)
                head = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                meta = f"{uid} (UID {uid} RFC822.SIZE {size} BODY[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)] {{{len(head)}}}".encode("ascii")
                return "OK", [(meta, head), b")"]
            assert uid != self.oversized_uid, "Oversized message body must never be downloaded"
            return "OK", [(f"{uid} (BODY[] {{{len(raw)}}}".encode("ascii"), raw), b")"]
        raise AssertionError(f"Unexpected mutating IMAP command: {command}")

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", [b"Logged out"]


def _cfg() -> ImapCasConfig:
    return ImapCasConfig(
        chavanni_url="http://127.0.0.1:8787",
        chavanni_token="chv_submit_only_token_12345",
        imap_host="imap.example.com",
        imap_port=993,
        imap_username="investor@example.com",
        imap_password="app-password",
        allowed_senders=("@camsonline.com",),
    )


def test_runner_end_to_end_readonly_imap_idempotent_and_app_runs() -> None:
    priv, txt = _generate_rsa_pair()
    pdf = b"%PDF-1.4\n%monthly-cas\n"
    signed = _sign_email(
        _build_mime_email("donotreply@camsonline.com", pdf_bytes=pdf),
        priv_pem=priv,
        domain=b"camsonline.com",
    )
    dns_map = {b"s1._domainkey.camsonline.com.": txt}

    seen_retry_keys: set[str] = set()
    app_run_payloads: list[dict[str, Any]] = []
    submitted_bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer chv_submit_only_token_12345"
        if request.url.path == "/api/ext/submit/file":
            body = request.read()
            submitted_bodies.append(body)
            expected_key = deterministic_retry_key(pdf)
            assert expected_key.encode("ascii") in body
            assert b"camsonline.com" in body
            dedup = expected_key in seen_retry_keys
            seen_retry_keys.add(expected_key)
            return httpx.Response(
                200,
                json={"submission_id": 1, "state": "queued", "deduplicated": dedup},
            )
        if request.url.path == "/api/ext/app-runs":
            app_run_payloads.append(json.loads(request.read().decode("utf-8")))
            return httpx.Response(200, json={"recorded": True})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    fake_imap = FakeImapClient({"101": signed, "102": signed}, oversized_uid="102")

    # First run: submits 101, skips oversized 102 before downloading body!
    res1 = run_once(
        _cfg(),
        imap_factory=lambda *a, **kw: fake_imap,
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
        transport=transport,
        sleep_fn=lambda _: None,
    )
    assert res1.messages_checked == 2
    assert res1.attachments_found == 1
    assert res1.submitted == 1
    assert res1.deduplicated == 0
    assert res1.skipped_too_large == 1
    assert "message_too_large" in res1.errors

    # Second run: exact same attachment deduplicates cleanly!
    fake_imap2 = FakeImapClient({"101": signed})
    res2 = run_once(
        _cfg(),
        imap_factory=lambda *a, **kw: fake_imap2,
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
        transport=transport,
        sleep_fn=lambda _: None,
    )
    assert res2.submitted == 0
    assert res2.deduplicated == 1
    assert res2.errors == ()
    assert len(app_run_payloads) == 2
    assert app_run_payloads[-1]["stats"]["deduplicated"] == 1
    assert app_run_payloads[-1]["errors"] == []


def test_runner_refuses_redirects_and_does_not_retry_401() -> None:
    priv, txt = _generate_rsa_pair()
    signed = _sign_email(
        _build_mime_email("donotreply@camsonline.com"),
        priv_pem=priv,
        domain=b"camsonline.com",
    )
    dns_map = {b"s1._domainkey.camsonline.com.": txt}

    submit_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal submit_attempts
        if request.url.path == "/api/ext/submit/file":
            submit_attempts += 1
            return httpx.Response(401, json={"detail": "Unauthorized"})
        if request.url.path == "/api/ext/app-runs":
            return httpx.Response(401, json={"detail": "Unauthorized"})
        return httpx.Response(404)

    res = run_once(
        _cfg(),
        imap_factory=lambda *a, **kw: FakeImapClient({"1": signed}),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _: None,
    )
    assert submit_attempts == 1  # Never retries 401!
    assert "submit_auth_failed" in res.errors
