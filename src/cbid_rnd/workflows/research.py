"""Literature workflow: reproducible retrieval, citation verification, quote-checked evidence extraction."""

from __future__ import annotations

from typing import Any

from ..db import dumps, loads, now
from ..gateway import ContextItem
from ..logging_setup import get_logger, log_event
from ..scheduler import Context, PermanentTaskError
from ..task_queue import Task
from .common import call_model, quote_supported, require, sources
from .roles import untrusted
from .sources import SourceError, log_search, store_citation, verify_doi_against_crossref

log = get_logger("research")


def literature_search(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {query, sources?: [pubmed, europepmc, clinicaltrials], max_results?, mindate?, with_abstracts?}"""
    p = task.payload
    require(p, "query")
    srcs = p.get("sources") or ["pubmed"]
    n = min(int(p.get("max_results", ctx.settings.get("research.max_results_per_query", 20))), 100)
    # Completed-research cache: identical search parameters within the source TTL reuse the result.
    from ..gateway import cache_key

    rkey = cache_key(
        "research_task",
        query=p["query"],
        sources=srcs,
        n=n,
        mindate=p.get("mindate"),
        term=p.get("term"),
        condition=p.get("condition"),
    )
    if ctx.cache is not None:
        hit = ctx.cache.get("research_task", rkey)
        if hit is not None:
            ctx.gateway.event("research_cache_hit", task.id, query=p["query"])
            return {**hit, "served_from": "cache"}
        # Repeated-query limit: beyond policy, serve the last stored result instead of re-querying sources.
        limit = int(ctx.policy.get("research.max_repeat_query_per_week"))
        n_prev = ctx.db.scalar(
            "SELECT count(*) FROM search_log WHERE query=? AND created_at>=?", (p["query"], now() - 7 * 86400), 0
        )
        if n_prev >= limit:
            ids = []
            for r in ctx.db.all(
                "SELECT source, returned_ids FROM search_log WHERE query=? ORDER BY id DESC", (p["query"],)
            ):
                for ext in loads(r["returned_ids"], []):
                    cid = ctx.db.scalar("SELECT id FROM citations WHERE source=? AND external_id=?", (r["source"], ext))
                    if cid and cid not in ids:
                        ids.append(cid)
            ctx.gateway.event("repeat_query_served_from_cache", task.id, query=p["query"], prior_runs=n_prev)
            return {
                "query": p["query"],
                "citation_ids": ids,
                "by_source": {},
                "errors": {},
                "served_from": f"repeat-query limit ({n_prev} runs in 7 days)",
            }
    clients = sources(ctx)
    summary: dict[str, Any] = {"query": p["query"], "by_source": {}, "citation_ids": [], "errors": {}}
    for src in srcs:
        try:
            if src == "pubmed":
                count, pmids = clients["pubmed"].search(p["query"], n, p.get("mindate"))
                cits = clients["pubmed"].summaries(pmids)
                if p.get("with_abstracts", True):
                    abstracts = clients["pubmed"].abstracts(pmids)
                    for c in cits:
                        c.abstract = abstracts.get(c.pmid or "")
                note = "retrieved directly from PubMed E-utilities (source of record for PMID)"
            elif src == "europepmc":
                count, cits = clients["europepmc"].search(p["query"], n)
                note = "retrieved directly from Europe PMC REST API"
            elif src == "clinicaltrials":
                count, cits = clients["clinicaltrials"].search(p.get("condition") or p["query"], p.get("term"), n)
                note = "retrieved directly from ClinicalTrials.gov API v2"
            else:
                raise PermanentTaskError(f"unknown source {src}")
        except SourceError as e:
            summary["errors"][src] = str(e)
            ctx.db.record_failure("research.sources", "source_error", f"{src}: {e}", task.id)
            continue
        ids = [store_citation(ctx.db, c, verified=True, note=note) for c in cits]
        log_search(
            ctx.db,
            src,
            p["query"],
            {"max_results": n, "mindate": p.get("mindate")},
            count,
            [c.external_id for c in cits],
            task.id,
        )
        summary["by_source"][src] = {"total_hits": count, "stored": len(ids)}
        summary["citation_ids"] += ids
    if not summary["citation_ids"] and summary["errors"]:
        raise RuntimeError(f"all sources failed: {summary['errors']}")  # retryable
    log_event(log, "literature search", query=p["query"], **{k: v["stored"] for k, v in summary["by_source"].items()})
    if ctx.cache is not None and not summary["errors"]:
        ctx.cache.put("research_task", rkey, summary, int(ctx.policy.get("cache.source_retrieval_ttl_s")))
    return summary


def verify_citations(ctx: Context, task: Task) -> dict[str, Any]:
    """Cross-check DOIs against Crossref. payload: {citation_ids?: [...]} (default: unverified-by-crossref with DOI)."""
    ids = task.payload.get("citation_ids") or [
        r["id"]
        for r in ctx.db.all(
            "SELECT id FROM citations WHERE doi IS NOT NULL AND (verification_note IS NULL OR verification_note "
            "NOT LIKE 'Crossref%') LIMIT 50"
        )
    ]
    crossref = sources(ctx)["crossref"]
    results = {}
    for cid in ids:
        try:
            ok, note = verify_doi_against_crossref(ctx.db, crossref, int(cid))
        except SourceError as e:
            ok, note = False, f"error: {e}"
        results[str(cid)] = {"verified": ok, "note": note}
    return {
        "checked": len(results),
        "mismatches": [k for k, v in results.items() if not v["verified"]],
        "results": results,
    }


EXTRACTION_SCHEMA = {
    "type": "object",
    "required": ["findings", "gaps"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["citation_id", "statement", "quote"],
                "properties": {
                    "citation_id": {"type": "integer"},
                    "statement": {"type": "string"},
                    "quote": {"type": "string"},
                    "value": {"type": ["number", "null"]},
                    "unit": {"type": ["string", "null"]},
                    "population": {"type": ["string", "null"]},
                    "study_design": {"type": ["string", "null"]},
                    "sample_size": {"type": ["integer", "null"]},
                },
            },
        },
        "contradictions": {"type": "array", "items": {"type": "string"}},
        "gaps": {"type": "array", "items": {"type": "string"}},
    },
}


def extract_evidence(ctx: Context, task: Task) -> dict[str, Any]:
    """LLM extracts quantitative findings from stored abstracts. Every finding must carry a verbatim quote;
    findings whose quote is not found in the cited abstract are rejected (anti-fabrication)."""
    p = task.payload
    ids = p.get("citation_ids")
    if not ids and p.get("from_task"):
        dep = ctx.queue.get(p["from_task"])
        ids = (dep.result or {}).get("citation_ids", [])
    if not ids:
        raise PermanentTaskError("no citation_ids (or from_task with results) given")
    rows = ctx.db.all(
        f"SELECT id, title, abstract, year, journal FROM citations WHERE id IN ({','.join('?' * len(ids))}) "
        "AND abstract IS NOT NULL AND abstract != ''",
        tuple(ids[:40]),
    )
    if not rows:
        return {"accepted": 0, "rejected": 0, "note": "no abstracts available for the given citations"}
    by_id = {r["id"]: r for r in rows}
    # One context item per source; earlier (higher-relevance) sources get higher priority.
    items = [
        ContextItem(
            f"citation:{r['id']}",
            untrusted(
                f"citation:{r['id']}",
                f"TITLE: {r['title']} ({r['journal']}, {r['year']})\nABSTRACT: {r['abstract']}",
                3500,
            ),
            source="evidence",
            priority=100 - i,
        )
        for i, r in enumerate(rows)
    ]
    question = p.get(
        "question",
        "quantitative findings relevant to unmet clinical needs, outcomes and limitations "
        "of the current standard of care",
    )
    prompt = (
        f"Extract {question}.\nFor each finding give citation_id (integer from the source id), a one-sentence "
        "statement, and `quote`: an EXACT verbatim substring of that abstract supporting it (>= 12 characters). "
        "Also list contradictions between sources and evidence gaps."
    )
    out = call_model(
        ctx, task, prompt, items=items, schema=EXTRACTION_SCHEMA, role="literature", checkpoint="extraction"
    )
    accepted, rejected = [], []
    for f in out.result.data.get("findings", []):
        src = by_id.get(f.get("citation_id"))
        if src is None or not quote_supported(f.get("quote", ""), src["abstract"]):
            rejected.append(
                {
                    "statement": f.get("statement"),
                    "reason": "quote not found in cited abstract" if src else "citation id not among provided sources",
                }
            )
            continue
        quant = {k: f.get(k) for k in ("value", "unit", "population", "study_design", "sample_size", "quote")}
        fid = ctx.db.execute(
            "INSERT INTO findings(project_id,task_id,statement,evidence_level,quantitative,citation_ids,provider,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                task.project_id or p.get("project_id"),
                task.id,
                f["statement"],
                "verified_source",
                dumps(quant),
                dumps([src["id"]]),
                out.provider,
                now(),
            ),
        ).lastrowid
        accepted.append(fid)
    if rejected:
        ctx.db.record_failure(
            "research.extraction",
            "unsupported_claims",
            f"{len(rejected)} extracted findings rejected by quote check",
            task.id,
        )
    return {
        "provider": out.provider,
        "accepted": len(accepted),
        "finding_ids": accepted,
        "rejected": rejected,
        "contradictions": out.result.data.get("contradictions", []),
        "gaps": out.result.data.get("gaps", []),
    }


def evidence_table(ctx: Context, project_id: int | None = None) -> list[dict]:
    q = (
        "SELECT f.id, f.statement, f.evidence_level, f.quantitative, f.citation_ids, f.provider FROM findings f "
        + ("WHERE f.project_id=? " if project_id else "")
        + "ORDER BY f.id"
    )
    rows = ctx.db.all(q, (project_id,) if project_id else ())
    out = []
    for r in rows:
        cits = loads(r["citation_ids"], [])
        refs = (
            [
                dict(c)
                for c in ctx.db.all(
                    f"SELECT id, title, year, url, doi, pmid FROM citations WHERE id IN ({','.join('?' * len(cits))})",
                    tuple(cits),
                )
            ]
            if cits
            else []
        )
        out.append(
            {
                "id": r["id"],
                "statement": r["statement"],
                "evidence_level": r["evidence_level"],
                "quantitative": loads(r["quantitative"], {}),
                "citations": refs,
                "provider": r["provider"],
            }
        )
    return out
