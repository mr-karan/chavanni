"""CLI entrypoint for `chavanni-imap-cas`. Never accepts secret flags on argv."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from chavanni_imap_cas.config import (
    DEFAULT_POLL_SECONDS,
    ConfigError,
    RedactingFilter,
    load_config,
)
from chavanni_imap_cas.runner import run_once, run_watch


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chavanni-imap-cas",
        description=(
            "Read-only IMAP fetcher that verifies DKIM signatures on CAS statement emails and "
            "submits PDF attachments to Chavanni (/api/ext/submit/file)."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to a private 0600 TOML configuration file (credentials never accepted as CLI flags).",
    )
    parser.add_argument(
        "--allow-group-read",
        action="store_true",
        help="Allow 0640 group-readable mounted secret files (world-readable files are always refused).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="Run a single scan cycle and exit (default).",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        help="Poll continuously on an interval.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=DEFAULT_POLL_SECONDS,
        help=f"Seconds between scans in --watch mode (default {DEFAULT_POLL_SECONDS}, minimum 60).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.watch and args.poll_seconds < 60:
        print("Error: --poll-seconds must be at least 60.", file=sys.stderr)
        return 2

    try:
        cfg = load_config(args.config, allow_group_read=bool(args.allow_group_read))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    handler = logging.StreamHandler()
    handler.addFilter(RedactingFilter(secrets=(cfg.chavanni_token, cfg.imap_password)))
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(levelname)s %(message)s")

    if args.watch:
        run_watch(cfg, poll_seconds=args.poll_seconds)
        return 0

    summary = run_once(cfg)
    logging.getLogger("chavanni_imap_cas").info(
        "Scan complete: checked=%d attachments=%d submitted=%d deduplicated=%d dkim_skipped=%d errors=%s",
        summary.messages_checked,
        summary.attachments_found,
        summary.submitted,
        summary.deduplicated,
        summary.skipped_dkim_failed,
        ",".join(summary.errors) or "none",
    )
    return 1 if summary.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
