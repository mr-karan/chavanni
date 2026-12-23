"""Shared safe-egress HTTPS helper for outbound webhooks and future delivery plugins (#214, #218).

Guarantees:
- HTTPS only (unconditionally, even when `allow_local_address=True`).
- Single canonical URL/authority parse (no double-parse target drift); rejects userinfo, control
  characters, IPv6 zone IDs, and caller-controlled hop-by-hop/Host transport headers.
- Single `socket.getaddrinfo()` resolution per attempt; validates EVERY returned IP (fail-closed on
  mixed public+private RRsets), unwraps IPv4-mapped IPv6, rejects nonzero IPv6 scope IDs, and
  connects directly to the validated numeric sockaddr (eliminates DNS-rebinding TOCTOU).
- Keeps original hostname for `Host` (including bracketed IPv6 and nondefault ports) and TLS SNI /
  X.509 verification (`ssl.CERT_REQUIRED`, `check_hostname=True`, `trust_env=False`, `proxy=None`).
- Refuses all HTTP 3xx redirects.
- Enforces a single monotonic total deadline across DNS, connect, TLS, write, and response read,
  plus a strict `max_response_bytes` cap.
- Suppresses `httpcore`/`httpx` transport debug logs during egress calls so URLs, headers, and
  redirect `Location` values never leak even at DEBUG log level.
- Maps all failures to allowlisted error codes and fixed safe messages (never raw URLs/bodies).
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import ssl
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

# Always-refused IP networks, even when `allow_local_address=True`.
_ALWAYS_REFUSED_V4: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("0.0.0.0/8"),  # Unspecified / "this network"
    ipaddress.IPv4Network("169.254.0.0/16"),  # Link-local (includes cloud IMDS 169.254.169.254/32)
    ipaddress.IPv4Network("192.0.0.0/24"),  # IETF protocol assignments
    ipaddress.IPv4Network("192.0.2.0/24"),  # TEST-NET-1 documentation
    ipaddress.IPv4Network("192.88.99.0/24"),  # Deprecated 6to4 relay
    ipaddress.IPv4Network("198.18.0.0/15"),  # Benchmarking
    ipaddress.IPv4Network("198.51.100.0/24"),  # TEST-NET-2 documentation
    ipaddress.IPv4Network("203.0.113.0/24"),  # TEST-NET-3 documentation
    ipaddress.IPv4Network("224.0.0.0/4"),  # Multicast
    ipaddress.IPv4Network("240.0.0.0/4"),  # Reserved / broadcast (includes 255.255.255.255/32)
)

_ALWAYS_REFUSED_V6: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::/128"),  # Unspecified
    ipaddress.IPv6Network("::ffff:0:0/96"),  # IPv4-mapped (unwrapped above, defense in depth)
    ipaddress.IPv6Network("::ffff:0:0:0/96"),  # SIIT IPv4-translated (RFC 2765)
    ipaddress.IPv6Network("64:ff9b::/96"),  # NAT64 well-known prefix
    ipaddress.IPv6Network("64:ff9b:1::/48"),  # NAT64 local-use prefix
    ipaddress.IPv6Network("100::/64"),  # Discard-only
    ipaddress.IPv6Network("2001:db8::/32"),  # Documentation
    ipaddress.IPv6Network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
    ipaddress.IPv6Network("fe80::/10"),  # Link-local
    ipaddress.IPv6Network("fec0::/10"),  # Deprecated site-local
    ipaddress.IPv6Network("ff00::/8"),  # Multicast
)

# Networks allowed ONLY when `allow_local_address=True` (loopback, RFC1918 LAN, ULA, CGNAT/Tailscale).
_ALLOWED_LOCAL_V4: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),  # privacy-scan: allow
    ipaddress.IPv4Network("172.16.0.0/12"),  # privacy-scan: allow
    ipaddress.IPv4Network("192.168.0.0/16"),  # privacy-scan: allow
    ipaddress.IPv4Network("100.64.0.0/10"),  # privacy-scan: allow
)

_ALLOWED_LOCAL_V6: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("fc00::/7"),
)

_IPV4_COMPAT_V6 = ipaddress.IPv6Network("::/96")
_LOOPBACK_V6 = ipaddress.IPv6Address("::1")

_FORBIDDEN_CALLER_HEADERS: frozenset[str] = frozenset(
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
    }
)

_SUPPRESS_LOCAL = threading.local()  # privacy-scan: allow
_TRANSPORT_LOGGERS: tuple[str, ...] = (
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
    "httpx",
)
_FILTER_INSTALLED = False
_FILTER_LOCK = threading.Lock()


class _EgressLogSuppressFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(_SUPPRESS_LOCAL, "active", False)


def _ensure_transport_log_filter() -> None:
    global _FILTER_INSTALLED
    if _FILTER_INSTALLED:
        return
    with _FILTER_LOCK:
        if _FILTER_INSTALLED:
            return
        flt = _EgressLogSuppressFilter()
        for name in _TRANSPORT_LOGGERS:
            logging.getLogger(name).addFilter(flt)
        _FILTER_INSTALLED = True


@contextmanager
def _suppress_transport_logs():
    _ensure_transport_log_filter()
    prev = getattr(_SUPPRESS_LOCAL, "active", False)
    _SUPPRESS_LOCAL.active = True
    try:
        yield
    finally:
        _SUPPRESS_LOCAL.active = prev


class SafeEgressError(RuntimeError):
    """Base error for safe-egress HTTP failures with allowlisted code and fixed safe message."""

    def __init__(self, code: str, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.safe_message = message
        self.transient = transient


class SafeEgressPolicyError(SafeEgressError):
    """URL, header, or resolved IP violated egress policy (permanent failure)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, transient=False)


class SafeEgressRedirectError(SafeEgressPolicyError):
    """Remote server returned an HTTP 3xx redirect (permanent failure)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(
            "redirect_refused",
            f"Blocked: webhook endpoint returned an HTTP {status_code} redirect, which is refused.",
        )
        self.status_code = status_code


class SafeEgressTlsError(SafeEgressError):
    """TLS handshake or certificate verification failed (permanent failure)."""

    def __init__(self, message: str = "TLS certificate verification failed.") -> None:
        super().__init__("tls_error", message, transient=False)


class SafeEgressTimeoutError(SafeEgressError):
    """DNS, connect, TLS, write, or read exceeded timeout (transient failure)."""

    def __init__(self, message: str = "Webhook request timed out.") -> None:
        super().__init__("timeout", message, transient=True)


class SafeEgressNetworkError(SafeEgressError):
    """DNS resolution or TCP connection failed (transient failure)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, transient=True)


class SafeEgressResponseTooLargeError(SafeEgressError):
    """Response body exceeded `max_response_bytes`."""

    def __init__(self) -> None:
        super().__init__(
            "response_too_large",
            "Webhook response exceeded maximum allowed size.",
            transient=False,
        )


@dataclass(frozen=True, slots=True)
class SafeHttpPolicy:
    allow_local_address: bool = False
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 10.0
    write_timeout_s: float = 10.0
    total_timeout_s: float = 15.0
    max_response_bytes: int = 65_536
    allowed_methods: frozenset[str] = frozenset({"POST", "PUT"})


@dataclass(frozen=True, slots=True)
class ValidatedUrl:
    scheme: str
    ascii_host: str
    is_ipv6_literal: bool
    port: int
    host_header: str
    target_bytes: bytes
    authority_key: str  # canonical "host:port" for consent binding

    def to_httpcore_url(self) -> httpcore.URL:
        return httpcore.URL(
            scheme=b"https",
            host=self.ascii_host.encode("ascii"),
            port=self.port,
            target=self.target_bytes,
        )


@dataclass(frozen=True, slots=True)
class SafeHttpResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def parse_and_validate_egress_url(url: str) -> ValidatedUrl:
    """Parse and validate an outbound HTTPS URL once into canonical components."""
    if not isinstance(url, str) or not url.strip():
        raise SafeEgressPolicyError("invalid_url", "Webhook URL must be a non-empty HTTPS URL.")
    if url != url.strip():
        raise SafeEgressPolicyError("invalid_url", "Webhook URL must not have leading or trailing whitespace.")
    if _has_control_chars(url):
        raise SafeEgressPolicyError("invalid_url", "Webhook URL contains invalid control characters.")

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise SafeEgressPolicyError("invalid_url", "Webhook URL is malformed.") from exc

    if parsed.scheme.lower() != "https":
        raise SafeEgressPolicyError("https_required", "Webhook URL must use https://.")
    if not parsed.netloc:
        raise SafeEgressPolicyError("invalid_url", "Webhook URL is missing a host.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SafeEgressPolicyError("userinfo_refused", "Webhook URL must not contain credentials (userinfo).")
    if parsed.fragment:
        raise SafeEgressPolicyError("invalid_url", "Webhook URL must not contain a fragment (#...).")

    # Split host and port cleanly from netloc without re-parsing the whole URL later.
    netloc = parsed.netloc
    if "%" in netloc:
        raise SafeEgressPolicyError("invalid_host", "Webhook host must not contain percent-encoding or IPv6 zone IDs.")

    is_ipv6 = False
    raw_port: int | None = None
    if netloc.startswith("["):
        end_bracket = netloc.find("]")
        if end_bracket == -1:
            raise SafeEgressPolicyError("invalid_host", "Webhook IPv6 host is malformed.")
        raw_host = netloc[1:end_bracket]
        rest = netloc[end_bracket + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                raise SafeEgressPolicyError("invalid_port", "Webhook URL port is invalid.")
            raw_port = int(rest[1:])
        try:
            ip_obj = ipaddress.IPv6Address(raw_host)
        except ValueError as exc:
            raise SafeEgressPolicyError("invalid_host", "Webhook IPv6 address is invalid.") from exc
        ascii_host = ip_obj.compressed
        is_ipv6 = True
    else:
        if ":" in netloc:
            raw_host, port_str = netloc.rsplit(":", 1)
            if not port_str.isdigit():
                raise SafeEgressPolicyError("invalid_port", "Webhook URL port is invalid.")
            raw_port = int(port_str)
        else:
            raw_host = netloc
        if not raw_host:
            raise SafeEgressPolicyError("invalid_host", "Webhook URL is missing a host.")
        if any(ch.isspace() or ch in "/\\?#" for ch in raw_host):
            raise SafeEgressPolicyError("invalid_host", "Webhook host contains invalid characters.")
        try:
            ip4 = ipaddress.IPv4Address(raw_host)
            ascii_host = str(ip4)
        except ValueError:
            try:
                ascii_host = raw_host.encode("idna").decode("ascii").lower().rstrip(".")
            except UnicodeError as exc:
                raise SafeEgressPolicyError("invalid_host", "Webhook hostname is invalid.") from exc
            if not ascii_host or ".." in ascii_host or ascii_host.startswith("."):
                raise SafeEgressPolicyError("invalid_host", "Webhook hostname is invalid.") from None

    port = 443 if raw_port is None else raw_port
    if not (1 <= port <= 65535):
        raise SafeEgressPolicyError("invalid_port", "Webhook URL port must be between 1 and 65535.")

    if is_ipv6:
        host_header = f"[{ascii_host}]" if port == 443 else f"[{ascii_host}]:{port}"
        authority_key = f"[{ascii_host}]:{port}"
    else:
        host_header = ascii_host if port == 443 else f"{ascii_host}:{port}"
        authority_key = f"{ascii_host}:{port}"

    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    target = f"{path}?{parsed.query}" if parsed.query else path
    try:
        target_bytes = target.encode("ascii")
    except UnicodeEncodeError as exc:
        raise SafeEgressPolicyError("invalid_url", "Webhook URL path/query must be ASCII.") from exc

    return ValidatedUrl(
        scheme="https",
        ascii_host=ascii_host,
        is_ipv6_literal=is_ipv6,
        port=port,
        host_header=host_header,
        target_bytes=target_bytes,
        authority_key=authority_key,
    )


def _classify_ip(ip_str: str, *, allow_local_address: bool) -> None:
    if "%" in ip_str:
        raise SafeEgressPolicyError("ip_refused", "Blocked: IPv6 zone identifiers are not allowed.")
    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise SafeEgressPolicyError("ip_refused", "Blocked: resolved address is not a valid IP.") from exc

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if isinstance(ip, ipaddress.IPv4Address):
        for net in _ALWAYS_REFUSED_V4:
            if ip in net:
                raise SafeEgressPolicyError(
                    "ip_refused",
                    "Blocked: destination resolves to a disallowed network address.",
                )
        if not allow_local_address:
            if not ip.is_global:
                raise SafeEgressPolicyError(
                    "local_address_refused",
                    "Blocked: destination resolves to a private or local IP address. "
                    "Enable 'Allow local address' to allow private LAN/loopback/Tailscale endpoints.",
                )
            return
        if ip.is_global or any(ip in net for net in _ALLOWED_LOCAL_V4):
            return
        raise SafeEgressPolicyError(
            "ip_refused",
            "Blocked: destination resolves to a disallowed network address.",
        )

    # IPv6
    if ip in _IPV4_COMPAT_V6 and ip != _LOOPBACK_V6:
        raise SafeEgressPolicyError(
            "ip_refused",
            "Blocked: destination resolves to a disallowed network address.",
        )
    for net in _ALWAYS_REFUSED_V6:
        if ip in net:
            raise SafeEgressPolicyError(
                "ip_refused",
                "Blocked: destination resolves to a disallowed network address.",
            )
    if not allow_local_address:
        if not ip.is_global:
            raise SafeEgressPolicyError(
                "local_address_refused",
                "Blocked: destination resolves to a private or local IP address. "
                "Enable 'Allow local address' to allow private LAN/loopback/Tailscale endpoints.",
            )
        return
    if ip.is_global or any(ip in net for net in _ALLOWED_LOCAL_V6):
        return
    raise SafeEgressPolicyError(
        "ip_refused",
        "Blocked: destination resolves to a disallowed network address.",
    )


def _getaddrinfo_with_timeout(
    host: str,
    port: int,
    timeout_s: float | None,
) -> list[Any]:
    if timeout_s is None:
        return socket.getaddrinfo(
            host, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP
        )
    if timeout_s <= 0:
        raise SafeEgressTimeoutError("Webhook DNS lookup timed out.")

    result_box: list[Any] = []
    err_box: list[BaseException] = []
    done = threading.Event()

    def _lookup() -> None:
        try:
            result_box.append(
                socket.getaddrinfo(
                    host, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP
                )
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            err_box.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=_lookup, name="egress-dns", daemon=True)
    t.start()
    if not done.wait(timeout=timeout_s):
        raise SafeEgressTimeoutError("Webhook DNS lookup timed out.")
    if err_box:
        raise err_box[0]
    return result_box[0]


def resolve_and_validate_addresses(
    validated: ValidatedUrl,
    *,
    allow_local_address: bool,
    timeout_s: float | None = None,
) -> list[tuple[int, int, int, tuple[Any, ...]]]:
    """Resolve hostname once (bounded by timeout_s) and validate EVERY returned address (fail-closed)."""
    try:
        infos = _getaddrinfo_with_timeout(validated.ascii_host, validated.port, timeout_s)
    except SafeEgressTimeoutError:
        raise
    except socket.gaierror as exc:
        raise SafeEgressNetworkError(
            "dns_failed",
            "Could not resolve webhook hostname.",
        ) from exc
    except OSError as exc:
        raise SafeEgressNetworkError(
            "dns_failed",
            "Could not resolve webhook hostname.",
        ) from exc

    if not infos:
        raise SafeEgressNetworkError("dns_failed", "Webhook hostname resolved to no addresses.")

    validated_targets: list[tuple[int, int, int, tuple[Any, ...]]] = []
    seen: set[tuple[int, tuple[Any, ...]]] = set()
    for family, socktype, proto, _canonname, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise SafeEgressPolicyError(
                "ip_refused",
                "Blocked: destination resolved to an unsupported address family.",
            )
        if family == socket.AF_INET6 and len(sockaddr) >= 4 and sockaddr[3] != 0:
            raise SafeEgressPolicyError(
                "ip_refused",
                "Blocked: scoped IPv6 addresses are not allowed.",
            )
        ip_str = str(sockaddr[0])
        _classify_ip(ip_str, allow_local_address=allow_local_address)
        key = (family, sockaddr)
        if key not in seen:
            seen.add(key)
            validated_targets.append((family, socktype, proto, sockaddr))
    return validated_targets


def _validate_and_build_headers(
    validated: ValidatedUrl,
    caller_headers: Mapping[str, str | bytes] | None,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = [(b"Host", validated.host_header.encode("ascii"))]
    if not caller_headers:
        return out
    for raw_k, raw_v in caller_headers.items():
        if not isinstance(raw_k, str) or not raw_k.strip():
            raise SafeEgressPolicyError("invalid_header", "Webhook header name is invalid.")
        if _has_control_chars(raw_k):
            raise SafeEgressPolicyError("invalid_header", "Webhook header name contains control characters.")
        if raw_k.lower() in _FORBIDDEN_CALLER_HEADERS:
            raise SafeEgressPolicyError(
                "forbidden_header",
                f"Header '{raw_k}' is managed internally and cannot be overridden.",
            )
        try:
            k_bytes = raw_k.encode("ascii")
        except UnicodeEncodeError as exc:
            raise SafeEgressPolicyError("invalid_header", "Webhook header name must be ASCII.") from exc

        if isinstance(raw_v, bytes):
            if b"\r" in raw_v or b"\n" in raw_v or b"\x00" in raw_v:
                raise SafeEgressPolicyError("invalid_header", "Webhook header value contains control characters.")
            v_bytes = raw_v
        elif isinstance(raw_v, str):
            if _has_control_chars(raw_v):
                raise SafeEgressPolicyError("invalid_header", "Webhook header value contains control characters.")
            try:
                v_bytes = raw_v.encode("ascii")
            except UnicodeEncodeError as exc:
                raise SafeEgressPolicyError(
                    "invalid_header",
                    "Webhook header value must be ASCII or RFC 2047 encoded.",
                ) from exc
        else:
            raise SafeEgressPolicyError("invalid_header", "Webhook header value is invalid.")
        out.append((k_bytes, v_bytes))
    return out


# Isolated adapter for httpcore's private SyncStream so any future httpcore change is localized here.
def _make_sync_stream(sock: socket.socket) -> httpcore.NetworkStream:
    from httpcore._backends.sync import SyncStream

    return SyncStream(sock)


class _DeadlineSyncStream(httpcore.NetworkStream):
    """Wraps an httpcore NetworkStream so every I/O and TLS step respects one monotonic deadline."""

    def __init__(
        self,
        inner: httpcore.NetworkStream,
        *,
        deadline: float,
        tls_error_sink: list[BaseException],
    ) -> None:
        self._inner = inner
        self._deadline = deadline
        self._tls_error_sink = tls_error_sink

    def _remaining(self, op_timeout: float | None, *, exc_cls: type[Exception]) -> float:
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise exc_cls("total deadline exceeded")
        if op_timeout is None:
            return rem
        return min(rem, max(0.001, float(op_timeout)))

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        eff = self._remaining(timeout, exc_cls=httpcore.ReadTimeout)
        return self._inner.read(max_bytes, timeout=eff)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        eff = self._remaining(timeout, exc_cls=httpcore.WriteTimeout)
        self._inner.write(buffer, timeout=eff)

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        eff = self._remaining(timeout, exc_cls=httpcore.ConnectTimeout)
        try:
            tls_stream = self._inner.start_tls(
                ssl_context=ssl_context,
                server_hostname=server_hostname,
                timeout=eff,
            )
        except Exception as exc:
            # Record TLS failures before httpcore wraps them in ConnectError with __cause__=None.
            if isinstance(exc, ssl.SSLError) or isinstance(exc.__cause__, ssl.SSLError) or (
                isinstance(exc, httpcore.ConnectError)
                and ("SSL" in str(exc) or "CERTIFICATE" in str(exc).upper() or "TLS" in str(exc).upper())
            ):
                self._tls_error_sink.append(exc)
            raise
        return _DeadlineSyncStream(
            tls_stream,
            deadline=self._deadline,
            tls_error_sink=self._tls_error_sink,
        )

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _PinnedIPNetworkBackend(httpcore.NetworkBackend):
    """Connects directly to pre-validated numeric socket addresses with zero extra DNS lookups."""

    def __init__(
        self,
        *,
        expected_host: str,
        expected_port: int,
        targets: list[tuple[int, int, int, tuple[Any, ...]]],
        deadline: float,
        tls_error_sink: list[BaseException],
    ) -> None:
        self._expected_host = expected_host
        self._expected_port = expected_port
        self._targets = targets
        self._deadline = deadline
        self._tls_error_sink = tls_error_sink

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        if host != self._expected_host or port != self._expected_port:
            raise SafeEgressPolicyError(
                "authority_mismatch",
                "Blocked: connection target did not match validated authority.",
            )
        last_err: OSError | None = None
        saw_timeout = False
        for family, socktype, proto, sockaddr in self._targets:
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise httpcore.ConnectTimeout("total deadline exceeded")
            eff = rem if timeout is None else min(rem, max(0.001, float(timeout)))
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(eff)
                sock.connect(sockaddr)
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                return _DeadlineSyncStream(
                    _make_sync_stream(sock),
                    deadline=self._deadline,
                    tls_error_sink=self._tls_error_sink,
                )
            except TimeoutError as exc:
                sock.close()
                last_err = exc
                saw_timeout = True
                continue
            except OSError as exc:
                sock.close()
                last_err = exc
                continue
        if saw_timeout:
            raise httpcore.ConnectTimeout("connect timed out") from last_err
        raise httpcore.ConnectError("could not connect to any validated address") from last_err

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        raise SafeEgressPolicyError("unix_socket_refused", "Unix sockets are not allowed.")

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _default_ssl_context() -> ssl.SSLContext:
    # trust_env=False ignores SSL_CERT_FILE/SSL_CERT_DIR and uses certifi's CA bundle.
    ctx = httpx.create_ssl_context(verify=True, trust_env=False)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def safe_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str | bytes] | None = None,
    content: bytes | None = None,
    policy: SafeHttpPolicy | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> SafeHttpResponse:
    """Execute a single safe-egress HTTPS request with IP pinning, TLS SNI, and no redirects."""
    pol = policy or SafeHttpPolicy()
    upper_method = method.upper().strip()
    if upper_method not in pol.allowed_methods:
        raise SafeEgressPolicyError(
            "method_refused",
            f"HTTP method '{upper_method}' is not allowed.",
        )

    deadline = time.monotonic() + max(0.5, float(pol.total_timeout_s))
    validated = parse_and_validate_egress_url(url)
    req_headers = _validate_and_build_headers(validated, headers)
    targets = resolve_and_validate_addresses(
        validated,
        allow_local_address=pol.allow_local_address,
        timeout_s=min(pol.connect_timeout_s, max(0.001, deadline - time.monotonic())),
    )

    if time.monotonic() >= deadline:
        raise SafeEgressTimeoutError()

    tls_errors: list[BaseException] = []
    backend = _PinnedIPNetworkBackend(
        expected_host=validated.ascii_host,
        expected_port=validated.port,
        targets=targets,
        deadline=deadline,
        tls_error_sink=tls_errors,
    )
    ctx = ssl_context if ssl_context is not None else _default_ssl_context()

    def _rem(cap: float) -> float:
        return max(0.001, min(cap, deadline - time.monotonic()))

    timeouts = {
        "connect": _rem(pol.connect_timeout_s),
        "read": _rem(pol.read_timeout_s),
        "write": _rem(pol.write_timeout_s),
        "pool": _rem(pol.connect_timeout_s),
    }

    with _suppress_transport_logs():
        try:
            with httpcore.ConnectionPool(
                ssl_context=ctx,
                proxy=None,
                max_connections=1,
                max_keepalive_connections=0,
                http1=True,
                http2=False,
                retries=0,
                network_backend=backend,
            ) as pool:
                with pool.stream(
                    method=upper_method.encode("ascii"),
                    url=validated.to_httpcore_url(),
                    headers=req_headers,
                    content=content,
                    extensions={"timeout": timeouts},
                ) as resp:
                    status = int(resp.status)
                    if 300 <= status < 400:
                        raise SafeEgressRedirectError(status)

                    resp_headers: dict[str, str] = {}
                    for hk, hv in resp.headers:
                        k_str = hk.decode("latin-1").lower()
                        v_str = hv.decode("latin-1")
                        resp_headers[k_str] = v_str

                    chunks: list[bytes] = []
                    total_bytes = 0
                    for chunk in resp.iter_stream():
                        if time.monotonic() > deadline:
                            raise SafeEgressTimeoutError()
                        total_bytes += len(chunk)
                        if total_bytes > pol.max_response_bytes:
                            raise SafeEgressResponseTooLargeError()
                        chunks.append(chunk)

                    return SafeHttpResponse(
                        status_code=status,
                        headers=resp_headers,
                        body=b"".join(chunks),
                    )
        except SafeEgressError:
            raise
        except (httpcore.ConnectTimeout, httpcore.ReadTimeout, httpcore.WriteTimeout, httpcore.PoolTimeout, TimeoutError) as exc:
            raise SafeEgressTimeoutError() from exc
        except (httpcore.ConnectError, ssl.SSLError) as exc:
            if tls_errors or isinstance(exc, ssl.SSLError):
                raise SafeEgressTlsError() from exc
            raise SafeEgressNetworkError(
                "connect_failed",
                "Could not connect to webhook server.",
            ) from exc
        except (httpcore.RemoteProtocolError, httpcore.LocalProtocolError, httpcore.ReadError, httpcore.WriteError) as exc:
            if tls_errors:
                raise SafeEgressTlsError() from exc
            raise SafeEgressNetworkError(
                "protocol_error",
                "Webhook connection failed with a protocol error.",
            ) from exc
        except Exception as exc:
            if tls_errors:
                raise SafeEgressTlsError() from exc
            raise SafeEgressNetworkError(
                "transport_error",
                "Webhook request failed.",
            ) from exc
