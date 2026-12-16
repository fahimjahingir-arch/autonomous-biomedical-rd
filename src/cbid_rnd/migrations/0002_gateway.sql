-- 0002: ModelGateway support: persistent cache, context manifests, efficiency events.

CREATE TABLE cache_entries (
    key TEXT PRIMARY KEY,                -- sha256 over namespace + parameters + input versions
    namespace TEXT NOT NULL,             -- model_result | source | citation | code_analysis | research_task | computation
    value TEXT NOT NULL,
    input_version TEXT,                  -- hash of the inputs; mismatch => invalid
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_cache_ns ON cache_entries(namespace, expires_at);

CREATE TABLE context_manifests (
    id INTEGER PRIMARY KEY,
    task_id TEXT,
    purpose TEXT,
    request_key TEXT NOT NULL,
    items TEXT NOT NULL,                 -- JSON [{id, source, chars, est_tokens, essential, included, reason}]
    est_input_tokens INTEGER NOT NULL,   -- ESTIMATE (chars / chars_per_token), excludes provider-side context
    dropped_items INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL,               -- invoked | cache_hit | dedup_hit | rejected_context | budget_blocked | permission_denied
    provider_execution_id INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX idx_manifest_task ON context_manifests(task_id);

CREATE TABLE gateway_events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    task_id TEXT,
    event TEXT NOT NULL,                 -- invoked | cache_hit | dedup_hit | deterministic_bypass | budget_blocked |
                                         -- context_restructured | context_rejected | permission_denied | review_enqueued |
                                         -- review_skipped_budget | retry_cap_reached | repeat_query_served_from_cache
    detail TEXT
);
CREATE INDEX idx_gw_events ON gateway_events(event, ts);
