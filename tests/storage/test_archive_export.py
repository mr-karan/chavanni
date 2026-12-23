"""Issue #33: ledger export and import, shared columns, zip checks, table classification."""

from __future__ import annotations

import csv
import io
import sqlite3
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.export_format import (
    EVENT_COLUMNS,
    EXPORTED_TABLES,
    LEFT_OUT_COLUMNS,
    LEFT_OUT_TABLES,
    REBUILT_FROM_FEED_TABLES,
    TABLE_COLUMNS,
)
from chavanni.core.ingest.models import IngestionError
from chavanni.core.ingest.pipeline import commit_import, preview_import
from chavanni.core.ledger_export import (
    export_ledger_archive,
    export_ledger_csv,
)
from chavanni.core.seed_demo import seed_demo_data
from chavanni.web.app import create_app
from chavanni.web.auth import create_session, session_cookie_name


def _cfg(tmp_path: Path, name: str = "a") -> Config:
    cfg = Config.load(data_dir=tmp_path / name / "data", config_dir=tmp_path / name / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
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


def _demo_cfg(tmp_path: Path, name: str = "a") -> Config:
    cfg = _cfg(tmp_path, name)
    conn = connect_rw(cfg.db_path)
    try:
        seed_demo_data(conn)
    finally:
        conn.close()
    return cfg


def _export_and_import(src: Config, dst: Config) -> tuple[bytes, object]:
    sconn = connect_rw(src.db_path)
    try:
        data = export_ledger_archive(sconn)
    finally:
        sconn.close()
    dconn = connect_rw(dst.db_path)
    try:
        preview = preview_import(dconn, data, "chavanni_ledger.zip")
        result = commit_import(dconn, dst, preview, data)
    finally:
        dconn.close()
    return data, result


def _json_api(client: TestClient, path: str) -> object:
    r = client.get(path)
    assert r.status_code == 200, (path, r.status_code, r.text[:400])
    return r.json()


def test_export_import_demo_roundtrip_identical_and_second_import_adds_nothing(
    tmp_path: Path,
) -> None:
    src = _demo_cfg(tmp_path, "src")
    # Add user-entered facts beyond the seed: renamed PAN, custom account, tax-class override,
    # ignored instrument, manual corporate action with record/allotment dates, edited SGB details,
    # and an EPF contribution with an employee/employer split.
    client = _client(src)
    hdrs = {"Origin": "https://localhost"}
    meta = client.get("/api/meta").json()
    pan = next(p for p in meta["pans"] if p["pan"] == "ABCDE1234F")
    r = client.patch(
        f"/api/settings/pans/{pan['pan_id']}",
        json={"label": "Aarav Renamed", "is_primary": True},
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/manual-events",
        json={
            "pan": "ABCDE1234F",
            "kind": "custom",
            "name": "Custom Asset",
            "event_type": "BUY",
            "trade_date": "2025-04-10",
            "quantity": "1",
            "price": "100",
            "amount": "100",
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    inst_id = r.json().get("instrument_id")
    if inst_id is None:
        rows = client.get("/api/events?limit=5000").json()
        custom_ev = next(e for e in rows if e["instrument_name"] == "Custom Asset")
        inst_id = custom_ev["instrument_id"]
    assert inst_id is not None
    r = client.post(
        "/api/corporate-actions",
        json={
            "instrument_id": inst_id,
            "action_kind": "BONUS",
            "ex_date": "2025-04-17",
            "record_date": "2025-04-20",
            "allotment_date": "2025-05-10",
            "ratio_num": "1",
            "ratio_den": "2",
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    # Tax class override on a fund.
    holdings = _json_api(client, "/api/holdings")
    fund = next(h for h in holdings if h["kind"] == "mutual_fund")
    r = client.put(
        f"/api/instruments/{fund['instrument_id']}/classification",
        json={"before_fy2025_26": "specified_mf", "from_fy2025_26": "equity_oriented"},
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    # Ignored instrument (user choice).
    r = client.patch(
        "/api/settings/preferences",
        json={"preferences": {"per_holding_lookups_enabled": "false"}},
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    # SGB user details metadata for an SGB whose ISIN is not in the built-in table.
    r = client.post(
        "/api/manual-events",
        json={
            "pan": "ABCDE1234F",
            "kind": "sgb",
            "name": "Custom SGB",
            "event_type": "BUY",
            "trade_date": "2025-01-02",
            "quantity": "1",
            "price": "5000",
            "amount": "5000",
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    custom_sgb = next(
        h for h in _json_api(client, "/api/holdings") if h["name"] == "Custom SGB"
    )
    r = client.patch(
        f"/api/instruments/{custom_sgb['instrument_id']}/sgb-details",
        json={
            "issue_date": "2020-01-01",
            "maturity_date": "2028-01-01",
            "face_value": "5000",
            "coupon_pct": "2.5",
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    # Enter a purchase date on an unknown-date opening lot so original_acq_date round-trips.
    all_events = _json_api(client, "/api/events?limit=5000")
    wipro_open = next(
        e for e in all_events
        if e["event_type"] == "OPENING_LOT" and e["instrument_name"].startswith("Wipro")
    )
    r = client.patch(
        f"/api/events/{wipro_open['id']}", json={"acquired_on": "2020-01-15"}, headers=hdrs
    )
    assert r.status_code == 200, r.text
    # A user-entered 31-Jan-2018 FMV (schema v5 keyed by instrument and source) must round-trip.
    hdfc_hold = next(h for h in holdings if h["name"].startswith("HDFC Bank"))
    r = client.put(
        f"/api/instruments/{hdfc_hold['instrument_id']}/fmv-2018",
        json={"fmv": "2000.00"},
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    # A dismissed note is a user choice too.
    sconn = connect_rw(src.db_path)
    try:
        with write_tx(sconn):
            sconn.execute(
                "INSERT INTO dismissed_notes (note_key, action, until_date, updated_at) "
                "VALUES ('test:note:key', 'dismiss', NULL, '2026-01-01T00:00:00+00:00')"
            )
    finally:
        sconn.close()

    src_client = client
    api_paths = [
        "/api/meta",
        "/api/holdings",
        "/api/lots",
        "/api/reconcile",
        "/api/income",
        "/api/analytics/look-through",
        "/api/events?limit=5000",
    ]
    meta_src = _json_api(src_client, "/api/meta")
    fy = meta_src["current_fy"]
    for p in meta_src["pans"]:
        api_paths.append(f"/api/gains?fy={fy}&pan_id={p['pan_id']}")
    before = {path: _json_api(src_client, path) for path in api_paths}

    sconn = connect_rw(src.db_path)
    try:
        archive_bytes = export_ledger_archive(sconn)
    finally:
        sconn.close()
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
        event_rows = list(csv.DictReader(io.StringIO(zf.read("ledger_events.csv").decode())))
    assert {"cost_known", "acquired_known", "original_acq_date", "employee_amount", "employer_amount"} <= set(event_rows[0])
    assert any(r["original_acq_date"] == "2020-01-15" for r in event_rows)
    assert any(r["cost_known"] == "false" for r in event_rows)
    assert any(r["employee_amount"] == "340000.00" for r in event_rows)

    dst = _cfg(tmp_path, "dst")
    data, result = _export_and_import(src, dst)
    assert result.inserted_events > 0
    assert result.already_imported is False

    dst_client = _client(dst)
    for path in api_paths:
        after = _json_api(dst_client, path)
        if path == "/api/meta":
            # The cache token reflects import-file bookkeeping as well as ledger data, so the
            # fresh import has a new token; every portfolio field must still match.
            before_meta = {k: v for k, v in before[path].items() if k != "ledger_version"}
            after_meta = {k: v for k, v in after.items() if k != "ledger_version"}
            assert after_meta == before_meta, f"{path} differs after export/import"
        else:
            assert after == before[path], f"{path} differs after export/import"
    # The user-entered 2018 FMV and the existing stored value both came back.
    conn_nav = connect_rw(dst.db_path)
    try:
        nav_rows = conn_nav.execute(
            "SELECT source, fmv FROM nav_2018_01_31 WHERE instrument_id = ? ORDER BY source",
            (hdfc_hold["instrument_id"],),
        ).fetchall()
        assert [(r["source"], r["fmv"]) for r in nav_rows] == [
            ("nse_seed", "1810.00"),
            ("user", "2000.00"),
        ]
    finally:
        conn_nav.close()
    # Specifically the facts from the issue.
    events = _json_api(dst_client, "/api/events?limit=5000")
    assert any(e["instrument_name"] == "Custom Asset" for e in events)
    sgbs = [h for h in _json_api(dst_client, "/api/holdings") if h["kind"] == "sgb"]
    assert sgbs == [h for h in _json_api(src_client, "/api/holdings") if h["kind"] == "sgb"]

    # Compare every exported table via the portable archive representation (which restores full
    # PANs and decrypts history), ignoring the app_settings marker key added by the import.
    from chavanni.core.ledger_export import parse_ledger_export

    src_conn = connect_rw(src.db_path)
    dst_conn = connect_rw(dst.db_path)
    try:
        src_tables = parse_ledger_export(export_ledger_archive(src_conn)).tables
        dst_tables = parse_ledger_export(export_ledger_archive(dst_conn)).tables
        for table in sorted(EXPORTED_TABLES):
            a = src_tables.get(table, [])
            b = dst_tables.get(table, [])
            if table == "app_settings":
                a = [r for r in a if not str(r.get("key", "")).startswith("imported_ledger_export:")]
                b = [r for r in b if not str(r.get("key", "")).startswith("imported_ledger_export:")]
            assert sorted(b, key=lambda r: str(sorted(r.items()))) == sorted(
                a, key=lambda r: str(sorted(r.items()))
            ), table
        before_counts = {
            t: dst_conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in EXPORTED_TABLES
        }
        # Importing the same archive again changes nothing (same database).
        preview2 = preview_import(dst_conn, data, "chavanni_ledger.zip")
        assert preview2.already_imported is True
        result2 = commit_import(dst_conn, dst, preview2, data)
        assert result2.already_imported is True
        assert result2.inserted_events == 0
        after_counts = {
            t: dst_conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in EXPORTED_TABLES
        }
        assert after_counts == before_counts
    finally:
        src_conn.close()
        dst_conn.close()


def test_export_csv_formula_cells_are_safe_and_roundtrip_through_importer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, "formula")
    client = _client(cfg)
    hdrs = {"Origin": "https://localhost"}
    names = ["=SUM(A1)", "+CMD()", "-3+4", "@evil", "'already-quoted"]
    for index, name in enumerate(names):
        r = client.post(
            "/api/manual-events",
            json={
                "pan": "ABCDE1234F",
                "kind": "custom",
                "name": name,
                "event_type": "BUY",
                "trade_date": "2025-01-01",
                "quantity": "1",
                "price": str(10 + index),
                "amount": str(10 + index),
            },
            headers=hdrs,
        )
        assert r.status_code == 200, (name, r.text)
    conn = connect_rw(cfg.db_path)
    try:
        csv_text = export_ledger_csv(conn)
        zip_bytes = export_ledger_archive(conn)
    finally:
        conn.close()
    # No raw formula cell appears at the start of a CSV field.
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == len(names)
    for row in rows:
        for col in ("name", "account", "pan", "event_type"):
            value = row[col]
            assert not value.startswith(("=", "+", "-", "@")), (col, value)
        assert row["format_version"] == "1"
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        assert tuple(next(csv.reader(io.StringIO(zf.read("ledger_events.csv").decode())))[: len(EVENT_COLUMNS)]) == EVENT_COLUMNS
        zip_rows = list(csv.DictReader(io.StringIO(zf.read("ledger_events.csv").decode())))
    for row in zip_rows:
        for col in ("name", "account", "pan", "event_type"):
            assert not row[col].startswith(("=", "+", "-", "@")), (col, row[col])

    # The archive restores the exact names, including the leading apostrophe one.
    dst = _cfg(tmp_path, "formula_dst")
    _export_and_import(cfg, dst)
    dconn = connect_rw(dst.db_path)
    try:
        restored = [r[0] for r in dconn.execute("SELECT name FROM instruments ORDER BY id")]
    finally:
        dconn.close()
    assert restored == names

    # The events-only CSV is for spreadsheets only; importing it is refused with a clear message.
    dst2 = _cfg(tmp_path, "formula_dst2")
    dconn2 = connect_rw(dst2.db_path)
    try:
        with pytest.raises(IngestionError, match="copy for spreadsheets"):
            preview_import(dconn2, csv_text.encode("utf-8"), "chavanni_ledger.csv", source_kind="chavanni_csv")
    finally:
        dconn2.close()


def _mutate_zip(
    original: bytes, mutate: dict[str, bytes | None], **extra
) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as zin, zipfile.ZipFile(out, "w") as zout:
        for info in zin.infolist():
            if info.filename in mutate:
                value = mutate[info.filename]
                if value is not None:
                    zout.writestr(info.filename, value)
            else:
                zout.writestr(info.filename, zin.read(info.filename))
        for name, content in extra.items():
            zout.writestr(name, content)
    return out.getvalue()


def _empty_unchanged(cfg: Config, action) -> None:  # noqa: ANN001
    conn = connect_rw(cfg.db_path)
    try:
        before = list(conn.iterdump())
        with pytest.raises(IngestionError) as excinfo:
            action(conn)
    finally:
        conn.close()
    conn = connect_rw(cfg.db_path)
    try:
        assert list(conn.iterdump()) == before
    finally:
        conn.close()
    return str(excinfo.value)


def test_bad_archives_are_refused_with_clear_messages_and_change_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _cfg(tmp_path, "good")
    conn = connect_rw(src.db_path)
    try:
        seed_demo_data(conn)
        good = export_ledger_archive(conn)
    finally:
        conn.close()
    dst = _cfg(tmp_path, "bad")
    raw_events = None
    with zipfile.ZipFile(io.BytesIO(good)) as zf:
        raw_events = zf.read("ledger_events.csv").decode()
    manifest = (
        "format_version,exported_at,schema_version,import_commits_seq,user_actions_seq\n"
        "999,2026-01-01,4,0,0\n"
    )

    def parse_attempt(conn: sqlite3.Connection, data: bytes) -> None:  # noqa: ANN001
        preview = preview_import(conn, data, "chavanni_ledger.zip")
        commit_import(conn, dst, preview, data)

    msg = _empty_unchanged(
        dst, lambda c: parse_attempt(c, _mutate_zip(good, {"manifest.csv": manifest.encode()}))
    )
    assert "format version" in msg and "999" in msg

    # Remove one required column cleanly with the csv module.
    parsed = list(csv.reader(io.StringIO(raw_events)))
    idx = parsed[0].index("cost_known")
    reduced = [row[:idx] + row[idx + 1 :] for row in parsed]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerows(reduced)
    msg = _empty_unchanged(
        dst, lambda c: parse_attempt(c, _mutate_zip(good, {"ledger_events.csv": buf.getvalue().encode()}))
    )
    assert "missing column" in msg and "cost_known" in msg

    corrupt = good[: len(good) // 2]
    msg = _empty_unchanged(dst, lambda c: parse_attempt(c, corrupt))
    assert "damaged" in msg.lower() or "not a valid zip" in msg.lower()

    # A crafted entry path never becomes a file path and is refused.
    evil = tmp_path / "evil.txt"
    msg = _empty_unchanged(
        dst, lambda c: parse_attempt(c, _mutate_zip(good, {}, **{"../evil.txt": b"boom"}))
    )
    assert not evil.exists()
    assert "unsafe" in msg.lower() or "unexpected" in msg.lower()

    # Size limit on unpacking.
    monkeypatch.setattr("chavanni.core.ledger_export.MAX_UNCOMPRESSED_BYTES", 100)
    msg = _empty_unchanged(dst, lambda c: parse_attempt(c, good))
    assert "refused" in msg.lower() or "large" in msg.lower() or "MB" in msg


def assert_exported_columns_are_classified(conn: sqlite3.Connection) -> None:
    """Every column of an exported table is in its archive CSV list or left out with a reason."""
    assert set(LEFT_OUT_COLUMNS) <= set(EXPORTED_TABLES)
    for table, columns in LEFT_OUT_COLUMNS.items():
        for column, reason in columns.items():
            assert reason.strip(), (table, column)
    for table in sorted(EXPORTED_TABLES):
        actual = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
        archive = set(
            EVENT_COLUMNS if table == "ledger_events" else TABLE_COLUMNS[f"{table}.csv"]
        )
        left_out = LEFT_OUT_COLUMNS.get(table, {})
        assert set(left_out) <= actual, table
        assert not (set(left_out) & archive), table
        missing = sorted(actual - archive - set(left_out))
        assert not missing, (
            f"Exported table {table} has column(s) the archive does not export or list as "
            f"left out: {', '.join(missing)}. Add them to TABLE_COLUMNS/EVENT_COLUMNS, or to "
            "LEFT_OUT_COLUMNS with the reason."
        )


def test_every_schema_table_is_classified(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, "schema")
    conn = connect_rw(cfg.db_path)
    try:
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert_exported_columns_are_classified(conn)
    finally:
        conn.close()
    exported = set(EXPORTED_TABLES)
    rebuilt = set(REBUILT_FROM_FEED_TABLES)
    left_out = set(LEFT_OUT_TABLES)
    assert exported.isdisjoint(rebuilt) and exported.isdisjoint(left_out) and rebuilt.isdisjoint(left_out)
    assert exported | rebuilt | left_out == tables
    # Every exported table is actually written to the archive by a known CSV column list.
    for table in exported:
        if table == "ledger_events":
            assert set(TABLE_COLUMNS["ledger_events.csv"]) == set(EVENT_COLUMNS)
        else:
            assert f"{table}.csv" in TABLE_COLUMNS, table
    # Every deliberately left-out table explains why and is not in the archive.
    for table, reason in LEFT_OUT_TABLES.items():
        assert reason.strip()
        assert f"{table}.csv" not in TABLE_COLUMNS
    # Tables from the archive columns are all real schema tables.
    archive_tables = {name.removesuffix(".csv") for name in TABLE_COLUMNS}
    assert archive_tables <= tables
def test_web_export_archive_endpoints_and_unknown_csv_version(tmp_path: Path) -> None:
    src = _demo_cfg(tmp_path, "web")
    client = _client(src)
    hdrs = {"Origin": "https://localhost"}
    z = client.get("/api/export/ledger.zip")
    assert z.status_code == 200
    assert z.headers["content-type"].startswith("application/zip")
    assert "chavanni_ledger.zip" in z.headers["content-disposition"]
    assert zipfile.is_zipfile(io.BytesIO(z.content))

    csv_r = client.get("/api/export/ledger.csv")
    assert csv_r.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_r.text)))
    assert rows
    assert "format_version" in rows[0] and "pan" in rows[0] and "name" in rows[0]

    dst = _cfg(tmp_path, "web_dst")
    dclient = _client(dst)
    prev = dclient.post(
        "/api/imports/preview",
        files={"file": ("chavanni_ledger.zip", z.content, "application/zip")},
        headers=hdrs,
    )
    assert prev.status_code == 200, prev.text
    token = prev.json()["preview_token"]
    assert prev.json()["source_kind"] == "chavanni_export"
    commit = dclient.post(
        "/api/imports/commit", json={"preview_token": token}, headers=hdrs
    )
    assert commit.status_code == 200, commit.text
    assert commit.json()["inserted_events"] > 0
    # Uploading the same export again adds nothing.
    prev2 = dclient.post(
        "/api/imports/preview",
        files={"file": ("chavanni_ledger.zip", z.content, "application/zip")},
        headers=hdrs,
    )
    assert prev2.status_code == 200
    assert prev2.json()["already_imported"] is True
    commit2 = dclient.post(
        "/api/imports/commit", json={"preview_token": prev2.json()["preview_token"]}, headers=hdrs
    )
    assert commit2.status_code == 200
    assert commit2.json()["inserted_events"] == 0

    # An unknown format version in an events CSV is refused with a clear message.
    bad_csv = csv_r.text.replace("format_version", "format_version", 1).splitlines()
    header = bad_csv[0].split(",")
    version_idx = header.index("format_version")
    bad_rows = [header]
    for line in bad_csv[1:]:
        cells = next(csv.reader([line]))
        cells[version_idx] = "999"
        buf = io.StringIO()
        csv.writer(buf, lineterminator="").writerow(cells)
        bad_rows.append(next(csv.reader([buf.getvalue()])))
    out = io.StringIO()
    csv.writer(out).writerows(bad_rows)
    r = dclient.post(
        "/api/imports/preview",
        files={"file": ("ledger.csv", out.getvalue().encode(), "text/csv")},
        headers=hdrs,
    )
    assert r.status_code == 400
    assert r.json()["detail"] == (
        "This file is a copy for spreadsheets. To move your data, use Export → Full ledger archive."
    )
