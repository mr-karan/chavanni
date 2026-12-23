-- Chavanni schema v7: connected apps REST access, CAS auto-apply, run summaries, and review file storage (issue #215).

ALTER TABLE mcp_tokens
    ADD COLUMN auto_apply_cas INTEGER NOT NULL DEFAULT 0 CHECK (auto_apply_cas IN (0, 1));

ALTER TABLE review_submissions
    ADD COLUMN import_file_id INTEGER;

CREATE TABLE connected_app_runs (
    token_id INTEGER PRIMARY KEY REFERENCES mcp_tokens(id),
    app_name TEXT NOT NULL DEFAULT '',
    app_version TEXT NOT NULL DEFAULT '',
    last_run_at TEXT NOT NULL,
    last_success_at TEXT,
    coverage TEXT NOT NULL DEFAULT '',
    stats_json TEXT NOT NULL DEFAULT '{}',
    errors_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE review_item_files (
    review_item_id INTEGER PRIMARY KEY REFERENCES review_items(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    raw_size_bytes INTEGER NOT NULL,
    content_blob BLOB NOT NULL,
    content_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
