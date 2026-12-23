"""Manifest parsing, typed settings validation, and hardened ZIP upload for WASM plugins."""

from __future__ import annotations

import hashlib
import io
import math
import re
import stat
import tomllib
import zipfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from chavanni.core.extensions.wasm_runner import MAX_WASM_BYTES, WASM_MAGIC
from chavanni.core.log_redaction import redact_text

MAX_MANIFEST_BYTES = 64 * 1024
MAX_ZIP_BYTES = 2 * 1024 * 1024
MAX_SETTINGS_COUNT = 20

ALLOWED_PLUGIN_VIEWS: frozenset[str] = frozenset({"holdings", "overview"})
ALLOWED_PLUGIN_OUTPUTS: frozenset[str] = frozenset({"cards", "alerts", "proposals"})
ALLOWED_SETTING_TYPES: frozenset[str] = frozenset(
    {"decimal", "integer", "boolean", "string", "select"}
)

ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "id",
        "name",
        "version",
        "description",
        "author",
        "wasm_file",
        "views",
        "outputs",
        "settings",
    }
)
FORBIDDEN_MANIFEST_KEYS: frozenset[str] = frozenset(
    {
        "network",
        "http",
        "https",
        "urls",
        "hosts",
        "secrets",
        "filesystem",
        "fs",
        "files",
        "env",
        "permissions",
        "write",
        "shell",
        "exec",
        "subprocess",
    }
)
ALLOWED_SETTING_KEYS: frozenset[str] = frozenset(
    {"key", "label", "type", "default", "min", "max", "help", "options", "max_length"}
)

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+([+-][0-9A-Za-z.-]+)?$")
SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
WASM_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.wasm$")
_PLAIN_DECIMAL_RE = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")
_MAX_DECIMAL_TOTAL_DIGITS = 24
_MAX_DECIMAL_FRAC_DIGITS = 8
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


class ManifestError(ValueError):
    """Raised when a plugin manifest, settings payload, or ZIP archive is invalid."""


@dataclass(frozen=True, slots=True)
class PluginSettingSpec:
    key: str
    label: str
    type: Literal["decimal", "integer", "boolean", "string", "select"]
    default: str | int | bool
    min_value: str | int | None = None
    max_value: str | int | None = None
    help: str | None = None
    options: tuple[str, ...] = ()
    max_length: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "default": self.default,
        }
        if self.min_value is not None:
            out["min"] = self.min_value
        if self.max_value is not None:
            out["max"] = self.max_value
        if self.help is not None:
            out["help"] = self.help
        if self.options:
            out["options"] = list(self.options)
        if self.max_length is not None:
            out["max_length"] = self.max_length
        return out


@dataclass(frozen=True, slots=True)
class PluginManifest:
    schema_version: int
    id: str
    name: str
    version: str
    description: str
    author: str
    wasm_file: str
    views: tuple[str, ...]
    outputs: tuple[str, ...]
    settings: tuple[PluginSettingSpec, ...]

    def default_settings(self) -> dict[str, str | int | bool]:
        return {spec.key: spec.default for spec in self.settings}


def _clean_text(value: Any, *, field: str, min_len: int, max_len: int, redact: bool = False) -> str:
    if not isinstance(value, str):
        raise ManifestError(f"Manifest field '{field}' must be a string.")
    if _CONTROL_CHARS_RE.search(value):
        raise ManifestError(f"Manifest field '{field}' cannot contain control characters.")
    cleaned = redact_text(value.strip()) if redact else value.strip()
    if len(cleaned) < min_len or len(cleaned) > max_len:
        raise ManifestError(
            f"Manifest field '{field}' must be {min_len}..{max_len} characters."
        )
    return cleaned


def _parse_finite_decimal(raw: Any, *, field: str) -> Decimal:
    if isinstance(raw, bool):
        raise ManifestError(f"Field '{field}' must be a decimal number, not boolean.")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ManifestError(f"Field '{field}' must be finite.")
    text = str(raw).strip()
    if not text or not _PLAIN_DECIMAL_RE.fullmatch(text):
        raise ManifestError(
            f"Field '{field}' must be a plain decimal number (scientific notation is not allowed)."
        )
    unsigned = text.lstrip("-")
    int_part, _, frac_part = unsigned.partition(".")
    if len(int_part) + len(frac_part) > _MAX_DECIMAL_TOTAL_DIGITS:
        raise ManifestError(
            f"Field '{field}' exceeds maximum precision ({_MAX_DECIMAL_TOTAL_DIGITS} digits)."
        )
    if len(frac_part) > _MAX_DECIMAL_FRAC_DIGITS:
        raise ManifestError(
            f"Field '{field}' exceeds maximum decimal places ({_MAX_DECIMAL_FRAC_DIGITS})."
        )
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ManifestError(f"Field '{field}' is not a valid decimal number.") from exc
    if not dec.is_finite():
        raise ManifestError(f"Field '{field}' must be finite.")
    return dec


def _format_decimal_str(dec: Decimal) -> str:
    # Plain fixed-point decimal without scientific notation.
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _parse_int(raw: Any, *, field: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ManifestError(f"Field '{field}' must be an integer.")
    return raw


def _parse_setting_spec(raw: Any, seen_keys: set[str]) -> PluginSettingSpec:
    if not isinstance(raw, dict):
        raise ManifestError("Each [[settings]] entry must be a table.")
    unknown = set(raw.keys()) - ALLOWED_SETTING_KEYS
    if unknown:
        raise ManifestError(
            f"Unsupported key(s) in [[settings]]: {', '.join(sorted(unknown))}."
        )

    key = _clean_text(raw.get("key"), field="settings.key", min_len=1, max_len=48)
    if not SETTING_KEY_RE.fullmatch(key):
        raise ManifestError(
            f"Setting key '{key}' must match ^[a-z][a-z0-9_]{{0,47}}$."
        )
    if key in seen_keys:
        raise ManifestError(f"Duplicate setting key '{key}'.")
    seen_keys.add(key)

    label = _clean_text(raw.get("label"), field=f"settings.{key}.label", min_len=1, max_len=60, redact=True)
    stype = raw.get("type")
    if stype not in ALLOWED_SETTING_TYPES:
        raise ManifestError(
            f"Setting '{key}' has unsupported type '{stype}'. Allowed: {', '.join(sorted(ALLOWED_SETTING_TYPES))}."
        )

    help_text: str | None = None
    if "help" in raw and raw["help"] is not None:
        help_text = _clean_text(raw["help"], field=f"settings.{key}.help", min_len=1, max_len=160, redact=True)

    if "default" not in raw:
        raise ManifestError(f"Setting '{key}' is missing a 'default' value.")

    if stype == "decimal":
        default_dec = _parse_finite_decimal(raw["default"], field=f"settings.{key}.default")
        min_dec = _parse_finite_decimal(raw["min"], field=f"settings.{key}.min") if "min" in raw else None
        max_dec = _parse_finite_decimal(raw["max"], field=f"settings.{key}.max") if "max" in raw else None
        if min_dec is not None and max_dec is not None and min_dec > max_dec:
            raise ManifestError(f"Setting '{key}' has min > max.")
        if min_dec is not None and default_dec < min_dec:
            raise ManifestError(f"Setting '{key}' default is below min.")
        if max_dec is not None and default_dec > max_dec:
            raise ManifestError(f"Setting '{key}' default is above max.")
        return PluginSettingSpec(
            key=key,
            label=label,
            type="decimal",
            default=_format_decimal_str(default_dec),
            min_value=_format_decimal_str(min_dec) if min_dec is not None else None,
            max_value=_format_decimal_str(max_dec) if max_dec is not None else None,
            help=help_text,
        )

    if stype == "integer":
        default_int = _parse_int(raw["default"], field=f"settings.{key}.default")
        min_int = _parse_int(raw["min"], field=f"settings.{key}.min") if "min" in raw else None
        max_int = _parse_int(raw["max"], field=f"settings.{key}.max") if "max" in raw else None
        if min_int is not None and max_int is not None and min_int > max_int:
            raise ManifestError(f"Setting '{key}' has min > max.")
        if min_int is not None and default_int < min_int:
            raise ManifestError(f"Setting '{key}' default is below min.")
        if max_int is not None and default_int > max_int:
            raise ManifestError(f"Setting '{key}' default is above max.")
        return PluginSettingSpec(
            key=key,
            label=label,
            type="integer",
            default=default_int,
            min_value=min_int,
            max_value=max_int,
            help=help_text,
        )

    if stype == "boolean":
        if not isinstance(raw["default"], bool):
            raise ManifestError(f"Setting '{key}' default must be a boolean.")
        return PluginSettingSpec(
            key=key,
            label=label,
            type="boolean",
            default=raw["default"],
            help=help_text,
        )

    if stype == "select":
        raw_options = raw.get("options")
        if not isinstance(raw_options, list) or not (2 <= len(raw_options) <= 20):
            raise ManifestError(f"Select setting '{key}' must define 2..20 options.")
        options: list[str] = []
        seen_opts: set[str] = set()
        for opt in raw_options:
            clean_opt = _clean_text(opt, field=f"settings.{key}.options", min_len=1, max_len=60, redact=True)
            if clean_opt in seen_opts:
                raise ManifestError(f"Select setting '{key}' has duplicate option '{clean_opt}'.")
            seen_opts.add(clean_opt)
            options.append(clean_opt)
        default_str = _clean_text(raw["default"], field=f"settings.{key}.default", min_len=1, max_len=60, redact=True)
        if default_str not in seen_opts:
            raise ManifestError(f"Select setting '{key}' default must be one of its options.")
        return PluginSettingSpec(
            key=key,
            label=label,
            type="select",
            default=default_str,
            help=help_text,
            options=tuple(options),
        )

    # stype == "string"
    max_len = _parse_int(raw.get("max_length", 80), field=f"settings.{key}.max_length")
    if max_len < 1 or max_len > 200:
        raise ManifestError(f"String setting '{key}' max_length must be 1..200.")
    default_str = _clean_text(raw["default"], field=f"settings.{key}.default", min_len=0, max_len=max_len, redact=True)
    return PluginSettingSpec(
        key=key,
        label=label,
        type="string",
        default=default_str,
        help=help_text,
        max_length=max_len,
    )


def parse_manifest_toml(raw_toml: str | bytes) -> PluginManifest:
    """Strictly parse and validate a plugin's manifest.toml."""
    if isinstance(raw_toml, bytes):
        if len(raw_toml) > MAX_MANIFEST_BYTES:
            raise ManifestError("manifest.toml exceeds 64 KiB limit.")
        try:
            text = raw_toml.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ManifestError("manifest.toml must be valid UTF-8.") from exc
    else:
        if len(raw_toml.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise ManifestError("manifest.toml exceeds 64 KiB limit.")
        text = raw_toml

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"Invalid TOML in manifest.toml: {exc}") from exc

    for key in sorted(data.keys()):
        if key in FORBIDDEN_MANIFEST_KEYS:
            raise ManifestError(
                f"Plugins run offline with no network, filesystem, or secret access; key '{key}' is not supported."
            )
    unknown = set(data.keys()) - ALLOWED_TOP_LEVEL_KEYS
    if unknown:
        raise ManifestError(f"Unsupported key(s) in manifest.toml: {', '.join(sorted(unknown))}.")

    schema_version = data.get("schema_version")
    if schema_version != 1 or isinstance(schema_version, bool):
        raise ManifestError("manifest.toml must set schema_version = 1.")

    plugin_id = _clean_text(data.get("id"), field="id", min_len=2, max_len=40)
    if not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise ManifestError(
            f"Plugin id '{plugin_id}' must match ^[a-z0-9][a-z0-9_-]{{1,39}}$."
        )

    name = _clean_text(data.get("name"), field="name", min_len=1, max_len=80, redact=True)
    version = _clean_text(data.get("version"), field="version", min_len=1, max_len=40)
    if not VERSION_RE.fullmatch(version):
        raise ManifestError(f"Plugin version '{version}' must be semver (e.g. 1.0.0).")
    description = _clean_text(data.get("description"), field="description", min_len=1, max_len=300, redact=True)
    author = (
        _clean_text(data["author"], field="author", min_len=1, max_len=80, redact=True)
        if "author" in data and data["author"] is not None
        else "Unknown"
    )

    wasm_file = str(data.get("wasm_file", "plugin.wasm")).strip()
    if not WASM_FILENAME_RE.fullmatch(wasm_file) or "/" in wasm_file or "\\" in wasm_file or ".." in wasm_file:
        raise ManifestError(
            "Manifest 'wasm_file' must be a plain .wasm filename with no path separators."
        )

    raw_views = data.get("views")
    if not isinstance(raw_views, list) or not raw_views:
        raise ManifestError("Manifest 'views' must be a non-empty list.")
    views: list[str] = []
    for v in raw_views:
        if not isinstance(v, str) or v not in ALLOWED_PLUGIN_VIEWS:
            raise ManifestError(
                f"Unsupported view '{v}'. Allowed views: {', '.join(sorted(ALLOWED_PLUGIN_VIEWS))}."
            )
        if v not in views:
            views.append(v)

    raw_outputs = data.get("outputs")
    if not isinstance(raw_outputs, list) or not raw_outputs:
        raise ManifestError("Manifest 'outputs' must be a non-empty list.")
    outputs: list[str] = []
    for o in raw_outputs:
        if not isinstance(o, str) or o not in ALLOWED_PLUGIN_OUTPUTS:
            raise ManifestError(
                f"Unsupported output '{o}'. Allowed outputs: {', '.join(sorted(ALLOWED_PLUGIN_OUTPUTS))}."
            )
        if o not in outputs:
            outputs.append(o)

    raw_settings = data.get("settings", [])
    if not isinstance(raw_settings, list):
        raise ManifestError("Manifest 'settings' must be a list of tables.")
    if len(raw_settings) > MAX_SETTINGS_COUNT:
        raise ManifestError(f"Manifest cannot declare more than {MAX_SETTINGS_COUNT} settings.")
    seen_keys: set[str] = set()
    settings = tuple(_parse_setting_spec(item, seen_keys) for item in raw_settings)

    return PluginManifest(
        schema_version=1,
        id=plugin_id,
        name=name,
        version=version,
        description=description,
        author=author,
        wasm_file=wasm_file,
        views=tuple(views),
        outputs=tuple(outputs),
        settings=settings,
    )


def validate_plugin_settings(
    manifest: PluginManifest,
    values: Mapping[str, Any] | None,
) -> dict[str, str | int | bool]:
    """Validate and normalize user-provided settings against a manifest's typed schema."""
    merged: dict[str, str | int | bool] = manifest.default_settings()
    if not values:
        return merged

    specs_by_key = {spec.key: spec for spec in manifest.settings}
    unknown = set(values.keys()) - set(specs_by_key.keys())
    if unknown:
        raise ManifestError(f"Unknown setting key(s): {', '.join(sorted(unknown))}.")

    for key, raw_val in values.items():
        spec = specs_by_key[key]
        if spec.type == "decimal":
            dec = _parse_finite_decimal(raw_val, field=key)
            if spec.min_value is not None and dec < Decimal(str(spec.min_value)):
                raise ManifestError(f"Setting '{spec.label}' must be at least {spec.min_value}.")
            if spec.max_value is not None and dec > Decimal(str(spec.max_value)):
                raise ManifestError(f"Setting '{spec.label}' must be at most {spec.max_value}.")
            merged[key] = _format_decimal_str(dec)
        elif spec.type == "integer":
            if isinstance(raw_val, bool):
                raise ManifestError(f"Setting '{spec.label}' must be an integer.")
            if isinstance(raw_val, int):
                iv = raw_val
            elif isinstance(raw_val, str) and re.fullmatch(r"-?[0-9]+", raw_val.strip()):
                iv = int(raw_val.strip())
            else:
                raise ManifestError(f"Setting '{spec.label}' must be an integer.")
            if spec.min_value is not None and iv < int(spec.min_value):
                raise ManifestError(f"Setting '{spec.label}' must be at least {spec.min_value}.")
            if spec.max_value is not None and iv > int(spec.max_value):
                raise ManifestError(f"Setting '{spec.label}' must be at most {spec.max_value}.")
            merged[key] = iv
        elif spec.type == "boolean":
            if isinstance(raw_val, bool):
                merged[key] = raw_val
            elif isinstance(raw_val, str) and raw_val.strip().lower() in ("true", "false"):
                merged[key] = raw_val.strip().lower() == "true"
            else:
                raise ManifestError(f"Setting '{spec.label}' must be true or false.")
        elif spec.type == "select":
            text = _clean_text(raw_val, field=key, min_len=1, max_len=60)
            if text not in spec.options:
                raise ManifestError(
                    f"Setting '{spec.label}' must be one of: {', '.join(spec.options)}."
                )
            merged[key] = text
        else:  # string
            max_len = spec.max_length or 80
            text = _clean_text(raw_val, field=key, min_len=0, max_len=max_len)
            merged[key] = redact_text(text)

    # Plugin-specific invariant for bundled asset_drift: target equity + debt + gold must sum to 100.
    if manifest.id == "asset_drift":
        target_sum = (
            Decimal(str(merged["target_equity_pct"]))
            + Decimal(str(merged["target_debt_pct"]))
            + Decimal(str(merged["target_gold_pct"]))
        )
        if target_sum != Decimal("100"):
            raise ManifestError(
                f"Target equity, debt, and gold percentages must add up to 100% (currently {_format_decimal_str(target_sum)}%)."
            )

    return merged


@dataclass(frozen=True, slots=True)
class ParsedPluginArchive:
    manifest: PluginManifest
    manifest_toml: str
    wasm_bytes: bytes
    wasm_sha256: str


def _read_zip_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes:
    with zf.open(info, "r") as fh:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ManifestError(
                    f"Archive member '{info.filename}' exceeds maximum decompressed size ({max_bytes:,} bytes)."
                )
            chunks.append(chunk)
        return b"".join(chunks)


def parse_plugin_zip(
    zip_bytes: bytes,
    *,
    bundled_ids: Collection[str],
) -> ParsedPluginArchive:
    """Validate and extract manifest.toml + declared .wasm directly from a ZIP in memory."""
    if len(zip_bytes) > MAX_ZIP_BYTES:
        raise ManifestError(
            f"Plugin archive exceeds maximum size ({MAX_ZIP_BYTES // (1024 * 1024)} MiB)."
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r")
    except zipfile.BadZipFile as exc:
        raise ManifestError("Uploaded file is not a valid ZIP archive.") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise ManifestError("Plugin archive is empty.")
        if len(infos) > 10:
            raise ManifestError("Plugin archive contains too many entries (max 10).")

        seen_names: set[str] = set()
        files: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            name = info.filename
            if "\x00" in name or "\\" in name or name.startswith("/") or ".." in name.split("/"):
                raise ManifestError(f"Archive contains unsafe path '{name}'.")
            if info.flag_bits & 0x1:
                raise ManifestError("Encrypted ZIP archives are not supported.")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ManifestError(
                    f"Archive member '{name}' uses unsupported compression method {info.compress_type}."
                )
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ManifestError(f"Archive member '{name}' is a symlink, which is not allowed.")
            if info.is_dir():
                continue
            if mode not in (0, stat.S_IFREG):
                raise ManifestError(
                    f"Archive member '{name}' is not a regular file (unsupported file type)."
                )
            if "/" in name:
                raise ManifestError(
                    f"Archive member '{name}' must be at the root of the ZIP (no subdirectories)."
                )
            if name in seen_names:
                raise ManifestError(f"Archive contains duplicate entry '{name}'.")
            seen_names.add(name)
            files[name] = info

        if "manifest.toml" not in files:
            raise ManifestError("Plugin archive must contain 'manifest.toml' at its root.")

        manifest_raw = _read_zip_member_bounded(zf, files["manifest.toml"], MAX_MANIFEST_BYTES)
        manifest = parse_manifest_toml(manifest_raw)

        if manifest.id in bundled_ids:
            raise ManifestError(
                f"Plugin id '{manifest.id}' is reserved by a bundled plugin and cannot be shadowed."
            )

        expected_files = {"manifest.toml", manifest.wasm_file}
        extra = set(files.keys()) - expected_files
        if extra:
            raise ManifestError(
                f"Archive contains unexpected file(s): {', '.join(sorted(extra))}. "
                f"Only 'manifest.toml' and '{manifest.wasm_file}' are allowed."
            )
        if manifest.wasm_file not in files:
            raise ManifestError(
                f"Plugin archive is missing declared WASM file '{manifest.wasm_file}'."
            )

        wasm_bytes = _read_zip_member_bounded(zf, files[manifest.wasm_file], MAX_WASM_BYTES)
        if not wasm_bytes.startswith(WASM_MAGIC):
            raise ManifestError(
                f"File '{manifest.wasm_file}' is not a valid WebAssembly binary (missing '\\x00asm' header)."
            )

        return ParsedPluginArchive(
            manifest=manifest,
            manifest_toml=manifest_raw.decode("utf-8"),
            wasm_bytes=wasm_bytes,
            wasm_sha256=hashlib.sha256(wasm_bytes).hexdigest(),
        )


_VIEW_DESCRIPTIONS: dict[str, str] = {
    "holdings": "Reads your holdings summary and asset classes (no raw PANs, PRANs, or account numbers).",
    "overview": "Reads your portfolio summary totals and allocation breakdown (no raw PANs, PRANs, or account numbers).",
}


def build_permissions_summary(
    manifest: PluginManifest,
    *,
    source: Literal["bundled", "unverified"],
) -> list[str]:
    """Build deterministic plain-language permission statements from the manifest."""
    lines: list[str] = []
    for view in manifest.views:
        desc = _VIEW_DESCRIPTIONS.get(view)
        if desc:
            lines.append(desc)
    lines.append("Runs offline inside a sandbox — no network, no files, no secrets.")
    if "cards" in manifest.outputs:
        lines.append("Can add a card to Overview.")
    if "alerts" in manifest.outputs:
        if source == "bundled":
            lines.append(
                "Can send alerts to Inbox (and to your configured alert webhook if enabled)."
            )
        else:
            lines.append(
                "Can send alerts to Inbox only (unverified plugins never trigger external webhooks)."
            )
    if "proposals" in manifest.outputs:
        lines.append(
            "Can suggest corporate-action proposals in Inbox for your review (never auto-applied)."
        )
    return lines
