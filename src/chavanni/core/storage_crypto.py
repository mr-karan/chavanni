"""At-rest encryption helpers for PANs, history payloads, statements and backups (issue #209).

Everything is derived from the installation's existing 32-byte master key with domain-separated
purpose keys. The database stores a keyed PAN token and masked PAN for lookup/display plus an
AES-256-GCM encrypted full PAN; import history stores encrypted strings; raw statements and
scheduled backups use authenticated AES-256-GCM containers.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PAN_PATTERN = re.compile(r"[A-Za-z]{5}[0-9]{4}[A-Za-z]")
PAN_EXACT = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
PAN_TOKEN_RE = re.compile(r"^pt(?:-[0-9a-f]{4}){8}$")
ENC_TEXT_PREFIX = "enc:v1:"
RAW_MAGIC = b"CHAVANNI-RAW-V1\n"
BLOB_MAGIC = b"CHAVANNI-BLOB-V1\n"
BACKUP_MAGIC = b"CHAVANNI-BACKUP-V1\n"
_BACKUP_CHUNK = 1024 * 1024
_BACKUP_HEADER = struct.Struct(">II")

_CONFIG_BY_DB: dict[Path, Any] = {}
_LAST_CONFIG: Any = None
class StorageKeyError(RuntimeError):
    """Raised when the installation key cannot be loaded or decrypted safely."""


def _is_encrypted_text(value: str) -> bool:
    if not value.startswith(ENC_TEXT_PREFIX):
        return False
    body = value[len(ENC_TEXT_PREFIX) :]
    try:
        raw = base64.b64decode(body.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeEncodeError):
        return False
    return len(raw) >= 12 + 16


def register_config(config: Any) -> None:
    """Remember which config belongs to a database path so connections can pick up its key."""
    global _LAST_CONFIG
    _LAST_CONFIG = config
    try:
        db = Path(config.db_path).expanduser().resolve()
        _CONFIG_BY_DB[db] = config
    except Exception:
        pass
    try:
        if getattr(config, "data_dir", None) is not None:
            data = Path(config.data_dir).expanduser().resolve()
            _CONFIG_BY_DB.setdefault(data, config)
    except Exception:
        pass


def _config_for_db(db_path: Path) -> Any | None:
    try:
        resolved = db_path.expanduser().resolve()
    except OSError:
        resolved = db_path
    cfg = _CONFIG_BY_DB.get(resolved)
    if cfg is not None:
        return cfg
    for key, candidate in reversed(list(_CONFIG_BY_DB.items())):
        try:
            if resolved.is_relative_to(key) or key == resolved:
                return candidate
        except ValueError:  # pragma: no cover
            pass
    return None


def _derive(master: bytes, purpose: bytes) -> bytes:
    return hmac.new(master, b"chavanni:" + purpose, hashlib.sha256).digest()


@dataclass(frozen=True, slots=True)
class StorageKey:
    master: bytes

    def _key(self, purpose: bytes) -> bytes:
        return _derive(self.master, purpose)

    @property
    def pan_key(self) -> bytes:
        return self._key(b"pan-v1")

    @property
    def content_key(self) -> bytes:
        return self._key(b"content-v1")

    @property
    def raw_key(self) -> bytes:
        return self._key(b"raw-v1")

    @property
    def backup_key(self) -> bytes:
        return self._key(b"backup-v1")

    def pan_token(self, full_pan: str) -> str:
        clean = full_pan.strip().upper()
        digest = hmac.new(self.pan_key, b"token-v1:" + clean.encode(), hashlib.sha256).hexdigest()[:32]
        return "pt-" + "-".join(digest[i : i + 4] for i in range(0, 32, 4))

    def encrypt_pan(self, token: str, full_pan: str) -> bytes:
        nonce = os.urandom(12)
        ciphertext = AESGCM(self.pan_key).encrypt(
            nonce, full_pan.strip().upper().encode("utf-8"), token.encode("utf-8")
        )
        return nonce + ciphertext

    def decrypt_pan(self, token: str, blob: bytes) -> str:
        if len(blob) < 12 + 16:
            raise StorageKeyError("The stored PAN is damaged.")
        nonce, ciphertext = bytes(blob[:12]), bytes(blob[12:])
        try:
            plain = AESGCM(self.pan_key).decrypt(nonce, ciphertext, token.encode("utf-8"))
        except InvalidTag as exc:
            raise StorageKeyError(
                "Could not decrypt a PAN with this installation's master key."
            ) from exc
        return plain.decode("utf-8")

    def encrypt_text(self, text: str) -> str:
        nonce = os.urandom(12)
        ciphertext = AESGCM(self.content_key).encrypt(nonce, text.encode("utf-8"), b"text-v1")
        return ENC_TEXT_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")

    def decrypt_text(self, text: str) -> str:
        if not _is_encrypted_text(text):
            return text
        try:
            raw = base64.b64decode(
                text[len(ENC_TEXT_PREFIX) :].encode("ascii"), altchars=b"-_", validate=True
            )
            nonce, ciphertext = raw[:12], raw[12:]
            return AESGCM(self.content_key).decrypt(nonce, ciphertext, b"text-v1").decode("utf-8")
        except (ValueError, InvalidTag, UnicodeDecodeError) as exc:
            raise StorageKeyError("Could not decrypt a stored record.") from exc

    def protect_text(self, text: str, *, always: bool = False) -> str:
        if always or PAN_PATTERN.search(text) or text.startswith(ENC_TEXT_PREFIX):
            return self.encrypt_text(text)
        return text

    def unprotect_text(self, text: str) -> str:
        return self.decrypt_text(text)

    def protect_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.protect_text(value)
        if isinstance(value, list):
            return [self.protect_obj(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self.protect_obj(v) for v in value)
        if isinstance(value, dict):
            return {
                self.protect_text(k) if isinstance(k, str) else k: self.protect_obj(v)
                for k, v in value.items()
            }
        return value

    def unprotect_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.unprotect_text(value)
        if isinstance(value, list):
            return [self.unprotect_obj(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self.unprotect_obj(v) for v in value)
        if isinstance(value, dict):
            return {
                self.unprotect_text(k) if isinstance(k, str) else k: self.unprotect_obj(v)
                for k, v in value.items()
            }
        return value

    def encrypt_blob(self, data: bytes) -> bytes:
        nonce = os.urandom(12)
        ciphertext = AESGCM(self.content_key).encrypt(nonce, data, BLOB_MAGIC)
        return BLOB_MAGIC + nonce + ciphertext

    def decrypt_blob(self, data: bytes) -> bytes:
        if not data.startswith(BLOB_MAGIC):
            return data
        body = data[len(BLOB_MAGIC) :]
        if len(body) < 28:
            raise StorageKeyError("The stored encrypted blob is damaged.")
        nonce, ciphertext = body[:12], body[12:]
        try:
            return AESGCM(self.content_key).decrypt(nonce, ciphertext, BLOB_MAGIC)
        except InvalidTag as exc:
            raise StorageKeyError("Could not decrypt a stored blob.") from exc

    def encrypt_raw(self, data: bytes) -> bytes:
        nonce = os.urandom(12)
        ciphertext = AESGCM(self.raw_key).encrypt(nonce, data, RAW_MAGIC)
        return RAW_MAGIC + nonce + ciphertext

    def decrypt_raw(self, data: bytes) -> bytes:
        if not data.startswith(RAW_MAGIC):
            return data
        body = data[len(RAW_MAGIC) :]
        if len(body) < 28:
            raise StorageKeyError("The saved statement is damaged.")
        nonce, ciphertext = body[:12], body[12:]
        try:
            return AESGCM(self.raw_key).decrypt(nonce, ciphertext, RAW_MAGIC)
        except InvalidTag as exc:
            raise StorageKeyError(
                "Could not decrypt the saved statement with this installation's master key."
            ) from exc


def master_key_file(config: Any) -> Path:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        path = Path(cred_dir) / "chavanni-master-key"
        if path.exists():
            return path
    return Path(config.config_dir) / "master.key"


def _load_key_bytes(path: Path) -> bytes:
    import stat

    if not path.exists():
        raise StorageKeyError(
            f"Master key not found at {path}. It is needed to open encrypted portfolio data."
        )
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise StorageKeyError(
            f"Master key {path} has insecure permissions {oct(mode)}; must be 0600."
        )
    key = path.read_bytes()
    if len(key) != 32:
        raise StorageKeyError(f"Master key {path} must be exactly 32 bytes.")
    return key


def _ensure_key_bytes(path: Path) -> bytes:
    if path.exists():
        return _load_key_bytes(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.urandom(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _load_key_bytes(path)
    try:
        view = memoryview(key)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    except BaseException:
        os.close(fd)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    return key


def storage_key_for_db_path(db_path: Path, *, create: bool = False) -> StorageKey | None:
    cfg = _config_for_db(db_path)
    if cfg is None and str(db_path) == ":memory:":
        cfg = _LAST_CONFIG
    path: Path | None = None
    if cfg is not None:
        path = master_key_file(cfg)
    else:
        config_dir = os.environ.get("CHAVANNI_CONFIG_DIR")
        if config_dir and config_dir.strip():
            path = Path(config_dir).expanduser() / "master.key"
        elif (Path(db_path).parent / "chavanni.db").exists() and (Path(db_path).parent / "master.key").exists():
            path = Path(db_path).parent / "master.key"
        else:
            cred = os.environ.get("CREDENTIALS_DIRECTORY")
            if cred:
                candidate = Path(cred) / "chavanni-master-key"
                if candidate.exists():
                    path = candidate
    if path is None:
        if not create:
            return None
        raise StorageKeyError(
            "No installation config was found for this database; cannot create an encryption key. "
            "Run Chavanni with its configured data and config folders."
        )
    master = _ensure_key_bytes(path) if create else (
        _load_key_bytes(path) if path.exists() else None
    )
    if master is None:
        return None
    key = StorageKey(master)
    if cfg is not None and getattr(cfg, "config_dir", None) is not None:
        pass
    return key


def attach_storage_key(conn: sqlite3.Connection, db_path: Path | None, *, create: bool = False) -> StorageKey | None:
    try:
        key = storage_key_for_db_path(db_path or Path("."), create=create)
    except StorageKeyError:
        # Connection setup stays usable for auth and non-PAN requests; decrypting encrypted
        # records reports the key problem explicitly when it is actually needed.
        key = None
    _remember_key(conn, key)
    return key


def _remember_key(conn: sqlite3.Connection, key: StorageKey | None) -> None:
    if key is None:
        return
    try:
        conn._chavanni_storage_key = key
    except AttributeError:
        pass


def storage_key_for_conn(conn: sqlite3.Connection, *, create: bool = False) -> StorageKey | None:
    key = getattr(conn, "_chavanni_storage_key", None)
    if isinstance(key, StorageKey):
        return key
    db_path: Path | None = None
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        if row is not None and row[2]:
            db_path = Path(str(row[2]))
    except sqlite3.Error:
        pass
    if db_path is None or not str(db_path):
        db_path = Path(":memory:")
    key = storage_key_for_db_path(db_path, create=create)
    if key is not None:
        _remember_key(conn, key)
    return key


def _conn_has_encrypted_data(conn: sqlite3.Connection) -> bool:
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    except sqlite3.Error:
        return False
    try:
        if "pans" in tables:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(pans)")}
            if "pan_enc" in cols and conn.execute(
                "SELECT 1 FROM pans WHERE pan_enc IS NOT NULL LIMIT 1"
            ).fetchone():
                return True
        if "secrets" in tables and conn.execute("SELECT 1 FROM secrets LIMIT 1").fetchone():
            return True
        if "review_item_files" in tables:
            for row in conn.execute(
                "SELECT content_blob FROM review_item_files WHERE content_blob IS NOT NULL"
            ):
                if bytes(row[0]).startswith(BLOB_MAGIC):
                    return True
        import json

        for table, columns in (
            ("import_commits", ("content",)),
            ("user_actions", ("content",)),
            ("review_items", ("payload_json", "owner_choices_json", "sources_json", "applied_result_json")),
        ):
            if table not in tables:
                continue
            cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                if column not in cols:
                    continue
                for row in conn.execute(
                    f"SELECT {column} FROM {table} WHERE {column} LIKE ?", ("%enc:v1:%",)
                ).fetchall():
                    try:
                        parsed = json.loads(str(row[0]))
                    except (TypeError, ValueError):
                        continue
                    if _find_encrypted_text(parsed) is not None:
                        return True
    except sqlite3.Error:
        return False
    return False


def _find_encrypted_text(value: Any) -> str | None:
    if isinstance(value, str):
        return value if _is_encrypted_text(value) else None
    if isinstance(value, list):
        for item in value:
            found = _find_encrypted_text(item)
            if found is not None:
                return found
    if isinstance(value, dict):
        for key, item in value.items():
            found = _find_encrypted_text(key) or _find_encrypted_text(item)
            if found is not None:
                return found
    return None


def _decrypt_all_encrypted_text(key: StorageKey, value: Any) -> None:
    if isinstance(value, str):
        key.decrypt_text(value)
    elif isinstance(value, list):
        for item in value:
            _decrypt_all_encrypted_text(key, item)
    elif isinstance(value, dict):
        for dict_key, item in value.items():
            _decrypt_all_encrypted_text(key, dict_key)
            _decrypt_all_encrypted_text(key, item)


def validate_key_against_conn(key: StorageKey, conn: sqlite3.Connection) -> None:
    """Refuse a key that does not decrypt every encrypted record already in this database."""
    import json

    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "pans" in tables:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(pans)")}
            if "pan_enc" in cols:
                for row in conn.execute(
                    "SELECT pan, pan_enc FROM pans WHERE pan_enc IS NOT NULL"
                ).fetchall():
                    key.decrypt_pan(str(row[0]), bytes(row[1]))
        if "secrets" in tables:
            for row in conn.execute(
                "SELECT name, nonce, ciphertext FROM secrets"
            ).fetchall():
                try:
                    AESGCM(key.master).decrypt(
                        bytes(row[1]), bytes(row[2]), str(row[0]).encode("utf-8")
                    )
                except InvalidTag as exc:
                    raise StorageKeyError(
                        "The installation master key does not match the encrypted secrets in this database."
                    ) from exc
        if "review_item_files" in tables:
            for row in conn.execute(
                "SELECT content_blob FROM review_item_files WHERE content_blob IS NOT NULL"
            ).fetchall():
                blob = bytes(row[0])
                if blob.startswith(BLOB_MAGIC):
                    key.decrypt_blob(blob)
        for table, columns in (
            ("import_commits", ("content",)),
            ("user_actions", ("content",)),
            ("review_items", ("payload_json", "owner_choices_json", "sources_json", "applied_result_json")),
        ):
            if table not in tables:
                continue
            cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                if column not in cols:
                    continue
                for row in conn.execute(
                    f"SELECT {column} FROM {table} WHERE {column} LIKE ?", ("%enc:v1:%",)
                ).fetchall():
                    try:
                        parsed = json.loads(str(row[0]))
                    except (TypeError, ValueError):
                        continue
                    _decrypt_all_encrypted_text(key, parsed)
    except sqlite3.Error:
        return

def validate_key_against_db_bytes(key: StorageKey, db_bytes: bytes) -> None:
    import sqlite3 as _sqlite3

    if (
        len(db_bytes) >= 20
        and db_bytes.startswith(b"SQLite format 3\x00")
        and (db_bytes[18] == 2 or db_bytes[19] == 2)
    ):
        patched = bytearray(db_bytes)
        patched[18] = 1
        patched[19] = 1
        db_bytes = bytes(patched)
    conn = _sqlite3.connect(":memory:")
    try:
        conn.deserialize(db_bytes)
        validate_key_against_conn(key, conn)
    finally:
        conn.close()


def db_has_encrypted_content(db_bytes: bytes) -> bool:
    import sqlite3 as _sqlite3

    if (
        len(db_bytes) >= 20
        and db_bytes.startswith(b"SQLite format 3\x00")
        and (db_bytes[18] == 2 or db_bytes[19] == 2)
    ):
        patched = bytearray(db_bytes)
        patched[18] = 1
        patched[19] = 1
        db_bytes = bytes(patched)
    conn = _sqlite3.connect(":memory:")
    try:
        conn.deserialize(db_bytes)
        return _conn_has_encrypted_data(conn)
    finally:
        conn.close()


def validate_or_create_key_for_config(config: Any, conn: sqlite3.Connection) -> StorageKey:
    """Load and verify the config key, or create one only when no encrypted data exists."""
    from chavanni.core.secrets import ensure_master_key, load_master_key

    path = master_key_file(config)
    if path.exists() or path.is_symlink():
        try:
            master = load_master_key(config)
        except Exception as exc:
            raise StorageKeyError(str(exc)) from exc
        key = StorageKey(master)
        validate_key_against_conn(key, conn)
        return key
    if _conn_has_encrypted_data(conn):
        raise StorageKeyError(
            f"Master key not found at {path}, but this database has encrypted data. "
            "Refusing to create a new key; restore the matching master key or a full backup."
        )
    master = ensure_master_key(config)
    key = StorageKey(master)
    return key


def _cached_key_is_valid(conn: sqlite3.Connection, key: StorageKey) -> bool:
    return getattr(conn, "_chavanni_key_validated_master", None) == key.master


def _remember_validated_key(conn: sqlite3.Connection, key: StorageKey) -> None:
    try:
        conn._chavanni_key_validated_master = key.master
    except AttributeError:
        pass


def require_storage_key_for_conn(conn: sqlite3.Connection, *, create: bool = False) -> StorageKey:
    key = storage_key_for_conn(conn, create=False)
    if key is None:
        if not create:
            raise StorageKeyError(
                "No installation encryption key is available for this database. "
                "Open it through Chavanni with its configured folders."
            )
        if _conn_has_encrypted_data(conn):
            raise StorageKeyError(
                "The installation master key is missing, but this database has encrypted data. "
                "Refusing to create a new key; restore the matching master key or a full backup."
            )
        db_path: Path | None = None
        try:
            row = conn.execute("PRAGMA database_list").fetchone()
            if row is not None and row[2]:
                db_path = Path(str(row[2]))
        except sqlite3.Error:
            pass
        key = storage_key_for_db_path(db_path or Path(":memory:"), create=True)
        if key is not None:
            _remember_key(conn, key)
    if key is None:
        raise StorageKeyError(
            "No installation encryption key is available for this database. "
            "Open it through Chavanni with its configured folders."
        )
    if not _cached_key_is_valid(conn, key):
        validate_key_against_conn(key, conn)
        _remember_validated_key(conn, key)
    return key


def validated_optional_key_for_conn(conn: sqlite3.Connection) -> StorageKey | None:
    key = storage_key_for_conn(conn, create=False)
    if key is None:
        return None
    if not _cached_key_is_valid(conn, key):
        validate_key_against_conn(key, conn)
        _remember_validated_key(conn, key)
    return key


def copy_key_context(src: sqlite3.Connection, dst: sqlite3.Connection) -> None:
    key = storage_key_for_conn(src, create=False)
    if key is not None:
        _remember_key(dst, key)


def protect_json_text(text: str, key: StorageKey) -> str:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return text
    if not isinstance(value, (dict, list, str, int, float, bool, type(None))):
        return text
    return json.dumps(key.protect_obj(value))


def unprotect_json_text(text: str, key: StorageKey) -> str:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return text
    return json.dumps(key.unprotect_obj(value))


def encrypt_backup_bytes(key: StorageKey, data: bytes) -> bytes:
    out = bytearray()
    out.extend(BACKUP_MAGIC)
    out.extend(_BACKUP_HEADER.pack(1, len(data)))
    index = 0
    aes = AESGCM(key.backup_key)
    for offset in range(0, len(data), _BACKUP_CHUNK):
        chunk = data[offset : offset + _BACKUP_CHUNK]
        nonce = os.urandom(12)
        aad = BACKUP_MAGIC + struct.pack(">Q", index)
        ciphertext = aes.encrypt(nonce, chunk, aad)
        out.extend(struct.pack(">I", len(chunk)))
        out.extend(nonce)
        out.extend(ciphertext)
        index += 1
    out.extend(struct.pack(">I", 0))
    return bytes(out)


def decrypt_backup_bytes(key: StorageKey, data: bytes) -> bytes:
    if not data.startswith(BACKUP_MAGIC):
        raise StorageKeyError("This is not an encrypted Chavanni backup.")
    pos = len(BACKUP_MAGIC)
    if len(data) < pos + _BACKUP_HEADER.size:
        raise StorageKeyError("The encrypted backup is cut off before its header ends.")
    version, _total = _BACKUP_HEADER.unpack_from(data, pos)
    pos += _BACKUP_HEADER.size
    if version != 1:
        raise StorageKeyError("Unsupported encrypted backup version.")
    aes = AESGCM(key.backup_key)
    out = bytearray()
    index = 0
    while True:
        if len(data) < pos + 4:
            raise StorageKeyError("The encrypted backup is cut off.")
        (length,) = struct.unpack_from(">I", data, pos)
        pos += 4
        if length == 0:
            break
        if length > _BACKUP_CHUNK or len(data) < pos + 12 + length + 16:
            raise StorageKeyError("The encrypted backup is damaged or cut off.")
        nonce = data[pos : pos + 12]
        ciphertext = data[pos + 12 : pos + 12 + length + 16]
        pos += 12 + length + 16
        aad = BACKUP_MAGIC + struct.pack(">Q", index)
        try:
            out.extend(aes.decrypt(nonce, ciphertext, aad))
        except InvalidTag as exc:
            raise StorageKeyError(
                "Could not decrypt the backup: wrong master key or damaged file."
            ) from exc
        index += 1
    if pos != len(data):
        raise StorageKeyError("The encrypted backup has unexpected trailing data.")
    return bytes(out)


def is_encrypted_backup_bytes(data: bytes) -> bool:
    return data.startswith(BACKUP_MAGIC)


def is_encrypted_raw_bytes(data: bytes) -> bool:
    return data.startswith(RAW_MAGIC)


def is_encrypted_blob_bytes(data: bytes) -> bool:
    return data.startswith(BLOB_MAGIC)


def mask_pan_text(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        value = match.group(0).upper()
        return f"******{value[-4:]}"

    return PAN_PATTERN.sub(repl, text)


def write_encrypted_raw_file(path: Path, raw_bytes: bytes, key: StorageKey) -> None:
    import tempfile

    from chavanni.core.permissions import PRIVATE_FILE_MODE

    path.parent.mkdir(parents=True, exist_ok=True)
    encrypted = key.encrypt_raw(raw_bytes)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(fd, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(encrypted)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def read_raw_file(path: Path, key: StorageKey | None) -> bytes:
    data = path.read_bytes()
    if not data.startswith(RAW_MAGIC):
        return data
    if key is None:
        raise StorageKeyError(
            "This saved statement is encrypted but this installation's master key is unavailable."
        )
    return key.decrypt_raw(data)
