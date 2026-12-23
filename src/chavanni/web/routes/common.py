"""Shared request helpers and dependencies for the web routers."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from typing import Annotated, Any

from fastapi import Depends, Request

from chavanni.core.config import Config
from chavanni.core.data_mode import (
    DATA_MODE_HEADER,
    DataContext,
    DataModeConflict,
    DataModeController,
    read_active_mode,
)
from chavanni.core.db.connect import connect_rw
from chavanni.core.feeds import immediate as import_prices
from chavanni.core.ledger.cache import LedgerCache

# Tables (or focused views) read directly by report builders, outside the cached ledger snapshot.
_STAMP_SQL: dict[str, str] = {
    "app_settings": 'SELECT * FROM "app_settings" ORDER BY rowid',
    "dismissed_notes": 'SELECT * FROM "dismissed_notes" ORDER BY rowid',
    # Reports read each job's latest attempt and latest success; older rows are immutable history
    # (the second-backup history is carried forward in the latest backup summary). The count/max
    # hash below catches inserts/deletes while avoiding a scan of every old summary.
    "job_runs": """
        SELECT id, job_name, status, started_at, finished_at, error, summary
        FROM job_runs
        WHERE id IN (
            SELECT MAX(id) FROM job_runs GROUP BY job_name
            UNION
            SELECT MAX(id) FROM job_runs WHERE status = 'ok' GROUP BY job_name
        )
        ORDER BY id
    """,
    # Append-only price hints: grouped rows stay compact while detecting new dates or renames.
    "price_feed_candidates": """
        SELECT isin, ticker, name, source, count(*), min(trade_date), max(trade_date)
        FROM price_feed_candidates
        GROUP BY isin, ticker, name, source
        ORDER BY isin, ticker, name, source
    """,
    # Data Health suggestions read catalogue rows that join to those hints; most are not held and
    # therefore not in the ledger fingerprint.
    "candidate_instruments": """
        SELECT i.id, i.kind, i.isin, i.ticker, i.name, i.exchange
        FROM instruments i
        WHERE i.isin IN (SELECT isin FROM price_feed_candidates)
        ORDER BY i.rowid
    """,
    "corporate_action_feed": """
        SELECT count(*), coalesce(max(id), 0), coalesce(max(fetched_at), '')
        FROM corporate_action_feed
    """,
    "mcp_tokens": """
        SELECT id, label, revoked_at, paused_at, expires_at, last_used_at, auto_apply_cas
        FROM mcp_tokens
        ORDER BY id
    """,
    "connected_app_runs": """
        SELECT token_id, last_run_at, last_success_at, updated_at
        FROM connected_app_runs
        ORDER BY token_id
    """,
    "plugin_state": """
        SELECT plugin_id, enabled, settings_revision, consecutive_failures, paused_at,
               pause_reason, last_run_at, last_run_status, updated_at
        FROM plugin_state
        ORDER BY plugin_id
    """,
    "plugin_cards": """
        SELECT id, plugin_id, card_key, run_date, generated_at, card_json
        FROM plugin_cards
        ORDER BY id
    """,
}


def _hash_stamp_rows(h: Any, rows: Iterable[Any]) -> None:
    for row in rows:
        h.update(repr(tuple(row)).encode("utf-8", "backslashreplace"))
        h.update(b"\x1e")


def table_stamp(conn: sqlite3.Connection, tables: Sequence[str]) -> bytes:
    """Digest of focused operational state that affects a report but not the ledger snapshot."""
    h = hashlib.blake2b(digest_size=16)
    for table in sorted(set(tables)):
        sql = _STAMP_SQL.get(table)
        if sql is None:
            raise ValueError(f"Not a stampable table: {table}")
        h.update(table.encode("utf-8"))
        h.update(b"\x00")
        _hash_stamp_rows(h, conn.execute(sql))
        if table == "job_runs":
            _hash_stamp_rows(h, conn.execute("SELECT count(*), coalesce(max(id), 0) FROM job_runs"))
        h.update(b"\x1f")
    return h.digest()


def get_data_context(request: Request) -> Iterator[DataContext]:
    """Pin the request to its data set and check the tab's declared mode under the same lock."""
    from fastapi import HTTPException

    controller: DataModeController = request.app.state.data_mode
    is_write = request.method.upper() not in ("GET", "HEAD", "OPTIONS")
    try:
        ctx = controller.pin(
            request.headers.get(DATA_MODE_HEADER),
            is_write=is_write,
        )
    except DataModeConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    request.state.data_context = ctx
    try:
        yield ctx
    finally:
        controller.unpin(ctx)
        if getattr(request.state, "data_context", None) is ctx:
            request.state.data_context = None


DataContextDep = Annotated[DataContext, Depends(get_data_context)]


def get_db(request: Request, ctx: DataContextDep):
    conn = connect_rw(ctx.config.db_path)
    try:
        yield conn
    finally:
        conn.close()


DbDep = Annotated[sqlite3.Connection, Depends(get_db)]


def get_real_db(request: Request):
    """A connection to the real installation database (auth, passkeys, sessions, MCP tokens)."""
    cfg = get_real_config(request)
    conn = connect_rw(cfg.db_path)
    try:
        yield conn
    finally:
        conn.close()


RealDbDep = Annotated[sqlite3.Connection, Depends(get_real_db)]


def get_config(request: Request) -> Config:
    ctx = getattr(request.state, "data_context", None)
    if ctx is not None:
        return ctx.config
    controller: DataModeController = request.app.state.data_mode
    return controller.current_config()


def get_real_config(request: Request) -> Config:
    controller: DataModeController | None = getattr(request.app.state, "data_mode", None)
    if controller is not None:
        return controller.real_config
    return request.app.state.config


ConfigDep = Annotated[Config, Depends(get_config)]


def get_ledger_cache(request: Request) -> LedgerCache:
    ctx = getattr(request.state, "data_context", None)
    if ctx is not None:
        return ctx.ledger_cache
    controller: DataModeController = request.app.state.data_mode
    return controller.current_cache()


LedgerCacheDep = Annotated[LedgerCache, Depends(get_ledger_cache)]


def schedule_price_refresh_if_needed(cfg: Config, conn: sqlite3.Connection) -> None:
    # Sample mode never downloads prices or makes any network request.
    if cfg.sample_mode or read_active_mode(cfg) == "sample":
        return
    if import_prices.instruments_needing_prices(conn):
        import_prices.schedule_price_refresh(cfg)
