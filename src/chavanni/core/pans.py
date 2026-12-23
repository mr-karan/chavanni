"""Opaque PAN ids and at-rest PAN storage helpers (issues #30, #209).

Each row in `pans` has a random `pan_id`. The database key (`pans.pan`) is a keyed token, never
the plain PAN, alongside the masked form and an AES-GCM encrypted full PAN. Callers that need the
full PAN for display, tax exports or statement matching resolve it through these helpers.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from chavanni.core.secrets import mask_pan
from chavanni.core.storage_crypto import (
    PAN_EXACT,
    PAN_TOKEN_RE,
    StorageKey,
    require_storage_key_for_conn,
    storage_key_for_conn,
)


def _decrypt_row(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    stored = str(row["pan"])
    blob = row["pan_enc"] if "pan_enc" in row.keys() else None
    masked_col = str(row["pan_masked"] or "") if "pan_masked" in row.keys() else ""
    if blob is not None:
        key = storage_key_for_conn(conn, create=False)
        if key is None:
            raise RuntimeError(
                "Encrypted PANs are present but this installation's master key is unavailable."
            )
        full = key.decrypt_pan(stored, bytes(blob))
        token = stored
        masked = masked_col or mask_pan(full)
    elif PAN_EXACT.fullmatch(stored.upper()):
        # Legacy/plain fixture row (direct inserts before issue #209 or in tests).
        full = stored.upper()
        key = storage_key_for_conn(conn, create=False)
        token = key.pan_token(full) if key is not None else stored
        masked = masked_col or mask_pan(full)
    else:
        # Already tokenised but without ciphertext: cannot recover a full PAN.
        full = stored
        token = stored
        masked = masked_col or mask_pan(stored)
    return {
        "token": token,
        "pan": full,
        "pan_id": str(row["pan_id"] or ""),
        "label": str(row["label"] or ""),
        "is_primary": bool(row["is_primary"]),
        "masked": masked,
    }


def pan_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT pan, pan_id, label, is_primary, pan_masked, pan_enc FROM pans "
        "ORDER BY is_primary DESC, label ASC"
    ).fetchall()
    return [_decrypt_row(conn, row) for row in rows]


def pan_by_db_value(conn: sqlite3.Connection) -> dict[str, str]:
    """Map each database identity (token or legacy full PAN) to its full PAN."""
    rows = conn.execute(
        "SELECT pan, pan_id, label, is_primary, pan_masked, pan_enc FROM pans"
    ).fetchall()
    mapping: dict[str, str] = {}
    for row in rows:
        info = _decrypt_row(conn, row)
        mapping[str(row["pan"])] = str(info["pan"])
    return mapping


def pan_ids(conn: sqlite3.Connection) -> dict[str, str]:
    """Map every full PAN to its opaque id."""
    return {str(r["pan"]): str(r["pan_id"]) for r in pan_rows(conn)}


def pan_for_id(conn: sqlite3.Connection, pan_id: str) -> str | None:
    """Return the full PAN for an opaque id, or None if there is no such id."""
    row = conn.execute(
        "SELECT pan, pan_id, label, is_primary, pan_masked, pan_enc FROM pans WHERE pan_id = ?",
        (pan_id.strip(),),
    ).fetchone()
    return str(_decrypt_row(conn, row)["pan"]) if row else None


def pan_db_value(conn: sqlite3.Connection, full_pan: str | None) -> str:
    """Return the value stored in `pans.pan` / `accounts.owner_pan` for `full_pan`.

    Existing rows keep their identity (token for new rows, legacy plaintext for direct test/legacy
    fixtures); new values resolve to the deterministic token so SQL joins and filters match.
    """
    if not full_pan:
        return ""
    raw = str(full_pan).strip()
    if PAN_TOKEN_RE.fullmatch(raw):
        return raw
    clean = raw.upper()
    key = storage_key_for_conn(conn, create=False)
    token = key.pan_token(clean) if key is not None else None
    if token is not None:
        row = conn.execute(
            "SELECT pan FROM pans WHERE pan = ? OR pan = ?", (token, clean)
        ).fetchone()
    else:
        row = conn.execute("SELECT pan FROM pans WHERE pan = ?", (clean,)).fetchone()
    if row is not None:
        return str(row[0])
    return token if token is not None else clean


def ensure_pan(
    conn: sqlite3.Connection,
    full_pan: str,
    now: str,
    *,
    label: str | None = None,
    is_primary_override: int | None = None,
) -> str:
    """Insert the PAN row if missing using the token/masked/encrypted representation.

    Returns the database identity value to use for FK references.
    """
    clean = full_pan.strip().upper()
    key = require_storage_key_for_conn(conn, create=True)
    token = key.pan_token(clean)
    existing = conn.execute(
        "SELECT pan, pan_enc FROM pans WHERE pan = ? OR pan = ?", (token, clean)
    ).fetchone()
    if existing is not None:
        if existing["pan"] == clean and existing["pan_enc"] is None:
            # Legacy direct-SQL fixture: keep its identity; refresh mask column when available.
            return clean
        return str(existing["pan"])
    is_first = conn.execute("SELECT count(*) FROM pans").fetchone()[0] == 0
    display = label if label is not None else ("Primary" if is_first else f"Member {clean[-4:]}")
    primary_value = is_primary_override if is_primary_override is not None else (1 if is_first else 0)
    conn.execute(
        """
        INSERT INTO pans (pan, label, is_primary, created_at, pan_masked, pan_enc)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            token,
            display,
            primary_value,
            now,
            mask_pan(clean),
            key.encrypt_pan(token, clean),
        ),
    )
    return token


def decrypt_pan_value(conn: sqlite3.Connection, value: str | None) -> str | None:
    """Return the full PAN for a database identity when it is resolvable, else the value."""
    if not value:
        return value
    mapping = pan_by_db_value(conn)
    return mapping.get(str(value), str(value))


def safe_account_external_id(conn: sqlite3.Connection, value: object) -> str:
    """Replace any PAN-shaped account identifier with the keyed token (never store a PAN)."""
    from chavanni.core.storage_crypto import PAN_PATTERN, validated_optional_key_for_conn

    text = str(value or "")
    if not PAN_PATTERN.search(text):
        return text
    key = validated_optional_key_for_conn(conn)
    if key is None:
        from chavanni.core.storage_crypto import mask_pan_text

        return mask_pan_text(text)
    return PAN_PATTERN.sub(lambda match: key.pan_token(match.group(0).upper()), text)


def protected_pan_text(conn: sqlite3.Connection, text: str) -> str:
    """Mask any PAN-shaped text for storage in non-replay history text fields."""
    from chavanni.core.storage_crypto import mask_pan_text

    return mask_pan_text(text)


def key_for(conn: sqlite3.Connection, *, create: bool = False) -> StorageKey | None:
    return storage_key_for_conn(conn, create=create)
