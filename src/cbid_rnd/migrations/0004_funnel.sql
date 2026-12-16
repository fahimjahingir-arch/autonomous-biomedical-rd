-- 0004: staged research funnel (needs -> screened -> concepts -> finalists -> advance) and effort ledger.
CREATE TABLE needs (
    id INTEGER PRIMARY KEY,
    run TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    setting TEXT,
    source_type TEXT NOT NULL,          -- literature_need | workflow | clinician_perspective | guideline_gap | device_limitation | patient_safety | fda_recall
    statement TEXT NOT NULL,            -- verbatim sentence / record text from the source
    context TEXT,                       -- article title or device name
    source_ref TEXT,
    source_url TEXT,
    citation_id INTEGER REFERENCES citations(id),
    signals TEXT NOT NULL DEFAULT '{}', -- deterministic features (cues, counts, merged sources)
    det_score REAL,
    stage TEXT NOT NULL DEFAULT 'pool', -- pool | longlist | screened | selected | concept | dropped
    screen TEXT,                        -- model screening ratings (model_hypothesis)
    screen_score REAL,
    project_id INTEGER REFERENCES projects(id),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (run, fingerprint)
);
CREATE INDEX idx_needs_run_stage ON needs(run, stage);
ALTER TABLE projects ADD COLUMN funnel_stage TEXT;   -- pipeline_demo | concept | finalist | advance_recommended | parked
ALTER TABLE projects ADD COLUMN need_id INTEGER REFERENCES needs(id);
CREATE TABLE work_log (
    id INTEGER PRIMARY KEY,
    category TEXT NOT NULL CHECK (category IN ('research','infrastructure')),
    activity TEXT NOT NULL,
    started_at REAL,
    ended_at REAL,
    wall_s REAL NOT NULL,
    model_invocations INTEGER NOT NULL DEFAULT 0,
    deliverables INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at REAL NOT NULL
);
