-- 0001: initial schema. All timestamps are UTC unix epoch seconds (REAL).

CREATE TABLE system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE projects (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    area TEXT,
    status TEXT NOT NULL DEFAULT 'candidate'
        CHECK (status IN ('candidate','active','paused','terminated','selected')),
    dossier TEXT NOT NULL DEFAULT '{}',          -- JSON: opportunity fields (problem, population, ...)
    score REAL,
    score_breakdown TEXT,                         -- JSON
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE project_scores (                     -- ranking history
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    score REAL NOT NULL,
    breakdown TEXT NOT NULL,
    scored_by TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    role TEXT,
    title TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK (status IN
        ('pending','running','succeeded','failed','paused','awaiting_approval','cancelled','blocked')),
    priority INTEGER NOT NULL DEFAULT 50,
    provider_pref TEXT,
    allow_fallback INTEGER NOT NULL DEFAULT 1,
    idempotency_key TEXT UNIQUE,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    interruptions INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    timeout_s INTEGER,
    lease_owner TEXT,
    lease_expires REAL,
    depth INTEGER NOT NULL DEFAULT 0,
    parent_id TEXT REFERENCES tasks(id),
    project_id INTEGER REFERENCES projects(id),
    approval_id INTEGER REFERENCES approvals(id),
    recurring_id INTEGER REFERENCES recurring_tasks(id),
    result TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);
CREATE INDEX idx_tasks_claim ON tasks(status, not_before, priority);
CREATE INDEX idx_tasks_parent ON tasks(parent_id);

CREATE TABLE task_deps (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    depends_on TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (task_id, depends_on)
);

CREATE TABLE recurring_tasks (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    interval_s INTEGER NOT NULL CHECK (interval_s >= 60),
    template TEXT NOT NULL,                       -- JSON TaskSpec fields
    next_run REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);

CREATE TABLE checkpoints (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    step TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, step)
);

CREATE TABLE citations (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,                         -- pubmed | europepmc | crossref | clinicaltrials | openfda | web
    external_id TEXT NOT NULL,
    doi TEXT,
    pmid TEXT,
    title TEXT NOT NULL,
    authors TEXT,
    journal TEXT,
    year INTEGER,
    url TEXT,
    abstract TEXT,
    verified INTEGER NOT NULL DEFAULT 0,          -- 1 = metadata confirmed against the source of record
    verified_at REAL,
    verification_note TEXT,
    raw TEXT,
    retrieved_at REAL NOT NULL,
    UNIQUE (source, external_id)
);
CREATE INDEX idx_citations_doi ON citations(doi);

CREATE TABLE search_log (                         -- reproducible search strategies
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    query TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    result_count INTEGER,
    returned_ids TEXT,
    task_id TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE findings (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),
    task_id TEXT,
    statement TEXT NOT NULL,
    evidence_level TEXT NOT NULL CHECK (evidence_level IN
        ('verified_source','reported_unverified','model_hypothesis','clinician_feedback','computational_result')),
    quantitative TEXT,                            -- JSON {value, unit, ci, n, ...} when present
    citation_ids TEXT NOT NULL DEFAULT '[]',
    provider TEXT,
    contradicts TEXT,                             -- JSON list of finding ids
    created_at REAL NOT NULL
);

CREATE TABLE assumptions (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),
    statement TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','validated','refuted','abandoned')),
    validation_plan TEXT,
    evidence TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE design_decisions (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),
    decision TEXT NOT NULL,
    rationale TEXT NOT NULL,
    alternatives TEXT,
    decided_by TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE experiments (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),
    name TEXT NOT NULL,
    hypothesis TEXT,
    method TEXT,
    code_path TEXT,
    params TEXT,
    seed INTEGER,
    results TEXT,
    limitations TEXT,
    status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned','running','completed','failed','abandoned')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE prototype_versions (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),
    version TEXT NOT NULL,
    description TEXT,
    rationale TEXT,
    source_path TEXT,
    build_instructions TEXT,
    test_procedure TEXT,
    test_results TEXT,
    known_limitations TEXT,
    failure_modes TEXT,
    est_cost_usd REAL,
    created_at REAL NOT NULL,
    UNIQUE (project_id, version)
);

CREATE TABLE provider_status (
    provider TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('available','rate_limited','auth_failed','unavailable','disabled')),
    until REAL NOT NULL DEFAULT 0,
    reason TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE provider_executions (
    id INTEGER PRIMARY KEY,
    task_id TEXT,
    provider TEXT NOT NULL,
    model TEXT,
    purpose TEXT,
    started_at REAL NOT NULL,
    finished_at REAL,
    duration_s REAL,
    exit_code INTEGER,
    outcome TEXT,                                 -- ok | timeout | usage_limit | auth | malformed | unavailable | error
    prompt_sha256 TEXT,
    output_excerpt TEXT,
    meta TEXT
);
CREATE INDEX idx_exec_time ON provider_executions(started_at);

CREATE TABLE failures (
    id INTEGER PRIMARY KEY,
    task_id TEXT,
    component TEXT NOT NULL,
    error_type TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE approvals (
    id INTEGER PRIMARY KEY,
    action_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','expired','executing','executed','failed')),
    requested_by TEXT NOT NULL,
    decided_by TEXT,
    decision_note TEXT,
    decided_at REAL,
    expires_at REAL NOT NULL,
    executed_at REAL,
    idempotency_key TEXT UNIQUE,
    created_at REAL NOT NULL
);

CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    details TEXT
);

CREATE TABLE contacts (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email_normalized TEXT UNIQUE,
    affiliation TEXT,
    role TEXT,
    source_url TEXT NOT NULL,                     -- where the public professional info came from
    relevance TEXT,
    project_id INTEGER REFERENCES projects(id),
    do_not_contact INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE communications (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL CHECK (channel IN ('gmail','telegram')),
    direction TEXT NOT NULL CHECK (direction IN ('outbound','inbound')),
    contact_id INTEGER REFERENCES contacts(id),
    subject TEXT,
    body TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('draft','pending_approval','approved','sending','sent','failed','received','rejected')),
    external_id TEXT,
    thread_id TEXT,
    approval_id INTEGER REFERENCES approvals(id),
    idempotency_key TEXT UNIQUE,
    category TEXT,
    extracted_feedback TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE notifications (
    id INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL,
    text TEXT NOT NULL,
    dedupe_key TEXT UNIQUE,
    delivered INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE milestones (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),
    name TEXT NOT NULL,
    due TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done','dropped')),
    completed_at REAL
);

CREATE TABLE resource_usage (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    provider TEXT,
    task_id TEXT,
    kind TEXT NOT NULL,                           -- invocation | seconds | http_request
    amount REAL NOT NULL
);
CREATE INDEX idx_usage_ts ON resource_usage(ts, kind);
