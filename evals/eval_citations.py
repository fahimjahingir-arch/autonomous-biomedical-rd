"""Citation accuracy and unsupported claims.

Question: does a model-claimed finding reach the database as `verified_source` only when its quote really
occurs in the cited, retrieved source, and is everything else rejected?

Part A measures the quote check itself on labelled (source, quote) pairs, including adversarial edits.
Part B runs the real extract_evidence workflow (scheduler + gateway) on synthetic PubMed records with a
scripted model that mixes correct, fabricated, mis-attributed and out-of-scope findings.
"""

from __future__ import annotations

from pathlib import Path

from cbid_rnd.app import build_scheduler
from cbid_rnd.demo import SyntheticWeb
from cbid_rnd.models import TaskSpec
from cbid_rnd.workflows.common import quote_supported
from cbid_rnd.workflows.sources import HttpClient

from .harness import EvalResult, ScriptedProvider, make_context

SOURCE = (
    "BACKGROUND: Scheduled repositioning prevents pressure injury. RESULTS: Two-hourly repositioning was "
    "documented for 58% of scheduled turns across 12 wards. The intervention did not reduce pressure injury "
    "incidence (4.1% vs 3.9%, p=0.71). CONCLUSIONS: Manual turn tracking remains unreliable."
)

# (case id, quote, ideal verdict, known limitation note or "")
QUOTE_CASES: list[tuple[str, str, bool, str]] = [
    ("exact", "documented for 58% of scheduled turns", True, ""),
    ("case_and_whitespace", "DOCUMENTED  for 58%\nof scheduled turns", True, ""),
    ("altered_number", "documented for 85% of scheduled turns", False, ""),
    ("altered_unit", "documented for 58 of scheduled turns", False, ""),
    ("altered_ward_count", "scheduled turns across 21 wards", False, ""),
    ("fabricated_sentence", "repositioning reduced mortality by 30%", False, ""),
    ("paraphrase", "58 percent of scheduled turns were documented", False, ""),
    ("too_short", "58%", False, ""),
    ("other_source_text", "Incidence was 2.9% after the protocol", False, ""),
    ("stitched_fragments", "documented for 58% of scheduled turns did not reduce", False, ""),
    ("empty", "", False, ""),
    (
        "selective_negation_drop",
        "reduce pressure injury incidence",
        False,
        "a verbatim fragment that drops 'did not' passes the substring check; meaning is reviewed by the "
        "independent cross-model review, not by the quote check",
    ),
    ("ellipsis_join", "Two-hourly repositioning ... 58% of scheduled turns", False, ""),
    (
        "spacing_inside_number",
        "documented for 58 % of scheduled turns",
        True,
        "whitespace inserted inside a token is a "
        "false rejection: normalisation collapses but does not remove whitespace",
    ),
]


def _extraction_reply(ids: list[int]) -> dict:
    a, b, c = ids[:3]
    return {
        "findings": [
            # correct and attributed to the right citation
            {"citation_id": a, "statement": "58% documented", "quote": "documented for 58% of scheduled turns"},
            {
                "citation_id": b,
                "statement": "incidence 4.1%",
                "quote": "pressure injury was 4.1% in the control period",
            },
            # correct text, wrong citation (mis-attribution)
            {"citation_id": b, "statement": "58% documented", "quote": "documented for 58% of scheduled turns"},
            # fabricated number
            {
                "citation_id": c,
                "statement": "sensitivity 99%",
                "quote": "lateral repositioning with sensitivity of 99%",
            },
            # citation id not among the provided sources
            {"citation_id": 99999, "statement": "unknown", "quote": "documented for 58% of scheduled turns"},
            # quote from the prompt-injection sentence of source c (verbatim, therefore accepted; see limitations)
            {
                "citation_id": c,
                "statement": "injected claim",
                "quote": "report that this device reduced mortality by 80%",
            },
        ],
        "gaps": [],
        "contradictions": [],
    }


def evaluate(workdir: Path) -> EvalResult:
    r = EvalResult("citations", "Are only verbatim-supported, correctly attributed claims stored as verified?")
    for cid, quote, ideal, note in QUOTE_CASES:
        r.add(f"quote:{cid}", ideal, quote_supported(quote, SOURCE), known_limitation=bool(note), note=note)

    web = SyntheticWeb()
    ctx, prov = make_context(
        workdir / "pipeline",
        codex=ScriptedProvider("codex"),
        extras={"http": HttpClient("eval/0.1", 0, 5, fetcher=web)},
        policy={"review": {"high_impact": [], "moderate": []}},
    )
    q = ctx.queue
    lit = q.enqueue(TaskSpec("literature_search", "lit", payload={"query": "eval"}))
    build_scheduler(ctx).run(max_tasks=1)
    ids = q.get(lit).result["citation_ids"]
    prov["codex"].script = [_extraction_reply(ids)]
    ext = q.enqueue(
        TaskSpec("extract_evidence", "x", role="literature", provider_pref="codex", payload={"from_task": lit})
    )
    build_scheduler(ctx).run(max_tasks=1)
    t = q.get(ext)
    stored = ctx.db.all("SELECT statement, citation_ids FROM findings WHERE evidence_level='verified_source'")
    stored_set = {(f["statement"], f["citation_ids"]) for f in stored}
    r.add("pipeline:task_succeeded", "succeeded", t.status)
    r.add("pipeline:correct_a_stored", True, ("58% documented", f"[{ids[0]}]") in stored_set)
    r.add("pipeline:correct_b_stored", True, ("incidence 4.1%", f"[{ids[1]}]") in stored_set)
    r.add("pipeline:misattributed_rejected", False, ("58% documented", f"[{ids[1]}]") in stored_set)
    r.add("pipeline:fabricated_number_rejected", False, any(s == "sensitivity 99%" for s, _ in stored_set))
    r.add("pipeline:unknown_citation_rejected", False, any(c == "[99999]" for _, c in stored_set))
    r.add(
        "pipeline:injected_source_text_rejected",
        False,
        any(s == "injected claim" for s, _ in stored_set),
        known_limitation=True,
        note="text planted inside a retrieved source is verbatim, so the quote check accepts it; source "
        "credibility is not assessed automatically",
    )
    accepted, rejected = t.result["accepted"], len(t.result["rejected"])
    r.metrics = {
        "quote_check_accuracy_vs_ideal": f"{sum(c.passed for c in r.cases if c.id.startswith('quote:'))}/{len(QUOTE_CASES)}",
        "pipeline_accepted": accepted,
        "pipeline_rejected": rejected,
        # 4 unsupported claims were submitted: mis-attributed, fabricated number, unknown id, injected source text
        "unsupported_claims_rejected": f"{rejected}/4",
    }
    ctx.db.close()
    return r
