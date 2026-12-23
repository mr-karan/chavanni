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
        stored = persisted.read_bytes()
        assert stored.startswith(b"CHAVANNI-RAW-V1\n") and month2_pdf not in stored
        from chavanni.core.secrets import load_master_key
        from chavanni.core.storage_crypto import StorageKey, read_raw_file

        assert read_raw_file(persisted, StorageKey(load_master_key(cfg))) == month2_pdf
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


def test_direct_channel_never_auto_applies_and_disabled_token_records_reason(
    tmp_path: Path,
) -> None:
    """Regressions for MUST-FIX #1 (no channel='direct' DKIM bypass) and #10 (auto_apply_disabled)."""
    env = _setup_known_folio_env(tmp_path)
    client, conn = env["client"], env["conn"]
    try:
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
        # 1. channel="direct" on auto_apply_cas=1 token MUST NOT bypass DKIM!
        r_direct = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={"channel": "direct"},
            files={"file": ("direct_cas.pdf", month2_pdf, "application/pdf")},
        )
        assert r_direct.status_code == 200
        # 2. Token with auto_apply_cas=0 MUST record auto_apply_disabled reason!
        r_disabled = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_manual']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
            },
            files={"file": ("manual_cas.pdf", month2_pdf, "application/pdf")},
        )
        assert r_disabled.status_code == 200

        items = {it["title"]: it for it in list_review_items(conn, state="pending")["items"]}
        assert any("channel='email'" in r for r in items["direct_cas.pdf"]["auto_apply_reasons"])
        assert any("turned off" in r.lower() for r in items["manual_cas.pdf"]["auto_apply_reasons"])
    finally:
        conn.close()


def test_six_scheme_monthly_cas_auto_applies_and_manual_undo_blocks_reapply(
    tmp_path: Path,
) -> None:
    """Regressions for MUST-FIX #4 (>5 schemes) and #8 (manual upload reversed blocks auto-apply)."""
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO pans (pan, pan_id, label, is_primary, created_at) "
                "VALUES (?, 'p_aarav', 'Aarav', 1, '2024-01-01T00:00:00+00:00')",
                (PAN_A,),
            )
        set_secret(conn, cfg, "cas_password_primary", CAS_PW)

        # Build 6 distinct MF schemes so >5 opening balances collapse to "Opening balances: 6 unchanged."
        isins = [
            ("INF879O01027", "Parag Parikh Flexi Cap Fund - Direct Plan - Growth"),
            ("INF179K01BB8", "HDFC Mid-Cap Opportunities Fund - Direct Plan - Growth"),
            ("INF209K01VA3", "Aditya Birla Sun Life Frontline Equity Fund - Direct - Growth"),
            ("INF109K01Z48", "ICICI Prudential Bluechip Fund - Direct Plan - Growth"),
            ("INF200K01UT4", "SBI Bluechip Fund - Direct Plan - Growth"),
            ("INF846K01EW2", "Axis Bluechip Fund - Direct Plan - Growth"),
        ]
        m1_schemes = [
            SyntheticScheme(
                amc=f"AMC {idx}",
                folio=f"10000{idx}/01",
                header_lines=[f"{name} (Advisor: DIRECT) ISIN: {isin}"],
                opening="0.000",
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
                closing="100.000",
                nav_date="31-Jan-2025",
                nav_value="100.0000",
                val_date="31-Jan-2025",
                val_value="10,000.00",
            )
            for idx, (isin, name) in enumerate(isins, start=1)
        ]
        m1_pdf = build_mfcentral_detailed_pdf(
            m1_schemes,
            investor_pan=PAN_A,
            period_from="01-Jan-2025",
            period_to="31-Jan-2025",
            password=CAS_PW,
        )
        p1 = preview_import_with_auto_unlock(conn, cfg, m1_pdf, "m1.pdf")
        commit_import(
            conn,
            cfg,
            p1,
            m1_pdf,
            pan_confirmations={u.account_key: PAN_A for u in p1.unconfirmed_accounts},
        )

        # Month 2 has all 6 schemes with 100.000 opening balance (all unchanged!) + 1 new purchase
        m2_schemes = [
            SyntheticScheme(
                amc=f"AMC {idx}",
                folio=f"10000{idx}/01",
                header_lines=[f"{name} (Advisor: DIRECT) ISIN: {isin}"],
                opening="100.000",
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
                closing="150.000",
                nav_date="28-Feb-2025",
                nav_value="100.0000",
                val_date="28-Feb-2025",
                val_value="15,000.00",
            )
            for idx, (isin, name) in enumerate(isins, start=1)
        ]
        m2_pdf = build_mfcentral_detailed_pdf(
            m2_schemes,
            investor_pan=PAN_A,
            period_from="01-Feb-2025",
            period_to="28-Feb-2025",
            password=CAS_PW,
        )

        _, _, tok_auto = create_mcp_token(
            conn,
            "Email CAS 6",
            allowed_pan_ids=["p_aarav"],
            permissions=("submit",),
            auto_apply_cas=True,
        )
        sess = create_session(conn)
        app = create_app(cfg)
        with TestClient(app) as client:
            r = client.post(
                "/api/ext/submit/file",
                headers={"Authorization": f"Bearer {tok_auto}"},
                data={
                    "channel": "email",
                    "email_dkim_passed": "true",
                    "email_from_domain": "mfcentral.com",
                    "email_sender_domain": "mfcentral.com",
                },
                files={"file": ("six_schemes.pdf", m2_pdf, "application/pdf")},
            )
            assert r.status_code == 200
            assert list_review_items(conn, state="pending")["pending_count"] == 0

            # Now manually upload Month 3, reverse it, and verify email submit does NOT re-auto-apply!
            m3_pdf = _build_month_pdf(
                opening="150.000",
                closing="200.000",
                period="01-Mar-2025 To 31-Mar-2025",
                txns=[
                    SyntheticTxn(
                        date="10-Mar-2025",
                        description="Purchase - SIP",
                        amount="5,000.00",
                        units="50.000",
                        nav="100.0000",
                        balance="200.000",
                    )
                ],
                password=CAS_PW,
            )
            m3_schemes = [
                SyntheticScheme(
                    amc="AMC 1",
                    folio="100001/01",
                    header_lines=[f"{isins[0][1]} (Advisor: DIRECT) ISIN: {isins[0][0]}"],
                    opening="150.000",
                    txns=[
                        SyntheticTxn(
                            date="10-Mar-2025",
                            description="Purchase - SIP",
                            amount="5,000.00",
                            units="50.000",
                            nav="100.0000",
                            balance="200.000",
                        )
                    ],
                    closing="200.000",
                    nav_date="31-Mar-2025",
                    nav_value="100.0000",
                    val_date="31-Mar-2025",
                    val_value="20,000.00",
                )
            ]
            m3_pdf = build_mfcentral_detailed_pdf(
                m3_schemes,
                investor_pan=PAN_A,
                period_from="01-Mar-2025",
                period_to="31-Mar-2025",
                password=CAS_PW,
            )
            p3 = preview_import_with_auto_unlock(conn, cfg, m3_pdf, "manual_m3.pdf")
            res3 = commit_import(conn, cfg, p3, m3_pdf)
            client.cookies.set(session_cookie_name(cfg), sess.session_id)
            rev = client.post(
                f"/api/imports/{res3.import_file_id}/reverse",
                headers={"Origin": "http://testserver"},
            )
            assert rev.status_code == 200

            r_m3 = client.post(
                "/api/ext/submit/file",
                headers={"Authorization": f"Bearer {tok_auto}"},
                data={
                    "channel": "email",
                    "email_dkim_passed": "true",
                    "email_from_domain": "mfcentral.com",
                    "email_sender_domain": "mfcentral.com",
                },
                files={"file": ("m3_from_email.pdf", m3_pdf, "application/pdf")},
            )
            assert r_m3.status_code == 200
            pending = list_review_items(conn, state="pending")
            assert pending["pending_count"] == 1
            assert any("undone" in r.lower() for r in pending["items"][0]["auto_apply_reasons"])
    finally:
        conn.close()


def test_uniform_retained_file_cap_before_auto_apply_and_depository_group_review(
    tmp_path: Path, monkeypatch
) -> None:
    """Regressions for MUST-FIX #9 (uniform 250 MiB cap before auto-apply) and #3 (depository_groups)."""
    import chavanni.core.review_queue as rq

    env = _setup_known_folio_env(tmp_path)
    client, cfg, conn = env["client"], env["cfg"], env["conn"]
    try:
        # 1. MUST-FIX #9: Even a valid auto-applicable CAS returns 413 when retained cap is reached!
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
        monkeypatch.setattr(rq, "MAX_RETAINED_REVIEW_FILES_BYTES", 100)
        r_cap = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_auto']}"},
            data={
                "channel": "email",
                "email_dkim_passed": "true",
                "email_from_domain": "mfcentral.com",
                "email_sender_domain": "mfcentral.com",
            },
            files={"file": ("feb_cas.pdf", month2_pdf, "application/pdf")},
        )
        assert r_cap.status_code == 413
        monkeypatch.undo()

        # 2. MUST-FIX #3: Queued CDSL Easi CSV with depository_groups previews & approves cleanly!
        # Seed a broker buy for TCS first so the incoming CDSL credit triggers a depository group.
        broker_csv = (
            b"symbol,isin,trade_date,exchange,segment,series,trade_type,quantity,price,trade_id,order_id\n"
            b"TCS,INE467B01029,2024-05-10,NSE,EQ,EQ,buy,10,3500.00,T10,O10\n"
        )
        p_br = preview_import_with_auto_unlock(conn, cfg, broker_csv, "zerodha.csv")
        commit_import(
            conn,
            cfg,
            p_br,
            broker_csv,
            pan_confirmations={u.account_key: PAN_A for u in p_br.unconfirmed_accounts},
        )
        cdsl_csv = (
            f'"BO ID","1208160001234567"\n"PAN","{PAN_A}"\n"Period","01-05-2024 to 31-05-2024"\n\n'
            '"Transaction Date","Settlement ID","ISIN","Security Name","DR/CR","Quantity","Balance","Counter BO ID","Narration"\n'
            '"15-05-2024","2024090","INE467B01029","TATA CONSULTANCY SERVICES LTD","CR","5.000","5.000","1208160000000000","Off Market Transfer"\n'
        ).encode()
        r_cdsl = client.post(
            "/api/ext/submit/file",
            headers={"Authorization": f"Bearer {env['tok_manual']}"},
            data={"channel": "direct"},
            files={"file": ("cdsl_easi.csv", cdsl_csv, "text/csv")},
        )
        assert r_cdsl.status_code == 200
        item_id = list_review_items(conn, state="pending")["items"][0]["id"]

        client.cookies.set(session_cookie_name(cfg), env["sess"].session_id)
        hdrs = {"Origin": "http://testserver"}
        prev_r = client.post(
            f"/api/review-items/{item_id}/preview",
            headers=hdrs,
            json={"owner_choices": {}},
        )
        assert prev_r.status_code == 200, prev_r.text
        prev_data = prev_r.json()
        sp = prev_data["statement_preview"]
        pan_confs = {
            u["account_key"]: PAN_A
            for u in sp["unconfirmed_accounts"]
            if u["pan_required"]
        }
        prev_r2 = client.post(
            f"/api/review-items/{item_id}/preview",
            headers=hdrs,
            json={"owner_choices": {"pan_confirmations": pan_confs}},
        )
        assert prev_r2.status_code == 200, prev_r2.text
        sp2 = prev_r2.json()["statement_preview"]
        groups = sp2["depository_groups"]
        assert len(groups) >= 1
        # Verify keyed HMAC group_key (32-hex after grp_, never exposes raw PAN)
        for g in groups:
            assert g["group_key"].startswith("grp_")
            assert len(g["group_key"]) == 36
            assert PAN_A not in g["group_key"]
            if g["needs_answer"]:
                assert g["question_prompt"]

        dep_answers = {g["group_key"]: "add" for g in groups if g["needs_answer"]}
        prev_r3 = client.post(
            f"/api/review-items/{item_id}/preview",
            headers=hdrs,
            json={
                "owner_choices": {
                    "pan_confirmations": pan_confs,
                    "depository_answers": dep_answers,
                }
            },
        )
        assert prev_r3.status_code == 200, prev_r3.text
        appr = client.post(
            f"/api/review-items/{item_id}/approve",
            headers=hdrs,
            json={
                "preview_revision": prev_r3.json()["preview_revision"],
                "owner_choices": {
                    "pan_confirmations": pan_confs,
                    "depository_answers": dep_answers,
                },
            },
        )
        assert appr.status_code == 200, appr.text
        assert appr.json()["state"] == "applied"
    finally:
        conn.close()
