"""Reread keeps accounts, conflicts and deleted rows visible. All data is made up."""

from __future__ import annotations

import dataclasses
import json
import random
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from chavanni.core.db.connect import write_tx
from chavanni.core.ingest.models import compute_dedup_key
from chavanni.core.ingest.pipeline import commit_import, preview_import, reverse_import
from chavanni.core.ledger.mutations import delete_events, edit_event
from tests.ingest.test_import_guidance import (
    HDFC,
    INFY,
    ORIGIN,
    PAN,
    REL,
    chavanni_file,
    client_for,
    setup,
    units,
    zerodha,
)

OTHER_PAN = "QQQQQ1111Q"


def parse_real(raw: bytes, name: str):
    from chavanni.core.ingest.pipeline.preview import detect_and_parse

    return detect_and_parse(raw, name)


def mutate_event(ev, **changes):
    """Change what an older parser read for one row, with its dedup key recomputed."""
    data = dataclasses.asdict(ev)
    data.update(changes)
    if any(k in changes for k in ("trade_date", "quantity", "amount")):
        ext = str(data.get("detail", {}).get("trade_id") or "").strip() or None
        changes["dedup_key"] = compute_dedup_key(
            event_type=data["event_type"],
            instrument_key=data["instrument_key"],
            trade_date=data["trade_date"],
            quantity=data["quantity"],
            amount=data["amount"],
            external_ref=ext,
        )
    return dataclasses.replace(ev, **changes)


def import_with_statement(conn, cfg, raw: bytes, name: str, statement, *, pan=PAN):
    with patch("chavanni.core.ingest.pipeline.preview.detect_and_parse", return_value=statement):
        prev = preview_import(conn, raw, name)
        commit_import(
            conn,
            cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: pan for u in prev.unconfirmed_accounts},
            depository_answers={
                g.group_key: "add" for g in prev.depository_groups if g.needs_answer
            }
            or None,
        )
    return prev


def old_statement(raw: bytes, name: str, mutate):
    real = parse_real(raw, name)
    events = mutate(list(real.events))
    return dataclasses.replace(
        real, parser_version="old-parser-v0", events=events
    )


def reread_api(client: TestClient, import_file_id: int, **data):
    return client.post(f"/api/imports/{import_file_id}/reread", data=data, headers=ORIGIN)


def commit_preview_api(client: TestClient, preview: dict, **extra):
    body = {
        "preview_token": preview["preview_token"],
        **extra,
    }
    return client.post("/api/imports/commit", json=body, headers=ORIGIN)


# --------------------------------------------------------------------------------------
# 1. Re-read = undo + ordinary import
# --------------------------------------------------------------------------------------


def test_reread_keeps_ravi_on_ravi_and_does_not_move_to_asha(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    # Asha (PAN) has her own holding; Ravi (OTHER_PAN) imports 100 HDFCBANK.
    asha_raw = zerodha(("RELIANCE", REL, "2026-04-11", "buy", "10", "1000.00", ""))
    p_asha = preview_import(conn, asha_raw, "asha.csv")
    commit_import(
        conn, cfg, p_asha, asha_raw,
        pan_confirmations={u.account_key: PAN for u in p_asha.unconfirmed_accounts},
    )
    ravi_raw = zerodha(("HDFCBANK", HDFC, "2026-04-10", "buy", "100", "1600.00", ""))
    p_ravi = preview_import(conn, ravi_raw, "ravi_tradebook.csv")
    r_ravi = commit_import(
        conn, cfg, p_ravi, ravi_raw,
        pan_confirmations={u.account_key: OTHER_PAN for u in p_ravi.unconfirmed_accounts},
    )
    assert units(conn, HDFC, pan=OTHER_PAN) == Decimal("100")
    assert units(conn, HDFC, pan=PAN) == Decimal("0")

    with client_for(cfg, conn) as client:
        prev = reread_api(client, r_ravi.import_file_id)
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["reread"] is not None
        assert body["reread"]["nothing_changes"] is True
        assert body["reread"]["holding_changes"] == []
        # The saved confirmation is the starting choice, never the first known PAN (Asha).
        starting = body["reread"]["starting_pan_confirmations"]
        assert list(starting.values()) == [OTHER_PAN]
        assert all(u["confirmed_pan"] in (None, OTHER_PAN) for u in body["unconfirmed_accounts"])
        # Commit without resending anything keeps Ravi's row on Ravi.
        done = commit_preview_api(client, body)
        assert done.status_code == 200, done.text

    assert units(conn, HDFC, pan=OTHER_PAN) == Decimal("100")
    assert units(conn, HDFC, pan=PAN) == Decimal("0")
    assert conn.execute(
        "SELECT count(*) FROM ledger_events WHERE event_type != 'REVERSAL' "
        "AND NOT EXISTS (SELECT 1 FROM ledger_events r WHERE r.event_type = 'REVERSAL' "
        "AND r.related_event_id = ledger_events.id)"
    ).fetchone()[0] == 2
    conn.close()


def test_reread_keeps_linked_account_and_shows_conflicts_with_it(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    broker = zerodha(("HDFCBANK", HDFC, "2026-04-10", "buy", "10", "1600.00", ""))
    p = preview_import(conn, broker, "broker.csv")
    commit_import(conn, cfg, p, broker, pan_confirmations={u.account_key: PAN for u in p.unconfirmed_accounts})
    # Link a second file to the same account at preview.
    other = zerodha(
        ("HDFCBANK", HDFC, "2026-04-10", "buy", "10", "1650.00", "T2"),
        ("INFY", INFY, "2026-04-12", "buy", "5", "1800.00", ""),
    )
    p2 = preview_import(conn, other, "linked.csv")
    key = p2.accounts[0].account_key
    acc_id = conn.execute("SELECT id FROM accounts WHERE institution = 'Zerodha' AND status = 'active'").fetchone()[0]
    p2 = preview_import(conn, other, "linked.csv", account_overrides={key: int(acc_id)})
    assert any(d.status == "conflict" for d in p2.diff_events)
    r2 = commit_import(
        conn, cfg, p2, other,
        pan_confirmations={u.account_key: PAN for u in p2.unconfirmed_accounts},
        account_overrides={key: int(acc_id)},
        conflict_resolutions={d.row_index: "skip" for d in p2.diff_events if d.status == "conflict"},
    )
    before_units = units(conn, HDFC)
    with client_for(cfg, conn) as client:
        prev = reread_api(client, r2.import_file_id)
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["reread"]["starting_account_overrides"] == {key: int(acc_id)}
        assert body["reread"]["nothing_changes"] is True
        done = commit_preview_api(client, body)
        assert done.status_code == 200, done.text
    assert units(conn, HDFC) == before_units
    assert units(conn, HDFC) == Decimal("10")
    conn.close()


def _file_rows(*rows: tuple[str, str, str]) -> bytes:
    """Zerodha rows as (date, quantity, price); same instrument/account, blank trade id."""
    return zerodha(*[("HDFCBANK", HDFC, d, "buy", q, p, "") for d, q, p in rows])


def test_reread_old_parser_missed_first_row(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"), ("2026-04-11", "20", "100.00"), ("2026-04-12", "30", "100.00"))
    old = old_statement(raw, "f.csv", lambda evs: evs[1:])
    import_with_statement(conn, cfg, raw, "f.csv", old)
    assert units(conn, HDFC) == Decimal("50")
    import_id = conn.execute("SELECT id FROM import_files").fetchone()[0]
    with client_for(cfg, conn) as client:
        prev = reread_api(client, int(import_id))
        assert prev.status_code == 200, prev.text
        body = prev.json()
        change = body["reread"]["holding_changes"]
        assert len(change) == 1
        assert change[0]["units_before"] == "50"
        assert change[0]["units_after"] == "60"
        assert change[0]["person"] and change[0]["account"] and change[0]["name"]
        assert body["reread"]["nothing_changes"] is False
        done = commit_preview_api(client, body)
        assert done.status_code == 200, done.text
    assert units(conn, HDFC) == Decimal("60")
    conn.close()


def test_reread_old_parser_missed_middle_row_with_other_file(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"), ("2026-04-11", "30", "100.00"), ("2026-04-12", "50", "100.00"))
    old = old_statement(raw, "f.csv", lambda evs: [evs[0], evs[2]])
    import_with_statement(conn, cfg, raw, "f.csv", old)
    other = zerodha(("INFY", INFY, "2026-04-12", "buy", "5", "1800.00", ""))
    p_o = preview_import(conn, other, "o.csv")
    commit_import(conn, cfg, p_o, other, pan_confirmations={u.account_key: PAN for u in p_o.unconfirmed_accounts})
    assert units(conn, HDFC) == Decimal("60") and units(conn, INFY) == Decimal("5")
    import_id = conn.execute("SELECT id FROM import_files WHERE filename = 'f.csv'").fetchone()[0]
    with client_for(cfg, conn) as client:
        prev = reread_api(client, int(import_id))
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["reread"]["holding_changes"][0]["units_before"] == "60"
        assert body["reread"]["holding_changes"][0]["units_after"] == "90"
        done = commit_preview_api(client, body)
        assert done.status_code == 200, done.text
    assert units(conn, HDFC) == Decimal("90")
    assert units(conn, INFY) == Decimal("5")
    conn.close()


def test_reread_old_parser_wrong_date_duplicates_file2_correctly(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw1 = _file_rows(("2026-04-10", "10", "100.00"))
    old = old_statement(raw1, "f1.csv", lambda evs: [mutate_event(evs[0], trade_date=date(2026, 4, 1))])
    import_with_statement(conn, cfg, raw1, "f1.csv", old)
    raw2 = _file_rows(("2026-04-10", "10", "100.00"))
    p2 = preview_import(conn, raw2, "f2.csv")
    commit_import(conn, cfg, p2, raw2, pan_confirmations={u.account_key: PAN for u in p2.unconfirmed_accounts})
    assert units(conn, HDFC) == Decimal("20")
    import_id = conn.execute("SELECT id FROM import_files WHERE filename = 'f1.csv'").fetchone()[0]
    with client_for(cfg, conn) as client:
        prev = reread_api(client, int(import_id))
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["reread"]["holding_changes"][0]["units_before"] == "20"
        assert body["reread"]["holding_changes"][0]["units_after"] == "10"
        done = commit_preview_api(client, body)
        assert done.status_code == 200, done.text
    assert units(conn, HDFC) == Decimal("10")
    conn.close()


def test_reread_lost_manual_edit_is_listed_and_needs_a_tick(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"), ("2026-04-11", "30", "100.00"), ("2026-04-12", "50", "100.00"))
    old = old_statement(raw, "f.csv", lambda evs: evs[1:])
    import_with_statement(conn, cfg, raw, "f.csv", old)
    row = conn.execute(
        "SELECT id FROM ledger_events WHERE event_type = 'BUY' AND quantity = '30'"
    ).fetchone()[0]
    edit_event(conn, int(row), quantity="33", price="100.00", amount="3300.00", confirm_shortfall=True)
    assert units(conn, HDFC) == Decimal("83")
    import_id = conn.execute("SELECT id FROM import_files").fetchone()[0]
    with client_for(cfg, conn) as client:
        prev = reread_api(client, int(import_id))
        assert prev.status_code == 200, prev.text
        body = prev.json()
        lost = body["reread"]["lost_edits"]
        assert len(lost) == 1
        assert lost[0]["kind"] == "edit"
        assert "30" in lost[0]["message"] or "33" in lost[0]["message"]
        refused = commit_preview_api(client, body)
        assert refused.status_code == 400, refused.text
        assert "lost" in refused.text.lower() or "tick" in refused.text.lower()
        assert units(conn, HDFC) == Decimal("83")  # nothing changed
        done = commit_preview_api(client, body, confirm_lost_edits=True)
        assert done.status_code == 200, done.text
    # Undo followed by import of the real file loses the edit the same way.
    assert units(conn, HDFC) == Decimal("90")
    conn.close()


def test_reread_lost_manual_delete_is_listed_and_needs_a_tick(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"), ("2026-04-11", "30", "100.00"), ("2026-04-12", "50", "100.00"))
    old = old_statement(raw, "f.csv", lambda evs: evs[1:])
    import_with_statement(conn, cfg, raw, "f.csv", old)
    assert units(conn, HDFC) == Decimal("80")
    row = conn.execute(
        "SELECT id FROM ledger_events WHERE event_type = 'BUY' AND quantity = '30'"
    ).fetchone()[0]
    assert delete_events(conn, [int(row)]) == 1
    assert units(conn, HDFC) == Decimal("50")
    import_id = conn.execute("SELECT id FROM import_files").fetchone()[0]
    with client_for(cfg, conn) as client:
        prev = reread_api(client, int(import_id))
        assert prev.status_code == 200, prev.text
        body = prev.json()
        lost = body["reread"]["lost_edits"]
        assert len(lost) == 1
        assert lost[0]["kind"] == "delete"
        assert "You deleted" in lost[0]["message"] and "quantity 30" in lost[0]["message"]
        refused = commit_preview_api(client, body)
        assert refused.status_code == 400, refused.text
        assert units(conn, HDFC) == Decimal("50")  # nothing changed
        done = commit_preview_api(client, body, confirm_lost_edits=True)
        assert done.status_code == 200, done.text
    # Undo then import the real file brings the deleted row back, so the tick was required.
    assert units(conn, HDFC) == Decimal("90")
    conn.close()


def test_reread_matches_saved_conflict_answer_by_row_content_not_row_number(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = zerodha(("RELIANCE", REL, "2026-04-10", "buy", "10", "1600.00", ""))
    p1 = preview_import(conn, first, "a.csv")
    commit_import(conn, cfg, p1, first, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    raw = zerodha(
        ("INFY", INFY, "2026-04-01", "buy", "5", "1800.00", "I1"),
        ("RELIANCE", REL, "2026-04-10", "buy", "10", "1650.00", "R1"),
    )
    real = parse_real(raw, "b.csv")
    # Old parser dropped the first row, so the conflict answer was saved at row index 0.
    old = dataclasses.replace(real, parser_version="old-parser-v0", events=list(real.events[1:]))
    old_statement_ = old
    with patch("chavanni.core.ingest.pipeline.preview.detect_and_parse", return_value=old_statement_):
        p_old = preview_import(conn, raw, "b.csv")
        c = next(d for d in p_old.diff_events if d.status == "conflict")
        res_old = commit_import(
            conn,
            cfg,
            p_old,
            raw,
            pan_confirmations={u.account_key: PAN for u in p_old.unconfirmed_accounts},
            conflict_resolutions={c.row_index: "keep_both"},
        )
    assert units(conn, REL) == Decimal("20")
    assert units(conn, INFY) == Decimal("0")
    with client_for(cfg, conn) as client:
        prev = reread_api(client, res_old.import_file_id)
        assert prev.status_code == 200, prev.text
        body = prev.json()
        conflict = next(d for d in body["diff_events"] if d["instrument_key"] == REL)
        assert conflict["status"] == "conflict"
        assert body["reread"]["starting_conflict_resolutions"][str(conflict["row_index"])] == "keep_both"
        done = commit_preview_api(client, body)
        assert done.status_code == 200, done.text
    assert units(conn, REL) == Decimal("20")
    assert units(conn, INFY) == Decimal("5")
    conn.close()


def test_reread_then_undo_other_file_restores_removed_rows_correctly(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    # file0: 5 units (INFY so it does not clash with HDFC)
    raw0 = zerodha(("INFY", INFY, "2026-04-10", "buy", "5", "100.00", ""))
    p0 = preview_import(conn, raw0, "f0.csv")
    r0 = commit_import(conn, cfg, p0, raw0, pan_confirmations={u.account_key: PAN for u in p0.unconfirmed_accounts})
    # file1: real rows 10 and 50 HDFC, old parser also invented a bogus 99 row.
    raw1 = _file_rows(("2026-04-10", "10", "100.00"), ("2026-04-11", "50", "100.00"))
    real1 = parse_real(raw1, "f1.csv")
    bogus = mutate_event(real1.events[0], quantity=Decimal("99"), amount=Decimal("9900.00"), trade_date=date(2026, 4, 9))
    old = old_statement(raw1, "f1.csv", lambda evs: [bogus, *evs])
    import_with_statement(conn, cfg, raw1, "f1.csv", old)
    r1_id = conn.execute("SELECT id FROM import_files WHERE filename = 'f1.csv'").fetchone()[0]
    assert units(conn, HDFC) == Decimal("159")
    with client_for(cfg, conn) as client:
        prev = reread_api(client, int(r1_id))
        assert prev.status_code == 200, prev.text
        body = prev.json()
        assert body["reread"]["holding_changes"][0]["units_before"] == "159"
        assert body["reread"]["holding_changes"][0]["units_after"] == "60"
        done = commit_preview_api(client, body)
        assert done.status_code == 200, done.text
    assert units(conn, HDFC) == Decimal("60")
    assert units(conn, INFY) == Decimal("5")
    # Undoing file0 must leave 60 HDFC, not bring back the old removed rows.
    reverse_import(conn, r0.import_file_id)
    assert units(conn, HDFC) == Decimal("60")
    assert units(conn, INFY) == Decimal("0")
    conn.close()


def test_reread_stale_preview_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"))
    old = old_statement(raw, "f.csv", lambda evs: [])
    import_with_statement(conn, cfg, raw, "f.csv", old)
    import_id = conn.execute("SELECT id FROM import_files").fetchone()[0]
    assert units(conn, HDFC) == Decimal("0")
    with client_for(cfg, conn) as client:
        prev = reread_api(client, int(import_id))
        assert prev.status_code == 200, prev.text
        body = prev.json()
        # Another import lands between the preview and the commit.
        extra = zerodha(("INFY", INFY, "2026-04-12", "buy", "2", "1800.00", ""))
        px = preview_import(conn, extra, "x.csv")
        commit_import(conn, cfg, px, extra, pan_confirmations={u.account_key: PAN for u in px.unconfirmed_accounts})
        before = conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0]
        stale = commit_preview_api(client, body)
        assert stale.status_code == 400, stale.text
        assert "preview" in stale.json()["detail"].lower()
        assert conn.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == before
        assert units(conn, HDFC) == Decimal("0")
    conn.close()


def test_reread_shows_the_same_undo_refusal_message(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = _file_rows(("2026-04-10", "10", "100.00"))
    p = preview_import(conn, raw, "f.csv")
    res = commit_import(
        conn, cfg, p, raw, pan_confirmations={u.account_key: PAN for u in p.unconfirmed_accounts}
    )
    # Make this import one the undo refuses (no saved copy, like an older/demo import).
    conn.execute("DELETE FROM import_commits WHERE import_file_id = ?", (res.import_file_id,))
    conn.execute("DELETE FROM saved_records WHERE scope = ?", (f"commits:{res.import_file_id}",))
    with client_for(cfg, conn) as client:
        refused = reread_api(client, res.import_file_id)
    assert refused.status_code == 400
    assert "saved before" in refused.text.lower()
    conn.close()


def _simple_state(conn) -> dict:
    from tests.ingest.test_import_undo_shared_rows import _state

    return _state(conn)


def _run_reread_property(seed: int, root: Path) -> None:
    rng = random.Random(1200 + seed)
    cfg, conn = setup(root / "live")
    ocfg, oconn = setup(root / "oracle")
    raw_files: dict[int, bytes] = {}
    old_statements: dict[int, object] = {}

    def damage(evs, file_idx, rng):
        evs = list(evs)
        mode = rng.choice(["miss_first", "miss_mid", "wrong_date", "wrong_qty", "extra"])
        if len(evs) >= 2 and mode == "miss_first":
            evs = evs[1:]
        elif len(evs) >= 3 and mode == "miss_mid":
            evs = [evs[0], *evs[2:]]
        elif evs and mode == "wrong_date":
            k = rng.randrange(len(evs))
            evs[k] = mutate_event(evs[k], trade_date=date(2020, 1, 1 + file_idx * 7 + k))
        elif evs and mode == "wrong_qty":
            k = rng.randrange(len(evs))
            q = Decimal(str(int(evs[k].quantity) + 5))
            evs[k] = mutate_event(evs[k], quantity=q, amount=q * evs[k].price)
        elif evs and mode == "extra":
            extra = mutate_event(
                evs[0],
                quantity=Decimal("99"),
                amount=Decimal("9900.00"),
                trade_date=date(2020, 2, 1 + file_idx * 7),
            )
            evs.insert(0, extra)
        return evs

    for i in range(3):
        rows = []
        base_day = 1 + i * 5
        for j in range(3):
            rows.append(
                (
                    f"2025-03-{base_day + j:02d}",
                    str(10 * (j + 1) + i),
                    "100.00",
                )
            )
        raw = _file_rows(*rows)
        real = parse_real(raw, f"f{i}.csv")
        raw_files[i] = raw
        old_statements[i] = dataclasses.replace(
            real,
            parser_version=f"old-parser-{seed}-{i}",
            events=damage(real.events, i, rng),
        )

    def ordinary_import(target_conn, target_cfg, raw, name, parser_version, statement=None):
        if statement is not None:
            with patch(
                "chavanni.core.ingest.pipeline.preview.detect_and_parse",
                return_value=statement,
            ):
                prev = preview_import(target_conn, raw, name)
                res = commit_import(
                    target_conn,
                    target_cfg,
                    prev,
                    raw,
                    pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
                )
                return res.import_file_id
        prev = preview_import(target_conn, raw, name)
        res = commit_import(
            target_conn,
            target_cfg,
            prev,
            raw,
            pan_confirmations={u.account_key: PAN for u in prev.unconfirmed_accounts},
        )
        return res.import_file_id

    for i in range(2):
        ordinary_import(conn, cfg, raw_files[i], f"f{i}.csv", None, old_statements[i])
        ordinary_import(oconn, ocfg, raw_files[i], f"f{i}.csv", None, old_statements[i])
    assert _simple_state(conn) == _simple_state(oconn)

    def ids_by_name(c):
        return {
            r["filename"]: int(r["id"])
            for r in c.execute(
                "SELECT id, filename FROM import_files WHERE status = 'committed' ORDER BY id"
            )
        }

    # Re-read file 0 with the real parser: live via undo+ordinary import in one transaction,
    # oracle by actually undoing it and importing the real file.
    from chavanni.core.ingest.pipeline import commit_reread_import, reread_import_preview

    prev, raw, ctx = reread_import_preview(conn, cfg, ids_by_name(conn)["f0.csv"])
    commit_reread_import(conn, cfg, prev, raw, ctx)
    reverse_import(oconn, ids_by_name(oconn)["f0.csv"])
    ordinary_import(oconn, ocfg, raw_files[0], "f0.csv", None)
    assert _simple_state(conn) == _simple_state(oconn)

    # Undo another file after the re-read.
    reverse_import(conn, ids_by_name(conn)["f1.csv"])
    reverse_import(oconn, ids_by_name(oconn)["f1.csv"])
    assert _simple_state(conn) == _simple_state(oconn)

    # Import file 2 normally, re-read it, then undo file 0.
    ordinary_import(conn, cfg, raw_files[2], "f2.csv", None)
    ordinary_import(oconn, ocfg, raw_files[2], "f2.csv", None)
    assert _simple_state(conn) == _simple_state(oconn)
    prev2, raw2, ctx2 = reread_import_preview(conn, cfg, ids_by_name(conn)["f2.csv"])
    commit_reread_import(conn, cfg, prev2, raw2, ctx2)
    reverse_import(oconn, ids_by_name(oconn)["f2.csv"])
    ordinary_import(oconn, ocfg, raw_files[2], "f2.csv", None)
    assert _simple_state(conn) == _simple_state(oconn)
    reverse_import(conn, ids_by_name(conn)["f0.csv"])
    reverse_import(oconn, ids_by_name(oconn)["f0.csv"])
    assert _simple_state(conn) == _simple_state(oconn)
    conn.close()
    oconn.close()


@pytest.mark.parametrize("seed", range(5))
def test_reread_equals_undo_then_import_property(tmp_path: Path, seed: int) -> None:
    """Random files, old parser damage, re-read with the real parser, undo others: equals undo+import."""
    _run_reread_property(seed, tmp_path)

# --------------------------------------------------------------------------------------
# 2. Linked account checks
# --------------------------------------------------------------------------------------


def test_linked_account_of_another_pan_is_refused_in_preview_and_commit(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    other_raw = zerodha(("RELIANCE", REL, "2026-04-01", "buy", "1", "100.00", ""))
    p = preview_import(conn, other_raw, "other.csv")
    commit_import(conn, cfg, p, other_raw, pan_confirmations={u.account_key: OTHER_PAN for u in p.unconfirmed_accounts})
    other_acc = conn.execute(
        "SELECT id FROM accounts WHERE owner_pan = ? AND status = 'active'",
        (__import__("chavanni.core.pans", fromlist=["pan_db_value"]).pan_db_value(conn, OTHER_PAN),),
    ).fetchone()[0]
    file_raw = chavanni_file(
        ("CDSL-LINK", PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "100", "1000", "0")
    )
    with client_for(cfg, conn) as client:
        plain = client.post(
            "/api/imports/preview", files={"file": ("link.csv", file_raw, "text/csv")}, headers=ORIGIN
        )
        assert plain.status_code == 200, plain.text
        key = plain.json()["unconfirmed_accounts"][0]["account_key"]
        for url, payload in (
            ("preview", None),
            ("commit", {"preview_token": plain.json()["preview_token"]}),
        ):
            if url == "preview":
                r = client.post(
                    "/api/imports/preview",
                    files={"file": ("link.csv", file_raw, "text/csv")},
                    data={"account_overrides": json.dumps({key: int(other_acc)})},
                    headers=ORIGIN,
                )
            else:
                r = client.post(
                    "/api/imports/commit",
                    json={
                        **payload,
                        "account_overrides": {key: int(other_acc)},
                    },
                    headers=ORIGIN,
                )
            assert r.status_code == 400, r.text
            text = r.text
            assert "******234F" in text and "******111Q" in text
            assert PAN not in text and OTHER_PAN not in text
    conn.close()


def test_linked_account_without_pan_requires_a_pan(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, holding_pattern, status, created_at) "
            "VALUES ('demat', 'CDSL', '1208160099990000', NULL, 'single', 'active', '2026-01-01')"
        )
    acc_id = conn.execute("SELECT id FROM accounts WHERE external_id = '1208160099990000'").fetchone()[0]
    raw = chavanni_file(
        ("CDSL-NOPAN", PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "100", "1000", "0")
    )
    with client_for(cfg, conn) as client:
        plain = client.post(
            "/api/imports/preview", files={"file": ("link.csv", raw, "text/csv")}, headers=ORIGIN
        )
        key = plain.json()["unconfirmed_accounts"][0]["account_key"]
        p = client.post(
            "/api/imports/preview",
            files={"file": ("link.csv", raw, "text/csv")},
            data={"account_overrides": json.dumps({key: int(acc_id)})},
            headers=ORIGIN,
        )
        assert p.status_code == 200, p.text
        body = p.json()
        assert body["reread"] is None
        acc = body["unconfirmed_accounts"][0]
        assert acc["pan_required"] is True
        assert acc["linked_account_without_pan"] is True
        refused = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"], "account_overrides": {key: int(acc_id)}},
            headers=ORIGIN,
        )
        assert refused.status_code == 400, refused.text
        assert "Choose a PAN" in refused.text
        done = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body["preview_token"],
                "account_overrides": {key: int(acc_id)},
                "pan_confirmations": {key: PAN},
            },
            headers=ORIGIN,
        )
        assert done.status_code == 200, done.text
    assert __import__("chavanni.core.pans", fromlist=["decrypt_pan_value"]).decrypt_pan_value(conn, conn.execute("SELECT owner_pan FROM accounts WHERE id = ?", (acc_id,)).fetchone()[0]) == PAN
    conn.close()


def acc_key_map(acc: dict, acc_id: int) -> dict[str, int]:
    return {acc["account_key"]: int(acc_id)}


def test_account_linked_only_at_commit_is_refused(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni_file(
        ("ACC-1", PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "100", "1000", "0")
    )
    p1 = preview_import(conn, raw, "a.csv")
    commit_import(conn, cfg, p1, raw, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    acc_id = conn.execute("SELECT id FROM accounts WHERE external_id = 'ACC-1'").fetchone()[0]
    raw2 = chavanni_file(
        ("ACC-1-NEW", PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "105", "1050", "0")
    )
    with client_for(cfg, conn) as client:
        p = client.post("/api/imports/preview", files={"file": ("b.csv", raw2, "text/csv")}, headers=ORIGIN)
        assert p.status_code == 200, p.text
        body = p.json()
        key = body["unconfirmed_accounts"][0]["account_key"]
        assert body["conflict_count"] == 0
        refused = client.post(
            "/api/imports/commit",
            json={
                "preview_token": body["preview_token"],
                "pan_confirmations": {key: PAN},
                "account_overrides": {key: int(acc_id)},
            },
            headers=ORIGIN,
        )
        assert refused.status_code == 400, refused.text
        assert "preview the file again with this account" in refused.text.lower()
        assert units(conn, HDFC) == Decimal("10")
    conn.close()


# --------------------------------------------------------------------------------------
# 3. Skipped before needs the exact occurrence that was asked
# --------------------------------------------------------------------------------------


def test_skipped_before_does_not_cover_a_second_identical_trade(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    first = zerodha(("HDFCBANK", HDFC, "2026-04-10", "buy", "10", "100.00", ""))
    p1 = preview_import(conn, first, "a.csv")
    commit_import(conn, cfg, p1, first, pan_confirmations={u.account_key: PAN for u in p1.unconfirmed_accounts})
    one = zerodha(("HDFCBANK", HDFC, "2026-04-10", "buy", "11", "100.00", ""))
    p2 = preview_import(conn, one, "b.csv")
    commit_import(conn, cfg, p2, one, pan_confirmations={u.account_key: PAN for u in p2.unconfirmed_accounts})
    two = zerodha(
        ("HDFCBANK", HDFC, "2026-04-10", "buy", "11", "100.00", ""),
        ("HDFCBANK", HDFC, "2026-04-10", "buy", "11", "100.00", ""),
    )
    p3 = preview_import(conn, two, "c.csv")
    assert len(p3.diff_events) == 2
    assert p3.diff_events[0].status == "conflict" and p3.diff_events[0].skipped_before is True
    # One stored row explains at most one row of the file (issue #187); the second copy is new.
    assert p3.diff_events[1].status == "new" and p3.diff_events[1].skipped_before is False
    assert p3.conflict_count == 0
    assert p3.skipped_before_count == 1
    assert p3.new_count == 1
    conn.close()


# --------------------------------------------------------------------------------------
# 4. Columns found: only fixed column words, count others, never row/sheet contents
# --------------------------------------------------------------------------------------


def test_columns_found_recognises_header_and_never_leaks_data(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = (
        b"Stock,Date,Qty,\n"
        b"Made Up Motors,2026-01-05,10,asha@example.com\n"
    )
    with pytest.raises(Exception) as excinfo:
        preview_import(conn, raw, "orders.csv")
    err = excinfo.value
    text = str(err)
    assert "Stock" in text and "Date" in text and "Qty" in text
    assert "Made Up Motors" not in text
    assert "asha@example.com" not in text
    assert "2026-01-05" not in text
    detail = err.detail()
    assert detail["columns"] == ["Stock", "Date", "Qty"]
    assert detail.get("other_columns") == 0
    conn.close()


def test_no_header_file_shows_no_column_headings_and_no_values(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = (
        b"Name,Asha Sharma\n"
        b"Email,asha@example.com\n"
        b"Phone,98765 43210\n"
        b"Folio,12345/67\n"
    )
    with pytest.raises(Exception) as excinfo:
        preview_import(conn, raw, "mystery.csv")
    text = str(excinfo.value)
    assert "No column headings" in text
    for leaked in ("Asha", "asha@example.com", "98765", "43210", "12345", "67"):
        assert leaked not in text
    assert excinfo.value.detail()["columns"] == []
    conn.close()


def test_metadata_lines_above_table_do_not_become_the_header(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = (
        b"Name,Asha Sharma\n"
        b"Client,Asha\n"
        b"Stock,Date,Qty,Notes\n"
        b"Made Up Motors,2026-01-05,10,hidden remark\n"
    )
    with pytest.raises(Exception) as excinfo:
        preview_import(conn, raw, "table.csv")
    text = str(excinfo.value)
    assert "Stock" in text and "Date" in text and "Qty" in text
    assert "hidden remark" not in text
    assert "Asha" not in text
    detail = excinfo.value.detail()
    assert detail["columns"] == ["Stock", "Date", "Qty"]
    assert detail["other_columns"] == 1
    assert "and 1 other" in text
    conn.close()


def test_metadata_line_with_two_column_words_does_not_hide_the_real_header(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = (
        b"Name,PAN,Email,Phone\n"
        b"Asha Sharma,ABCDE1234F,asha@example.com,98765 43210\n"
        b"Stock,Date,Qty,Remark\n"
        b"Made Up Motors,2026-01-05,10,hidden remark\n"
    )
    with pytest.raises(Exception) as excinfo:
        preview_import(conn, raw, "report.csv")
    text = str(excinfo.value)
    assert "Stock" in text and "Date" in text and "Qty" in text
    assert "Asha" not in text and "asha@example.com" not in text
    assert "ABCDE1234F" not in text and "******234F" not in text
    detail = excinfo.value.detail()
    assert detail["columns"] == ["Stock", "Date", "Qty"]
    assert detail["other_columns"] == 1
    conn.close()


def test_xlsx_sheet_names_and_other_rows_are_never_shown(tmp_path: Path) -> None:
    import io

    import openpyxl

    cfg, conn = setup(tmp_path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Asha Sharma"
    ws.append(["Name", "Asha Sharma"])
    ws.append(["Stock", "Date", "Made Up Column", "Qty"])
    ws.append(["Made Up Motors", "2026-01-05", "hidden remark", 10])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    raw = buf.getvalue()
    with pytest.raises(Exception) as excinfo:
        preview_import(conn, raw, "book.xlsx")
    text = str(excinfo.value)
    assert "Stock" in text and "Date" in text and "Qty" in text
    assert "Asha Sharma" not in text
    assert "Made Up Column" not in text
    assert "hidden remark" not in text
    assert "Made Up Motors" not in text
    detail = excinfo.value.detail()
    assert detail["columns"] == ["Stock", "Date", "Qty"]
    assert detail["other_columns"] == 1
    assert "sheet_names" not in detail
    conn.close()


def test_columns_found_reads_at_most_first_50_rows(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    lines = [f"Made Up {i},2026-01-05".encode() for i in range(60)]
    lines.append(b"Stock,Date,Qty")
    with pytest.raises(Exception) as excinfo:
        preview_import(conn, b"\n".join(lines) + b"\n", "late.csv")
    assert "No column headings" in str(excinfo.value)
    conn.close()


# --------------------------------------------------------------------------------------
# 5. Small notes
# --------------------------------------------------------------------------------------


def test_bad_ids_are_4xx_and_fractional_overrides_are_refused(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni_file(
        ("ACC-1", PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "100", "1000", "0")
    )
    with client_for(cfg, conn) as client:
        huge = client.post(
            "/api/imports/999999999999999999999999999999999/reread", headers=ORIGIN
        )
        assert 400 <= huge.status_code < 500
        p = client.post("/api/imports/preview", files={"file": ("a.csv", raw, "text/csv")}, headers=ORIGIN)
        body = p.json()
        key = body["preview_token"]
        for bad in ('{"demat:Manual:ACC-1": 1.5}', '{"demat:Manual:ACC-1": 99999999999999999999999999}', '{"demat:Manual:ACC-1": true}'):
            r = client.post(
                "/api/imports/preview",
                files={"file": ("a.csv", raw, "text/csv")},
                data={"account_overrides": bad},
                headers=ORIGIN,
            )
            assert 400 <= r.status_code < 500, (bad, r.status_code, r.text)
        for bad in (1.5, 99999999999999999999999999, True):
            r = client.post(
                "/api/imports/commit",
                json={"preview_token": key, "account_overrides": {"demat:Manual:ACC-1": bad}},
                headers=ORIGIN,
            )
            assert 400 <= r.status_code < 500, (bad, r.status_code, r.text)
    conn.close()


def test_one_pan_example_is_used_everywhere(tmp_path: Path) -> None:
    cfg, conn = setup(tmp_path)
    raw = chavanni_file(
        ("ACC-1", PAN, "equity", HDFC, "HDFCBANK", "HDFC Bank Ltd", "BUY", "2026-04-10", "10", "100", "1000", "0")
    )
    with client_for(cfg, conn) as client:
        p = client.post("/api/imports/preview", files={"file": ("a.csv", raw, "text/csv")}, headers=ORIGIN)
        body = p.json()
        key = body["unconfirmed_accounts"][0]["account_key"]
        r = client.post(
            "/api/imports/commit",
            json={"preview_token": body["preview_token"], "pan_confirmations": {key: "BADPAN"}},
            headers=ORIGIN,
        )
        assert r.status_code == 400
        text = r.text
        assert "ABCDE1234F" in text
        assert "******234F" not in text
    conn.close()


