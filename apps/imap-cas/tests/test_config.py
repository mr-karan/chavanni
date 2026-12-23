"""Tests for config loading, 0600 permission checks, URL validation, and log redaction."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest
from chavanni_imap_cas.cli import build_parser
from chavanni_imap_cas.config import (
    ConfigError,
    RedactingFilter,
    load_config,
    validate_chavanni_url,
)


def _write_cfg(tmp_path: Path, body: str, mode: int = 0o600) -> Path:
    p = tmp_path / "imap-cas.toml"
    p.write_text(body, encoding="utf-8")
    os.chmod(p, mode)
    return p


def test_refuses_world_and_group_readable_config(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        """
[chavanni]
url = "http://127.0.0.1:8787"
token = "chv_test_secret_123456"
[imap]
host = "imap.example.com"
username = "user@example.com"
password = "app-password"
""",
        mode=0o644,
    )
    with pytest.raises(ConfigError, match="world-accessible"):
        load_config(cfg_path)

    os.chmod(cfg_path, 0o640)
    with pytest.raises(ConfigError, match="group-accessible"):
        load_config(cfg_path)

    # With allow_group_read, 0640 is permitted (e.g. Docker secret mount), but 0644 is still refused.
    cfg = load_config(cfg_path, allow_group_read=True)
    assert cfg.imap_host == "imap.example.com"
    os.chmod(cfg_path, 0o644)
    with pytest.raises(ConfigError, match="world-accessible"):
        load_config(cfg_path, allow_group_read=True)


def test_url_validation_rejects_non_loopback_http_and_credentials() -> None:
    assert validate_chavanni_url("https://chavanni.example.com/") == "https://chavanni.example.com"
    assert validate_chavanni_url("http://127.0.0.1:8787") == "http://127.0.0.1:8787"
    assert validate_chavanni_url("http://localhost:8787") == "http://localhost:8787"

    with pytest.raises(ConfigError, match="plain http://"):
        validate_chavanni_url("http://chavanni.example.com")

    assert (
        validate_chavanni_url("http://chavanni.example.com", allow_insecure_http=True)
        == "http://chavanni.example.com"
    )

    with pytest.raises(ConfigError, match="embedded credentials"):
        validate_chavanni_url("https://user:pass@chavanni.example.com")

    with pytest.raises(ConfigError, match="query parameters"):
        validate_chavanni_url("https://chavanni.example.com?token=chv_abc")


def test_cli_exposes_no_secret_flags() -> None:
    parser = build_parser()
    option_strings = {opt for action in parser._actions for opt in action.option_strings}
    assert "--token" not in option_strings
    assert "--password" not in option_strings
    assert "--imap-password" not in option_strings


def test_log_redacting_filter_scrubs_tokens_pans_and_passwords() -> None:
    flt = RedactingFilter(secrets=("my-super-imap-pass",))
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Token chv_abcdef1234567890 PAN ABCDE1234F pw my-super-imap-pass",
        args=(),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    assert "chv_abcdef1234567890" not in rec.msg
    assert "ABCDE1234F" not in rec.msg
    assert "my-super-imap-pass" not in rec.msg
