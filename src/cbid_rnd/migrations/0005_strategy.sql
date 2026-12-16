-- 0005: strategic research decisions, versioned score assessments, validated deliverables (audit 2026-12-12).
-- Persistent research decisions: every advance / revise / suspend / terminate / reopen / new_discovery with its
-- evidence and reasoning. Consequential decisions (advance, terminate, reopen) wait for a director approval.
CREATE TABLE research_decisions (
    id INTEGER PRIMARY KEY,
    project_id INTEGER REFERENCES projects(id),          -- NULL for portfolio-level decisions (new_discovery)
    decision TEXT NOT NULL CHECK (decision IN ('advance','revise','suspend','terminate','reopen','new_discovery')),
    status TEXT NOT NULL CHECK (status IN ('proposed','applied','rejected','superseded')),
    rationale TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '{}',                  -- JSON: compare key, review task + verdict, dossier version, citation ids, scores
    conditions TEXT,                                      -- reopen / advance conditions (what new evidence would change it)
    source TEXT NOT NULL,                                 -- e.g. campaign:compare:<campaign-id>, director, reopen_request
    consequential INTEGER NOT NULL DEFAULT 0,
    approval_id INTEGER REFERENCES approvals(id),
    decided_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    applied_at REAL,
    superseded_by INTEGER REFERENCES research_decisions(id)
);
CREATE INDEX idx_decisions_project ON research_decisions(project_id, status);

-- Versioned scoring methodologies; projects.score / project_scores (legacy 8-criterion score) are preserved as-is.
CREATE TABLE score_assessments (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    kind TEXT NOT NULL CHECK (kind IN ('opportunity','readiness')),
    method TEXT NOT NULL,                                 -- e.g. opportunity-v2, readiness-v1
    score REAL NOT NULL,
    detail TEXT NOT NULL,                                 -- JSON: per-criterion scores, basis, evidence, uncertainty
    trigger TEXT NOT NULL,                                -- dossier_v2, experiment, scoring, evidence, backfill ...
    task_id TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX idx_assess_project ON score_assessments(project_id, kind, created_at);

-- A task can succeed (ran to completion) without producing a validated research deliverable.
ALTER TABLE tasks ADD COLUMN deliverable_status TEXT;    -- validated | invalid | blocked | unvalidated | NULL (not applicable)
ALTER TABLE tasks ADD COLUMN deliverable_note TEXT;
-- Computational experiments: 1 = fresh, valid results from an isolated run; 0 = ran but invalid; NULL = legacy/unknown.
ALTER TABLE experiments ADD COLUMN validated INTEGER;
ALTER TABLE experiments ADD COLUMN validation TEXT;
