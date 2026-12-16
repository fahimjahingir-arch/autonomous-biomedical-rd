-- 0006: iterative, experiment-driven research loop (hypothesis -> preregistered experiment -> execution ->
-- independent analysis -> decision -> architecture revision -> follow-up), value-of-information action selection,
-- versioned engineering artifacts and need-first gates. Additive only.
ALTER TABLE assumptions ADD COLUMN importance INTEGER;      -- 1..5 (5 = the concept fails if this is false)
ALTER TABLE assumptions ADD COLUMN uncertainty TEXT;        -- low | medium | high
ALTER TABLE assumptions ADD COLUMN criterion TEXT;          -- opportunity criterion it bears on
ALTER TABLE assumptions ADD COLUMN architecture TEXT;       -- architecture it belongs to (NULL = need-level)
ALTER TABLE assumptions ADD COLUMN discriminates INTEGER;   -- 1 = its answer separates competing architectures
ALTER TABLE assumptions ADD COLUMN decision_if_false TEXT;
ALTER TABLE assumptions ADD COLUMN source TEXT;             -- dossier_v2, experiment:12 ...

ALTER TABLE experiments ADD COLUMN preregistration TEXT;    -- JSON fixed BEFORE execution (hypothesis, comparator, criteria ...)
ALTER TABLE experiments ADD COLUMN fidelity TEXT;           -- analytical | computational | sensitivity | bench | clinical
ALTER TABLE experiments ADD COLUMN outcome TEXT;            -- supported | contradicted | inconclusive
ALTER TABLE experiments ADD COLUMN analysis TEXT;           -- JSON: deterministic criteria check + independent model analysis
ALTER TABLE experiments ADD COLUMN assumption_id INTEGER REFERENCES assumptions(id);
ALTER TABLE experiments ADD COLUMN parent_id INTEGER REFERENCES experiments(id);
ALTER TABLE experiments ADD COLUMN architecture TEXT;

ALTER TABLE design_decisions ADD COLUMN kind TEXT;          -- architecture_switch | requirement_update | follow_up | escalation | termination
ALTER TABLE design_decisions ADD COLUMN experiment_id INTEGER REFERENCES experiments(id);

-- Every candidate action the loop considered, with its transparent value-of-information components.
CREATE TABLE research_actions (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),
    action TEXT NOT NULL,                 -- design_experiment | run_experiment | analyze_experiment | review | revise | escalate
    target TEXT,                          -- assumption:<id> / experiment:<id>
    voi REAL,
    components TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'considered' CHECK (status IN ('considered','chosen','escalated')),
    task_id TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX idx_actions_project ON research_actions(project_id, created_at);

-- Versioned engineering artifacts with traceable provenance.
CREATE TABLE artifacts (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    kind TEXT NOT NULL,                   -- requirements | model | bench_protocol | bom | fmea | architecture | cad | electronics
    version INTEGER NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    summary TEXT,
    experiment_id INTEGER REFERENCES experiments(id),
    origin TEXT,                          -- dossier_v2 / experiment:5 / decision:3
    created_at REAL NOT NULL,
    UNIQUE (project_id, kind, version)
);

-- Need-first gates: problem established before solution investment.
CREATE TABLE need_gates (
    id INTEGER PRIMARY KEY,
    need_id INTEGER REFERENCES needs(id),
    project_id INTEGER REFERENCES projects(id),
    gate TEXT NOT NULL,                   -- screen_gate (before concept) | need_established (after dossier)
    passed INTEGER NOT NULL,
    reasons TEXT NOT NULL,
    created_at REAL NOT NULL
);
