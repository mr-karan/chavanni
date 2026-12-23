"""Integration tests for opt-in CAS auto-apply gate, real encrypted CAS PDF, undo, re-read, and fallbacks."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from fastapi.testclient import TestClient
from tests.support.mfcentral_pdf_builder import (
    SyntheticScheme,
    SyntheticTxn,
    build_mfcentral_detailed_pdf,
)

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.db.restore import _pause_write_mcp_tokens
from chavanni.core.ingest.pipeline import commit_import, preview_import_with_auto_unlock
from chavanni.core.ingest.pipeline.reread import commit_reread_import, reread_import_preview
from chavanni.core.review_queue import approve_review_item, list_review_items, preview_review_item
from chavanni.core.secrets import set_secret
from chavanni.core.settings import create_mcp_token, set_mcp_token_auto_apply
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN_A = "AAAPA1111A"  # privacy-scan: allow
PAN_B = "BBBPB2222B"  # privacy-scan: allow
CAS_PW = "AAAPA1111A"  # privacy-scan: allow


def _build_month_pdf(
    *,
    pan: str = PAN_A,
    folio: str = "10293847/01",
    txns: list[SyntheticTxn],
    opening: str,
    closing: str,
    period: str,
    password: str | None = CAS_PW,
) -> bytes:
    scheme = SyntheticScheme(
        amc="PPFAS Mutual Fund",
        folio=folio,
        header_lines=[
            "Parag Parikh Flexi Cap Fund - Direct Plan - Growth (Advisor: DIRECT) ISIN: INF879O01027"
        ],
        opening=opening,
        txns=txns,
        closing=closing,
        nav_date="31-Jan-2025",
        nav_value="100.0000",
        val_date="31-Jan-2025",
        val_value=f"{float(closing) * 100:,.2f}",
    )
    period_from, period_to = [p.strip() for p in period.split("To", 1)]
    return build_mfcentral_detailed_pdf(
        [scheme],
        investor_pan=pan,
        period_from=period_from,
        period_to=period_to,
        password=password,
    )


def _setup_known_folio_env(tmp_path: Path):
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)

    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, pan_id, label, is_primary, created_at) VALUES (?, 'p_aarav', 'Aarav', 1, '2024-01-01T00:00:00+00:00')",
            (PAN_A,),
        )
        conn.execute(
            "INSERT INTO pans (pan, pan_id, label, is_primary, created_at) VALUES (?, 'p_bhavna', 'Bhavna', 0, '2024-01-01T00:00:00+00:00')",
            (PAN_B,),
        )
    ids = {
        str(r["pan"]): str(r["pan_id"])
        for r in conn.execute("SELECT pan, pan_id FROM pans").fetchall()
    }
    set_secret(conn, cfg, "cas_password_primary", CAS_PW)

    # Seed Month 1 so the folio account is ALREADY KNOWN in Chavanni.
    month1_pdf = _build_month_pdf(
        opening="0.000",
        closing="100.000",
        period="01-Jan-2025 To 31-Jan-2025",
        txns=[
            SyntheticTxn(
                date="10-Jan-2025",
                description="Purchase - SIP",
                amount="10,000.00",
                units="100.000",
                nav="100.0000",
                balance="100.000",
            )
        ],
        password=CAS_PW,
    )
    p1 = preview_import_with_auto_unlock(conn, cfg, month1_pdf, "jan_cas.pdf")
    commit_import(
        conn,
        cfg,
        p1,
        month1_pdf,
        pan_confirmations={u.account_key: PAN_A for u in p1.unconfirmed_accounts},
    )

    tid_auto, _, tok_auto = create_mcp_token(
        conn,
        "Email CAS",
        allowed_pan_ids=[ids[PAN_A]],
        permissions=("submit",),
        auto_apply_cas=True,
    )
    tid_manual, _, tok_manual = create_mcp_token(
        conn,
        "Manual Uploader",
        allowed_pan_ids=[ids[PAN_A]],
        permissions=("submit",),
        auto_apply_cas=False,
    )
    sess = create_session(conn)
    app = create_app(cfg)
    client = TestClient(app)
    return {
        "cfg": cfg,
        "conn": conn,
        "client": client,
        "sess": sess,
        "ids": ids,
        "tid_auto": tid_auto,
        "tok_auto": tok_auto,
        "tid_manual": tid_manual,
        "tok_manual": tok_manual,
    }


def test_real_encrypted_monthly_cas_adding_purchase_auto_applies_persists_rereads_and_undoes(
    tmp_path: Path,
) -> None:
    """Critical Review #1 + #6 + #11 test: encrypted monthly CAS changing holdings auto-applies cleanly."""
    env = _setup_known_folio_env(tmp_path)
    client, cfg, conn = env["client"], env["cfg"], env["conn"]
    try:
        # Month 2 encrypted CAS adds a NEW purchase changing holdings from 100 -> 150 units!
        month2_pdf = _build_month_pdf(
            opening="100.000",
            closing="150.000",
            period="01-Feb-2025 To 28-Feb-2025",
            txns=[
                SyntheticTxn(
                    date="10-Feb-2025",
                    description="Purchase - SIP",
                    amount="5,000.00",
                    units="50.000",
                    nav="100.0000",
                    balance="150.000",
                )
            ],
            password=CAS_PW,
        )
        month2_sha = hashlib.sha256(month2_pdf).hexdigest()

        resp = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
                "retry_key": f"imap-cas:sha256:{month2_sha}",
            },
            files={"file": ("feb_cas.pdf", month2_pdf, "application/pdf")},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # Opaque uniform receipt!
        assert set(body.keys()) == {"submission_id", "state", "deduplicated"}
        assert body["state"] == "queued"
        assert body["deduplicated"] is False

        # Must have auto-applied directly (0 pending review items)
        assert list_review_items(conn, state="pending")["pending_count"] == 0

        # Raw bytes persisted atomically with 0o600 permissions
        persisted = cfg.imports_dir / month2_sha
        assert persisted.exists()
        assert persisted.read_bytes() == month2_pdf
        if os.name == "posix":
            assert stat.S_IMODE(persisted.stat().st_mode) == 0o600

        # Check import_files.summary is portable (no auth IDs, email metadata, or secret names!)
        imp_row = conn.execute(
            "SELECT id, summary, status FROM import_files WHERE sha256 = ?",
            (month2_sha,),
        ).fetchone()
        assert imp_row is not None
        assert imp_row["status"] == "committed"
        summary = json.loads(str(imp_row["summary"]))
        assert summary["auto_applied"] is True
        assert summary["producer_label"] == "Email CAS"
        assert "cas_password" not in str(imp_row["summary"])
        assert "mfcentral.com" not in str(imp_row["summary"])
        assert "mcp_token" not in str(imp_row["summary"])

        # Visible in GET /api/imports with auto_applied=True & producer_label
        client.cookies.set(session_cookie_name(cfg), env["sess"].session_id)
        imports_list = client.get("/api/imports").json()
        auto_imp = next(i for i in imports_list if i["id"] == int(imp_row["id"]))
        assert auto_imp["auto_applied"] is True
        assert auto_imp["producer_label"] == "Email CAS"

        # Re-read preserves auto_applied & producer_label!
        reread_prev, reread_raw, reread_ctx = reread_import_preview(conn, cfg, int(imp_row["id"]))
        commit_reread_import(conn, cfg, reread_prev, reread_raw, reread_ctx)
        reread_row = conn.execute(
            "SELECT summary FROM import_files WHERE id = ?", (int(imp_row["id"]),)
        ).fetchone()
        reread_summary = json.loads(str(reread_row["summary"]))
        assert reread_summary["auto_applied"] is True
        assert reread_summary["producer_label"] == "Email CAS"

        # Exact re-delivery with a NEW retry_key is an already_imported no-op (not queued!)
        resp_noop = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
                "retry_key": "different-retry-key-same-file",
            },
            files={"file": ("feb_cas.pdf", month2_pdf, "application/pdf")},
        )
        assert resp_noop.status_code == 200
        assert resp_noop.json()["state"] == "queued"
        assert list_review_items(conn, state="pending")["pending_count"] == 0

        # Undo via normal Reverse button works!
        rev = client.post(
            f"/api/imports/{imp_row['id']}/reverse",
            headers={"Origin": "http://testserver"},
        )
        assert rev.status_code == 200

        # Repeated scan after Undo (with a new retry_key) MUST NOT silently re-auto-apply!
        resp_after_undo = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
                "retry_key": "rescan-after-undo",
            },
            files={"file": ("feb_cas.pdf", month2_pdf, "application/pdf")},
        )
        assert resp_after_undo.status_code == 200
        pending = list_review_items(conn, state="pending")
        assert pending["pending_count"] == 1
        assert any("undone" in r.lower() for r in pending["items"][0]["auto_apply_reasons"])
    finally:
        conn.close()


def test_auto_apply_invariant_fallbacks_zero_oracle_and_inbox_password_unlock(
    tmp_path: Path,
) -> None:
    """Every invariant failure queues cleanly with identical opaque receipt (no oracle)."""
    env = _setup_known_folio_env(tmp_path)
    client, cfg, conn = env["client"], env["cfg"], env["conn"]
    try:
        # 1. Unlocked PDF (password=None) MUST NOT auto-apply even if valid CAS!
        unlocked_pdf = _build_month_pdf(
            opening="100.000",
            closing="120.000",
            period="01-Feb-2025 To 28-Feb-2025",
            txns=[
                SyntheticTxn(
                    date="10-Feb-2025",
                    description="Purchase - SIP",
                    amount="2,000.00",
                    units="20.000",
                    nav="100.0000",
                    balance="120.000",
                )
            ],
            password=None,
        )
        r_unlocked = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
            },
            files={"file": ("unlocked.pdf", unlocked_pdf, "application/pdf")},
        )
        assert r_unlocked.status_code == 200
        assert r_unlocked.json()["state"] == "queued"

        # 2. Failed DKIM queues cleanly with same opaque receipt
        enc_pdf = _build_month_pdf(
            opening="100.000",
            closing="130.000",
            period="01-Mar-2025 To 31-Mar-2025",
            txns=[
                SyntheticTxn(
                    date="10-Mar-2025",
                    description="Purchase - SIP",
                    amount="3,000.00",
                    units="30.000",
                    nav="100.0000",
                    balance="130.000",
                )
            ],
            password=CAS_PW,
        )
        r_dkim = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "false",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
            },
            files={"file": ("bad_dkim.pdf", enc_pdf, "application/pdf")},
        )
        assert r_dkim.status_code == 200
        assert r_dkim.json()["state"] == "queued"

        # 3. Unknown password (not saved in Settings) queues cleanly AND owner can unlock in Inbox!
        custom_pw_pdf = _build_month_pdf(
            opening="100.000",
            closing="140.000",
            period="01-Apr-2025 To 30-Apr-2025",
            txns=[
                SyntheticTxn(
                    date="10-Apr-2025",
                    description="Purchase - SIP",
                    amount="4,000.00",
                    units="40.000",
                    nav="100.0000",
                    balance="140.000",
                )
            ],
            password="EPHEMERAL_OWNER_PW",
        )
        r_pw = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
            },
            files={"file": ("locked.pdf", custom_pw_pdf, "application/pdf")},
        )
        assert r_pw.status_code == 200
        assert r_pw.json()["state"] == "queued"

        # 4. Out-of-scope PAN (PAN_B when token is scoped to PAN_A) queues cleanly!
        pan_b_pdf = _build_month_pdf(
            pan=PAN_B,
            folio="99999999/01",
            opening="0.000",
            closing="50.000",
            period="01-Feb-2025 To 28-Feb-2025",
            txns=[
                SyntheticTxn(
                    date="10-Feb-2025",
                    description="Purchase - SIP",
                    amount="5,000.00",
                    units="50.000",
                    nav="100.0000",
                    balance="50.000",
                )
            ],
            password=CAS_PW,
        )
        r_pan = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
            },
            files={"file": ("pan_b.pdf", pan_b_pdf, "application/pdf")},
        )
        assert r_pan.status_code == 200
        assert r_pan.json()["state"] == "queued"

        # All 4 failed checks queued in Inbox with clear reasons
        pending = list_review_items(conn, state="pending")["items"]
        assert len(pending) == 4
        by_title = {it["title"]: it for it in pending}
        assert any("password-protected" in r.lower() for r in by_title["unlocked.pdf"]["auto_apply_reasons"])
        assert any("dkim" in r.lower() for r in by_title["bad_dkim.pdf"]["auto_apply_reasons"])
        assert any("password" in r.lower() for r in by_title["locked.pdf"]["auto_apply_reasons"])
        assert by_title["pan_b.pdf"]["out_of_scope_pan"] is True

        # Owner unlocks & approves locked.pdf in Inbox using ephemeral password!
        locked_id = by_title["locked.pdf"]["id"]
        prev = preview_review_item(conn, cfg, locked_id, password="EPHEMERAL_OWNER_PW")
        assert prev["statement_preview"].new_count == 1
        approved = approve_review_item(
            conn,
            cfg,
            locked_id,
            preview_revision=prev["preview_revision"],
            password="EPHEMERAL_OWNER_PW",
        )
        assert approved["state"] == "applied"
        # Ephemeral password MUST NOT be stored in owner_choices or DB!
        row_dump = str(
            conn.execute("SELECT * FROM review_items WHERE id = ?", (locked_id,)).fetchone()
        )
        assert "EPHEMERAL_OWNER_PW" not in row_dump

        # Turning auto_apply_cas off/on never retroactively auto-applies waiting items!
        set_mcp_token_auto_apply(conn, env["tid_auto"], False)
        set_mcp_token_auto_apply(conn, env["tid_auto"], True)
        assert list_review_items(conn, state="pending")["pending_count"] == 3

        # Restore safety pauses active auto_apply_cas tokens!
        _pause_write_mcp_tokens(conn, "2026-01-01T00:00:00+00:00")
        paused_row = conn.execute(
            "SELECT paused_at FROM mcp_tokens WHERE id = ?", (env["tid_auto"],)
        ).fetchone()
        assert paused_row["paused_at"] is not None
    finally:
        conn.close()
