"""Quality-item sync fixes: MF sync decision, job deep links and startup catch-up."""

from __future__ import annotations

import fcntl
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from chavanni.core.config import Config
from chavanni.core.data_mode import write_active_mode
from chavanni.core.db.connect import connect_rw, write_tx
from chavanni.core.db.migrate import migrate
from chavanni.core.feeds.mf_portfolios import last_mf_sync_finished, mf_portfolios_need_sync
from chavanni.core.jobs import clear_interrupted_job_runs, run_job
from chavanni.core.scheduler import (
    IST,
    SCHEDULED_JOBS,
    SchedulerLoop,
    start_startup_sync,
    update_job_schedule,
)
from chavanni.web.app import create_app


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(data_dir=tmp_path / "data", config_dir=tmp_path / "cfg")
    cfg.ensure_dirs()
    migrate(cfg.db_path)
    return cfg


def _held_fund(cfg: Config, isin: str = "INF000A99001") -> int:
    conn = connect_rw(cfg.db_path)
    now = "2026-12-20T00:00:00+00:00"
    with write_tx(conn):
        if conn.execute("SELECT 1 FROM pans WHERE pan = 'ABCDE1234F'").fetchone() is None:
            conn.execute(
                "INSERT INTO pans (pan, label, is_primary, created_at) VALUES ('ABCDE1234F', 'Me', 1, ?)",
                (now,),
            )
        acc = conn.execute(
            "INSERT INTO accounts (kind, institution, external_id, owner_pan, status, created_at) "
            "VALUES ('mf_folio', 'AMC', ?, 'ABCDE1234F', 'active', ?)",
            (f"F-{isin[-4:]}", now),
        ).lastrowid
        inst = conn.execute(
            "INSERT INTO instruments (kind, isin, name, category, sub_category) "
            "VALUES ('mutual_fund', ?, 'Sample Equity Fund', 'Equity Scheme', 'Flexi Cap Fund')",
            (isin,),
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, quantity, "
            "price, amount, fees, currency, source_kind, dedup_key, occurrence_index, detail, created_at) "
            "VALUES ('BUY', ?, ?, '2026-01-10', '10', '100', '1000', '0', 'INR', 'manual', ?, 0, '{}', ?)",
            (acc, inst, f"k-{isin}", now),
        )
    conn.close()
    return int(inst)


def _disclosure(cfg: Config, inst_id: int, month: str) -> None:
    conn = connect_rw(cfg.db_path)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO mf_portfolio_holdings (scheme_id, month, holding_isin, holding_name, "
            "weight, asset_type, is_hedged, source) "
            "VALUES (?, ?, 'INE009A01021', 'Infosys Ltd', '100', 'Equity', 0, 'test')",
            (inst_id, month),
        )
    conn.close()


def test_mf_sync_needed_until_every_held_fund_has_a_fresh_disclosure(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    inst = _held_fund(cfg)
    today = date(2026, 12, 21)
    conn = connect_rw(cfg.db_path)
    try:
        assert mf_portfolios_need_sync(conn, today=today, max_age_days=40) is True
    finally:
        conn.close()
    _disclosure(cfg, inst, "2026-12")
    conn = connect_rw(cfg.db_path)
    try:
        assert mf_portfolios_need_sync(conn, today=today, max_age_days=40) is False
    finally:
        conn.close()
    # A second held fund without rows needs the sync again.
    second = _held_fund(cfg, "INF000A99002")
    conn = connect_rw(cfg.db_path)
    try:
        assert mf_portfolios_need_sync(conn, today=today, max_age_days=40) is True
    finally:
        conn.close()
    _disclosure(cfg, second, "2026-10")
    conn = connect_rw(cfg.db_path)
    try:
        assert mf_portfolios_need_sync(conn, today=today, max_age_days=40) is True
    finally:
        conn.close()
    _disclosure(cfg, second, "2026-12")
    conn = connect_rw(cfg.db_path)
    try:
        assert mf_portfolios_need_sync(conn, today=today, max_age_days=40) is False
    finally:
        conn.close()


def test_sync_all_runs_mf_holdings_when_a_held_fund_is_missing_disclosure(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _held_fund(cfg)
    with (
        patch("chavanni.core.jobs.today_ist", return_value=date(2026, 12, 21)),
        patch("chavanni.core.jobs.sync_amfi_nav", return_value={"prices_upserted": 1}),
        patch("chavanni.core.jobs.sync_nse_bhavcopy", return_value={"prices_upserted": 1}),
        patch("chavanni.core.jobs.sync_nifty_benchmark", return_value={"data_date": "2026-12-21"}),
        patch("chavanni.core.jobs.sync_mf_portfolios", return_value={"matched_schemes": 1}) as mf,
    ):
        res = run_job(cfg, "sync-all")
    assert res.status == "ok"
    assert mf.called
    assert res.summary["sync_mf_portfolios"] == {"matched_schemes": 1}


def test_sync_all_skips_mf_holdings_when_every_held_fund_is_fresh(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    inst = _held_fund(cfg)
    _disclosure(cfg, inst, "2026-12")
    with (
        patch("chavanni.core.jobs.today_ist", return_value=date(2026, 12, 21)),
        patch("chavanni.core.jobs.sync_amfi_nav", return_value={"prices_upserted": 1}),
        patch("chavanni.core.jobs.sync_nse_bhavcopy", return_value={"prices_upserted": 1}),
        patch("chavanni.core.jobs.sync_nifty_benchmark", return_value={"data_date": "2026-12-21"}),
        patch("chavanni.core.jobs.sync_mf_portfolios", return_value={"matched_schemes": 1}) as mf,
    ):
        res = run_job(cfg, "sync-all")
    assert res.status == "ok"
    assert not mf.called
    assert "sync_mf_portfolios" not in res.summary


def test_startup_sync_runs_due_enabled_jobs_once_and_respects_sample(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    update_job_schedule(conn, "backup", enabled=False, cron="30 3 * * *")
    conn.close()
    calls: list[str] = []

    def runner(_cfg: Config, job_name: str) -> object:
        calls.append(job_name)
        return type("R", (), {"status": "ok"})()

    started = start_startup_sync(
        cfg, runner=runner, spawn=lambda _name, fn: fn()
    )
    expected = sorted(
        spec.job_name
        for spec in SCHEDULED_JOBS
        if spec.job_name != "backup" and spec.default_enabled == "true"
    )
    assert sorted(started) == expected
    assert sorted(calls) == expected

    # Sample mode never starts background syncs.
    sample_cfg = _cfg(tmp_path / "sample")
    write_active_mode(sample_cfg, "sample")
    sample_calls: list[str] = []
    assert (
        start_startup_sync(
            sample_cfg,
            runner=lambda _cfg, job: sample_calls.append(job) or {"status": "ok"},
            spawn=lambda _name, fn: fn(),
        )
        == []
    )
    assert sample_calls == []


def test_web_app_starts_background_catch_up_only_when_enabled(
    tmp_path: Path, monkeypatch
) -> None:
    from chavanni.core import scheduler as scheduler_mod

    cfg = _cfg(tmp_path)
    called = threading.Event()
    monkeypatch.setattr(
        scheduler_mod,
        "start_startup_sync",
        lambda _cfg: called.set() or [],
    )
    app = create_app(cfg, startup_sync=True)
    with TestClient(app):
        assert called.wait(2)


def test_mf_sync_staleness_boundary_future_month_and_unmatched_cooldown(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    inst = _held_fund(cfg)
    conn = connect_rw(cfg.db_path)
    try:
        with write_tx(conn):
            conn.execute("DELETE FROM mf_portfolio_holdings WHERE scheme_id = ?", (inst,))
            conn.execute(
                "INSERT INTO mf_portfolio_holdings (scheme_id, month, holding_isin, holding_name, "
                "weight, asset_type, is_hedged, source) "
                "VALUES (?, '2030-01', 'INE009A01021', 'Future Month', '100', 'Equity', 0, 'test')",
                (inst,),
            )
        assert (
            mf_portfolios_need_sync(conn, today=date(2026, 12, 21), max_age_days=40) is True
        )
        with write_tx(conn):
            conn.execute("DELETE FROM mf_portfolio_holdings WHERE scheme_id = ?", (inst,))
            conn.execute(
                "INSERT INTO mf_portfolio_holdings (scheme_id, month, holding_isin, holding_name, "
                "weight, asset_type, is_hedged, source) "
                "VALUES (?, '2026-11', 'INE009A01021', 'Infosys Ltd', '100', 'Equity', 0, 'test')",
                (inst,),
            )
        # 30 Nov to 21 Dec is 21 days.
        assert (
            mf_portfolios_need_sync(conn, today=date(2026, 12, 21), max_age_days=20) is True
        )
        assert (
            mf_portfolios_need_sync(conn, today=date(2026, 12, 21), max_age_days=21) is False
        )

        # A fund the feed never matches is not re-downloaded again within 24h unless its
        # holding changed after the last successful sync.
        with write_tx(conn):
            conn.execute("DELETE FROM mf_portfolio_holdings WHERE scheme_id = ?", (inst,))
        fixed_now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
        finished = datetime(2026, 12, 21, 11, 0, tzinfo=UTC).isoformat()
        with write_tx(conn):
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('sync-mf-portfolios', 'ok', ?, ?, '{}')",
                (finished, finished),
            )
        assert (
            mf_portfolios_need_sync(
                conn, today=date(2026, 12, 21), max_age_days=40, now=fixed_now
            )
            is False
        )
        with write_tx(conn):
            acc_id = conn.execute(
                "SELECT account_id FROM ledger_events WHERE instrument_id = ? LIMIT 1", (inst,)
            ).fetchone()["account_id"]
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, currency, source_kind, dedup_key, occurrence_index, "
                "detail, created_at) VALUES ('BUY', ?, ?, '2026-12-20', '5', '100', '500', '0', "
                "'INR', 'manual', 'new-event', 0, '{}', ?)",
                (acc_id, inst, fixed_now.isoformat()),
            )
        assert (
            mf_portfolios_need_sync(
                conn, today=date(2026, 12, 21), max_age_days=40, now=fixed_now
            )
            is True
        )
    finally:
        conn.close()


def test_startup_catch_up_rechecks_success_before_running(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    calls: list[str] = []

    def runner(_cfg: Config, job_name: str) -> object:
        calls.append(job_name)
        return type("R", (), {"status": "ok"})()

    captured: list[object] = []
    loop = SchedulerLoop(cfg, runner=runner, spawn=lambda _name, fn: captured.append(fn))
    fixed_now = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    started = loop.tick(fixed_now)
    assert "sync-nav" in started and len(captured) == 1
    conn = connect_rw(cfg.db_path)
    now = fixed_now.astimezone(UTC).isoformat()
    with write_tx(conn):
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
            "VALUES ('sync-nav', 'ok', ?, ?, '{}')",
            (now, now),
        )
    conn.close()
    captured[0]()  # type: ignore[operator]
    assert "sync-nav" not in calls
    assert "sync-bhavcopy" in calls


def test_stale_running_job_rows_are_cleared_only_when_unlocked(tmp_path: Path) -> None:
    from chavanni.core.permissions import open_private_lock_file

    cfg = _cfg(tmp_path)
    conn = connect_rw(cfg.db_path)
    now = "2026-12-20T00:00:00+00:00"
    with write_tx(conn):
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at) VALUES ('sync-nav', 'running', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO job_runs (job_name, status, started_at) VALUES ('sync-bhavcopy', 'running', ?)",
            (now,),
        )
    lock_fh = open_private_lock_file(cfg.locks_dir / "sync-bhavcopy.lock", "w")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert clear_interrupted_job_runs(conn, cfg) == 1
        rows = {
            r["job_name"]: r
            for r in conn.execute(
                "SELECT job_name, status, error FROM job_runs WHERE job_name IN ('sync-nav', 'sync-bhavcopy')"
            )
        }
        assert rows["sync-nav"]["status"] == "failed"
        assert "Interrupted" in rows["sync-nav"]["error"]
        assert rows["sync-bhavcopy"]["status"] == "running"
    finally:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()
    assert clear_interrupted_job_runs(conn, cfg) == 1
    conn.close()


def test_mf_sync_ignores_sold_out_funds_and_uses_sync_all_part_summary(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    inst = _held_fund(cfg)
    conn = connect_rw(cfg.db_path)
    try:
        acc_id = conn.execute(
            "SELECT account_id FROM ledger_events WHERE instrument_id = ? LIMIT 1", (inst,)
        ).fetchone()["account_id"]
        with write_tx(conn):
            conn.execute(
                "INSERT INTO ledger_events (event_type, account_id, instrument_id, trade_date, "
                "quantity, price, amount, fees, currency, source_kind, dedup_key, occurrence_index, "
                "detail, created_at) VALUES ('SELL', ?, ?, '2026-02-01', '10', '120', '1200', '0', "
                "'INR', 'manual', 'sell-all', 0, '{}', '2026-02-01T00:00:00+00:00')",
                (acc_id, inst),
            )
        assert mf_portfolios_need_sync(conn, today=date(2026, 12, 21), max_age_days=40) is False

        done_ok = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
        done_newer = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
        with write_tx(conn):
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('sync-all', 'ok', ?, ?, ?)",
                (
                    done_ok.isoformat(),
                    done_ok.isoformat(),
                    '{"sync_mf_portfolios": {"matched_schemes": 1}}',
                ),
            )
            conn.execute(
                "INSERT INTO job_runs (job_name, status, started_at, finished_at, summary) "
                "VALUES ('sync-all', 'ok', ?, ?, ?)",
                (
                    done_newer.isoformat(),
                    done_newer.isoformat(),
                    '{"sync_mf_portfolios": {"error": "down"}}',
                ),
            )
        assert last_mf_sync_finished(conn) == done_ok
    finally:
        conn.close()


def test_sync_all_survives_mf_freshness_check_failure(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _held_fund(cfg)
    with (
        patch("chavanni.core.jobs.today_ist", return_value=date(2026, 12, 21)),
        patch("chavanni.core.jobs.sync_amfi_nav", return_value={"prices_upserted": 1}),
        patch("chavanni.core.jobs.sync_nse_bhavcopy", return_value={"prices_upserted": 1}),
        patch("chavanni.core.jobs.sync_nifty_benchmark", return_value={"data_date": "2026-12-21"}),
        patch("chavanni.core.jobs.mf_portfolios_need_sync", side_effect=RuntimeError("bad ledger")),
        patch("chavanni.core.jobs.sync_mf_portfolios", return_value={"matched_schemes": 1}) as mf,
    ):
        res = run_job(cfg, "sync-all")
    assert res.status == "ok"
    assert mf.called
    assert res.summary["sync_mf_portfolios"] == {"matched_schemes": 1}
