"""Issue #37: guide users through imports that fail or repeat. All data is made up."""

from __future__ import annotations

import io
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest
from casparser.exceptions import IncorrectPasswordError
from fastapi.testclient import TestClient

from chavanni.cli.main import main as cli_main
from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw
from chavanni.core.db.migrate import migrate
from chavanni.core.ingest.file_guidance import UnknownFileError
from chavanni.core.ingest.models import (
    ParsedStatement,
)
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger.engine import compute_holdings, load_ledger, replay_lots
from chavanni.core.ledger_export import export_ledger_archive
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "ABCDE1234F"
OTHER_PAN = "QQQQQ1111Q"
REL = "INE002A01018"
INFY = "INE009A01021"
HDFC = "INE040A01034"
ORIGIN = {"Origin": "https://localhost"}

ZERODHA_HEADER = (
    "symbol,isin,trade_date,exchange,segment,trade_type,quantity,price,trade_id\n"
)
CHAVANNI_HEADER = (
    "account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
)

GROWW_CSV = (
    b"Order Date,Order ID,Stock Name,Order Type,Quantity,Price,Exchange\n"
    b"2026-01-05,GRW-ONE,Made Up Motors Ltd,BUY,10,250.00,NSE\n"
)


def setup(tmp_path: Path) -> tuple[Config, object]:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg, connect_rw(cfg.db_path)


def client_for(cfg: Config, conn) -> TestClient:
    sess = create_session(conn, scope="full")
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def zerodha(*rows: tuple[str, str, str, str, str, str, str]) -> bytes:
    body = b""
    for symbol, isin, trade_date, trade_type, qty, price, trade_id in rows:
        body += (
            f"{symbol},{isin},{trade_date},NSE,EQ,{trade_type},{qty},{price},{trade_id}\n".encode()
        )
    return ZERODHA_HEADER.encode() + body


def chavanni_file(*rows: tuple[str, ...]) -> bytes:
    return CHAVANNI_HEADER.encode() + b"".join(
        (",".join(rows_row) + "\n").encode() for rows_row in rows
    )


def units(conn, isin: str = REL, pan: str | None = PAN) -> Decimal:
    ledger = load_ledger(conn)
    rep = replay_lots(ledger)
    return sum(
        (h.units for h in compute_holdings(ledger, rep, pan=pan) if h.isin == isin),
        Decimal("0"),
    )


def _minimal_pdf(text: str = "Made Up Salary Slip") -> bytes:
    esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 40 780 Td ({esc}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode()
        + stream
        + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def _groww_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Groww Orders"
    ws.append(
        [
            "Order Date",
            "Order ID",
            "Stock Name",
            "Account ABCDE1234F",
            "Mobile 9876543210",
            "Quantity",
        ]
    )
    ws.append(["2026-01-05", "GRW-XLSX-ONE", "Made Up Motors Ltd", "ABCDE1234F", "9876543210", 10])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


# --------------------------------------------------------------------------------------
# 1. Unknown files: structured guidance with columns, kind and downloads, never row contents
# --------------------------------------------------------------------------------------


def test_groww_csv_gives_structured_guidance_and_masks_nothing_it_should_not(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with pytest.raises(UnknownFileError) as excinfo:
        preview_import(conn, GROWW_CSV, "groww_order_history.csv")
    err = excinfo.value
    info = err.info
    assert info.kind == "csv"
    assert info.brand == "Groww"
    assert info.columns == (
        "Order Date",
        "Order ID",
        "Stock Name",
        "Order Type",
        "Quantity",
        "Price",
        "Exchange",
    )
    assert info.supported
    assert any("template" in f.download.lower() or "tradebook" in f.download.lower() for f in info.supported)
    assert info.recommended
    text = str(err)
    assert "Groww" in text
    assert "Order Date" in text
    assert "Supported formats" in text
    assert "Download" in text or "download" in text
    # Never row contents.
    assert "GRW-ONE" not in text
    assert "Made Up Motors" not in text
    assert "250.00" not in text
    conn.close()


def test_generic_unknown_csv_does_not_guess_a_broker(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = b"Trade Day,Script Code,Units,Rate\n2026-01-05,MADEUP,10,20.00\n"
    with pytest.raises(UnknownFileError) as excinfo:
        preview_import(conn, raw, "my_export.csv")
    info = excinfo.value.info
    assert info.kind == "csv"
    assert info.brand is None
    assert info.columns == ("Trade Day", "Script Code", "Units", "Rate")
    assert "looks like a Groww" not in str(excinfo.value)
    assert "looks like a Zerodha" not in str(excinfo.value)
    assert "MADEUP" not in str(excinfo.value)
    conn.close()


def test_groww_xlsx_gives_guidance_masks_personal_numbers_and_hides_rows(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _groww_xlsx()
    with pytest.raises(UnknownFileError) as excinfo:
        preview_import(conn, raw, "groww_holdings.xlsx")
    info = excinfo.value.info
    assert info.kind == "excel"
    assert info.brand == "Groww"
    assert info.columns == ("Order Date", "Order ID", "Stock Name", "Quantity")
    assert info.other_columns == 2
    text = str(excinfo.value)
    assert "GRW-XLSX-ONE" not in text
    assert "Made Up Motors" not in text
    assert "9876543210" not in text
    assert "ABCDE1234F" not in text
    assert "Groww Orders" not in text
    conn.close()


def test_unknown_pdf_gives_guidance_and_hides_its_text(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _minimal_pdf("Made Up Salary Slip 2026")
    with pytest.raises(UnknownFileError) as excinfo:
        preview_import(conn, raw, "salary_slip.pdf")
    info = excinfo.value.info
    assert info.kind == "pdf"
    assert info.columns == ()
    text = str(excinfo.value)
    assert "PDF" in text
    assert "Supported formats" in text
    assert "Salary Slip" not in text
    assert "Made Up" not in text
    conn.close()


def test_api_returns_structured_unknown_file_answer_and_writes_nothing(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        r = client.post(
            "/api/imports/preview",
            files={
                "file": (
                    "groww_orders.csv",
                    GROWW_CSV.replace(b"Order Date,Order ID", b"Order Date,Order ID"),
                    "text/csv",
                )
            },
            headers=ORIGIN,
        )
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "unknown_file"
    assert detail["file_kind"] == "csv"
    assert detail["brand"] == "Groww"
    assert detail["columns"] == [
        "Order Date",
        "Order ID",
        "Stock Name",
        "Order Type",
        "Quantity",
        "Price",
        "Exchange",
    ]
    assert detail["supported_formats"]
    assert detail["recommended_downloads"]
    assert "GRW-ONE" not in r.text
    assert "Made Up Motors" not in r.text
    assert conn.execute("SELECT count(*) FROM import_files").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 0
    conn.close()


def test_cli_unknown_file_prints_the_same_useful_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, conn = setup(tmp_path)
    conn.close()
    path = tmp_path / "groww_orders.csv"
    path.write_bytes(GROWW_CSV)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    with pytest.raises(SystemExit) as exc:
        cli_main(["import", str(path)])
    assert exc.value.code == 1
    output = capsys.readouterr()
    text = output.out + output.err
    assert "Groww" in text
    assert "Order Date" in text
    assert "Supported formats" in text
    assert "download" in text.lower()
    assert "GRW-ONE" not in text


# --------------------------------------------------------------------------------------
# 2. Commit stays disabled until PANs and questions are settled; conflicts default to skip
# --------------------------------------------------------------------------------------


def test_api_commit_blocked_with_same_missing_list_and_writes_nothing(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    # Two PANs exist so an account with no PAN cannot assume one.
    from chavanni.core.db.connect import write_tx

    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'One', 1, '2026-01-01')",
            (PAN,),
        )
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Two', 0, '2026-01-01')",
            (OTHER_PAN,),
        )
    raw = chavanni_file(
        ("UNLINKED-ACC", "", "equity", INFY, "INFY", "Infosys", "BUY", "2026-06-01", "5", "1500", "7500", "0")
    )
    with client_for(cfg, conn) as client:
        prev = client.post(
            "/api/imports/preview", files={"file": ("nopan.csv", raw, "text/csv")}, headers=ORIGIN
        )
        assert prev.status_code == 200, prev.text
        body = prev.json()
        acc = body["unconfirmed_accounts"][0]
        assert acc["pan_required"] is True
        assert acc["pan_required_message"]
        before_events = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        before_files = conn.execute("SELECT count(*) FROM import_files").fetchone()[0]
        before_accounts = conn.execute("SELECT count(*) FROM accounts").fetchone()[0]
        refused = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"]},
            headers=ORIGIN,
        )
    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert detail["missing"] == [acc["pan_required_message"]]
    assert acc["pan_required_message"] in detail["message"]
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == before_events
    assert conn.execute("SELECT count(*) FROM import_files").fetchone()[0] == before_files
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == before_accounts
    conn.close()


def test_api_commit_lists_missing_question_and_pan_together(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    # A broker trade and a CDSL credit that needs an answer, with no PAN in the CDSL file.
    tb = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1000.00", "T1"))
    p = preview_import(conn, tb, "tb.csv")
    commit_import(
        conn,
        cfg,
        p,
        tb,
        pan_confirmations={u.account_key: PAN for u in p.unconfirmed_accounts},
    )
    dpc9 = (
        b"01~1208160012345678~~2026-04-30\n"
        b"05~INE002A01018~RELIANCE~CR~2026-04-11~15~0\n"
        b"04~INE002A01018~RELIANCE~25~25000~2026-04-30\n"
    )
    with client_for(cfg, conn) as client:
        prev = client.post(
            "/api/imports/preview", files={"file": ("cdsl.dpc9", dpc9, "text/plain")}, headers=ORIGIN
        )
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["question_count"] == 1
        group = body["depository_groups"][0]
        assert group["needs_answer"] is True
        assert group["question_prompt"]
        refused = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"]},
            headers=ORIGIN,
        )
    assert refused.status_code == 400, refused.text
    missing = refused.json()["detail"]["missing"]
    assert len(missing) == 2
    assert group["question_prompt"] in missing
    assert any("PAN" in m for m in missing)
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] > 0
    # No row of the CDSL file was written.
    assert conn.execute(
        "SELECT count(*) FROM ledger_events WHERE source_kind = 'cdsl_dpc9'"
    ).fetchone()[0] == 0
    conn.close()


def test_conflict_defaults_to_skip_and_does_not_block_commit(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", ""))
    p1 = preview_import(conn, first, "a.csv")
    commit_import(
        conn, cfg, p1, first, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts}
    )
    overlapping = zerodha(
        ("RELIANCE", REL, "2026-04-10", "buy", "10", "1650.00", "B1"),
        ("INFY", INFY, "2026-04-12", "buy", "5", "1800.00", "B2"),
    )
    with client_for(cfg, conn) as client:
        prev = client.post(
            "/api/imports/preview", files={"file": ("b.csv", overlapping, "text/csv")}, headers=ORIGIN
        )
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["conflict_count"] == 1
        assert body["new_count"] == 1
        # No conflict_resolutions sent: the preselected skip counts as settled.
        done = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body["preview_token"],
                "pan_confirmations": {u["account_key"]: PAN for u in body["unconfirmed_accounts"]},
            },
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
        assert done.json()["inserted_events"] == 1
    assert units(conn, REL) == Decimal("10")
    assert units(conn, INFY) == Decimal("5")
    conn.close()


def test_cli_refuses_missing_points_with_the_same_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, conn = setup(tmp_path)
    from chavanni.core.db.connect import write_tx

    with write_tx(conn):
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'One', 1, '2026-01-01')",
            (PAN,),
        )
        conn.execute(
            "INSERT INTO pans (pan, label, is_primary, created_at) VALUES (?, 'Two', 0, '2026-01-01')",
            (OTHER_PAN,),
        )
    path = tmp_path / "nopan.csv"
    raw = chavanni_file(
        ("UNLINKED-ACC", "", "equity", INFY, "INFY", "Infosys", "BUY", "2026-06-01", "5", "1500", "7500", "0")
    )
    path.write_bytes(raw)
    monkeypatch.setenv("CHAVANNI_DATA_DIR", str(cfg.data_dir))
    monkeypatch.setenv("CHAVANNI_CONFIG_DIR", str(cfg.config_dir))
    with pytest.raises(SystemExit) as exc:
        cli_main(["import", str(path), "--commit"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "Choose a PAN" in text

    # Same missing message as the API.
    prev = preview_import(conn, raw, "nopan.csv")
    required = next(u for u in prev.unconfirmed_accounts if u.needs_confirmation)
    assert required.account_key
    from chavanni.core.ingest.pipeline.commit import commit_blockers

    assert commit_blockers(prev) == [f"Choose a PAN for {required.institution} · {required.external_id}."]
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 0
    conn.close()


# --------------------------------------------------------------------------------------
# 3. Skipped conflicts are remembered per person and account, removed by undo and archived
# --------------------------------------------------------------------------------------


def _commit_api_preview(client, files_name: str, raw: bytes, **extra) -> tuple[dict, dict]:
    prev = client.post(
        "/api/imports/preview",
        files={"file": (files_name, raw, "text/csv")},
        headers=ORIGIN,
    )
    assert prev.status_code == 200, prev.text
    body = prev.json()
    payload = {
        "preview_token": body["preview_token"],
        "pan_confirmations": {u["account_key"]: PAN for u in body["unconfirmed_accounts"]},
        **extra,
    }
    done = client.post("/api/imports/commit", json=payload, headers=ORIGIN)
    return body, done


def test_skipped_conflict_remembered_until_row_changes_or_undo_and_exported(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with client_for(cfg, conn) as client:
        first = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", ""))
        b1, d1 = _commit_api_preview(client, "a.csv", first)
        assert d1.status_code == 200, d1.text
        overlapping = zerodha(
            ("RELIANCE", REL, "2026-04-10", "buy", "10", "1650.00", "B1"),
            ("INFY", INFY, "2026-04-12", "buy", "5", "1800.00", "B2"),
        )
        b2, d2 = _commit_api_preview(client, "b.csv", overlapping)
        assert b2["conflict_count"] == 1
        assert d2.status_code == 200, d2.text
        import_b = d2.json()["import_file_id"]
        assert d2.json()["inserted_events"] == 1
        # One saved skip decision for the clashing row.
        rows = conn.execute("SELECT * FROM skipped_conflicts").fetchall()
        assert len(rows) == 1
        assert rows[0]["import_file_id"] == import_b
        assert rows[0]["pan"] != PAN
        assert rows[0]["pan"].startswith("pt-")
        assert rows[0]["incoming_fingerprint"] and rows[0]["ledger_fingerprint"]

        # The same overlapping file (or another with the same row) shows "skipped before".
        b3 = client.post(
            "/api/imports/preview",
            files={"file": ("c.csv", overlapping, "text/csv")},
            headers=ORIGIN,
        )
        assert b3.status_code == 200, b3.text
        body3 = b3.json()
        conflict_rows = [d for d in body3["diff_events"] if d["event_type"] == "BUY" and d["instrument_key"] == REL]
        assert len(conflict_rows) == 1
        assert conflict_rows[0]["status"] == "conflict"
        assert conflict_rows[0]["skipped_before"] is True
        assert "skipped before" in conflict_rows[0]["reason"].lower()
        assert body3["conflict_count"] == 0
        assert body3["skipped_before_count"] == 1
        # It can still be changed from the preview.
        assert conflict_rows[0]["conflicting_event_id"] is not None

        # Undo the import that made the decision: the memory goes with it.
        rev = client.post(f"/api/imports/{import_b}/reverse", headers=ORIGIN)
        assert rev.status_code == 200, rev.text
        assert conn.execute("SELECT count(*) FROM skipped_conflicts").fetchone()[0] == 0
        after = client.post(
            "/api/imports/preview",
            files={"file": ("b.csv", overlapping, "text/csv")},
            headers=ORIGIN,
        )
        assert after.status_code == 200
        again = [
            d for d in after.json()["diff_events"] if d["event_type"] == "BUY" and d["instrument_key"] == REL
        ][0]
        assert again["status"] == "conflict"
        assert after.json()["conflict_count"] == 1
        assert after.json()["skipped_before_count"] == 0
    conn.close()


def test_skipped_conflict_asks_again_when_either_row_changed(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", ""))
    overlapping = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1650.00", "B1"))

    p1 = preview_import(conn, first, "a.csv")
    commit_import(conn, cfg, p1, first, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    p2 = preview_import(conn, overlapping, "b.csv")
    commit_import(conn, cfg, p2, overlapping, pan_confirmations={u.account_key: PAN for u in p2.unconfirmed_accounts})
    p3 = preview_import(conn, overlapping, "c.csv")
    row = next(d for d in p3.diff_events if d.event_type == "BUY")
    assert row.status == "conflict" and row.skipped_before is True

    # Incoming row changed: asks again.
    changed_incoming = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1660.00", "D1"))
    p4 = preview_import(conn, changed_incoming, "d.csv")
    row4 = next(d for d in p4.diff_events if d.event_type == "BUY")
    assert row4.status == "conflict" and row4.skipped_before is False

    # Ledger row changed (edited to a different price): asks again.
    from chavanni.core.ledger.mutations import edit_event

    event_id = conn.execute(
        "SELECT id FROM ledger_events WHERE instrument_id = (SELECT id FROM instruments WHERE isin = ?) "
        "AND event_type = 'BUY' AND json_extract(detail, '$.trade_id') = ''",
        (REL,),
    ).fetchone()[0]
    edit_event(conn, int(event_id), price="1610.00", amount="16100.00")
    p5 = preview_import(conn, overlapping, "e.csv")
    row5 = next(d for d in p5.diff_events if d.event_type == "BUY" and d.instrument_key == REL)
    assert row5.status == "conflict" and row5.skipped_before is False
    conn.close()


def test_skipped_conflict_export_included_in_archive_round_trip(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", ""))
    overlapping = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1650.00", "B1"))
    p1 = preview_import(conn, first, "a.csv")
    commit_import(conn, cfg, p1, first, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    p2 = preview_import(conn, overlapping, "b.csv")
    commit_import(conn, cfg, p2, overlapping, pan_confirmations={u.account_key: PAN for u in p2.unconfirmed_accounts})
    assert conn.execute("SELECT count(*) FROM skipped_conflicts").fetchone()[0] == 1
    archive = export_ledger_archive(conn)

    dst_cfg, dst = setup(tmp_path / "dst")
    prev = preview_import(dst, archive, "ledger.zip")
    commit_import(dst, dst_cfg, prev, archive)
    assert dst.execute("SELECT count(*) FROM skipped_conflicts").fetchone()[0] == 1
    p3 = preview_import(dst, overlapping, "c.csv")
    row = next(d for d in p3.diff_events if d.event_type == "BUY")
    assert row.status == "conflict" and row.skipped_before is True
    conn.close()
    dst.close()


# --------------------------------------------------------------------------------------
# 4. Reading an imported file again with stored bytes
# --------------------------------------------------------------------------------------


def test_reread_stored_file_preview_commit_and_unchanged_state(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", "A1"))
    p1 = preview_import(conn, raw, "a.csv")
    res = commit_import(conn, cfg, p1, raw, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    stored = cfg.imports_dir / res.file_sha256
    assert stored.is_file()

    with client_for(cfg, conn) as client:
        again = client.post(f"/api/imports/{res.import_file_id}/reread", headers=ORIGIN)
        assert again.status_code == 200, again.text
        body = again.json()
        assert body["reread"]["nothing_changes"] is True
        assert body["reread"]["holding_changes"] == []
        assert body["already_imported"] is False
        done = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"]},
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
    assert conn.execute(
        "SELECT count(*) FROM ledger_events WHERE event_type != 'REVERSAL' AND NOT EXISTS "
        "(SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' AND r.related_event_id = ledger_events.id)"
    ).fetchone()[0] == 1
    assert units(conn, REL) == Decimal("10")
    # A missing or changed stored file is refused clearly.
    with client_for(cfg, conn) as client:
        stored.write_bytes(b"different bytes")
        bad_hash = client.post(f"/api/imports/{res.import_file_id}/reread", headers=ORIGIN)
        assert bad_hash.status_code == 400
        stored.unlink()
        gone = client.post(f"/api/imports/{res.import_file_id}/reread", headers=ORIGIN)
        assert gone.status_code == 400
    conn.close()


def test_skipped_before_can_be_changed_to_keep_both_through_reread(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", ""))
    overlapping = zerodha(
        ("RELIANCE", REL, "2026-04-10", "buy", "10", "1650.00", "B1"),
        ("INFY", INFY, "2026-04-12", "buy", "5", "1800.00", "B2"),
    )
    p1 = preview_import(conn, first, "a.csv")
    commit_import(conn, cfg, p1, first, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    p2 = preview_import(conn, overlapping, "b.csv")
    res_b = commit_import(
        conn, cfg, p2, overlapping,
        pan_confirmations={u.account_key: PAN for u in p2.unconfirmed_accounts},
    )
    with client_for(cfg, conn) as client:
        prev = client.post(f"/api/imports/{res_b.import_file_id}/reread", headers=ORIGIN)
        assert prev.status_code == 200, prev.text
        body = prev.json()
        conflict = next(d for d in body["diff_events"] if d["instrument_key"] == REL)
        assert conflict["status"] == "conflict"
        starting = body["reread"]["starting_conflict_resolutions"]
        assert starting[str(conflict["row_index"])] == "skip"
        assert body["reread"]["nothing_changes"] is True
        answer = {str(conflict["row_index"]): "keep_both"}

        # The answer changes the units, and the preview showed other units: preview it again.
        refused = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"], "conflict_resolutions": answer},
            headers=ORIGIN,
        )
        assert refused.status_code == 400, refused.text
        assert "units would differ from the preview" in refused.json()["detail"]
        assert units(conn, REL) == Decimal("10")

        again = client.post(
            f"/api/imports/{res_b.import_file_id}/reread",
            data={"conflict_resolutions": json.dumps(answer)},
            headers=ORIGIN,
        )
        assert again.status_code == 200, again.text
        body = again.json()
        assert body["reread"]["nothing_changes"] is False
        assert [
            (c["units_before"], c["units_after"]) for c in body["reread"]["holding_changes"]
        ] == [("10", "20")]
        done = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"], "conflict_resolutions": answer},
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
    assert units(conn, REL) == Decimal("20")
    assert units(conn, INFY) == Decimal("5")
    assert conn.execute("SELECT count(*) FROM skipped_conflicts").fetchone()[0] == 0
    different = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1660.00", "E1"))
    p4 = preview_import(conn, different, "d.csv")
    row4 = next(d for d in p4.diff_events if d.instrument_key == REL)
    assert row4.status == "conflict" and row4.skipped_before is False
    conn.close()


def test_reread_with_nothing_parsed_removes_the_old_rows(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", ""))
    p1 = preview_import(conn, raw, "a.csv")
    res = commit_import(conn, cfg, p1, raw, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    empty_statement = ParsedStatement(
        source_kind="zerodha_tradebook",
        parser_version="zerodha-v3",
        accounts=[],
        instruments={},
        events=[],
        snapshots=[],
    )
    with patch("chavanni.core.ingest.pipeline.preview.detect_and_parse", return_value=empty_statement):
        with client_for(cfg, conn) as client:
            r = client.post(f"/api/imports/{res.import_file_id}/reread", headers=ORIGIN)
            assert r.status_code == 200, r.text
            body = r.json()
            change = body["reread"]["holding_changes"][0]
            assert (change["units_before"], change["units_after"]) == ("10", "0")
            done = client.post(
                "/api/imports/commit",
                json={"preview_token": body["preview_token"]},
                headers=ORIGIN,
            )
            assert done.status_code == 200, done.text
    assert units(conn, REL) == Decimal("0")
    conn.close()


def test_reread_missing_file_and_hash_mismatch_say_so(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", "A1"))
    p1 = preview_import(conn, raw, "a.csv")
    res = commit_import(conn, cfg, p1, raw, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    stored = cfg.imports_dir / res.file_sha256
    with client_for(cfg, conn) as client:
        stored.write_bytes(b"different bytes")
        bad_hash = client.post(f"/api/imports/{res.import_file_id}/reread", headers=ORIGIN)
        assert bad_hash.status_code == 400
        assert "hash" in bad_hash.json()["detail"].lower() or "changed" in bad_hash.json()["detail"].lower()
        stored.unlink()
        gone = client.post(f"/api/imports/{res.import_file_id}/reread", headers=ORIGIN)
        assert gone.status_code == 400
        detail = gone.json()["detail"].lower()
        assert "imports folder" in detail or "no longer" in detail
    assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 1
    conn.close()


def test_reread_locked_pdf_asks_password_again_unless_stored(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    pdf = b"%PDF-1.4\nlocked-made-up"
    seen: list[str | None] = []

    def fake_cas(_bio, password=None, **_kwargs):
        seen.append(password)
        if password != "SECRET123":
            raise IncorrectPasswordError("need password")
        return {
            "investor_info": {"name": "Aarav Sharma", "email": "a@example.com"},
            "statement_period": {"to": "2026-06-30"},
            "folios": [
                {
                    "folio": "F-1001/01",
                    "amc": "PPFAS Mutual Fund",
                    "PAN": PAN,
                    "schemes": [
                        {
                            "scheme": "Parag Parikh Flexi Cap Direct Growth",
                            "isin": "INF879O01027",
                            "amfi": "122639",
                            "type": "EQUITY",
                            "close": "10.000",
                            "valuation": {"date": "2026-06-30", "value": "850.00"},
                            "transactions": [
                                {
                                    "date": "2025-04-10",
                                    "type": "PURCHASE",
                                    "description": "Purchase",
                                    "units": "10.000",
                                    "nav": "80.00",
                                    "amount": "800.00",
                                    "balance": "10.000",
                                }
                            ],
                        }
                    ],
                }
            ],
        }

    with patch("chavanni.core.ingest.parsers.cas_pdf.casparser.read_cas_pdf", fake_cas):
        with client_for(cfg, conn) as client:
            prev = client.post(
                "/api/imports/preview",
                files={"file": ("cas.pdf", pdf, "application/pdf")},
                data={"password": "SECRET123"},
                headers=ORIGIN,
            )
            assert prev.status_code == 200, prev.text
            body = prev.json()
            done = client.post(
                "/api/imports/commit",
                json={
                    "preview_token": body["preview_token"],
                    "pan_confirmations": {u["account_key"]: PAN for u in body["unconfirmed_accounts"]},
                },
                headers=ORIGIN,
            )
            assert done.status_code == 200, done.text
            imp_id = done.json()["import_file_id"]

            # No password and no stored secret: asks for the password again.
            asked = client.post(f"/api/imports/{imp_id}/reread", headers=ORIGIN)
            assert asked.status_code == 400, asked.text
            assert "password" in asked.json()["detail"].lower()

            unlocked = client.post(
                f"/api/imports/{imp_id}/reread",
                data={"password": "SECRET123"},
                headers=ORIGIN,
            )
            assert unlocked.status_code == 200, unlocked.text

            # Once stored, it unlocks on its own.
            from chavanni.core.secrets import set_secret

            set_secret(conn, cfg, "cas_password_primary", "SECRET123")
            auto = client.post(f"/api/imports/{imp_id}/reread", headers=ORIGIN)
            assert auto.status_code == 200, auto.text
            assert any("cas_password_primary" in w for w in auto.json()["warnings"])
    conn.close()


# --------------------------------------------------------------------------------------
# 5. Comment fixes: undo display API, account_overrides preview, EPF split duplicate wording
# --------------------------------------------------------------------------------------


def test_undo_api_returns_counts_and_decisions(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = zerodha(
        ("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", "A1"),
        ("INFY", INFY, "2026-04-12", "buy", "5", "1800.00", "A2"),
    )
    with client_for(cfg, conn) as client:
        body, done = _commit_api_preview(client, "a.csv", raw)
        assert done.status_code == 200, done.text
        imp_id = done.json()["import_file_id"]
        rev = client.post(f"/api/imports/{imp_id}/reverse", headers=ORIGIN)
    assert rev.status_code == 200, rev.text
    data = rev.json()
    assert data["reversed_events"] == 2
    assert data["restored_events"] == 0
    assert data["decisions"] == []
    conn.close()


def test_preview_takes_account_overrides_and_shows_conflicts_with_linked_account(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    # Existing tradebook in a Zerodha demat account.
    broker = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1000.00", "T1"))
    p = preview_import(conn, broker, "tb.csv")
    commit_import(conn, cfg, p, broker, pan_confirmations={u.account_key: PAN for u in p.unconfirmed_accounts})
    acc_id = conn.execute("SELECT id FROM accounts WHERE institution = 'Zerodha' AND status = 'active'").fetchone()[0]

    # A Chavanni CSV to be linked to that existing account; same-day same-type row is a conflict.
    linked = chavanni_file(
        ("CDSL-LINKED", PAN, "equity", REL, "RELIANCE", "Reliance Industries Ltd", "BUY", "2026-04-10", "10", "1010", "10100", "0")
    )
    with client_for(cfg, conn) as client:
        plain = client.post(
            "/api/imports/preview",
            files={"file": ("linked.csv", linked, "text/csv")},
            headers=ORIGIN,
        )
        assert plain.status_code == 200, plain.text
        plain_body = plain.json()
        assert plain_body["conflict_count"] == 0
        key = plain_body["unconfirmed_accounts"][0]["account_key"]
        linked_prev = client.post(
            "/api/imports/preview",
            files={"file": ("linked.csv", linked, "text/csv")},
            data={"account_overrides": json.dumps({key: int(acc_id)})},
            headers=ORIGIN,
        )
        assert linked_prev.status_code == 200, linked_prev.text
        body = linked_prev.json()
        assert body["conflict_count"] == 1
        assert body["diff_events"][0]["status"] == "conflict"
        # Commit with the same override works (preview and commit used the same account).
        done = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body["preview_token"],
                "account_overrides": {key: int(acc_id)},
                "conflict_resolutions": {"0": "replace_existing"},
            },
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
        assert done.json()["inserted_events"] == 1
    # CDSL DPC9 linked to the existing account also commits (used to be refused).
    dpc9 = (
        b"01~1208160012345678~ABCDE1234F~2026-04-30\n"
        b"04~INE002A01018~RELIANCE~20~20000~2026-04-30\n"
    )
    with client_for(cfg, conn) as client:
        p2 = client.post(
            "/api/imports/preview",
            files={"file": ("dpc9.dpc9", dpc9, "text/plain")},
            headers=ORIGIN,
        )
        assert p2.status_code == 200, p2.text
        key2 = p2.json()["unconfirmed_accounts"][0]["account_key"]
        p3 = client.post(
            "/api/imports/preview",
            files={"file": ("dpc9.dpc9", dpc9, "text/plain")},
            data={"account_overrides": json.dumps({key2: int(acc_id)})},
            headers=ORIGIN,
        )
        assert p3.status_code == 200, p3.text
        body3 = p3.json()
        done3 = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body3["preview_token"],
                "account_overrides": {key2: int(acc_id)},
            },
            headers=ORIGIN,
        )
        assert done3.status_code == 200, done3.text
    conn.close()


def test_epf_csv_reimport_with_split_says_what_happens_and_how_to_add_it(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    base = chavanni_file(
        ("EPF-ACC", PAN, "epf", "", "", "My EPF", "CONTRIBUTION", "2026-05-01", "1", "1", "60000", "0")
    )
    p = preview_import(conn, base, "epf.csv")
    commit_import(conn, cfg, p, base, pan_confirmations={u.account_key: PAN for u in p.unconfirmed_accounts})

    raw = (
        b"account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees,"
        b"employee_amount,employer_amount\n"
        b"EPF-ACC,ABCDE1234F,epf,,,My EPF,CONTRIBUTION,2026-05-01,1,1,60000,0,45000,15000\n"
    )
    p2 = preview_import(conn, raw, "epf_split.csv")
    assert p2.duplicate_count == 1
    row = p2.diff_events[0]
    assert row.status == "duplicate"
    # It stays a duplicate: the split is not silently dropped by adding a second row.
    assert p2.new_count == 0
    commit_import(conn, cfg, p2, raw)
    assert conn.execute(
        "SELECT count(*) FROM ledger_events WHERE json_extract(detail, '$.employee_amount') IS NOT NULL"
    ).fetchone()[0] == 0
    conn.close()


