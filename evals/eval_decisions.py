"""Research decision consistency.

Question: when comparative evaluations are turned into research decisions (strategy layer; deterministic),
is the mapping consistent, idempotent and reproducible, and do consequential decisions (advance, terminate)
take effect only after a human approval?
Comparisons are generated with a fixed seed over synthetic projects.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path

from cbid_rnd.db import now
from cbid_rnd.workflows import strategy as S

from .harness import EvalResult, make_context

SEED = 7
ROUNDS = 10
PROJECTS = 6


def _comparison(rng: random.Random, pids: list[int], key: str) -> dict:
    ranking, eliminated = [], []
    for rank, pid in enumerate(rng.sample(pids, len(pids)), start=1):
        roll = rng.random()
        if roll < 0.3:
            eliminated.append({"project_id": pid, "reason": "prior art already solves it"})
        else:
            ranking.append(
                {
                    "project_id": pid,
                    "rank": rank,
                    "rationale": "synthetic",
                    "competitive_now": roll > 0.8,
                    "key_uncertainty": "u",
                    "next_experiment": "e",
                }
            )
    return {"by": "codex", "key": key, "portfolio_verdict": "v", "ranking": ranking, "eliminated": eliminated}


def _expected(cmp_: dict) -> dict[int, str]:
    out = {e["project_id"]: "terminate" for e in cmp_["eliminated"]}
    out.update({r["project_id"]: "advance" if r["competitive_now"] else "revise" for r in cmp_["ranking"]})
    return out


def _seed_projects(ctx) -> list[int]:
    pids = []
    for i in range(PROJECTS):
        pids.append(
            ctx.db.insert(
                "INSERT INTO projects(slug,title,status,dossier,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (f"p{i}", f"Synthetic project {i}", "candidate", "{}", now(), now()),
            )
        )
    return pids


def _run(workdir: Path, comparisons: list[dict]) -> tuple[list[tuple[int, str, str]], object]:
    ctx, _ = make_context(workdir)
    _seed_projects(ctx)
    for c in comparisons:
        S.decisions_from_compare(ctx, c, c["key"])
    rows = [(r["project_id"], r["decision"], r["source"]) for r in ctx.db.all("SELECT * FROM research_decisions")]
    return rows, ctx


def evaluate(workdir: Path) -> EvalResult:
    r = EvalResult("decisions", "Are research decisions consistent, idempotent, reproducible and approval-gated?")
    rng = random.Random(SEED)
    ctx, _ = make_context(workdir / "probe")
    pids = _seed_projects(ctx)
    ctx.db.close()
    comparisons = [_comparison(rng, pids, f"campaign:compare:round{i}") for i in range(ROUNDS)]

    mapping_errors = premature_effects = 0
    rows, ctx = _run(workdir / "a", comparisons[:1])
    exp = _expected(comparisons[0])
    for pid, decision in exp.items():
        got = [d for p, d, _ in rows if p == pid]
        if got != [decision]:
            mapping_errors += 1
    for pid, decision in exp.items():
        status = ctx.db.scalar("SELECT status FROM projects WHERE id=?", (pid,))
        allowed = {"terminate": "paused", "advance": "candidate", "revise": "candidate"}[decision]
        if status != allowed:  # proposals must not take effect yet
            premature_effects += 1
    n_consequential = sum(d in S.CONSEQUENTIAL for d in exp.values())
    r.add("mapping:one_correct_decision_per_project", 0, mapping_errors)
    r.add("approval:no_effect_before_approval", 0, premature_effects)
    r.add(
        "approval:one_request_per_consequential_decision",
        n_consequential,
        ctx.db.scalar("SELECT count(*) FROM approvals WHERE action_type='research_decision'"),
    )

    # idempotency: re-applying the same comparison changes nothing
    before = (ctx.db.scalar("SELECT count(*) FROM research_decisions"), ctx.db.scalar("SELECT count(*) FROM approvals"))
    S.decisions_from_compare(ctx, comparisons[0], comparisons[0]["key"])
    after = (ctx.db.scalar("SELECT count(*) FROM research_decisions"), ctx.db.scalar("SELECT count(*) FROM approvals"))
    r.add("idempotency:reapply_same_comparison", before, after)

    # approval applies, rejection reverts
    approved = rejected = 0
    for d in ctx.db.all("SELECT * FROM research_decisions WHERE status='proposed'"):
        if d["decision"] == "terminate" and not approved:
            ctx.approvals.approve(d["approval_id"], "operator", "eval")
            approved = d["project_id"]
        elif d["decision"] == "terminate" and not rejected:
            ctx.approvals.reject(d["approval_id"], "operator", "eval")
            rejected = d["project_id"]
    S.sync_decisions(ctx)
    if approved:
        r.add(
            "approval:approved_termination_applied",
            "terminated",
            ctx.db.scalar("SELECT status FROM projects WHERE id=?", (approved,)),
        )
    if rejected:
        r.add(
            "approval:rejected_termination_reverted",
            "candidate",
            ctx.db.scalar("SELECT status FROM projects WHERE id=?", (rejected,)),
        )
    ctx.db.close()

    # reproducibility: the same sequence of comparisons in a fresh database gives the same decisions
    rows1, c1 = _run(workdir / "r1", comparisons)
    c1.db.close()
    rows2, c2 = _run(workdir / "r2", comparisons)
    c2.db.close()
    r.add("reproducible:same_inputs_same_decisions", Counter(rows1), Counter(rows2))
    # every applied/proposed decision cites its source comparison
    r.add("provenance:every_decision_has_source", True, all(s.startswith("campaign:compare:") for _, _, s in rows1))
    r.metrics = {
        "rounds": ROUNDS,
        "projects": PROJECTS,
        "decisions_recorded": len(rows1),
        "decision_mix": json.dumps(dict(Counter(d for _, d, _ in rows1))),
        "seed": SEED,
    }
    return r
