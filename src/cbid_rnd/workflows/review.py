"""Independent cross-model review. The reviewer is never the implementer."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..gateway import ContextItem
from ..scheduler import Context, PermanentTaskError
from ..task_queue import Task
from .common import call_model
from .roles import untrusted

FINDING_CATEGORIES = ("unsupported_interpretation", "context_unavailable", "fabricated_quote", "method", "other")
_FABRICATION = re.compile(
    r"fabricat|not (?:found|present|appear\w*|contained|in the (?:supplied|provided|source))|absent from|"
    r"does not (?:appear|contain)|cannot be found|missing from the (?:supplied|source)",
    re.I,
)


def annotate_with_machine_checks(findings: list[dict], machine: dict) -> int:
    """Deterministic post-check: a finding that calls a quote fabricated/absent, for a citation whose quote the
    machine check found verbatim in the stored source, is re-labelled context_unavailable and annotated. The reviewer
    may still dispute the interpretation; it may not call a verified quotation fabricated. Returns the count."""
    n = 0
    for f in findings:
        text = f"{f.get('issue', '')} {f.get('evidence', '')} {f.get('location', '')}"
        if not _FABRICATION.search(text) and f.get("category") != "fabricated_quote":
            continue
        cids = {c for c in re.findall(r"(?:cit(?:ation)?[ _:#]*|\[)(\d+)", text)}
        hits = [c for c in cids if c in machine]
        quoted = [q for qs in machine.values() for q in qs if q and len(q) >= 20 and q[:40].lower() in text.lower()]
        if hits or quoted:
            f["machine_check"] = (
                "quote(s) for cit " + ", ".join(sorted(hits)) if hits else "quoted text"
            ) + " found verbatim in the stored source by the machine check; the reviewer's excerpt was incomplete"
            if f.get("category") in (None, "fabricated_quote", "other"):
                f["category"] = "context_unavailable"
            n += 1
    return n


REVIEW_SCHEMA = {
    "type": "object",
    "required": ["verdict", "findings"],
    "properties": {
        "verdict": {"type": "string", "enum": ["accept", "accept_with_changes", "reject"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "location", "issue", "evidence"],
                "properties": {
                    "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                    "location": {"type": "string"},
                    "issue": {"type": "string"},
                    "evidence": {"type": "string"},
                    "suggested_fix": {"type": "string"},
                    "category": {"type": "string", "enum": list(FINDING_CATEGORIES)},
                },
            },
        },
        "criteria_assessment": {"type": "array", "items": {"type": "object"}},
        "uncertainties": {"type": "array", "items": {"type": "string"}},
    },
}
MAX_CHARS = 120_000


def _gather(root: Path, paths: list[str]) -> list[ContextItem]:
    parts: list[ContextItem] = []
    total = 0
    for rel in paths:
        f = (root / rel).resolve()
        if not f.is_relative_to(root.resolve()):
            raise PermanentTaskError(f"path escapes project root: {rel}")
        if not f.is_file():
            raise PermanentTaskError(f"not a file: {rel}")
        text = f.read_text(errors="replace")
        numbered = "\n".join(f"{i + 1:4d}| {line}" for i, line in enumerate(text.splitlines()))
        if total + len(numbered) > MAX_CHARS:
            raise PermanentTaskError(f"review material exceeds {MAX_CHARS} chars at {rel}; split the review")
        total += len(numbered)
        parts.append(ContextItem(f"file:{rel}", f"=== FILE: {rel} ===\n{numbered}", source="file", essential=True))
    return parts


def cross_review(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {implementer: claude|codex, paths?: [...], text?: str, criteria: [str], subject: str}"""
    p = task.payload
    implementer = p.get("implementer")
    if implementer not in ("claude", "codex"):
        raise PermanentTaskError("implementer must be claude or codex")
    criteria = p.get("criteria") or []
    if p.get("paths"):
        material = _gather(ctx.settings.root, p["paths"])
    elif p.get("text"):
        material = [
            ContextItem("artifact", untrusted("artifact", p["text"], MAX_CHARS), source="summary", essential=True)
        ]
    else:
        raise PermanentTaskError("nothing to review")
    prompt = (
        f"Independently review: {p.get('subject', 'deliverable')}. Another model produced it; do not assume it "
        "is correct. Report only ACTUAL defects you can point to (file:line or quoted passage) with concrete "
        "evidence - not style preferences. Assess each acceptance criterion.\n\nAcceptance criteria:\n"
        + "\n".join(f"- {c}" for c in criteria)
    )
    # Independence: exclude the implementer and do NOT fall back to it. If the reviewer is unavailable
    # the task is deferred rather than self-reviewed.
    # Unchanged files + criteria => identical compiled context => code_analysis cache hit (no new invocation).
    out = call_model(
        ctx,
        task,
        prompt,
        items=material,
        schema=REVIEW_SCHEMA,
        role="scientific_critic",
        exclude=implementer,
        allow_fallback=True,
        checkpoint="review",
        cache_namespace="code_analysis" if p.get("paths") else "model_result",
    )
    data = out.result.data
    corrected = annotate_with_machine_checks(data["findings"], p.get("machine_verified") or {})
    reviews_dir = ctx.settings.reports_dir / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    path = reviews_dir / f"review-{task.id}.md"
    lines = [
        f"# Cross-model review: {p.get('subject', '')}",
        "",
        f"- Implementer: {implementer}",
        f"- Reviewer: {out.provider}",
        f"- Verdict: **{data['verdict']}**",
        f"- Task: {task.id}",
        "",
        "Agreement between models is not proof of correctness; findings below must be verified by tests.",
        "",
        "## Findings",
    ]
    for f in data["findings"]:
        lines.append(
            f"- [{f['severity']}{', ' + f['category'] if f.get('category') else ''}] `{f['location']}` - {f['issue']}\n"
            f"  - Evidence: {f['evidence']}"
            + (f"\n  - Suggested fix: {f['suggested_fix']}" if f.get("suggested_fix") else "")
            + (f"\n  - Machine check: {f['machine_check']}" if f.get("machine_check") else "")
        )
    if data.get("uncertainties"):
        lines += ["", "## Reviewer uncertainties"] + [f"- {u}" for u in data["uncertainties"]]
    path.write_text("\n".join(lines) + "\n")
    ctx.db.audit(out.provider, "review.completed", f"task:{task.id}", verdict=data["verdict"], n=len(data["findings"]))
    return {
        "reviewer": out.provider,
        "verdict": data["verdict"],
        "n_findings": len(data["findings"]),
        "report": str(path.relative_to(ctx.settings.root)),
        "findings": data["findings"],
        "machine_check_corrections": corrected,
        "deliverable": (
            {"status": "validated", "note": "reviewer had the evidence pack (quotes, passages, machine checks)"}
            if "EVIDENCE PACK v2" in (p.get("text") or "")
            else {"status": "unvalidated", "note": "reviewer context had no evidence pack"}
            if p.get("text")
            else None
        ),
    }


def review_material(ctx: Context, task: Task) -> str:
    """What an independent reviewer needs to check a high-impact output: the substantive artifacts and the
    evidence behind them, not just the task's summary result (defect found when Codex reviewed the first
    real discovery run and could only see ids and counts)."""
    import json as _json

    from ..db import loads as _loads

    result = ctx.queue.get(task.id).result or {}
    pids: list[int] = []
    if task.kind == "opportunity_discovery":
        pids = [p["project_id"] for p in result.get("projects", [])]
    elif task.kind == "score_projects":
        pids = [p["project_id"] for p in result.get("scored", [])]
    elif task.kind in ("feasibility_analysis", "concept_develop", "deep_dossier", "engineering_compute"):
        pids = [result["project_id"]] if result.get("project_id") else []
    if not pids:
        return _json.dumps(result, default=str)[:60000]
    parts = []
    for pid in pids:
        p = ctx.db.one("SELECT * FROM projects WHERE id=?", (pid,))
        if p is None:
            continue
        parts.append(f"## PROJECT {pid}: {p['title']} (area: {p['area']})\nDOSSIER:\n{p['dossier']}")
        if p["score_breakdown"]:
            parts.append(f"SCORE BREAKDOWN:\n{p['score_breakdown']}")
        ev = []
        for f in ctx.db.all("SELECT statement, quantitative, citation_ids FROM findings WHERE project_id=?", (pid,)):
            for cid in _loads(f["citation_ids"], []):
                c = ctx.db.one(
                    "SELECT source, external_id, pmid, doi, year, title, abstract FROM citations WHERE id=?", (cid,)
                )
                if c:
                    ref = f"PMID {c['pmid']}" if c["pmid"] else f"{c['source']} {c['external_id']}"
                    ev.append(
                        f'- claim: {f["statement"]}\n  quote: "{_loads(f["quantitative"], {}).get("quote", "")}"\n'
                        f"  source c{cid}: {ref} ({c['year']}) {c['title']}\n"
                        f"  abstract: {(c['abstract'] or '')[:1500]}"
                    )
        parts.append(
            "VERIFIED EVIDENCE (quotes machine-checked as verbatim substrings of the abstract):\n"
            + ("\n".join(ev) or "(none)")
        )
        asm = [a["statement"] for a in ctx.db.all("SELECT statement FROM assumptions WHERE project_id=?", (pid,))]
        parts.append("OPEN ASSUMPTIONS:\n" + "\n".join(f"- {a}" for a in asm))
    return "\n\n".join(parts)[:100000]


def enqueue_required_review(ctx: Context, task: Task) -> str | None:
    """Enqueue the independent review a high-impact task requires (also used to drain the review backlog)."""
    from ..models import TaskSpec

    implementer = ctx.db.scalar(
        "SELECT provider FROM provider_executions WHERE task_id=? AND outcome='ok' ORDER BY id DESC LIMIT 1", (task.id,)
    )
    if implementer is None:
        return None
    return ctx.queue.enqueue(
        TaskSpec(
            "cross_review",
            f"Independent review: {task.title}"[:300],
            role="scientific_critic",
            priority=75,
            payload={
                "implementer": implementer,
                "subject": f"{task.kind} output of task {task.id}",
                "text": review_material(ctx, task),
                "reviewed_task": task.id,
                "criteria": [
                    "Every claim labelled verified_source is supported by the quoted source text",
                    "Every other claim is explicitly labelled as hypothesis/assumption",
                    "No fabricated citations, numbers or clinical feedback",
                    "Experiments use realistic comparators (current practice), justified sample sizes and "
                    "appropriate endpoints; no safety claim rests on bench data alone",
                    "Conclusions follow from the evidence; uncertainties are stated",
                ],
            },
            idempotency_key=f"review:{task.id}",
            project_id=task.project_id,
        ),
        requested_by="review_policy",
    )
