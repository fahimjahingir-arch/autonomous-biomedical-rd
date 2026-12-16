"""Opportunity discovery, scoring and portfolio ranking."""

from __future__ import annotations

import re
from typing import Any

from ..config import Settings
from ..db import Database, dumps, loads, now
from ..gateway import ContextItem
from ..scheduler import Context, PermanentTaskError
from ..task_queue import Task
from .assessment import (
    OPPORTUNITY_INSTRUCTIONS,
    OPPORTUNITY_SCHEMA,
    opportunity_v2,
    record_assessment,
    update_readiness,
    verified_citations,
)
from .common import call_model, quote_supported, slugify
from .roles import untrusted

CRITERIA = (
    "clinical_significance",
    "differentiation_novelty",
    "technical_feasibility",
    "experimental_validation",
    "competition_alignment",
    "commercial_potential",
    "workflow_compatibility",
    "resource_accessibility",
)
PENALTY_FLAGS = (
    "weak_evidence",
    "saturated_competition",
    "inaccessible_validation",
    "unrealistic_manufacturing",
    "excessive_regulatory",
)
DOSSIER_FIELDS = (
    "problem_statement",
    "population",
    "standard_of_care",
    "limitations_of_existing",
    "proposed_innovation",
    "competitive_landscape",
    "technical_feasibility",
    "validation_strategy",
    "development_requirements",
    "regulatory_considerations",
    "clinical_impact",
    "unresolved_assumptions",
)


def _relabel_unchecked(value: Any) -> Any:
    if isinstance(value, list):
        return [_relabel_unchecked(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"\[\s*verified_source", "[cited-unchecked", value)
    return value


# --- scoring math (pure, unit-tested) --------------------------------------------------------
def compute_score(criteria: dict[str, float], flags: dict[str, bool], settings: Settings) -> dict[str, Any]:
    """criteria: 1..5 per criterion. Returns 0..100 score with breakdown."""
    weights = settings.get("scoring.weights")
    penalties = settings.get("scoring.penalties")
    missing = [c for c in weights if c not in criteria]
    if missing:
        raise ValueError(f"missing criteria scores: {missing}")
    parts = {}
    for c, w in weights.items():
        s = float(criteria[c])
        if not 1 <= s <= 5:
            raise ValueError(f"{c} score {s} outside 1..5")
        parts[c] = round(w * (s - 1) / 4 * 100, 2)
    base = sum(parts.values())
    applied = {f: penalties.get(f, 0) for f, on in flags.items() if on}
    total = max(0.0, base - sum(applied.values()))
    return {"score": round(total, 2), "base": round(base, 2), "weighted": parts, "penalties": applied}


def rank_portfolio(db: Database) -> list[dict]:
    rows = db.all(
        "SELECT id, slug, title, area, status, score FROM projects WHERE status NOT IN ('terminated') "
        "ORDER BY score IS NULL, score DESC, id"
    )
    out = []
    for i, r in enumerate(rows, 1):
        prev = db.all("SELECT score FROM project_scores WHERE project_id=? ORDER BY id DESC LIMIT 2", (r["id"],))
        delta = round(prev[0]["score"] - prev[1]["score"], 2) if len(prev) == 2 else None
        out.append({"rank": i, **dict(r), "delta": delta})
    return out


def verified_citation_count(db: Database, project_id: int) -> int:
    ids: set[int] = set()
    for r in db.all(
        "SELECT citation_ids FROM findings WHERE project_id=? AND evidence_level='verified_source'", (project_id,)
    ):
        ids.update(loads(r["citation_ids"], []))
    return len(ids)


# --- discovery -----------------------------------------------------------------------------
DISCOVERY_SCHEMA = {
    "type": "object",
    "required": ["opportunities"],
    "properties": {
        "opportunities": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "area", *DOSSIER_FIELDS, "evidence"],
                "properties": {
                    "title": {"type": "string"},
                    "area": {"type": "string"},
                    **{f: {"type": ["string", "array"]} for f in DOSSIER_FIELDS},
                    "evidence": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["citation_id", "quote", "supports"],
                            "properties": {
                                "citation_id": {"type": "integer"},
                                "quote": {"type": "string"},
                                "supports": {"type": "string"},
                            },
                        },
                    },
                },
            },
        }
    },
}


def discover_opportunities(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {area, citation_ids? | from_task, n?: int}. Proposes candidate opportunities grounded in abstracts."""
    p = task.payload
    area = p.get("area") or "general"
    ids = p.get("citation_ids")
    if not ids and p.get("from_task"):
        ids = (ctx.queue.get(p["from_task"]).result or {}).get("citation_ids", [])
    if not ids:
        raise PermanentTaskError("discovery needs citation_ids or from_task (a literature_search task)")
    rows = ctx.db.all(
        f"SELECT id, title, abstract, year FROM citations WHERE id IN ({','.join('?' * len(ids))}) "
        "AND abstract IS NOT NULL",
        tuple(ids[:25]),
    )
    by_id = {r["id"]: r for r in rows}
    n = int(p.get("n", 2))
    items = [
        ContextItem(
            f"citation:{r['id']}",
            untrusted(f"citation:{r['id']}", f"{r['title']} ({r['year']})\n{r['abstract']}", 3000),
            source="evidence",
            priority=100 - i,
        )
        for i, r in enumerate(rows)
    ]
    prompt = (
        f"Clinical area: {area}.\nUsing ONLY the sources below as evidence, propose up to {n} distinct, clinically "
        "specific medical-technology opportunities suitable for an undergraduate biomedical engineering team "
        "(JHU CBID Healthcare Design Competition). Fill every field; write 'unknown' where the sources do not "
        "say. `evidence`: citation_id + EXACT verbatim quote from that abstract + what it supports. Put all "
        "speculation in unresolved_assumptions. Fewer, better-grounded opportunities beat more."
    )
    out = call_model(
        ctx, task, prompt, items=items, schema=DISCOVERY_SCHEMA, role="clinical_needs", checkpoint="discovery"
    )
    created = [
        store_opportunity(ctx, task, opp, by_id, out.provider, area) for opp in out.result.data["opportunities"][:n]
    ]
    return {"provider": out.provider, "projects": created}


def store_opportunity(
    ctx: Context,
    task: Task,
    opp: dict[str, Any],
    by_id: dict,
    provider: str,
    area: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist one proposed opportunity: dossier, quote-verified findings, assumptions. Idempotent by slug."""
    good_ev = [
        e
        for e in opp.get("evidence", [])
        if e.get("citation_id") in by_id and quote_supported(e.get("quote", ""), by_id[e["citation_id"]]["abstract"])
    ]
    # Inline "[verified_source cN]" tags in free text are the model's own assertion; only the structured
    # `evidence` quotes are machine-checked. Relabel so the dossier never overstates verification
    # (found by Claude's independent review of the first real scoring run).
    dossier = {f: _relabel_unchecked(opp.get(f)) for f in DOSSIER_FIELDS}
    dossier.update(
        {
            "proposed_by": provider,
            "source_task": task.id,
            "evidence_rejected": len(opp.get("evidence", [])) - len(good_ev),
        }
    )
    dossier.update(extra or {})
    slug = slugify(opp["title"])
    with ctx.db.tx():
        existing = ctx.db.one("SELECT id FROM projects WHERE slug=?", (slug,))
        if existing:
            pid = existing["id"]  # idempotent on re-run
        else:
            pid = ctx.db.execute(
                "INSERT INTO projects(slug,title,area,status,dossier,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (slug, opp["title"][:200], opp.get("area") or area, "candidate", dumps(dossier), now(), now()),
            ).lastrowid
            for e in good_ev:
                ctx.db.execute(
                    "INSERT INTO findings(project_id,task_id,statement,evidence_level,quantitative,"
                    "citation_ids,provider,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        pid,
                        task.id,
                        e["supports"],
                        "verified_source",
                        dumps({"quote": e["quote"]}),
                        dumps([e["citation_id"]]),
                        provider,
                        now(),
                    ),
                )
            assumptions = opp.get("unresolved_assumptions") or []
            if isinstance(assumptions, str):  # split on line/bullet boundaries only, never mid-sentence
                assumptions = [
                    re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s*", "", a).strip()
                    for a in re.split(r"\n+|(?:^|\s)(?=\(\d+\)\s)", assumptions)
                    if a and a.strip()
                ]
            for a in assumptions[:10]:
                ctx.db.execute(
                    "INSERT INTO assumptions(project_id,statement,created_at,updated_at) VALUES(?,?,?,?)",
                    (pid, str(a)[:1000], now(), now()),
                )
    return {
        "project_id": pid,
        "slug": slug,
        "verified_evidence": len(good_ev),
        "evidence_rejected": len(opp.get("evidence", [])) - len(good_ev),
    }


SCORING_SCHEMA = {
    "type": "object",
    "required": ["criteria", "flags", "rationale"],
    "properties": {
        "criteria": {
            "type": "object",
            "required": list(CRITERIA),
            "properties": {c: {"type": "number", "minimum": 1, "maximum": 5} for c in CRITERIA},
        },
        "flags": {"type": "object", "properties": {f: {"type": "boolean"} for f in PENALTY_FLAGS}},
        "rationale": {"type": "object"},
        "critical_weaknesses": {"type": "array", "items": {"type": "string"}},
        "recommendation": {"type": "string", "enum": ["advance", "investigate", "deprioritize", "terminate"]},
        "opportunity_assessment": OPPORTUNITY_SCHEMA,
    },
}
SCORING_SCHEMA["required"] = SCORING_SCHEMA["required"] + ["opportunity_assessment"]  # mandatory for new evaluations


def evidence_item(ctx: Context, pid: int) -> ContextItem:
    """The machine-verified evidence behind a dossier, so an independent scorer can judge it (defect found when
    the scorer, given only the dossier, marked every concept's evidence as unverifiable)."""
    lines = []
    for f in ctx.db.all(
        "SELECT statement, quantitative, citation_ids FROM findings WHERE project_id=? AND "
        "evidence_level='verified_source'",
        (pid,),
    ):
        for cid in loads(f["citation_ids"], []):
            c = ctx.db.one("SELECT source, pmid, external_id, year, title FROM citations WHERE id=?", (cid,))
            if c:
                ref = f"PMID {c['pmid']}" if c["pmid"] else f"{c['source']} {c['external_id']}"
                lines.append(
                    f"- [cit {cid}] {ref} ({c['year']}) {c['title'][:150]}\n  claim: {f['statement'][:300]}\n"
                    f'  verbatim quote: "{(loads(f["quantitative"], {}) or {}).get("quote", "")[:400]}"'
                )
    text = (
        "VERIFIED EVIDENCE: each quote below was machine-checked as a verbatim substring of the cited source "
        "(PubMed abstract or FDA record). Judge whether the quotes support the claims; do not treat them as "
        "unavailable.\n" + ("\n".join(lines) or "(none)")
    )
    return ContextItem(f"project:{pid}:evidence", text[:12000], source="evidence", essential=True)


def score_projects(ctx: Context, task: Task) -> dict[str, Any]:
    """Independent scoring. By default the scorer is the provider that did NOT propose the project."""
    ids = task.payload.get("project_ids") or [
        r["id"]
        for r in ctx.db.all(
            "SELECT id FROM projects WHERE status IN ('candidate','active') AND COALESCE(funnel_stage,'') != 'pipeline_demo' "
            "ORDER BY id"
        )
    ]
    competition = (
        ctx.db.get_state("competition_requirements_summary")
        or "UNVERIFIED: official CBID competition criteria not yet retrieved; treat competition_alignment conservatively."
    )
    results = []
    for pid in ids:
        row = ctx.db.one("SELECT * FROM projects WHERE id=?", (pid,))
        if row is None:
            continue
        dossier = loads(row["dossier"], {})
        n_verified = verified_citation_count(ctx.db, pid)
        n_open = ctx.db.scalar("SELECT count(*) FROM assumptions WHERE project_id=? AND status='open'", (pid,), 0)
        prompt = (
            f"Score this candidate project on each criterion 1 (poor) - 5 (excellent), set penalty flags, and give "
            f"a one-line rationale per criterion. Be skeptical. Competition context: {competition}\n"
            f"Verified supporting citations on file: {n_verified}. Open assumptions: {n_open}.\n"
            f"{(ctx.db.get_state('competition_calibration') or '')[:1500]}\n"
            "MAUDE report counts are not incidence; a single-firm QA recall is not a broad clinical need.\n"
            f"Also give the separate research-opportunity rating. {OPPORTUNITY_INSTRUCTIONS}\n"
            f"Project: {row['title']} (area: {row['area']})"
        )
        dossier_item = ContextItem(
            f"project:{pid}:dossier",
            "Dossier (model-generated, unverified unless cited):\n" + dumps(dossier)[:6000],
            source="summary",
            essential=True,
        )
        proposer = dossier.get("proposed_by")
        out = call_model(
            ctx,
            task,
            prompt,
            items=[dossier_item, evidence_item(ctx, pid)],
            schema=SCORING_SCHEMA,
            role="scientific_critic",
            exclude=proposer if task.payload.get("independent", True) else None,
            checkpoint=f"score:{pid}",
        )
        data = out.result.data
        flags = {f: bool(data.get("flags", {}).get(f)) for f in PENALTY_FLAGS}
        if n_verified < 2:
            flags["weak_evidence"] = True  # deterministic: model cannot waive the evidence penalty
        breakdown = compute_score(data["criteria"], flags, ctx.settings)
        breakdown.update(
            {
                "criteria": data["criteria"],
                "rationale": data.get("rationale"),
                "scored_by": out.provider,
                "recommendation": data.get("recommendation"),
                "weaknesses": data.get("critical_weaknesses", []),
            }
        )
        with ctx.db.tx():
            ctx.db.execute(
                "UPDATE projects SET score=?, score_breakdown=?, updated_at=? WHERE id=?",
                (breakdown["score"], dumps(breakdown), now(), pid),
            )
            ctx.db.execute(
                "INSERT INTO project_scores(project_id,score,breakdown,scored_by,created_at) VALUES(?,?,?,?,?)",
                (pid, breakdown["score"], dumps(breakdown), out.provider, now()),
            )
        # preliminary candidate selection uses the opportunity score; evidence pool = this project's verified sources
        cids = [
            int(x)
            for r in ctx.db.all(
                "SELECT citation_ids FROM findings WHERE project_id=? AND evidence_level='verified_source'", (pid,)
            )
            for x in (loads(r["citation_ids"], []) or [])
        ]
        opp = opportunity_v2(data.get("opportunity_assessment"), verified_citations(ctx, cids), None)
        if opp:
            record_assessment(ctx, pid, "opportunity", opp, "scoring", task.id)
        update_readiness(ctx, pid, "scoring", task.id)
        results.append(
            {
                "project_id": pid,
                "score": breakdown["score"],
                "scored_by": out.provider,
                "opportunity": opp and opp["score"],
            }
        )
    return {"scored": results, "ranking": rank_portfolio(ctx.db)}
