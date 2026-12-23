"""What the user did to the ledger, saved so an undo can do it again (`user_actions`).

Every place that changes a row for the user (edit, delete, remove an instrument, add by hand)
writes one record here in the same transaction. An undo of an import replays the surviving imports
and these records, in the order they happened; it never works out what the user did from the
reversals and copies in the ledger, and it adds no records of its own.

The row an action was made on is named by its `origin` (`ledger_events.origin`), never by its
values or its id: an import row is `c<commit>:<place>`, a row entered by hand `a<number>` and a
row made by an edit `e<number>` (the numbers are `user_actions.seq`). Two rows never share an
origin, so equal rows are told apart, and an undo that puts a row back keeps it.

Each record, and each saved import (`import_commits`), carries a checksum over everything that
decides how an undo uses it, so a damaged record is found before it is used or skipped.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from chavanni.core.ledger.settlement import _VOLATILE_DETAIL_KEYS

ACTION_KINDS = ("edit", "delete", "remove", "add", "link")

# The values of a row that make it the row it is (apart from where it came from).
_VALUE_FIELDS = (
    "account_id",
    "instrument_id",
    "source_kind",
    "event_type",
    "trade_date",
    "quantity",
    "price",
    "amount",
    "fees",
    "currency",
)
# The columns an added row is saved with, to put it back as it was.
_ADDED_ROW_FIELDS = (
    *_VALUE_FIELDS,
    "settle_date",
    "dedup_key",
    "occurrence_index",
    "detail",
    "created_at",
)


def row_values(row: sqlite3.Row | dict[str, Any]) -> tuple[object, ...]:
    """What a row holds, for telling a live row from its replayed copy (the origin says which).

    A row made by an edit has a new random key each time, so it has none here.
    """
    key = None if row["source_kind"] == "manual_edit" else row["dedup_key"]
    return (*(row[name] for name in _VALUE_FIELDS), key)


def detail_of_row(text: object) -> dict[str, Any]:
    """The part of a row's `detail` that belongs to the row (not marks, links or ids)."""
    try:
        detail = json.loads(str(text or "{}"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(detail, dict):
        return {}
    return {k: v for k, v in detail.items() if k not in _VOLATILE_DETAIL_KEYS}


def record_checksum(*parts: object) -> str:
    """One checksum over every field of a saved record that an undo relies on."""
    text = "\x1f".join(str(p) for p in parts)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_checksum(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def commit_checksum(seq: int, import_file_id: int, instruments: str, content_sha: str) -> str:
    return record_checksum("commit", seq, import_file_id, instruments, content_sha)


def action_checksum(seq: int, after_commit: int, kind: str, instrument_id: int, content_sha: str) -> str:
    return record_checksum("action", seq, after_commit, kind, instrument_id, content_sha)


def _count_checksum(scope: str, n: int, last: int) -> str:
    return record_checksum("count", scope, n, last)


def commits_scope(import_file_id: int) -> str:
    return f"commits:{import_file_id}"


ACTIONS_SCOPE = "actions"


def note_saved(conn: sqlite3.Connection, scope: str, seq: int) -> None:
    """Count one more saved record (number `seq`) in its set, in the transaction that saves it.

    A count that does not match its checksum is left as it is: it stays found.
    """
    old = conn.execute("SELECT n, last, checksum FROM saved_records WHERE scope = ?", (scope,)).fetchone()
    if old is not None and old["checksum"] != _count_checksum(scope, old["n"], old["last"]):
        return
    n = (old["n"] if old is not None else 0) + 1
    conn.execute(
        "INSERT OR REPLACE INTO saved_records (scope, n, last, checksum) VALUES (?, ?, ?, ?)",
        (scope, n, seq, _count_checksum(scope, n, seq)),
    )


def forget_saved(conn: sqlite3.Connection, scope: str) -> None:
    """Drop the count of a set whose records are all deleted (an undone import's saved copies)."""
    conn.execute("DELETE FROM saved_records WHERE scope = ?", (scope,))


def recount_saved_actions(conn: sqlite3.Connection) -> None:
    """Recount surviving `user_actions` rows into `saved_records` (preserving `sqlite_sequence`).

    Refuses to overwrite a damaged `saved_records` count or damaged `user_actions` checksum.
    """
    existing = conn.execute(
        "SELECT n, last, checksum FROM saved_records WHERE scope = ?",
        (ACTIONS_SCOPE,),
    ).fetchone()
    if existing is not None and existing["checksum"] != _count_checksum(
        ACTIONS_SCOPE, int(existing["n"]), int(existing["last"])
    ):
        raise ValueError("Saved action count checksum is damaged; refusing to recount.")
    for r in conn.execute(
        "SELECT seq, after_commit, kind, instrument_id, content, content_sha, checksum FROM user_actions"
    ):
        if content_checksum(str(r["content"])) != str(r["content_sha"]):
            raise ValueError("A saved user action's content checksum is damaged.")
        if str(r["checksum"]) != action_checksum(
            int(r["seq"]),
            int(r["after_commit"]),
            str(r["kind"]),
            r["instrument_id"],
            str(r["content_sha"]),
        ):
            raise ValueError("A saved user action's record checksum is damaged.")
    n, last = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM user_actions"
    ).fetchone()
    n_int, last_int = int(n), int(last)
    if n_int == 0:
        forget_saved(conn, ACTIONS_SCOPE)
    else:
        conn.execute(
            "INSERT OR REPLACE INTO saved_records (scope, n, last, checksum) VALUES (?, ?, ?, ?)",
            (ACTIONS_SCOPE, n_int, last_int, _count_checksum(ACTIONS_SCOPE, n_int, last_int)),
        )


def saved_sets_off(conn: sqlite3.Connection) -> list[str]:
    """The scopes whose records do not add up: wrong count or last number, or a count that is damaged.

    Every saved set is compared with its count in both directions: a set with records and no count
    is off, and so is a count with no records.
    """
    actual: dict[str, tuple[int, int]] = {
        commits_scope(int(r[0])): (int(r[1]), int(r[2]))
        for r in conn.execute("SELECT import_file_id, count(*), max(seq) FROM import_commits GROUP BY import_file_id")
    }
    n, last = conn.execute("SELECT count(*), COALESCE(max(seq), 0) FROM user_actions").fetchone()
    if n:
        actual[ACTIONS_SCOPE] = (int(n), int(last))
    kept = {r["scope"]: r for r in conn.execute("SELECT scope, n, last, checksum FROM saved_records")}
    off = []
    for scope in sorted(actual.keys() | kept.keys()):
        row = kept.get(scope)
        if (
            row is None
            or row["checksum"] != _count_checksum(scope, row["n"], row["last"])
            or (row["n"], row["last"]) != actual.get(scope, (0, 0))
        ):
            off.append(scope)
    return off


def account_states(conn: sqlite3.Connection) -> dict[str, list[Any]]:
    """Every account's PAN, status and `superseded_by` now: what a record saves of the accounts, so
    that a replay sees them as they were then (a user can move an account to another PAN later)."""
    return {
        str(r["id"]): [r["owner_pan"], r["status"], r["superseded_by"]]
        for r in conn.execute("SELECT id, owner_pan, status, superseded_by FROM accounts")
    }


def next_seq(conn: sqlite3.Connection, table: str) -> int:
    """The number the next row of an AUTOINCREMENT table gets (numbers never repeat)."""
    return int(
        conn.execute(
            "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = ?), 0) + 1", (table,)
        ).fetchone()[0]
    )


def commits_so_far(conn: sqlite3.Connection) -> int:
    """The highest `import_commits` number ever used, even if its import was undone since."""
    return next_seq(conn, "import_commits") - 1


def record_user_action(
    conn: sqlite3.Connection, kind: str, instrument_id: int | None, content: dict[str, Any]
) -> int:
    """Save one user action, inside the transaction that does it.

    It is placed after the last import saved so far (`import_commits` numbers never repeat, so
    that is the highest number ever used, even if its import was undone since).
    """
    assert kind in ACTION_KINDS
    from chavanni.core.storage_crypto import validated_optional_key_for_conn

    key = validated_optional_key_for_conn(conn)
    payload = {**content, "states": account_states(conn)}
    text = json.dumps(key.protect_obj(payload) if key is not None else payload, sort_keys=True)
    sha = content_checksum(text)
    after = commits_so_far(conn)
    seq = next_seq(conn, "user_actions")
    note_saved(conn, ACTIONS_SCOPE, seq)
    conn.execute(
        "INSERT INTO user_actions (seq, after_commit, kind, instrument_id, content, content_sha, checksum) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            seq,
            after,
            kind,
            instrument_id,
            text,
            sha,
            action_checksum(seq, after, kind, instrument_id, sha),
        ),
    )
    return seq


def added_origin(conn: sqlite3.Connection) -> str:
    """The origin of the row the next `add` will make: its action's number."""
    return f"a{next_seq(conn, 'user_actions')}"


def record_row_action(
    conn: sqlite3.Connection,
    kind: str,
    row: sqlite3.Row,
    *,
    meta: Mapping[str, Any] | None = None,
    **args: object,
) -> int:
    """Save an edit or a delete of one row: its origin, and what was done to it. Returns its number."""
    payload: dict[str, Any] = {"origin": row["origin"], "args": args}
    if meta:
        for k, v in meta.items():
            if k not in ("origin", "args", "states") and v is not None:
                payload[str(k)] = v
    return record_user_action(conn, kind, int(row["instrument_id"]), payload)


def record_added_row(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """Save a row the user entered by hand, whole, so an undo can put it back as it was.

    The row was written with `added_origin(conn)` just before.
    """
    seq = record_user_action(
        conn,
        "add",
        int(row["instrument_id"]),
        {"origin": row["origin"], "row": {name: row[name] for name in _ADDED_ROW_FIELDS}},
    )
    assert row["origin"] == f"a{seq}"
