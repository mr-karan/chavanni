"""Tests for core/egress.py safe-egress HTTPS helper (#214)."""

from __future__ import annotations

import ipaddress
import logging
import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from chavanni.core.egress import (
    SafeEgressPolicyError,
    SafeEgressRedirectError,
    SafeEgressResponseTooLargeError,
    SafeEgressTimeoutError,
    SafeEgressTlsError,
    SafeHttpPolicy,
    parse_and_validate_egress_url,
    resolve_and_validate_addresses,
    safe_request,
)


def _mint_ca_and_server_cert(
    tmp_path,
    *,
    dns_name: str = "alerts.example.test",
    ip_san: str | None = None,
) -> tuple[str, str, str]:
    """Generate a test CA and server certificate signed by that CA."""
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Chavanni Test CA")])
    now = datetime.now(UTC)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_name)])
    sans: list[x509.GeneralName] = [x509.DNSName(dns_name)]
    if ip_san:
        sans.append(x509.IPAddress(ipaddress.ip_address(ip_san)))
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = tmp_path / "ca.pem"
    cert_pem = tmp_path / "srv.pem"
    key_pem = tmp_path / "srv.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_pem.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return str(ca_pem), str(cert_pem), str(key_pem)


def _start_tls_server(cert_pem: str, key_pem: str, handler_cls):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert_pem, keyfile=key_pem)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def test_url_parsing_and_canonical_host_header():
    v = parse_and_validate_egress_url("https://example.com/hook;v=1?a=1")
    assert v.host_header == "example.com"
    assert v.target_bytes == b"/hook;v=1?a=1"

    v_port = parse_and_validate_egress_url("https://example.com:8443/hook")
    assert v_port.host_header == "example.com:8443"

    v_v6 = parse_and_validate_egress_url("https://[::1]:8443/hook")
    assert v_v6.is_ipv6_literal is True
    assert v_v6.host_header == "[::1]:8443"

    for bad in (
        "http://example.com/hook",
        "https://user:pass@example.com/hook",
        "https://example.com/hook\r\nX-Injected: 1",
        "https://example.com/hook#frag",
        "https://[fe80::1%en0]/hook",
        "https://[fd00:ec2::254%25en0]/hook",
    ):
        with pytest.raises(SafeEgressPolicyError):
            parse_and_validate_egress_url(bad)


def test_forbidden_caller_headers_rejected():
    for hdr in ("Host", "host", "Content-Length", "Transfer-Encoding", "Connection"):
        with pytest.raises(SafeEgressPolicyError):
            safe_request("POST", "https://93.184.216.34/hook", headers={hdr: "evil"})


@pytest.mark.parametrize(
    "ip_str",
    [
        "0.0.0.0",
        "0.1.2.3",
        "::",
        "169.254.169.254",
        "169.254.10.20",
        "fe80::1",
        "fd00:ec2::254",
        "fec0::1",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::1",
        "224.0.0.1",
        "ff02::1",
        "240.0.0.1",
        "255.255.255.255",
        "192.88.99.1",
        "::ffff:169.254.169.254",
        "::127.0.0.1",
        "::169.254.169.254",
        "::ffff:0:169.254.169.254",
    ],
)
def test_always_refused_ips_blocked_even_with_allow_local(monkeypatch, ip_str):
    family = socket.AF_INET6 if ":" in ip_str else socket.AF_INET
    sockaddr = (ip_str, 443, 0, 0) if family == socket.AF_INET6 else (ip_str, 443)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)],
    )
    v = parse_and_validate_egress_url("https://hook.example.test/x")
    for allow_local in (False, True):
        with pytest.raises(SafeEgressPolicyError):
            resolve_and_validate_addresses(v, allow_local_address=allow_local)


@pytest.mark.parametrize(
    "ip_str",
    ["127.0.0.1", "::1", "10.0.0.5", "192.168.1.10", "100.64.0.10", "fc00::1", "::ffff:127.0.0.1"],  # privacy-scan: allow
)
def test_local_addresses_require_explicit_opt_in(monkeypatch, ip_str):
    family = socket.AF_INET6 if ":" in ip_str else socket.AF_INET
    sockaddr = (ip_str, 443, 0, 0) if family == socket.AF_INET6 else (ip_str, 443)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)],
    )
    v = parse_and_validate_egress_url("https://ntfy.example.test/topic")
    with pytest.raises(SafeEgressPolicyError):
        resolve_and_validate_addresses(v, allow_local_address=False)
    targets = resolve_and_validate_addresses(v, allow_local_address=True)
    assert len(targets) == 1


def test_mixed_public_and_private_dns_answer_rejected(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443)),
        ],
    )
    v = parse_and_validate_egress_url("https://dual.example.test/hook")
    with pytest.raises(SafeEgressPolicyError):
        resolve_and_validate_addresses(v, allow_local_address=False)


def test_slow_dns_lookup_bounded_by_timeout(monkeypatch):
    def slow_getaddrinfo(*_a, **_kw):
        time.sleep(0.6)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", slow_getaddrinfo)
    v = parse_and_validate_egress_url("https://slowdns.example.test/hook")
    t0 = time.monotonic()
    with pytest.raises(SafeEgressTimeoutError):
        resolve_and_validate_addresses(v, allow_local_address=False, timeout_s=0.15)
    assert time.monotonic() - t0 < 0.5


def test_real_tls_sni_cert_verification_redirect_and_debug_log_suppression(
    tmp_path, monkeypatch, caplog
):
    ca_pem, cert_pem, key_pem = _mint_ca_and_server_cert(tmp_path, dns_name="alerts.example.test")
    received: dict[str, object] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received["host"] = self.headers.get("Host")
            received["path"] = self.path
            received["body"] = body
            if self.path.startswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "https://evil.test/steal?token=SUPERSECRET999")
                self.end_headers()
                return
            if self.path.startswith("/large"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * 2048)
                return
            if self.path.startswith("/slow"):
                time.sleep(0.9)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"late")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    server, port = _start_tls_server(cert_pem, key_pem, Handler)
    try:
        # Pin DNS resolution for alerts.example.test and wrong.example.test to 127.0.0.1.
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, p, *_a, **_kw: [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", int(p)))
            ],
        )

        trusted_ctx = ssl.create_default_context(cafile=ca_pem)
        trusted_ctx.check_hostname = True
        trusted_ctx.verify_mode = ssl.CERT_REQUIRED
        pol = SafeHttpPolicy(allow_local_address=True, total_timeout_s=5.0)

        # 1. Matching hostname + trusted CA succeeds with exact original Host header.
        resp = safe_request(
            "POST",
            f"https://alerts.example.test:{port}/ok;v=1",
            headers={"Content-Type": "application/json"},
            content=b'{"hello":"world"}',
            policy=pol,
            ssl_context=trusted_ctx,
        )
        assert resp.status_code == 200
        assert received["host"] == f"alerts.example.test:{port}"
        assert received["path"] == "/ok;v=1"

        # 2. Wrong hostname rejected as SafeEgressTlsError (classified before generic ConnectError).
        with pytest.raises(SafeEgressTlsError):
            safe_request(
                "POST",
                f"https://wrong.example.test:{port}/ok",
                content=b"{}",
                policy=pol,
                ssl_context=trusted_ctx,
            )

        # 3. Untrusted cert (default system/certifi CA) rejected as SafeEgressTlsError.
        with pytest.raises(SafeEgressTlsError):
            safe_request(
                "POST",
                f"https://alerts.example.test:{port}/ok",
                content=b"{}",
                policy=pol,
            )

        # 4. Redirect refused AND zero secret leaks even with DEBUG logging enabled!
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            logging.getLogger("httpcore").setLevel(logging.DEBUG)
            logging.getLogger("httpcore.http11").setLevel(logging.DEBUG)
            with pytest.raises(SafeEgressRedirectError):
                safe_request(
                    "POST",
                    f"https://alerts.example.test:{port}/redirect?bot=BOTSECRET123",
                    headers={"Authorization": "Bearer HEADERSECRET456"},
                    content=b"{}",
                    policy=pol,
                    ssl_context=trusted_ctx,
                )
        combined_logs = "\n".join(r.getMessage() for r in caplog.records)
        assert "SUPERSECRET999" not in combined_logs
        assert "BOTSECRET123" not in combined_logs
        assert "HEADERSECRET456" not in combined_logs

        # 5. Oversized response rejected.
        with pytest.raises(SafeEgressResponseTooLargeError):
            safe_request(
                "POST",
                f"https://alerts.example.test:{port}/large",
                content=b"{}",
                policy=SafeHttpPolicy(allow_local_address=True, max_response_bytes=512),
                ssl_context=trusted_ctx,
            )

        # 6. Monotonic total timeout enforced.
        with pytest.raises(SafeEgressTimeoutError):
            safe_request(
                "POST",
                f"https://alerts.example.test:{port}/slow",
                content=b"{}",
                policy=SafeHttpPolicy(
                    allow_local_address=True,
                    connect_timeout_s=2.0,
                    read_timeout_s=2.0,
                    total_timeout_s=0.5,
                ),
                ssl_context=trusted_ctx,
            )
    finally:
        server.shutdown()
        server.server_close()
