-- Chavanni schema v6: Inbox alerts, alert rules, webhook config, and delivery outbox (issue #214).

CREATE TABLE alert_rules (
    rule_id TEXT PRIMARY KEY CHECK (rule_id IN (
        'ltcg_112a_headroom',
        'statement_stale',
        'price_feed_stale',
        'holding_concentration',
        'corporate_action_review'
    )),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'action')),
    config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    rule_id TEXT,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'action')),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    link TEXT,
    state TEXT NOT NULL DEFAULT 'active'
        CHECK (state IN ('active', 'snoozed', 'dismissed', 'resolved')),
    figure_unknown INTEGER NOT NULL DEFAULT 0 CHECK (figure_unknown IN (0, 1)),
    snoozed_until TEXT,
    dismissed_at TEXT,
    resolved_at TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX uq_alerts_source_dedup
    ON alerts(source, dedup_key);

CREATE INDEX idx_alerts_state_updated
    ON alerts(state, updated_at DESC, id DESC);

CREATE INDEX idx_alerts_snoozed_until
    ON alerts(snoozed_until)
    WHERE state = 'snoozed';

CREATE TABLE alert_webhook_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    paused_at TEXT,
    pause_reason TEXT,
    preset TEXT NOT NULL DEFAULT 'custom'
        CHECK (preset IN ('telegram', 'ntfy', 'discord', 'slack', 'custom')),
    min_severity TEXT NOT NULL DEFAULT 'warning'
        CHECK (min_severity IN ('info', 'warning', 'action')),
    config_json TEXT NOT NULL DEFAULT '{}',
    body_template TEXT,
    content_type TEXT NOT NULL DEFAULT 'application/json'
        CHECK (content_type IN ('application/json', 'text/plain')),
    allow_local_address INTEGER NOT NULL DEFAULT 0 CHECK (allow_local_address IN (0, 1)),
    config_revision INTEGER NOT NULL DEFAULT 1,
    last_test_at TEXT,
    last_test_status TEXT CHECK (last_test_status IS NULL OR last_test_status IN ('ok', 'failed')),
    last_test_error TEXT,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE alert_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    channel TEXT NOT NULL DEFAULT 'core:webhook',
    status TEXT NOT NULL CHECK (status IN (
        'pending',
        'claimed',
        'delivered',
        'failed',
        'blocked_privacy',
        'skipped_severity',
        'skipped_paused',
        'cancelled'
    )),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 4,
    next_attempt_at TEXT,
    last_attempt_at TEXT,
    delivered_at TEXT,
    http_status INTEGER,
    last_error TEXT,
    claim_token TEXT,
    claimed_at TEXT,
    config_revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX uq_alert_deliveries_active
    ON alert_deliveries(alert_id, channel)
    WHERE status IN ('pending', 'claimed');

CREATE INDEX idx_alert_deliveries_due
    ON alert_deliveries(status, next_attempt_at)
    WHERE status = 'pending';

CREATE INDEX idx_alert_deliveries_alert_channel
    ON alert_deliveries(alert_id, channel, id DESC);

INSERT INTO alert_rules (rule_id, enabled, severity, config_json, updated_at) VALUES
    ('ltcg_112a_headroom', 1, 'action', '{"min_headroom_inr":"50000","window_start_mmdd":"03-01","window_end_mmdd":"03-31"}', strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ('statement_stale', 1, 'warning', '{"max_age_days":null}', strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ('price_feed_stale', 1, 'warning', '{"max_age_days":null,"feeds":["sync-nav","sync-bhavcopy","sync-benchmark"]}', strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ('holding_concentration', 0, 'info', '{"max_pct":"25","scope":"family"}', strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ('corporate_action_review', 1, 'action', '{}', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));

INSERT INTO alert_webhook_config (
    id, enabled, paused_at, pause_reason, preset, min_severity,
    config_json, body_template, content_type, allow_local_address,
    config_revision, updated_at
) VALUES (
    1, 0, NULL, NULL, 'custom', 'warning',
    '{}', NULL, 'application/json', 0,
    1, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
);
