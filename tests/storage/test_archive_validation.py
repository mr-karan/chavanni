"""Review A of PR #133: export/import limits, emptiness, import numbers, CSV rules."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.export_format import LEDGER_CSV_SPREADSHEET_MESSAGE
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.parsers.chavanni_csv import parse_chavanni_csv
from chavanni.core.ingest.pipeline import (
    commit_import,
    preview_import,
    reverse_import,
)
from chavanni.core.ledger.engine import load_ledger
from chavanni.core.ledger.mutations import remove_instrument_events
from chavanni.core.ledger.user_actions import commits_so_far, next_seq
from chavanni.core.ledger_export import (
    export_ledger_archive,
    export_ledger_csv,
    parse_ledger_export,
)
from chavanni.core.seed_demo import seed_demo_data
from chavanni.core.settings import get_app_settings
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name

PAN = "ABCDE1234F"


def _cfg(tmp_path: Path, name: str) -> Config:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _demo(tmp_path: Path, name: str = "demo") -> Config:
    cfg = _cfg(tmp_path, name)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
    finally:
        conn.close()
    return cfg


def _client(cfg: Config) -> TestClient:
    conn = connect_rw(cfg.db_path)
    try:
        sess = create_session(conn, scope="full")
    finally:
        conn.close()
    client = TestClient(create_app(cfg), base_url="https://localhost")
    client.cookies.set(session_cookie_name(cfg), sess.session_id)
    return client


def _import_commit(cfg: Config, raw: bytes, name: str = "x.csv") -> int:
    conn = connect_rw(cfg.db_path)
    try:
        prev = preview_import(conn, raw, name, source_kind="chavanni_csv")
        res = commit_import(conn, cfg, prev, raw)
        return res.import_file_id
    finally:
        conn.close()


def _trade_csv(name: str, *, account: str = "MANUAL-234F", qty: str = "5", date: str = "2025-01-10") -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["account", "pan", "kind", "isin", "name", "event_type", "trade_date", "quantity", "price", "amount", "fees"])
    w.writerow([account, PAN, "equity", "INE009A01021", name, "BUY", date, qty, "1600.00", str(float(qty) * 1600), "0"])
    return buf.getvalue().encode()


def _rows(conn, sql: str, params=()) -> list[tuple]:
    return [tuple(r) for r in conn.execute(sql, params).fetchall()]


def test_large_import_commit_cell_roundtrips_through_archive(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "large")
    rows = []
    for i in range(450):
        rows.append(
            [
                "MANUAL-234F",
                PAN,
                "equity",
                "INE009A01021",
                f"Infosys {i}",
                "BUY",
                f"2025-{1 + (i % 12):02d}-{1 + (i % 27):02d}",
                "1",
                "1600.00",
                "1600.00",
                "0",
            ]
        )
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["account", "pan", "kind", "isin", "name", "event_type", "trade_date", "quantity", "price", "amount", "fees"])
    w.writerows(rows)
    raw = buf.getvalue().encode()
    _import_commit(cfg, raw, "big.csv")
    conn = connect_rw(cfg.db_path)
    try:
        longest = max(len(r[0]) for r in conn.execute("SELECT content FROM import_commits"))
        assert longest > 131_072
        archive = export_ledger_archive(conn)
    finally:
        conn.close()
    fresh = _cfg(tmp_path, "large_dst")
    conn = connect_rw(fresh.db_path)
    try:
        preview = preview_import(conn, archive, "big.zip")
        res = commit_import(conn, fresh, preview, archive)
        assert res.inserted_events == 450
        assert conn.execute("SELECT count(*) FROM import_commits").fetchone()[0] == 1
        assert max(len(r[0]) for r in conn.execute("SELECT content FROM import_commits")) > 131_072
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 450
    finally:
        conn.close()
    # The archive writer itself refused to hand out anything unreadable.
    assert parse_ledger_export(archive).format_version == 1


def test_feed_only_database_counts_empty_and_archive_settings_win(tmp_path: Path) -> None:
    src = _demo(tmp_path, "src")
    conn = connect_rw(src.db_path)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('staleness_cas_days', '42', '2026-01-01T00:00:00+00:00') "
                "ON CONFLICT(key) DO UPDATE SET value='42'"
            )
        archive = export_ledger_archive(conn)
    finally:
        conn.close()

    dst = _cfg(tmp_path, "dst")
    conn = connect_rw(dst.db_path)
    try:
        # What the scheduler leaves on a fresh install: benchmark instrument + prices, job_runs,
        # changed settings. No user-entered or imported data.
        with write_tx(conn):
            conn.execute(
                "INSERT INTO instruments (id, kind, ticker, exchange, name, currency) "
                "VALUES (1, 'benchmark', 'NIFTY50', 'NSE', 'Nifty 50 TRI Proxy', 'INR')"
            )
            conn.execute(
                "INSERT INTO prices (instrument_id, as_of, source, price, currency) "
                "VALUES (1, '2026-12-19', 'mfapi_nifty50_tri', '25000.00', 'INR')"
            )
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('sync-benchmark', 'ok', '2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00', '{}')"
            )
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('staleness_cas_days', '40', '2026-01-01T00:00:00+00:00') "
                "ON CONFLICT(key) DO UPDATE SET value='40'"
            )
        preview = preview_import(conn, archive, "ledger.zip")
        assert any("settings replace" in w for w in preview.warnings)
        res = commit_import(conn, dst, preview, archive)
        assert res.inserted_events > 0
        assert get_app_settings(conn)["staleness_cas_days"] == "42"
        assert conn.execute("SELECT name FROM instruments WHERE id = 1").fetchone()[0] == "Parag Parikh Flexi Cap Fund - Direct Growth"
    finally:
        conn.close()

    # A real user-entered PAN means non-empty and the refusal message is the clear one.
    dst2 = _demo(tmp_path, "dst2")
    conn = connect_rw(dst2.db_path)
    try:
        before = list(conn.iterdump())
        preview = preview_import(conn, archive, "ledger.zip")
        with pytest.raises(IngestionError) as excinfo:
            commit_import(conn, dst2, preview, archive)
        assert "no user-entered or imported data" in str(excinfo.value)
        assert "cannot be stored" not in str(excinfo.value)
        assert list(conn.iterdump()) == before
    finally:
        conn.close()


def test_never_reuses_import_numbers_and_followup_undo_is_identical(tmp_path: Path) -> None:
    def run_steps(cfg: Config) -> tuple[list[tuple], int, int]:
        # Import tradebook 1 (5 INFY), tradebook 2 (RELIANCE), undo 2, remove INFY.
        _import_commit(cfg, _trade_csv("Infosys Ltd", qty="5", date="2025-01-10"), "one.csv")
        two = _trade_csv("Reliance Industries Ltd", qty="3", date="2025-01-11")
        file2 = _import_commit(cfg, two, "two.csv")
        conn = connect_rw(cfg.db_path)
        try:
            reverse_import(conn, file2)
            inst_id = conn.execute(
                "SELECT id FROM instruments WHERE lower(name) LIKE 'infosys%'"
            ).fetchone()[0]
            remove_instrument_events(conn, int(inst_id), ignore_future_imports=False)
            return [], commits_so_far(conn), next_seq(conn, "user_actions")
        finally:
            conn.close()

    cfg_a = _cfg(tmp_path, "a")
    run_steps(cfg_a)
    conn = connect_rw(cfg_a.db_path)
    try:
        archive = export_ledger_archive(conn)
        commit_high_a = commits_so_far(conn)
        action_next_a = next_seq(conn, "user_actions")
    finally:
        conn.close()
    cfg_b = _cfg(tmp_path, "b")
    conn = connect_rw(cfg_b.db_path)
    try:
        prev = preview_import(conn, archive, "ledger.zip")
        commit_import(conn, cfg_b, prev, archive)
        assert commits_so_far(conn) >= commit_high_a
        assert next_seq(conn, "user_actions") >= action_next_a
    finally:
        conn.close()

    for cfg in (cfg_a, cfg_b):
        _import_commit(cfg, _trade_csv("Infosys Ltd", qty="100", date="2025-02-01"), "hundred.csv")
        last = _import_commit(cfg, _trade_csv("Infosys Ltd", qty="7", date="2025-02-02"), "seven.csv")
        conn = connect_rw(cfg.db_path)
        try:
            reverse_import(conn, last)
            ledger = load_ledger(conn)
            from chavanni.core.ledger.engine import compute_holdings

            holdings = {h.name: h.units for h in compute_holdings(ledger)}
            from decimal import Decimal

            assert holdings.get("Infosys Ltd") == Decimal("100")
        finally:
            conn.close()


def test_ledger_csv_is_refused_and_template_large_rules(tmp_path: Path) -> None:
    cfg = _demo(tmp_path, "csv")
    conn = connect_rw(cfg.db_path)
    try:
        csv_text = export_ledger_csv(conn)
        conn.close()
        conn = connect_rw(cfg.db_path)
        client = _client(cfg)
        hdrs = {"Origin": "https://localhost"}
        for path in ("/api/imports/preview",):
            r = client.post(
                path,
                files={"file": ("chavanni_ledger.csv", csv_text.encode(), "text/csv")},
                headers=hdrs,
            )
            assert r.status_code == 400, r.text
            assert r.json()["detail"] == LEDGER_CSV_SPREADSHEET_MESSAGE
        # Even with an explicit source_kind it is refused, before the Zerodha detection.
        r = client.post(
            "/api/imports/preview",
            files={"file": ("chavanni_ledger.csv", csv_text.encode(), "text/csv")},
            data={"source_kind": "chavanni_csv"},
            headers=hdrs,
        )
        assert r.status_code == 400
        assert r.json()["detail"] == LEDGER_CSV_SPREADSHEET_MESSAGE
    finally:
        conn.close()

    # A universal Chavanni CSV template row with fewer columns than the header is refused with
    # its row number, and nothing is saved.
    template = (
        b"account,pan,kind,isin,ticker,name,event_type,trade_date,quantity,price,amount,fees\n"
        b"MANUAL-234F,ABCDE1234F,equity,INE009A01021,INFY,Infosys Ltd,BUY,2025-01-10,5,1600.00,8000.00,0\n"
        b"MANUAL-234F,ABCDE1234F,equity,INE009A01021,INFY,Infosys Ltd,BUY,2025-01-11,5\n"
    )
    conn = connect_rw(cfg.db_path)
    try:
        before = list(conn.iterdump())
        with pytest.raises(IngestionError, match=r"line 3: has fewer columns than the header"):
            preview_import(conn, template, "short.csv", source_kind="chavanni_csv")
        assert list(conn.iterdump()) == before
    finally:
        conn.close()

    # CR-only line endings are read as rows.
    cr_only = (
        b"account,pan,kind,isin,name,event_type,trade_date,quantity,price,amount,fees\r"
        b"MANUAL-234F,ABCDE1234F,equity,INE009A01021,Infosys Ltd,BUY,2025-01-10,5,1600.00,8000.00,0\r"
    )
    parsed = parse_chavanni_csv(cr_only)
    assert len(parsed.events) == 1
    # Spreadsheet-saved formats / bad text are refused with a clear message, not a crash.
    for bad in (
        "\ufeff".encode("utf-16"),  # UTF-16
        b"account;pan;kind;isin;name;event_type;trade_date;quantity;price;amount;fees\nx;y\n",
        (
            b"account,pan,kind,isin,name,event_type,trade_date,quantity,price,amount,fees\n"
            b"MANUAL-234F,ABCDE1234F,equity,INE009A01021,Infosys Ltd,BUY,10/01/2025,5,1600.00,8000.00,0\n"
        ),
        (
            b"account,pan,kind,isin,name,event_type,trade_date,quantity,price,amount,fees\n"
            b"MANUAL-234F,ABCDE1234F,equity,INE009A01021,Infosys Ltd,BUY,2025-01-10,1e2,1600.00,160000.00,0\n"
        ),
    ):
        with pytest.raises(IngestionError):
            parse_chavanni_csv(bad)


def _mutate_archive(original: bytes, mutate: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as zin, zipfile.ZipFile(out, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info.filename, mutate.get(info.filename, zin.read(info.filename)))
    return out.getvalue()


def _edit_csv_cell(text: str, row_index: int, column: str, value: str) -> bytes:
    rows = list(csv.reader(io.StringIO(text)))
    idx = rows[0].index(column)
    rows[row_index][idx] = value
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue().encode()


def test_archive_refuses_too_large_numbers_bad_dates_and_wrong_schema_version(
    tmp_path: Path,
) -> None:
    src = _demo(tmp_path, "src")
    conn = connect_rw(src.db_path)
    try:
        archive = export_ledger_archive(conn)
    finally:
        conn.close()
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        files = {name: zf.read(name) for name in zf.namelist()}
    dst = _cfg(tmp_path, "dst")

    def attempt(data: bytes) -> str:
        conn = connect_rw(dst.db_path)
        try:
            before = list(conn.iterdump())
            with pytest.raises(IngestionError) as excinfo:
                preview = preview_import(conn, data, "bad.zip")
                commit_import(conn, dst, preview, data)
            assert list(conn.iterdump()) == before
            return str(excinfo.value)
        finally:
            conn.close()

    # Wrong timestamp text in import_files.imported_at.
    mutated = dict(files)
    mutated["import_files.csv"] = _edit_csv_cell(
        files["import_files.csv"].decode(), 1, "imported_at", "yesterday"
    )
    assert "imported_at" in attempt(_mutate_archive(archive, mutated))

    # Amount 1e400.
    mutated = dict(files)
    events_text = files["ledger_events.csv"].decode()
    events_rows = list(csv.reader(io.StringIO(events_text)))
    amount_idx = events_rows[0].index("amount")
    events_rows[1][amount_idx] = "1e400"
    buf = io.StringIO()
    csv.writer(buf).writerows(events_rows)
    mutated["ledger_events.csv"] = buf.getvalue().encode()
    msg = attempt(_mutate_archive(archive, mutated))
    assert "amount" in msg and ("large" in msg or "decimal" in msg)

    # Integer too large for SQLite.
    mutated = dict(files)
    mutated["instruments.csv"] = _edit_csv_cell(
        files["instruments.csv"].decode(), 1, "id", "99999999999999999999999999"
    )
    msg = attempt(_mutate_archive(archive, mutated))
    assert "id" in msg and "large" in msg.lower()

    # Manifest schema_version 99.
    mutated = dict(files)
    manifest_text = files["manifest.csv"].decode()
    mutated["manifest.csv"] = _edit_csv_cell(manifest_text, 1, "schema_version", "99")
    msg = attempt(_mutate_archive(archive, mutated))
    assert "schema version 99" in msg and "newer" in msg
