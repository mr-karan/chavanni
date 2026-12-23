"""Real ephemeral RSA-signed DKIM verification tests (RFC 6376)."""

from __future__ import annotations

import base64
from email.message import EmailMessage

import dkim
from chavanni_imap_cas.dkim_verify import verify_message_dkim
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def _generate_rsa_pair() -> tuple[bytes, bytes]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_der = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_b64 = base64.b64encode(pub_der).decode("ascii")
    txt_record = f"v=DKIM1; k=rsa; p={pub_b64}".encode("ascii")
    return priv_pem, txt_record


def _build_mime_email(from_hdr: str, *, pdf_bytes: bytes = b"%PDF-1.4\n%test\n") -> bytes:
    msg = EmailMessage()
    msg["From"] = from_hdr
    msg["To"] = "investor@example.com"
    msg["Subject"] = "Consolidated Account Statement"
    msg.set_content("Attached is your monthly CAS.")
    msg.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename="cas.pdf")
    return msg.as_bytes()


def _sign_email(
    raw_msg: bytes,
    *,
    priv_pem: bytes,
    domain: bytes,
    selector: bytes = b"s1",
    include_headers: list[bytes] | None = None,
    length: bool = False,
) -> bytes:
    hdrs = include_headers or [b"from", b"to", b"subject", b"mime-version", b"content-type"]
    sig = dkim.sign(
        raw_msg,
        selector=selector,
        domain=domain,
        privkey=priv_pem,
        include_headers=hdrs,
        length=length,
    )
    return sig + raw_msg


def test_valid_rsa_signed_aligned_email_passes() -> None:
    priv, txt = _generate_rsa_pair()
    raw = _build_mime_email("CAMS CAS <donotreply@camsonline.com>")
    signed = _sign_email(raw, priv_pem=priv, domain=b"camsonline.com")

    dns_map = {b"s1._domainkey.camsonline.com.": txt}
    res = verify_message_dkim(
        signed,
        allowed_senders=("@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res.passed is True
    assert res.from_domain == "camsonline.com"
    assert res.signing_domain == "camsonline.com"


def test_exact_domain_rule_does_not_authorize_subdomains_unless_explicit() -> None:
    priv, txt = _generate_rsa_pair()
    raw = _build_mime_email("alerts@mail.camsonline.com")
    signed = _sign_email(raw, priv_pem=priv, domain=b"camsonline.com")
    dns_map = {b"s1._domainkey.camsonline.com.": txt}

    # Exact @camsonline.com rejects subdomain mail.camsonline.com
    res_exact = verify_message_dkim(
        signed,
        allowed_senders=("@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res_exact.passed is False
    assert res_exact.reason == "sender_not_allowed"

    # Explicit *.camsonline.com allows subdomain alignment
    res_sub = verify_message_dkim(
        signed,
        allowed_senders=("*.camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res_sub.passed is True
    assert res_sub.from_domain == "mail.camsonline.com"
    assert res_sub.signing_domain == "camsonline.com"


def test_tampered_body_and_forged_from_and_evil_signature_fail() -> None:
    priv_cams, txt_cams = _generate_rsa_pair()
    priv_evil, txt_evil = _generate_rsa_pair()
    raw = _build_mime_email("donotreply@camsonline.com")
    signed = _sign_email(raw, priv_pem=priv_cams, domain=b"camsonline.com")
    dns_map = {
        b"s1._domainkey.camsonline.com.": txt_cams,
        b"s1._domainkey.evil.example.": txt_evil,
    }

    # Tampered body
    tampered = signed + b"\nextra-unsigned-bytes"
    res_tampered = verify_message_dkim(
        tampered,
        allowed_senders=("@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res_tampered.passed is False

    # Valid DKIM signature from evil.example on forged From: donotreply@camsonline.com
    evil_signed = _sign_email(raw, priv_pem=priv_evil, domain=b"evil.example")
    res_evil = verify_message_dkim(
        evil_signed,
        allowed_senders=("@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res_evil.passed is False
    assert res_evil.reason == "dkim_domain_unaligned"


def test_partial_body_length_tag_and_missing_from_or_mime_headers_rejected() -> None:
    priv, txt = _generate_rsa_pair()
    raw = _build_mime_email("donotreply@camsonline.com")
    dns_map = {b"s1._domainkey.camsonline.com.": txt}

    # Partial-body l= signature rejected
    signed_l = _sign_email(raw, priv_pem=priv, domain=b"camsonline.com", length=True)
    res_l = verify_message_dkim(
        signed_l,
        allowed_senders=("@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res_l.passed is False
    assert res_l.reason == "partial_body_signature_rejected"

    # Missing content-type in h= rejected
    signed_no_ct = _sign_email(
        raw,
        priv_pem=priv,
        domain=b"camsonline.com",
        include_headers=[b"from", b"to", b"subject", b"mime-version"],
    )
    res_no_ct = verify_message_dkim(
        signed_no_ct,
        allowed_senders=("@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res_no_ct.passed is False
    assert res_no_ct.reason == "content_type_not_signed"


def test_multiple_from_headers_rejected() -> None:
    priv, txt = _generate_rsa_pair()
    raw = b"From: donotreply@camsonline.com\r\nFrom: attacker@evil.example\r\nSubject: CAS\r\n\r\nhi"
    signed = _sign_email(raw, priv_pem=priv, domain=b"camsonline.com", include_headers=[b"from"])
    dns_map = {b"s1._domainkey.camsonline.com.": txt}
    res = verify_message_dkim(
        signed,
        allowed_senders=("@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: dns_map.get(name),
    )
    assert res.passed is False
    assert res.reason == "missing_or_multiple_from_headers"


def test_exact_mailbox_rule_passes_and_wildcard_rejects_ancestor_domains() -> None:
    """Regressions for MUST-FIX #5 Bug A (exact mailbox) and Bug B (ancestor signing domains)."""
    priv, txt = _generate_rsa_pair()

    # Bug A: Exact mailbox allow-list rule ("donotreply@camsonline.com") MUST pass when d=camsonline.com
    raw_exact = _build_mime_email("donotreply@camsonline.com")
    signed_exact = _sign_email(raw_exact, priv_pem=priv, domain=b"camsonline.com")
    res_exact = verify_message_dkim(
        signed_exact,
        allowed_senders=("donotreply@camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: txt if name == b"s1._domainkey.camsonline.com." else None,
    )
    assert res_exact.passed is True
    assert res_exact.signing_domain == "camsonline.com"

    # Bug B: Wildcard rule "*.mail.camsonline.com" MUST reject ancestor d=camsonline.com and d=co.in!
    raw_sub = _build_mime_email("alerts@sub.mail.camsonline.com")
    signed_parent = _sign_email(raw_sub, priv_pem=priv, domain=b"camsonline.com")
    res_parent = verify_message_dkim(
        signed_parent,
        allowed_senders=("*.mail.camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: txt if name == b"s1._domainkey.camsonline.com." else None,
    )
    assert res_parent.passed is False
    assert res_parent.reason == "dkim_domain_unaligned"

    raw_co_in = _build_mime_email("alerts@sub.mail.nsdl.co.in")
    signed_co_in = _sign_email(raw_co_in, priv_pem=priv, domain=b"co.in")
    res_co_in = verify_message_dkim(
        signed_co_in,
        allowed_senders=("*.mail.nsdl.co.in",),
        dnsfunc=lambda name, timeout=5.0: txt if name == b"s1._domainkey.co.in." else None,
    )
    assert res_co_in.passed is False
    assert res_co_in.reason == "dkim_domain_unaligned"

    # Signing domain within *.mail.camsonline.com (d=mail.camsonline.com) DOES pass!
    signed_ok = _sign_email(raw_sub, priv_pem=priv, domain=b"mail.camsonline.com")
    res_ok = verify_message_dkim(
        signed_ok,
        allowed_senders=("*.mail.camsonline.com",),
        dnsfunc=lambda name, timeout=5.0: txt if name == b"s1._domainkey.mail.camsonline.com." else None,
    )
    assert res_ok.passed is True
    assert res_ok.signing_domain == "mail.camsonline.com"


def test_transient_dns_error_surfaces_as_dkim_dns_error() -> None:
    from chavanni_imap_cas.dkim_verify import DkimDnsLookupError

    priv, _txt = _generate_rsa_pair()
    raw = _build_mime_email("donotreply@camsonline.com")
    signed = _sign_email(raw, priv_pem=priv, domain=b"camsonline.com")

    def failing_dns(_name: bytes, timeout: float = 5.0) -> bytes | None:
        raise DkimDnsLookupError("DNS timeout")

    res = verify_message_dkim(
        signed,
        allowed_senders=("@camsonline.com",),
        dnsfunc=failing_dns,
    )
    assert res.passed is False
    assert res.reason == "dkim_dns_error"
