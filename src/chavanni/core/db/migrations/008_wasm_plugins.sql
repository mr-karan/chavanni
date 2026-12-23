-- Chavanni schema v8: sandboxed WASM plugins, runtime state, and cached Overview cards (issue #213).

CREATE TABLE user_plugins (
    id TEXT PRIMARY KEY,
    manifest_toml TEXT NOT NULL,
    wasm_blob BLOB NOT NULL,
    wasm_sha256 TEXT NOT NULL,
    installed_at TEXT NOT NULL
) STRICT;

CREATE TABLE plugin_state (
    plugin_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    settings_json TEXT NOT NULL DEFAULT '{}',
    settings_revision INTEGER NOT NULL DEFAULT 1 CHECK (settings_revision >= 1),
    consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    paused_at TEXT,
    pause_reason TEXT,
    last_run_at TEXT,
    last_run_status TEXT CHECK (last_run_status IN ('ok', 'error', 'skipped') OR last_run_status IS NULL),
    last_run_duration_ms INTEGER,
    last_run_fuel INTEGER,
    last_error TEXT,
    last_logs_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE plugin_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plugin_id TEXT NOT NULL,
    card_key TEXT NOT NULL,
    run_date TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    card_json TEXT NOT NULL,
    UNIQUE(plugin_id, card_key)
) STRICT;

CREATE INDEX idx_plugin_cards_plugin ON plugin_cards(plugin_id, id ASC);
