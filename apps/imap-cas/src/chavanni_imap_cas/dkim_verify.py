"""Strict cryptographic DKIM verification and From-header alignment (RFC 6376)."""

from __future__ import annotations

import email
import email.policy
import email.utils
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import dkim
import dkim.util
import dns.exception
import dns.resolver

DnsLookupFn = Callable[..., bytes | None]

_MAILBOX_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


class DkimDnsLookupError(RuntimeError):
    """Raised on transient DNS resolution failures during DKIM lookup."""


@dataclass(frozen=True, slots=True)
class DkimVerificationResult:
    passed: bool
    from_address: str | None
    from_domain: str | None
    signing_domain: str | None
    reason: str


def extract_single_from_mailbox(raw_bytes: bytes) -> tuple[str | None, str | None, str | None]:
    """Extract the single valid `From` mailbox (ignoring display names and `Resent-From`).

    Returns `(address, domain, error_reason)`.
    """
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.compat32)
    from_headers = msg.get_all("From") or []
    if len(from_headers) != 1:
        return None, None, "missing_or_multiple_from_headers"
    addrs = email.utils.getaddresses(from_headers)
    if len(addrs) != 1:
        return None, None, "multiple_from_mailboxes"
    _display_name, raw_addr = addrs[0]
    addr = (raw_addr or "").strip().lower()
    if not addr or not _MAILBOX_RE.match(addr):
        return None, None, "malformed_from_mailbox"
    local, domain = addr.rsplit("@", 1)
    if not local or not domain:
        return None, None, "malformed_from_mailbox"
    return addr, domain.rstrip("."), None


def sender_matches_allowlist(
    from_address: str,
    from_domain: str,
    allowed_senders: Sequence[str],
) -> tuple[bool, bool]:
    """Check whether `from_address`/`from_domain` matches `allowed_senders`.

    Rules:
    - Exact mailbox: `donotreply@camsonline.com` -> exact address match only.
    - Exact domain: `@camsonline.com` or `camsonline.com` -> exact domain only (NO implicit subdomains).
    - Explicit subdomain rule: `*.camsonline.com` or `@*.camsonline.com` -> exact domain OR subdomain.

    Returns `(matched, subdomain_allowed)`.
    """
    addr = from_address.strip().lower()
    dom = from_domain.strip().lower().rstrip(".")
    for raw_rule in allowed_senders:
        rule = raw_rule.strip().lower().rstrip(".")
        if not rule:
            continue
        if rule.startswith("@*.") or rule.startswith("*."):
            base = rule.lstrip("@")[2:]
            if base and (dom == base or dom.endswith("." + base)):
                return True, True
        elif rule.startswith("@"):
            base = rule[1:]
            if base and dom == base:
                return True, False
        elif "@" in rule:
            if addr == rule:
                return True, False
        else:
            if dom == rule:
                return True, False
    return False, False


def _domain_within_base(domain: str, base: str) -> bool:
    return bool(base) and (domain == base or domain.endswith("." + base))


def _allowlist_authorizes_signing_domain(
    from_address: str,
    from_domain: str,
    signing_domain: str,
    allowed_senders: Sequence[str],
) -> bool:
    """True iff at least one allow-list rule matches BOTH `from_*` and `signing_domain`.

    - Exact mailbox (`user@example.com`) or exact domain (`@example.com` / `example.com`):
      requires exact `signing_domain == from_domain`.
    - Explicit subdomain rule (`*.base.example` / `@*.base.example`):
      requires BOTH `from_domain` and `signing_domain` to be `base.example` or a subdomain of
      `base.example`, AND `from_domain == signing_domain or from_domain.endswith("." + signing_domain)`.
    """
    addr = from_address.strip().lower()
    fdom = from_domain.strip().lower().rstrip(".")
    sdom = signing_domain.strip().lower().rstrip(".")
    if not fdom or not sdom:
        return False
    for raw_rule in allowed_senders:
        rule = raw_rule.strip().lower().rstrip(".")
        if not rule:
            continue
        if rule.startswith("@*.") or rule.startswith("*."):
            base = rule.lstrip("@")[2:]
            if (
                _domain_within_base(fdom, base)
                and _domain_within_base(sdom, base)
                and (fdom == sdom or fdom.endswith("." + sdom))
            ):
                return True
        elif rule.startswith("@"):
            base = rule[1:]
            if base and fdom == base and sdom == fdom:
                return True
        elif "@" in rule:
            if addr == rule and sdom == fdom:
                return True
        else:
            if fdom == rule and sdom == fdom:
                return True
    return False


def _default_dns_lookup(name: bytes, timeout: float = 5.0) -> bytes | None:
    """Resolve a DKIM TXT record using dnspython with a bounded timeout."""
    qname = name.decode("ascii", errors="ignore").rstrip(".")
    resolver = dns.resolver.Resolver()
    resolver.lifetime = timeout
    try:
        answers = resolver.resolve(qname, "TXT")
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return None
    except (dns.resolver.LifetimeTimeout, dns.resolver.NoNameservers, dns.exception.Timeout, OSError) as exc:
        raise DkimDnsLookupError("Transient DNS failure during DKIM lookup.") from exc
    except Exception:  # noqa: BLE001
        return None
    for rdata in answers:
        parts = getattr(rdata, "strings", None)
        if parts:
            return b"".join(parts)
    return None


def _parse_dkim_signature_tags(raw_sig_value: bytes) -> dict[bytes, bytes] | None:
    try:
        return dkim.util.parse_tag_value(raw_sig_value)
    except Exception:  # noqa: BLE001
        return None


def verify_message_dkim(
    raw_bytes: bytes,
    *,
    allowed_senders: Sequence[str],
    dnsfunc: DnsLookupFn | None = None,
) -> DkimVerificationResult:
    """Cryptographically verify raw RFC 5322 bytes against DKIM + strict From/MIME/allowlist rules."""
    from_addr, from_domain, err = extract_single_from_mailbox(raw_bytes)
    if err or not from_addr or not from_domain:
        return DkimVerificationResult(
            passed=False,
            from_address=from_addr,
            from_domain=from_domain,
            signing_domain=None,
            reason=err or "invalid_from",
        )

    matched, _subdomain_allowed = sender_matches_allowlist(from_addr, from_domain, allowed_senders)
    if not matched:
        return DkimVerificationResult(
            passed=False,
            from_address=from_addr,
            from_domain=from_domain,
            signing_domain=None,
            reason="sender_not_allowed",
        )

    msg = email.message_from_bytes(raw_bytes, policy=email.policy.compat32)
    has_content_type = bool(msg.get_all("Content-Type"))
    has_mime_version = bool(msg.get_all("MIME-Version"))

    try:
        verifier = dkim.DKIM(raw_bytes)
    except Exception:  # noqa: BLE001
        return DkimVerificationResult(
            passed=False,
            from_address=from_addr,
            from_domain=from_domain,
            signing_domain=None,
            reason="dkim_init_failed",
        )

    sig_headers = [
        value for name, value in verifier.headers if name.lower() == b"dkim-signature"
    ]
    if not sig_headers:
        return DkimVerificationResult(
            passed=False,
            from_address=from_addr,
            from_domain=from_domain,
            signing_domain=None,
            reason="no_dkim_signature",
        )

    lookup = dnsfunc or _default_dns_lookup
    last_reason = "dkim_verify_failed"

    for idx, raw_sig in enumerate(sig_headers):
        tags = _parse_dkim_signature_tags(raw_sig)
        if not tags:
            last_reason = "malformed_dkim_signature"
            continue

        # Reject partial-body `l=` signatures (RFC 6376 section 8.2).
        if b"l" in tags:
            last_reason = "partial_body_signature_rejected"
            continue

        raw_d = tags.get(b"d", b"").strip().lower().rstrip(b".")
        try:
            signing_domain = raw_d.decode("ascii")
        except UnicodeDecodeError:
            last_reason = "malformed_dkim_domain"
            continue
        if not signing_domain:
            last_reason = "missing_dkim_domain"
            continue

        # Bind `d=` alignment and allow-list scope directly to THIS signature.
        if not _allowlist_authorizes_signing_domain(
            from_addr, from_domain, signing_domain, allowed_senders
        ):
            last_reason = "dkim_domain_unaligned"
            continue

        # Check `h=` signed header list on THIS signature.
        signed_headers = {
            h.strip().lower()
            for h in tags.get(b"h", b"").split(b":")
            if h.strip()
        }
        if b"from" not in signed_headers:
            last_reason = "from_header_not_signed"
            continue
        if has_content_type and b"content-type" not in signed_headers:
            last_reason = "content_type_not_signed"
            continue
        if has_mime_version and b"mime-version" not in signed_headers:
            last_reason = "mime_version_not_signed"
            continue

        # Cryptographically verify THIS exact signature index.
        try:
            ok = bool(verifier.verify(idx=idx, dnsfunc=lookup))
        except DkimDnsLookupError:
            last_reason = "dkim_dns_error"
            continue
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            return DkimVerificationResult(
                passed=True,
                from_address=from_addr,
                from_domain=from_domain,
                signing_domain=signing_domain,
                reason="ok",
            )
        last_reason = "dkim_signature_invalid"

    return DkimVerificationResult(
        passed=False,
        from_address=from_addr,
        from_domain=from_domain,
        signing_domain=None,
        reason=last_reason,
    )
