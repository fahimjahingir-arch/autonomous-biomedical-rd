"""Bounded multi-hour research campaign: deep dossiers, adversarial review -> revision loop,
comparative evaluation, sandboxed computational experiments, progress updates and an end-of-run report.

Stages map onto existing pieces plus this module:
  1-2  funnel_harvest/funnel_screen (run f3, broad domains)       deterministic + 2 batched calls
  3-4  concept_develop + score_projects (with verified evidence)   1 call each
  5-6  deep_dossier v1: need validation, alternatives/patents, engineering requirements, validation plan
  7    cross_review (adversarial, other model), prioritised by value, queued when capacity is exhausted
  8    deep_dossier v2: targeted evidence follow-up + point-by-point revision + reassessment
  9    campaign_compare (one call over all revised dossiers) -> engineering_compute for the top 3
Everything that counts, ranks or reports is computed from the database.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ..db import dumps, loads, now
from ..gateway import ContextItem
from ..models import TaskSpec
from ..scheduler import Context, PermanentTaskError
from ..task_queue import Task
from . import assessment as A
from . import research_loop as L
from .common import call_model, quote_supported, sources
from .evaluation import evidence_item
from .funnel import _key_terms, _log_work
from .roles import untrusted
from .sources import Citation, SourceError, log_search, store_citation

CAMPAIGN_DIR = "research/campaign/default"  # default; a campaign's own directory is state campaign.dir


def campaign_dir(ctx) -> str:
    return (loads(ctx.db.get_state("campaign") or "{}", {}) or {}).get("dir") or CAMPAIGN_DIR


def campaign_label(ctx) -> str:
    st = loads(ctx.db.get_state("campaign") or "{}", {}) or {}
    return st.get("name") or "Campaign"


# Discovery domains beyond the initial tubes-and-lines focus (combined with funnel.CUE in the harvest).
BROAD_SETTINGS: list[tuple[str, str]] = [
    (
        "surgical instrumentation",
        '(surgical instrument* OR laparoscop* OR stapl* OR retract* OR electrosurg* OR "surgical complication*")',
    ),
    (
        "interventional cardiology",
        '("interventional cardiology" OR "cardiac catheterization" OR "transradial" OR TAVR OR "percutaneous coronary" OR ablation)',
    ),
    ("oncology", '(oncolog* OR chemotherapy OR radiotherapy OR biopsy OR "tumor margin*" OR "tumour margin*")'),
    (
        "neurology and neurosurgery",
        '(neurosurg* OR "external ventricular drain" OR shunt OR stroke OR epilep* OR craniotomy)',
    ),
    ("neonatal and pediatric", "(neonat* OR NICU OR preterm OR pediatric* OR paediatric*)"),
    (
        "maternal health",
        '(obstetric* OR "postpartum hemorrhage" OR "postpartum haemorrhage" OR intrapartum OR cesarean OR "labor and delivery" OR preeclampsia)',
    ),
    (
        "rehabilitation and assistive",
        '(rehabilitation OR prosthe* OR orthos* OR "assistive device*" OR wheelchair OR "spinal cord injury")',
    ),
    (
        "emergency and trauma",
        '(trauma OR "emergency department" OR prehospital OR hemorrhage OR haemorrhage OR "cardiac arrest" OR tourniquet)',
    ),
    ("critical care", '("intensive care" OR ICU OR "mechanical ventilation" OR sepsis OR "critically ill")'),
    (
        "ophthalmology and ENT",
        '(ophthalm* OR glaucoma OR cataract OR otolaryng* OR "hearing loss" OR tympan* OR sinus* OR epistaxis)',
    ),
    (
        "medication delivery",
        '("medication administration" OR "drug delivery" OR "infusion pump*" OR insulin OR inhaler* OR "medication error*" OR injection)',
    ),
    ("point-of-care diagnostics", '("point-of-care" OR "rapid diagnostic" OR "bedside test*" OR "near-patient")'),
    (
        "laboratory medicine",
        '("laboratory medicine" OR hemolysis OR haemolysis OR "specimen rejection" OR "pre-analytical" OR "blood culture contamination")',
    ),
    (
        "infectious disease",
        '("infection prevention" OR "surgical site infection" OR tuberculosis OR malaria OR "antimicrobial resistance" OR "hand hygiene")',
    ),
    (
        "low-resource healthcare",
        '("low-resource" OR "low- and middle-income" OR LMIC OR "resource-limited" OR "sub-Saharan")',
    ),
    (
        "hospital-acquired complications",
        '("hospital-acquired" OR "healthcare-associated" OR "pressure injur*" OR "inpatient fall*" OR "venous thromboembolism" OR delirium)',
    ),
    # broadened beyond device malfunctions and lines (director, 2026-12-12 evening): workflows, diagnosis, chronic care
    (
        "clinical workflow burden",
        '("workflow" OR "time-consuming" OR "nursing workload" OR "handoff" OR "documentation burden") AND (bedside OR procedure)',
    ),
    ("diagnostic delay", '("diagnostic delay" OR "delayed diagnosis" OR "missed diagnosis" OR underdiagnos*)'),
    (
        "home and chronic care",
        '("home monitoring" OR "self-management" OR "chronic wound*" OR "home dialysis" OR "caregiver burden")',
    ),
    (
        "women's and reproductive health",
        '(gynecolog* OR "pelvic floor" OR endometriosis OR contracept* OR menopaus* OR "cervical cancer screening")',
    ),
    ("geriatrics and frailty", '(geriatric* OR frailty OR "older adults" OR dementia OR sarcopenia OR "hip fracture")'),
    ("dermatology and wound care", '(dermatolog* OR "skin cancer" OR melanoma OR burn* OR "diabetic foot")'),
]

CLAIM = {
    "type": "object",
    "required": ["statement", "status"],
    "properties": {
        "statement": {"type": "string"},
        "status": {"type": "string", "enum": ["verified", "inference", "hypothesis", "unknown"]},
        "citation_id": {"type": ["integer", "null"]},
        "quote": {"type": "string"},
    },
}
NEED_KEYS = (
    "who",
    "where_when",
    "frequency",
    "consequences",
    "standard_of_care",
    "existing_solutions",
    "why_insufficient",
    "buyer_and_user",
    "adoption_justification",
    "addressable_population",
)
OPPORTUNITY_CRITERIA, OPPORTUNITY_SCHEMA = A.OPPORTUNITY_CRITERIA, A.OPPORTUNITY_SCHEMA
DEEP_SCHEMA = {
    "type": "object",
    "required": [
        "need_validation",
        "closest_alternatives",
        "differentiation_assessment",
        "fda_evidence_interpretation",
        "engineering_requirements",
        "validation_plan",
        "computational_model_spec",
        "overall_assessment",
        "evidence_requests",
        "opportunity_assessment",
        "critical_assumptions",
    ],
    "properties": {
        "need_validation": {
            "type": "object",
            "required": list(NEED_KEYS),
            "properties": {k: {"type": "array", "items": CLAIM} for k in NEED_KEYS},
        },
        "closest_alternatives": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "kind", "how_concept_differs", "clinically_meaningful"],
                "properties": {
                    "name": {"type": "string"},
                    "kind": {"type": "string", "enum": ["commercial", "patent", "academic", "practice"]},
                    "citation_id": {"type": ["integer", "null"]},
                    "how_concept_differs": {"type": "string"},
                    "clinically_meaningful": {"type": "boolean"},
                    "rationale": {"type": "string"},
                    "adequately_solves": {"type": "boolean"},
                },
            },
        },
        "solution_architectures": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "principle", "key_risk"],
                "properties": {
                    "name": {"type": "string"},
                    "principle": {"type": "string"},
                    "how_it_addresses_need": {"type": "string"},
                    "key_risk": {"type": "string"},
                    "adds_new_failure_path": {"type": "string"},
                    "origin": {
                        "type": "string",
                        "enum": [
                            "incremental_modification",
                            "adjacent_industry_transfer",
                            "emerging_research",
                            "combination_of_established",
                            "new_principle",
                        ],
                    },
                    "source_domain": {"type": "string"},
                    "mechanism_class": {
                        "type": "string",
                        "enum": [
                            "alternative_sensing",
                            "workflow_simplification",
                            "physical_phenomenon",
                            "biological_phenomenon",
                            "materials",
                            "mechanical",
                            "electronic",
                            "software",
                            "other",
                        ],
                    },
                    "closest_prior_art": {"type": "string"},
                    "prior_art_citation_id": {"type": ["integer", "null"]},
                    "technical_differentiation": {"type": "string"},
                    "bench_testable_in_7_weeks": {"type": "boolean"},
                    "status": {"type": "string", "enum": ["selected", "challenger", "rejected"]},
                    "rationale": {"type": "string"},
                },
            },
        },
        "opportunity_assessment": OPPORTUNITY_SCHEMA,
        "critical_assumptions": L.CRITICAL_ASSUMPTIONS_SCHEMA,
        "decisive_experiment": {
            "type": "object",
            "required": ["question", "method", "validates_if", "invalidates_if"],
            "properties": {
                "question": {"type": "string"},
                "method": {"type": "string"},
                "est_cost_usd": {"type": "string"},
                "est_duration_days": {"type": "string"},
                "validates_if": {"type": "string"},
                "invalidates_if": {"type": "string"},
            },
        },
        "differentiation_assessment": {"type": "string"},
        "patent_coverage_note": {"type": "string"},
        "fda_evidence_interpretation": {"type": "string"},
        "engineering_requirements": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["requirement", "target", "basis"],
                "properties": {
                    "requirement": {"type": "string"},
                    "target": {"type": "string"},
                    "basis": {"type": "string"},
                },
            },
        },
        "system_architecture": {"type": "string"},
        "materials_and_components": {"type": "array", "items": {"type": "string"}},
        "failure_modes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string"},
                    "effect": {"type": "string"},
                    "mitigation": {"type": "string"},
                },
            },
        },
        "validation_plan": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "hypothesis",
                    "metric",
                    "comparator",
                    "comparator_is_current_practice",
                    "conditions",
                    "sample_size",
                    "sample_size_justification",
                    "success_criterion",
                    "failure_conditions",
                    "limitations",
                ],
                "properties": {
                    "hypothesis": {"type": "string"},
                    "metric": {"type": "string"},
                    "comparator": {"type": "string"},
                    "comparator_is_current_practice": {"type": "boolean"},
                    "conditions": {"type": "string"},
                    "variability_sources": {"type": "string"},
                    "measurement_uncertainty": {"type": "string"},
                    "sample_size": {"type": "string"},
                    "sample_size_justification": {"type": "string"},
                    "success_criterion": {"type": "string"},
                    "failure_conditions": {"type": "string"},
                    "limitations": {"type": "string"},
                    "confidence_impact": {"type": "string"},
                },
            },
        },
        "computational_model_spec": {
            "type": "object",
            "required": ["question", "approach", "parameters", "outputs", "decision_relevance"],
            "properties": {
                "question": {"type": "string"},
                "approach": {"type": "string"},
                "parameters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "value": {"type": "string"},
                            "source": {"type": "string"},
                        },
                    },
                },
                "outputs": {"type": "string"},
                "decision_relevance": {"type": "string"},
            },
        },
        "regulatory_and_commercial": {"type": "string"},
        "response_to_review": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["finding", "action", "detail"],
                "properties": {
                    "finding": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": ["revised", "disagree", "needs_evidence", "accepted_limitation"],
                    },
                    "detail": {"type": "string"},
                },
            },
        },
        "overall_assessment": {
            "type": "object",
            "required": ["verdict", "competitiveness", "biggest_weakness", "what_would_change_mind"],
            "properties": {
                "verdict": {"type": "string", "enum": ["advance", "revise", "terminate"]},
                "competitiveness": {
                    "type": "object",
                    "properties": {
                        k: {"type": "integer", "minimum": 1, "maximum": 5}
                        for k in ("problem", "solution", "reduction_to_practice", "pathway")
                    },
                },
                "biggest_weakness": {"type": "string"},
                "what_would_change_mind": {"type": "string"},
            },
        },
        "evidence_requests": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["source", "query"],
                "properties": {
                    "source": {"type": "string", "enum": ["pubmed", "patents", "maude", "510k"]},
                    "query": {"type": "string"},
                },
            },
        },
    },
}

VALIDATION_CHECKLIST = (
    "Each validation experiment must state: the specific hypothesis; a clinically meaningful metric; a comparator that is the "
    "CURRENT STANDARD OF CARE or the closest existing device used as clinicians actually use it (never a straw man such as an "
    "unsupported pull or 'no device' when a device is standard); realistic operating conditions; sources of variability; "
    "measurement uncertainty; a sample size with a justification (power calculation or a stated precision target), not a "
    "convenience number; failure conditions; a prespecified success criterion; limitations. No safety or efficacy claim "
    "may rest on a bench test or simulation alone. Prefer the experiment that would most change confidence in the concept."
)
FDA_RULES = (
    "FDA evidence rules: MAUDE report counts are NOT incidence (no denominator, under- and duplicate reporting); "
    "use them only as evidence that a failure mode recurs. A recall by one firm with a manufacturing/QA/labelling root "
    "cause is an isolated product defect, not evidence of a broader clinical need, unless the failure recurs across "
    "manufacturers or years (see the recurrence profile)."
)


OPPORTUNITY_INSTRUCTIONS = A.OPPORTUNITY_INSTRUCTIONS


def calibration_text(ctx: Context) -> str:
    return ctx.db.get_state("competition_calibration") or ""


# --- deterministic retrieval -------------------------------------------------------------------
def _store_fda_maude(ctx: Context, r: dict) -> int | None:
    texts = " ".join(t.get("text", "") for t in r.get("mdr_text", []) if t.get("text"))[:2500]
    if not texts:
        return None
    dev = (r.get("device") or [{}])[0]
    key = r.get("mdr_report_key") or r.get("report_number")
    cit = Citation(
        "openfda_maude",
        str(key),
        f"MAUDE report {key}: {dev.get('generic_name') or dev.get('brand_name') or ''}"[:200],
        year=int(str(r.get("date_received", "0"))[:4] or 0) or None,
        url=f"https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfMAUDE/detail.cfm?mdrfoi__id={key}",
        abstract=f"Device: {dev.get('generic_name')} / {dev.get('brand_name')} ({dev.get('manufacturer_d_name')}). "
        f"Event type: {r.get('event_type')}. Narrative: {texts}",
    )
    return store_citation(
        ctx.db, cit, verified=True, note="retrieved directly from openFDA device/event (single report; not incidence)"
    )


def targeted_retrieval(ctx: Context, task: Task, queries: dict[str, list[str]]) -> tuple[list[int], dict[str, Any]]:
    """Run the dossier's targeted searches. Returns new citation ids and a measured summary (exact counts)."""
    src = sources(ctx)
    pubmed, epmc, fda = src["pubmed"], src["europepmc"], src["openfda"]
    cids: list[int] = []
    summary: dict[str, Any] = {
        "pubmed": [],
        "patents": [],
        "maude": [],
        "510k": [],
        "patent_coverage": "Europe PMC patent index (EPO/WIPO/US abstracts); its coverage is sparse "
        "after ~2015, so recent patents are largely MISSING. Not a freedom-to-operate search.",
    }
    for q in queries.get("pubmed", [])[:3]:
        try:
            count, ids = pubmed.search(q, 6, mindate="2010")
            log_search(ctx.db, "pubmed", q, {"retmax": 6}, count, ids, task.id)
            cits, abstracts = pubmed.summaries(ids), pubmed.abstracts(ids)
            for c in cits:
                if c.pmid in abstracts:
                    c.abstract = abstracts[c.pmid]
                    cids.append(
                        store_citation(ctx.db, c, verified=True, note="retrieved directly from PubMed E-utilities")
                    )
            summary["pubmed"].append({"query": q, "hits": count})
        except SourceError as e:
            summary["pubmed"].append({"query": q, "error": str(e)[:100]})
    for q in queries.get("patents", [])[:3]:
        try:
            count, cits = epmc.search(f"({q}) AND SRC:PAT", 6)
            for c in cits:
                c.source = "patent_europepmc"
                if c.abstract:
                    cids.append(
                        store_citation(
                            ctx.db, c, verified=True, note="patent abstract retrieved from Europe PMC (SRC:PAT)"
                        )
                    )
            summary["patents"].append({"query": q, "hits": count, "ids": [c.external_id for c in cits]})
        except SourceError as e:
            summary["patents"].append({"query": q, "error": str(e)[:100]})
    for q in queries.get("maude", [])[:2]:
        prof: dict[str, Any] = {"query": q, "note": "report counts, NOT incidence"}
        try:
            prof["total_reports"], sample = fda.search("event", q, 3)
            prof["by_year"] = {}
            for y in range(2019, 2026):
                prof["by_year"][y], _ = fda.search("event", f"({q}) AND date_received:[{y}0101 TO {y}1231]", 1)
            prof["top_manufacturers"] = [
                (m.get("term"), m.get("count")) for m in fda.count("event", q, "device.manufacturer_d_name.exact", 8)
            ]
            for r in sample:
                cid = _store_fda_maude(ctx, r)
                if cid:
                    cids.append(cid)
        except SourceError as e:
            prof["error"] = str(e)[:100]
        summary["maude"].append(prof)
    for q in queries.get("510k", [])[:2]:
        try:
            n, rows = fda.search("510k", q, 5, sort="decision_date:desc")
            summary["510k"].append(
                {
                    "query": q,
                    "total": n,
                    "devices": [(k.get("k_number"), k.get("device_name"), k.get("applicant")) for k in rows],
                }
            )
            for k in rows:
                if k.get("k_number"):
                    cids.append(
                        store_citation(
                            ctx.db,
                            Citation(
                                "openfda_510k",
                                k["k_number"],
                                f"510(k) {k['k_number']}: {k.get('device_name')}",
                                year=int(str(k.get("decision_date", "0"))[:4] or 0) or None,
                                url=f"https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpmn/pmn.cfm?ID={k['k_number']}",
                                abstract=f"Device: {k.get('device_name')}. Applicant: {k.get('applicant')}. Decision date: "
                                f"{k.get('decision_date')}. Product code: {k.get('product_code')}.",
                            ),
                            verified=True,
                            note="retrieved directly from openFDA device/510k",
                        )
                    )
        except SourceError as e:
            summary["510k"].append({"query": q, "error": str(e)[:100]})
    return list(dict.fromkeys(cids)), summary


def _default_queries(row) -> dict[str, list[str]]:
    d = loads(row["dossier"], {}) or {}
    terms = _key_terms(f"{row['title']} {d.get('problem_statement', '')}", 4)
    q = " AND ".join(f"{t}[tiab]" for t in terms[:3])
    return {"pubmed": [q], "patents": [" AND ".join(terms[:3])]}


def _queries_from_requests(reqs: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in reqs or []:
        out.setdefault(r.get("source", ""), []).append(r.get("query", ""))
    return out


def project_citation_ids(ctx: Context, pid: int) -> list[int]:
    ids: list[int] = []
    for r in ctx.db.all("SELECT citation_ids FROM findings WHERE project_id=? AND citation_ids IS NOT NULL", (pid,)):
        ids += loads(r["citation_ids"], [])
    return list(dict.fromkeys(ids))


def cite_ref(c) -> str:
    return f"PMID {c['pmid']}" if c["pmid"] else f"{c['source']} {c['external_id']}"


# --- stage 5-8: deep dossier (v1) and revision after review (v2+) --------------------------------
def deep_dossier(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {project_id, version, queries?: {pubmed,patents,maude,510k: [..]}, review_task_id?, focus?}"""
    started = time.time()
    p = task.payload
    pid, version = int(p["project_id"]), int(p.get("version", 1))
    row = ctx.db.one("SELECT * FROM projects WHERE id=?", (pid,))
    if row is None:
        raise PermanentTaskError(f"project {pid} not found")
    d = loads(row["dossier"], {}) or {}
    prev = (d.get("deep") or {}).get(str(version - 1)) if version > 1 else None
    queries = (
        p.get("queries")
        or (_queries_from_requests(prev["data"].get("evidence_requests")) if prev else None)
        or _default_queries(row)
    )
    new_ids, measured = targeted_retrieval(ctx, task, queries)
    old_ids = project_citation_ids(ctx, pid)
    all_ids = list(dict.fromkeys(new_ids + old_ids))[:20]  # scoped context: ~20 sources, trimmed abstracts
    cits = (
        ctx.db.all(
            f"SELECT id, source, pmid, external_id, title, abstract, year FROM citations WHERE id IN "
            f"({','.join('?' * len(all_ids))}) AND abstract IS NOT NULL",
            tuple(all_ids),
        )
        if all_ids
        else []
    )
    by_id = {c["id"]: c for c in cits}
    review_txt = ""
    if p.get("review_task_id"):
        rv = ctx.queue.get(p["review_task_id"])
        if rv and rv.result:
            review_txt = "\n".join(
                f"- [{f['severity']}] {f['location']}: {f['issue']} | evidence: {f.get('evidence', '')[:300]}"
                + (f" | suggested: {f['suggested_fix'][:200]}" if f.get("suggested_fix") else "")
                for f in rv.result.get("findings", [])
            )
            review_txt = (
                f"INDEPENDENT REVIEW of version {version - 1} by {rv.result.get('reviewer')} (verdict "
                f"{rv.result.get('verdict')}):\n{review_txt}"
            )
    base = dict(d)
    base.pop("deep", None)
    items = [
        ContextItem(
            f"project:{pid}",
            f"PROJECT {pid}: {row['title']}\nCURRENT DOSSIER (model-generated):\n" + dumps(base)[:10000],
            source="summary",
            essential=True,
        ),
        evidence_item(ctx, pid),
        ContextItem(
            "measured",
            "MEASURED RETRIEVAL (deterministic; counts are exact query results):\n" + dumps(measured)[:5000],
            source="summary",
            essential=True,
        ),
        ContextItem(
            "calibration",
            "COMPETITION CALIBRATION (from past winners):\n" + calibration_text(ctx)[:3000],
            source="summary",
            essential=True,
        ),
    ]
    if prev:
        items.append(
            ContextItem(
                "previous",
                f"YOUR PREVIOUS VERSION {version - 1}:\n" + dumps(prev["data"])[:12000],
                source="summary",
                essential=True,
            )
        )
    if review_txt:
        items.append(ContextItem("review", untrusted("review", review_txt, 12000), source="summary", essential=True))
    if p.get("experiment_feedback"):
        exps = ctx.db.all(
            "SELECT id, fidelity, outcome, hypothesis, analysis FROM experiments WHERE project_id=? AND outcome IS NOT NULL",
            (pid,),
        )
        items.append(
            ContextItem(
                "experiments",
                "EXPERIMENT RESULTS (preregistered; computational = engineering estimate):\n"
                + p["experiment_feedback"]
                + "\n"
                + dumps([dict(e) for e in exps])[:8000],
                source="summary",
                essential=True,
            )
        )
    items += [
        ContextItem(
            f"citation:{c['id']}",
            untrusted(
                f"citation:{c['id']}", f"[{cite_ref(c)}] {c['title']} ({c['year']})\n{(c['abstract'] or '')[:1300]}"
            ),
            source="evidence",
            priority=100 - i,
        )
        for i, c in enumerate(cits)
    ]
    task_txt = (
        "Revise the dossier: respond to EVERY review finding in response_to_review (revised / disagree with "
        "reason / needs_evidence / accepted_limitation), fix the experiments, and reassess the claims and the "
        "verdict honestly."
        if review_txt
        else "Redesign the dossier in response to the experiment results: update the architecture selection, "
        "requirements and critical assumptions; do not defend a contradicted mechanism."
        if p.get("experiment_feedback")
        else "Build the deep dossier (brief stages 3-6) for this candidate."
    ) + (f" Focus: {p['focus']}" if p.get("focus") else "")
    prompt = (
        f"{task_txt} Everything you need is in this prompt: answer directly, do not run shell commands or open files. "
        f"You are a skeptical senior biomedical engineer preparing a JHU CBID competition entry for an "
        "undergraduate team (bench proof of concept needed before the proposal deadline, about 7 weeks). "
        "need_validation: separate verified facts (status 'verified' REQUIRES citation_id + an EXACT verbatim quote "
        "from that source; it is machine-checked and downgraded if wrong), inferences, hypotheses and unknowns. "
        "Do not confuse disease prevalence with the addressable population for this device. closest_alternatives: "
        "real commercial products, patents (cite the patent citation_id when one is provided), academic prototypes "
        "and current practice; say exactly how the concept differs and whether that difference matters clinically. "
        "solution_architectures: at least three genuinely DIFFERENT working principles for the need (not variants of the "
        "current concept, and not only incremental add-ons to an existing device); mark one selected, others challenger or "
        "rejected, each with its key risk and whether it adds a new failure path; the selection must follow from evidence. "
        "Label each architecture's origin; look deliberately for mechanisms transferred from adjacent industries "
        "(e.g. automotive, aerospace, packaging, consumer electronics, textiles, microfluidics), emerging research, and new "
        "combinations of established technologies. An incremental modification of an existing device may be selected only "
        "with a substantial, demonstrable clinical advantage stated. "
        "Search deliberately for alternative sensing/measurement mechanisms, under-used physical or biological "
        "phenomena and ways to simplify or replace the clinical workflow; for every architecture name the closest "
        "documented commercial product, academic prototype or patent (prior_art_citation_id when supplied) and the "
        "technical difference. Novel-sounding is not a merit: an architecture without a prior-art comparison is flagged. "
        "closest_alternatives.adequately_solves = true if that alternative already solves the need adequately. "
        f"{L.CRITICAL_ASSUMPTIONS_INSTRUCTIONS} "
        f"{OPPORTUNITY_INSTRUCTIONS} decisive_experiment: the cheapest, fastest "
        "experiment that could validate OR invalidate the core mechanism, with cost/duration estimates and the result "
        "that would kill the concept. "
        f"{FDA_RULES} {VALIDATION_CHECKLIST} engineering_requirements: quantitative targets with their basis. "
        "computational_model_spec: one deterministic calculation or simulation that a short Python script (numpy/scipy) "
        "could run to inform a design decision, with parameter values and their sources (label assumed values). "
        "overall_assessment.verdict: 'terminate' if the need is not real, is already solved, or cannot be shown at the "
        "bench in time; do not favour the concept because work was already invested. evidence_requests: the 2-5 most "
        "decision-relevant follow-up searches (pubmed query syntax; patents as keywords; maude/510k as openFDA search "
        'strings, e.g. device.generic_name:"gastrostomy" AND mdr_text.text:"dislodged").'
    )
    out = call_model(
        ctx,
        task,
        prompt,
        items=items,
        schema=DEEP_SCHEMA,
        role=task.role or "biomedical_engineering",
        checkpoint=f"deep:{version}",
    )
    data = out.result.data
    verified, downgraded = _verify_claims(ctx, task, pid, data, by_id, out.provider)
    # opportunity-v2: criterion-specific evidence, checked against the sources supplied to this call (verified=1 only)
    opp = A.opportunity_v2(data.get("opportunity_assessment"), A.verified_citations(ctx, list(by_id)), data)
    for a in data.get("solution_architectures", []):  # novelty is not merit: unsupported claims are flagged
        if a.get("origin") in ("new_principle", "emerging_research") and not (
            a.get("closest_prior_art") or a.get("prior_art_citation_id")
        ):
            a["novelty_flag"] = "no documented prior-art comparison: novelty unsubstantiated"
    d.setdefault("deep", {})[str(version)] = {
        "data": data,
        "by": out.provider,
        "task": task.id,
        "at": now(),
        "measured": measured,
        "verified_claims": verified,
        "downgraded_claims": downgraded,
        "review_task_id": p.get("review_task_id"),
        "opportunity": opp,
    }
    with ctx.db.tx():
        ctx.db.execute("UPDATE projects SET dossier=?, updated_at=? WHERE id=?", (dumps(d), now(), pid))
    L.store_assumptions(ctx, pid, data.get("critical_assumptions", []), f"dossier_v{version}")
    L.artifacts_from_dossier(ctx, pid, version, data)
    if opp:
        A.record_assessment(ctx, pid, "opportunity", opp, f"dossier_v{version}", task.id)
    ready = A.update_readiness(ctx, pid, f"dossier_v{version}", task.id)
    path = write_deep_md(ctx, pid)
    _log_work(
        ctx,
        task,
        f"campaign: deep dossier v{version}",
        started,
        1,
        f"project {pid}: {data['overall_assessment']['verdict']}; {verified} verified, {downgraded} downgraded",
    )
    return {
        "project_id": pid,
        "version": version,
        "provider": out.provider,
        "verdict": data["overall_assessment"]["verdict"],
        "verified_claims": verified,
        "downgraded_claims": downgraded,
        "new_citations": len(new_ids),
        "file": path,
        "opportunity": opp and opp["score"],
        "readiness": ready["score"],
        "deliverable": {
            "status": "validated" if opp and opp["complete"] else "invalid",
            "note": f"schema-valid dossier; quotes machine-checked ({verified} verified, {downgraded} downgraded); "
            + (
                f"opportunity-v2 complete, {opp['uncertain_criteria']} criteria uncertain"
                if opp and opp["complete"]
                else "opportunity assessment incomplete"
            ),
        },
    }


def _verify_claims(ctx: Context, task: Task, pid: int, data: dict, by_id: dict, provider: str) -> tuple[int, int]:
    ok = bad = 0
    for key in NEED_KEYS:
        for c in data["need_validation"].get(key, []):
            if c.get("status") != "verified":
                continue
            src = by_id.get(c.get("citation_id"))
            if src and quote_supported(c.get("quote", ""), f"{src['title']} {src['abstract']}"):
                ok += 1
                ctx.db.execute(
                    "INSERT INTO findings(project_id,task_id,statement,evidence_level,citation_ids,quantitative,"
                    "provider,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        pid,
                        task.id,
                        f"[{key}] {c['statement']}"[:2000],
                        "verified_source",
                        dumps([src["id"]]),
                        dumps({"quote": c["quote"]}),
                        provider,
                        now(),
                    ),
                )
            else:
                bad += 1
                c["status"] = "hypothesis"
                c["statement"] = A.clean_claim_label(c.get("statement", ""))  # free text must not still say 'verified'
                c["verification"] = "downgraded: quote not found verbatim in the cited source"
    return ok, bad


def write_deep_md(ctx: Context, pid: int) -> str:
    row = ctx.db.one("SELECT title, dossier FROM projects WHERE id=?", (pid,))
    d = loads(row["dossier"], {}) or {}
    out_dir = ctx.settings.root / campaign_dir(ctx) / "dossiers"
    out_dir.mkdir(parents=True, exist_ok=True)
    md = [
        f"# Project {pid}: {row['title']}",
        "",
        A.score_line(ctx, pid),
        "",
        "Model-generated analysis. Claims marked **verified** were machine-checked as verbatim quotes from the cited "
        "source; everything else is inference, hypothesis or unknown, as labelled.",
        "",
    ]
    for v, entry in sorted((d.get("deep") or {}).items(), key=lambda kv: int(kv[0])):
        x = entry["data"]
        oa = x["overall_assessment"]
        md += [
            f"## Version {v} (by {entry['by']}, task {entry['task']})",
            f"**Verdict: {oa['verdict']}** | competitiveness {oa.get('competitiveness')} | verified claims "
            f"{entry['verified_claims']}, downgraded {entry['downgraded_claims']}",
            f"- Biggest weakness: {oa['biggest_weakness']}",
            f"- What would change our mind: {oa['what_would_change_mind']}",
            "",
            "### Need validation",
        ]
        for k in NEED_KEYS:
            for c in x["need_validation"].get(k, []):
                tag = c["status"] + (f", cit {c.get('citation_id')}" if c.get("citation_id") else "")
                stmt = c["statement"] if c["status"] == "verified" else A.clean_claim_label(c["statement"])
                md.append(
                    f"- *{k}* ({tag}): {stmt}" + (f' — "{c["quote"][:200]}"' if c["status"] == "verified" else "")
                )
        md += ["", "### Closest alternatives"] + [
            f"- **{a['name']}** ({a['kind']}{', cit ' + str(a['citation_id']) if a.get('citation_id') else ''}): {a['how_concept_differs']} "
            f"— clinically meaningful: {a['clinically_meaningful']}. {a.get('rationale', '')}"
            for a in x["closest_alternatives"]
        ]
        if x.get("solution_architectures"):
            md += ["", "### Solution architectures considered"] + [
                f"- **{a['name']}** [{a.get('status', '?')}{', ' + a['origin'] if a.get('origin') else ''}"
                f"{' from ' + a['source_domain'] if a.get('source_domain') else ''}]: {a['principle']} — key risk: {a['key_risk']}"
                + (f"; new failure path: {a['adds_new_failure_path']}" if a.get("adds_new_failure_path") else "")
                + (f" ({a['rationale']})" if a.get("rationale") else "")
                for a in x["solution_architectures"]
            ]
        if entry.get("opportunity"):
            o = entry["opportunity"]
            md += [
                "",
                f"### Research opportunity score: {o['score']} / 100 ({o.get('method', 'opportunity-v1')}; separate from "
                "competition readiness)",
            ] + [
                f"- {k}: {c['score']}/5 ({c['basis']}"
                + (
                    f", claimed {c['claimed_basis']} {c['claimed_score']}"
                    if c.get("claimed_basis") and (c["claimed_basis"] != c["basis"] or c.get("clipped"))
                    else ""
                )
                + f", uncertainty {c.get('uncertainty')}{', UNCERTAIN' if c.get('uncertain') else ''}"
                + (f"; rejected evidence: {c['rejected_evidence'][:3]}" if c.get("rejected_evidence") else "")
                + ")"
                for k, c in o["criteria"].items()
            ]
        if x.get("decisive_experiment"):
            de = x["decisive_experiment"]
            md += [
                "",
                f"### Decisive experiment (proposed, not executed)\n{de['question']} — {de['method']} "
                f"(cost {de.get('est_cost_usd', '?')}, {de.get('est_duration_days', '?')} days). Validates if: {de['validates_if']}. "
                f"Invalidates if: {de['invalidates_if']}",
            ]
        md += [
            "",
            f"Differentiation: {x['differentiation_assessment']}",
            f"Patent coverage: {x.get('patent_coverage_note', '')}",
            f"FDA evidence: {x['fda_evidence_interpretation']}",
            "",
            "### Engineering requirements",
        ]
        md += [f"- {r['requirement']}: {r['target']} (basis: {r['basis']})" for r in x["engineering_requirements"]]
        if x.get("system_architecture"):
            md += ["", f"Architecture: {x['system_architecture']}"]
        if x.get("failure_modes"):
            md += ["", "### Failure modes"] + [
                f"- {f.get('mode')}: {f.get('effect')} → {f.get('mitigation')}" for f in x["failure_modes"]
            ]
        md += ["", "### Validation plan (proposed, not executed)"]
        for e in x["validation_plan"]:
            md.append(
                f"- **H:** {e['hypothesis']}\n  - metric: {e['metric']}; comparator: {e['comparator']} (current practice: "
                f"{e['comparator_is_current_practice']}); conditions: {e['conditions']}\n  - n: {e['sample_size']} "
                f"({e['sample_size_justification']}); success: {e['success_criterion']}; failure: {e['failure_conditions']}\n"
                f"  - variability: {e.get('variability_sources', '')}; uncertainty: {e.get('measurement_uncertainty', '')}; "
                f"limitations: {e['limitations']}"
            )
        cm = x["computational_model_spec"]
        md += [
            "",
            f"### Computational model spec\n{cm['question']} — {cm['approach']}. Outputs: {cm['outputs']}. "
            f"Decision relevance: {cm['decision_relevance']}",
        ]
        if x.get("regulatory_and_commercial"):
            md += ["", f"Regulatory/commercial: {x['regulatory_and_commercial']}"]
        if x.get("response_to_review"):
            md += ["", "### Response to independent review"] + [
                f"- [{r['action']}] {r['finding'][:200]} → {r['detail']}" for r in x["response_to_review"]
            ]
        md += [
            "",
            f"Measured retrieval: `{dumps({k: v for k, v in entry['measured'].items() if k != 'patent_coverage'})[:1500]}`",
            "",
        ]
    path = out_dir / f"project_{pid}.md"
    path.write_text("\n".join(md) + "\n")
    return str(path.relative_to(ctx.settings.root))


def deep_review_material(ctx: Context, pid: int, version: int) -> str:
    """Reviewer context: the dossier plus the deterministic evidence pack (exact quotes, surrounding passages, source
    ids/URLs, machine-check results, limiting evidence). Replaces the 700-character abstract heads that hid 40 of 76
    verified quotes from reviewers (audit 2026-12-12)."""
    row = ctx.db.one("SELECT title, dossier FROM projects WHERE id=?", (pid,))
    d = loads(row["dossier"], {}) or {}
    entry = d["deep"][str(version)]
    pack, _ = A.review_evidence_pack(ctx, entry["data"], max_chars=60000, pid=pid)
    body, cut = dossier_for_review(entry["data"])
    note = (
        f"NOTE: sections shortened for length (marked in place): {', '.join(cut)}."
        if cut
        else "All dossier sections included in full."
    )
    return (
        f"PROJECT {pid}: {row['title']} — deep dossier version {version} by {entry['by']}\n{note}\n"
        f"{body}\n\nMEASURED RETRIEVAL:\n{dumps(entry['measured'])[:2500]}\n\n{pack}"
    )


def dossier_for_review(data: dict, budget: int = 42000) -> tuple[str, list[str]]:
    """Every dossier section reaches the reviewer. Quotes and verification records of cited claims are dropped here
    because the evidence pack carries them in full; if the rest still exceeds the budget, the largest sections are
    shortened IN PLACE with an explicit marker (never silently cut off at the end, audit 2026-12-12 night)."""
    d = json.loads(json.dumps(data))
    for cl in (d.get("need_validation") or {}).values():
        for c in cl or []:
            if c.get("citation_id"):
                c.pop("quote", None)
                c.pop("verification", None)
                c["quote_in_evidence_pack"] = True
    parts = {k: dumps(v) for k, v in d.items()}
    cut: list[str] = []
    while sum(len(k) + len(v) + 6 for k, v in parts.items()) > budget:
        k = max(parts, key=lambda x: len(parts[x]))
        excess = sum(len(x) + len(y) + 6 for x, y in parts.items()) - budget
        keep = max(400, len(parts[k]) - excess - 200)
        if keep >= len(parts[k]):
            break
        parts[k] = (
            parts[k][:keep] + f" ...[SECTION {k} SHORTENED FOR LENGTH: {len(parts[k]) - keep} characters omitted]"
        )
        cut.append(k)
    return "{" + ", ".join(f'"{k}": {v}' for k, v in parts.items()) + "}", sorted(set(cut))


def machine_verified_quotes(ctx: Context, pid: int, version: int) -> dict[str, list[str]]:
    d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)) or "{}", {}) or {}
    _, machine = A.review_evidence_pack(ctx, d["deep"][str(version)]["data"], pid=pid)
    return {str(k): v for k, v in machine.items()}


REVIEW_CRITERIA = [
    "The need is real and specific: who/where/how often are supported by the cited sources; prevalence is not confused with the addressable population",
    "MAUDE/recall evidence is not used as incidence; isolated single-firm product defects are not presented as a broad clinical need",
    "Closest alternatives (commercial products, patents, practice) are credible and the claimed differentiation is clinically meaningful, not cosmetic",
    "Each experiment uses current practice or the closest existing device as comparator (no straw man), realistic conditions, a justified sample size, prespecified success criteria and appropriate endpoints",
    "No safety or efficacy claim rests only on bench tests or simulation; every quantitative claim is sourced or labelled as an assumption",
    "The verdict follows from the evidence; state plainly if the candidate is not competitive for the CBID rubric (problem, solution, reduction to practice, pathway)",
    "Quotation verification is not interpretation: set each finding's category (unsupported_interpretation, context_unavailable, "
    "fabricated_quote, method, other). A quote whose passage is an EXCERPT or omitted is context_unavailable, never fabricated",
]


# --- stage 9: comparative evaluation -------------------------------------------------------------
COMPARE_SCHEMA = {
    "type": "object",
    "required": ["ranking", "portfolio_verdict", "eliminated"],
    "properties": {
        "ranking": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "project_id",
                    "rank",
                    "rationale",
                    "competitive_now",
                    "key_uncertainty",
                    "next_experiment",
                ],
                "properties": {
                    "project_id": {"type": "integer"},
                    "rank": {"type": "integer"},
                    "rationale": {"type": "string"},
                    "competitive_now": {"type": "boolean"},
                    "key_uncertainty": {"type": "string"},
                    "next_experiment": {"type": "string"},
                },
            },
        },
        "eliminated": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"project_id": {"type": "integer"}, "reason": {"type": "string"}},
            },
        },
        "portfolio_verdict": {"type": "string"},
        "what_is_missing": {"type": "array", "items": {"type": "string"}},
    },
}


def campaign_compare(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {project_ids}. One model call across all latest dossiers; deterministic facts supplied."""
    started = time.time()
    lines = []
    for pid in task.payload["project_ids"]:
        row = ctx.db.one("SELECT id, title, score, dossier FROM projects WHERE id=?", (pid,))
        d = loads(row["dossier"], {}) or {}
        deep = d.get("deep") or {}
        if not deep:
            continue
        v = max(deep, key=int)
        x = deep[v]["data"]
        rv = review_for(ctx, pid)
        lines.append(
            dumps(
                {
                    "project_id": pid,
                    "title": row["title"],
                    "independent_score": row["score"],
                    "dossier_version": v,
                    "verified_claims_total": ctx.db.scalar(
                        "SELECT count(*) FROM findings WHERE project_id=? AND evidence_level='verified_source'",
                        (pid,),
                        0,
                    ),
                    "assessment": x["overall_assessment"],
                    "differentiation": x["differentiation_assessment"][:800],
                    "alternatives": [
                        (a["name"], a["kind"], a["clinically_meaningful"]) for a in x["closest_alternatives"]
                    ][:6],
                    "validation": [
                        (e["hypothesis"][:200], e["comparator"][:150], e["sample_size"]) for e in x["validation_plan"]
                    ][:3],
                    "review": rv,
                    "unresolved_review_items": [
                        r["finding"][:160]
                        for r in x.get("response_to_review", [])
                        if r["action"] in ("disagree", "needs_evidence")
                    ],
                }
            )
        )
    if len(lines) < 2:
        raise PermanentTaskError("fewer than two deep dossiers to compare")
    prompt = (
        "Compare these biomedical-engineering candidates for the JHU CBID competition (rubric: problem, solution, reduction "
        "to practice, pathway; 25% each; past winners had specific procedure-level problems, clinical mentors, working "
        "prototypes). Rank them. competitive_now = would plausibly reach the finals as it stands. Eliminate candidates "
        "whose need is weak, already solved, or untestable in time, with the reason. If NONE is genuinely competitive, "
        "say so in portfolio_verdict and list what is missing. Do not prefer a project because more work was invested.\n"
        + calibration_text(ctx)[:2000]
    )
    item = ContextItem("candidates", untrusted("candidates", "\n".join(lines), 60000), source="summary", essential=True)
    out = call_model(
        ctx, task, prompt, items=[item], schema=COMPARE_SCHEMA, role="research_director", checkpoint="compare"
    )
    data = out.result.data | {
        "by": out.provider,
        "at": now(),
        "key": ctx.db.scalar("SELECT idempotency_key FROM tasks WHERE id=?", (task.id,)),
    }
    ctx.db.set_state("campaign:compare", dumps(data))
    ctx.db.set_state(f"compare_history:{data['key']}", dumps(data))  # later comparisons never erase earlier ones
    from . import strategy as S

    S.decisions_from_compare(ctx, data, data["key"])  # decisions take effect at once (also for re-comparisons)
    _log_work(ctx, task, "campaign: comparative evaluation", started, 1, f"{len(lines)} candidates")
    return {
        "provider": out.provider,
        "ranking": [r["project_id"] for r in sorted(data["ranking"], key=lambda r: r["rank"])],
    }


def review_for(ctx: Context, pid: int) -> dict | None:
    r = ctx.db.one(
        "SELECT result FROM tasks WHERE kind='cross_review' AND idempotency_key LIKE ? AND status='succeeded' "
        "ORDER BY finished_at DESC LIMIT 1",
        (f"campaign:review:{pid}:%",),
    )
    if not r:
        return None
    res = loads(r["result"], {}) or {}
    return {
        "verdict": res.get("verdict"),
        "reviewer": res.get("reviewer"),
        "major": [f["issue"][:200] for f in res.get("findings", []) if f.get("severity") in ("critical", "major")][:5],
    }


# --- computational experiments (model writes, sandbox executes, results recorded) -----------------
COMPUTE_SCHEMA = {
    "type": "object",
    "required": ["script", "assumptions", "limitations", "interpretation_guide"],
    "properties": {
        "script": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "limitations": {"type": "array", "items": {"type": "string"}},
        "interpretation_guide": {"type": "string"},
    },
}
from ..sandbox import check_script, run_sandboxed, validate_results  # noqa: E402 (analysis-script sandbox; not a model path)


def engineering_compute(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {project_id}. Codex writes a deterministic analysis script for the dossier's computational model spec;
    it is statically checked and executed in a sandbox; code, output and assumptions are preserved."""
    started = time.time()
    pid = int(task.payload["project_id"])
    row = ctx.db.one("SELECT title, dossier FROM projects WHERE id=?", (pid,))
    d = loads(row["dossier"], {}) or {}
    deep = d.get("deep") or {}
    if not deep:
        raise PermanentTaskError("no deep dossier")
    x = deep[max(deep, key=int)]["data"]
    spec = {"model": x["computational_model_spec"], "requirements": x["engineering_requirements"]}
    workdir = ctx.settings.root / "prototypes" / "campaign" / f"project_{pid}"
    workdir.mkdir(parents=True, exist_ok=True)
    feedback = task.payload.get("feedback", "")
    prompt = (
        f"Write ONE self-contained Python 3 script for project '{row['title']}' that performs the computational "
        "analysis specified below (parameter sweep / sensitivity analysis / mechanical, fluid or signal model as "
        "appropriate). Rules: imports only from math, statistics, json, csv, itertools, functools, random, numpy, "
        "scipy, matplotlib (Agg backend); no file paths other than plain file names in the current directory; no "
        "network, os, sys, subprocess, eval/exec; deterministic (fix any random seed); finishes in under 2 minutes. "
        "Write results to 'results.json' (inputs, outputs, and which design targets pass) and optionally one PNG "
        "figure; print a short human-readable summary. Every parameter needs a comment with its source or "
        "'ASSUMED'. This is an engineering estimate, not evidence of clinical safety or efficacy." + feedback
    )
    out = call_model(
        ctx,
        task,
        prompt,
        items=[ContextItem("spec", "SPEC:\n" + dumps(spec)[:12000], source="summary", essential=True)],
        schema=COMPUTE_SCHEMA,
        role="computational_experimentation",
        checkpoint="compute",
    )
    data = out.result.data
    problems = check_script(data["script"])
    (workdir / "model.py").write_text(data["script"])
    result: dict[str, Any] = {
        "project_id": pid,
        "provider": out.provider,
        "static_check": problems or "passed",
        "dir": str(workdir.relative_to(ctx.settings.root)),
    }
    valid, why, results_json = False, "not executed: static check failed: " + "; ".join(problems), None
    if not problems:
        run = run_sandboxed(ctx.settings.root, workdir)  # OS-isolated; fresh run directory; fails closed
        result |= {"run": {k: v for k, v in run.items() if k != "stdout"}, "stdout_tail": run["stdout"][-3000:]}
        valid, why, results_json = validate_results(run)
        if run["status"] == "isolation_unavailable":
            why = run["stderr"]
            ctx.db.audit("sandbox", "isolation_unavailable", f"task:{task.id}", detail=run["stderr"][:300])
        result["results_json"] = results_json if valid else None
        if run.get("run_dir"):
            (Path(run["run_dir"]) / "run_log.txt").write_text(
                f"exit {run['exit_code']} status {run['status']} in {run['seconds']}s\nvalidation: {why}\n"
                f"--- stdout ---\n{run['stdout']}\n--- stderr ---\n{run['stderr']}\n"
            )
            result["run_dir"] = str(Path(run["run_dir"]).relative_to(ctx.settings.root))
    result["validation"] = why
    result["deliverable"] = {
        "status": "validated" if valid else ("blocked" if "isolation" in why else "invalid"),
        "note": why,
    }
    (workdir / "README.md").write_text(
        f"# Computational experiment: project {pid} — {row['title']}\n\nWritten by {out.provider} (model); executed under OS "
        f"isolation (namespaces, read-only minimal filesystem, no network, no capabilities, CPU/memory/time/output limits).\n"
        f"Status: {'VALIDATED' if valid else 'NOT VALIDATED'}: {why}\nRun directory (fresh per run): `{result.get('run_dir', 'none')}`\n\n"
        f"Reproduce: `prototypes/.venv-sci/bin/python -I model.py` in a copy of the run directory.\n\n## Question\n{spec['model']['question']}\n\n"
        "## Assumptions\n"
        + "\n".join(f"- {a}" for a in data["assumptions"])
        + "\n\n## Limitations\n"
        + "\n".join(f"- {a}" for a in data["limitations"])
        + f"\n\n## Interpretation\n{data['interpretation_guide']}\n\n"
        "An engineering estimate only. It does not establish clinical safety or efficacy.\n"
    )
    executed_ok = valid  # completed = fresh, valid results from an isolated run (not merely exit code 0)
    ctx.db.execute(
        "INSERT INTO experiments(project_id,name,hypothesis,method,code_path,params,results,limitations,status,"
        "created_at,updated_at,validated,validation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            pid,
            f"Computational model: {spec['model']['question'][:180]}",
            spec["model"]["decision_relevance"][:1000],
            spec["model"]["approach"][:1000],
            str((workdir / "model.py").relative_to(ctx.settings.root)),
            dumps(spec["model"].get("parameters")),
            dumps({k: result.get(k) for k in ("results_json", "stdout_tail", "static_check", "dir", "run_dir")}),
            dumps(data["limitations"]),
            "completed" if executed_ok else "failed",
            now(),
            now(),
            int(valid),
            why[:500],
        ),
    )
    result["readiness"] = A.update_readiness(ctx, pid, "experiment", task.id)["score"]
    _log_work(
        ctx,
        task,
        "campaign: computational experiment",
        started,
        int(executed_ok),
        f"project {pid}: " + ("validated" if executed_ok else f"not validated ({why[:100]})"),
    )
    return result


# --- planner ----------------------------------------------------------------------------------------
def _reviews_last_24h(ctx: Context) -> int:
    return ctx.db.scalar("SELECT count(*) FROM tasks WHERE kind='cross_review' AND created_at>=?", (now() - 86400,), 0)


def portfolio(ctx: Context) -> list[int]:
    from .strategy import blocked_projects

    st = loads(ctx.db.get_state("campaign") or "{}", {})
    blocked = blocked_projects(ctx)  # terminated/suspended concepts are not re-investigated without new evidence
    ids = [p for p in st.get("carryover", []) if p not in blocked]
    run = st.get("run")
    eliminated = set(st.get("eliminated", [])) | blocked
    screened_at = (
        ctx.db.scalar(
            "SELECT finished_at FROM tasks WHERE idempotency_key=? AND status='succeeded'", (f"funnel:{run}:screen",)
        )
        if run
        else None
    )
    # a run already judged by a comparison is closed: blocked slots are NOT refilled with that run's weaker, undeveloped
    # concepts (director, 2026-12-12 night: no rehabilitation of weak historical concepts); new candidates come from new discovery
    closed = run_closed(ctx, run)
    developed = (
        ctx.db.scalar(
            "SELECT count(*) FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? AND p.dossier LIKE '%\"deep\"%'",
            (run,),
            0,
        )
        if run
        else 0
    )
    if run and screened_at:
        # preliminary selection: research opportunity first (where assessed), legacy score as tie-break / fallback
        scored = sorted(
            ctx.db.all(
                "SELECT p.id, p.score, p.score_breakdown FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? "
                "AND p.score IS NOT NULL",
                (run,),
            ),
            key=lambda r: (
                -(latest_opportunity(ctx, r["id"]) if latest_opportunity(ctx, r["id"]) is not None else -1),
                -(r["score"] or 0),
            ),
        )
        for r in scored:
            if r["id"] in eliminated:
                continue
            if len(ids) >= len(st.get("carryover", [])) + int(st.get("new_deep", 5)):
                break
            if _latest_version(ctx, r["id"]) == 0 and (closed or developed >= 2 * int(st.get("new_deep", 5))):
                continue  # closed run, or the run's refill budget for gate-failed / blocked slots is used up
            if (loads(r["score_breakdown"], {}) or {}).get("recommendation") != "terminate" and r["id"] not in ids:
                ids.append(r["id"])
    return [i for i in ids if i not in eliminated]


def run_closed(ctx: Context, run: str | None) -> bool:
    """A discovery run is closed once a comparative evaluation finished after its screening."""
    screened_at = (
        ctx.db.scalar(
            "SELECT finished_at FROM tasks WHERE idempotency_key=? AND status='succeeded'", (f"funnel:{run}:screen",)
        )
        if run
        else None
    )
    if not screened_at:
        return False
    mine = {
        r["id"] for r in ctx.db.all("SELECT p.id FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=?", (run,))
    }
    return any(
        mine & set(loads(r["payload"], {}).get("project_ids", []))
        for r in ctx.db.all(  # only a comparison OF this run
            "SELECT payload FROM tasks WHERE kind='campaign_compare' AND status='succeeded' AND finished_at>?",
            (screened_at,),
        )
    )


def _latest_version(ctx: Context, pid: int) -> int:
    d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)) or "{}", {}) or {}
    return max((int(k) for k in (d.get("deep") or {})), default=0)


def plan_campaign(ctx: Context, add, active) -> None:
    """Deterministic campaign planner; called by director.plan_next when a campaign is active."""
    from . import strategy as S

    S.sync_decisions(ctx)  # director-approved proposals take effect before planning
    st = loads(ctx.db.get_state("campaign") or "{}", {})
    queries = st.get("queries", {})
    pids = portfolio(ctx)
    scores = (
        {
            r["id"]: (r["score"] or 0)
            for r in ctx.db.all(
                f"SELECT id, score FROM projects WHERE id IN ({','.join('?' * len(pids))})", tuple(pids)
            )
        }
        if pids
        else {}
    )
    carry = set(st.get("carryover", []))
    # director allocation (~70% new needs / ~20% existing): new candidates first, then by score
    # research investment follows opportunity quality where assessed, else the readiness score (director, 2026-12-12)
    pids.sort(
        key=lambda i: (
            i in carry,
            -(latest_opportunity(ctx, i) if latest_opportunity(ctx, i) is not None else scores.get(i, 0)),
        )
    )
    bump = lambda pid: 0 if pid in carry else 6
    cap = int(ctx.policy.get("review.max_reviews_per_day")) if ctx.policy else 10
    all_revised = True
    # iterative research loop for projects with ranked critical assumptions (replaces the fixed v1->review->v2 stages);
    # projects are served in order of expected research value, with a diversity floor (measured allocation)
    loop_pids = [pid for pid in pids if _latest_version(ctx, pid) >= 1 and L.loop_capable(ctx, pid)]
    for pid in L.allocation(ctx, loop_pids, slots=len(loop_pids)):
        L.plan_project(ctx, add, pid)
    for pid in pids:
        if pid in loop_pids:
            continue
        v = _latest_version(ctx, pid)
        if v == 0:
            all_revised = False
            add(
                TaskSpec(
                    "deep_dossier",
                    f"Deep dossier v1: project {pid}",
                    role="biomedical_engineering",
                    priority=56 + bump(pid),
                    payload={
                        "project_id": pid,
                        "version": 1,
                        **({"queries": queries[str(pid)]} if str(pid) in queries else {}),
                        **({"focus": st.get("focus", {}).get(str(pid))} if st.get("focus", {}).get(str(pid)) else {}),
                    },
                    idempotency_key=f"campaign:deep:{pid}:v1",
                    project_id=pid,
                    max_attempts=2,
                )
            )
            continue
        if v == 1:
            all_revised = False
            rkey = f"campaign:review:{pid}:v1"
            rv = ctx.db.one("SELECT id, status FROM tasks WHERE idempotency_key=?", (rkey,))
            if rv is None:
                if _reviews_last_24h(ctx) < cap:
                    d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)), {})
                    add(
                        TaskSpec(
                            "cross_review",
                            f"Adversarial review: project {pid} deep dossier v1",
                            role="scientific_critic",
                            priority=48 + bump(pid),
                            payload={
                                "implementer": d["deep"]["1"]["by"],
                                "subject": f"deep dossier v1 of project {pid}",
                                "text": deep_review_material(ctx, pid, 1),
                                "criteria": REVIEW_CRITERIA,
                                "machine_verified": machine_verified_quotes(ctx, pid, 1),
                            },
                            idempotency_key=rkey,
                            project_id=pid,
                            max_attempts=2,
                        )
                    )
                continue
            if rv["status"] == "succeeded":
                add(
                    TaskSpec(
                        "deep_dossier",
                        f"Revise dossier after review: project {pid}",
                        role="biomedical_engineering",
                        priority=47 + bump(pid),
                        payload={
                            "project_id": pid,
                            "version": 2,
                            "review_task_id": rv["id"],
                            **(
                                {"focus": st.get("focus", {}).get(str(pid))}
                                if st.get("focus", {}).get(str(pid))
                                else {}
                            ),
                        },
                        idempotency_key=f"campaign:deep:{pid}:v2",
                        project_id=pid,
                        max_attempts=2,
                    )
                )
    # backlog: high-impact outputs whose automatic review was skipped by the daily cap (e.g. a finalist feasibility analysis)
    from .review import enqueue_required_review

    for r in ctx.db.all("SELECT DISTINCT task_id FROM gateway_events WHERE event='review_skipped_budget'"):
        if _reviews_last_24h(ctx) >= cap:
            break
        if not ctx.db.one("SELECT 1 FROM tasks WHERE idempotency_key=?", (f"review:{r['task_id']}",)):
            t = ctx.queue.get(r["task_id"])
            if t and t.status == "succeeded":
                enqueue_required_review(ctx, t)
    cmp_now = loads(ctx.db.get_state("campaign:compare") or "null", None)
    if cmp_now:  # new discovery first (within the per-pass task limit), then the reassessment of historical concepts
        S.decisions_from_compare(ctx, cmp_now, S.compare_source(ctx, cmp_now))
        maybe_open_discovery(ctx, add, st, cmp_now, S.compare_source(ctx, cmp_now))
        st = loads(ctx.db.get_state("campaign") or "{}", {})
    plan_reassessment(ctx, add, cap)
    busy = active(
        (
            "deep_dossier",
            "cross_review",
            "funnel_screen",
            "concept_develop",
            "score_projects",
            "experiment_design",
            "experiment_run",
            "experiment_analysis",
        )
    )
    if not pids and not busy:  # e.g. every candidate blocked: the strategic layer still decides what comes next
        cmp0 = loads(ctx.db.get_state("campaign:compare") or "null", None)
        if cmp0:
            plan_strategy(ctx, add, st, cmp0, S.compare_source(ctx, cmp0), cap)
        return
    if not pids or not all_revised or busy:
        return
    done = [
        p
        for p in pids
        if _latest_version(ctx, p) >= 2
        or ctx.db.scalar("SELECT count(*) FROM experiments WHERE project_id=? AND outcome IS NOT NULL", (p,), 0)
    ]
    ckey = f"campaign:compare:{st['id']}" if st.get("id") else "campaign:compare:v1"
    if st.get("discovery_decision"):  # each discovery run gets its own comparison
        ckey += f":{st.get('run')}"
    compared = [
        set(loads(r["payload"], {}).get("project_ids", []))
        for r in ctx.db.all(
            "SELECT payload FROM tasks WHERE kind='campaign_compare' AND status IN ('succeeded','pending','running')"
        )
    ]
    new_set = not any(set(done) <= c for c in compared)  # never re-compare the same candidates (bounded loop) ...
    last_cmp = (
        ctx.db.scalar("SELECT max(finished_at) FROM tasks WHERE kind='campaign_compare' AND status='succeeded'") or 0
    )
    n_cmp = ctx.db.scalar(
        "SELECT count(*) FROM tasks WHERE kind='campaign_compare' AND idempotency_key LIKE ?", (ckey + "%",), 0
    )
    if (
        not new_set
        and n_cmp
        and n_cmp < 4
        and ctx.db.scalar(  # ... unless experiments produced new evidence since (max 3 re-compares)
            f"SELECT count(*) FROM experiments WHERE outcome IS NOT NULL AND updated_at>? AND project_id IN ({','.join('?' * len(done))})",
            (last_cmp, *done),
            0,
        )
    ):
        new_set, ckey = True, f"{ckey}:r{n_cmp}"
    if len(done) >= 2 and new_set and not ctx.db.one("SELECT 1 FROM tasks WHERE idempotency_key=?", (ckey,)):
        add(
            TaskSpec(
                "campaign_compare",
                "Comparative evaluation of revised candidates",
                role="research_director",
                priority=45,
                payload={"project_ids": done},
                idempotency_key=ckey,
                max_attempts=2,
            )
        )
        return
    cmp_ = loads(ctx.db.get_state("campaign:compare") or "null", None)
    if cmp_:
        plan_strategy(ctx, add, st, cmp_, ckey, cap)


def plan_strategy(ctx: Context, add, st: dict, cmp_: dict, ckey: str, cap: int) -> None:
    """Strategic layer after a comparison (audit 2026-12-12): decisions -> compute for survivors -> reassess reviews that
    lacked citation context -> new discovery direction when the portfolio is exhausted. Never ends with zero work
    while a productive direction exists."""
    from . import strategy as S

    src = (
        S.compare_source(ctx, cmp_)
        if (cmp_.get("key") or ctx.db.one("SELECT 1 FROM tasks WHERE kind='campaign_compare' AND status='succeeded'"))
        else ckey
    )  # tied to the comparison that produced them
    S.decisions_from_compare(ctx, cmp_, src)
    blocked = S.blocked_projects(ctx)
    eliminated = {e.get("project_id") for e in cmp_.get("eliminated", [])}
    top = [
        r["project_id"]
        for r in sorted(cmp_["ranking"], key=lambda r: r["rank"])
        if r["project_id"] not in eliminated and r["project_id"] not in blocked
    ][:3]
    for pid in (
        top if st.get("compute_survivors", True) else []
    ):  # pilot: survivors get a decision; the director funds work
        add(
            TaskSpec(
                "engineering_compute",
                f"Computational experiment: project {pid}",
                role="computational_experimentation",
                priority=44,
                payload={"project_id": pid},
                idempotency_key=f"campaign:compute:{pid}:v1",
                project_id=pid,
                max_attempts=2,
            )
        )
    plan_reassessment(ctx, add, cap)
    # exhausted portfolio -> the next productive direction (deterministic; informed by recorded failures)
    maybe_open_discovery(ctx, add, st, cmp_, src)


def maybe_open_discovery(ctx: Context, add, st: dict, cmp_: dict, src: str) -> None:
    """Exhausted portfolio -> the next discovery run. One direction per comparison (idempotent per source), never while
    the previous discovery run is still open. Planned before (not after) pending reassessment reviews: new clinical
    opportunities are not held back by the rehabilitation of historical concepts (director, 2026-12-12 night)."""
    from . import strategy as S

    if (not st.get("discovery_decision") or run_closed(ctx, st.get("run"))) and S.portfolio_exhausted(
        ctx, portfolio(ctx), cmp_
    ):
        new_st = S.open_discovery_direction(ctx, st, cmp_, src)
        if new_st:
            plan_funnel_for(ctx, add, new_st)


def plan_reassessment(ctx: Context, add, cap: int) -> None:
    """Projects suspended because their review lacked citation context: re-review each with the evidence pack, then ONE
    re-comparison of the reassessed and kept projects of that comparison. Planned on every pass, independent of the
    main flow and of later comparisons (keyed on the stored decisions, not on the latest comparison state)."""
    rows = ctx.db.all(
        "SELECT project_id, source FROM research_decisions WHERE decision='suspend' AND status='applied' "
        "AND source LIKE 'campaign:compare:%' AND source NOT LIKE '%:reassess' ORDER BY id"
    )
    by_src: dict[str, list[int]] = {}
    for r in rows:  # corrections of a comparison's decisions are reassessed together with that comparison's suspends
        by_src.setdefault(r["source"].removesuffix(":context_correction"), []).append(r["project_id"])
    for src, reassess in by_src.items():
        pending = False
        for pid in reassess:
            v = _latest_version(ctx, pid)
            if not v:
                continue
            key = f"campaign:review:{pid}:v{v}:pack"
            row = ctx.db.one("SELECT status FROM tasks WHERE idempotency_key=?", (key,))
            if row is None:
                pending = True
                if _reviews_last_24h(ctx) < cap:
                    d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)), {})
                    add(
                        TaskSpec(
                            "cross_review",
                            f"Reassessment review (evidence pack): project {pid} v{v}",
                            role="scientific_critic",
                            priority=50,
                            payload={
                                "implementer": d["deep"][str(v)]["by"],
                                "subject": f"deep dossier v{v} of project {pid}",
                                "text": deep_review_material(ctx, pid, v),
                                "criteria": REVIEW_CRITERIA,
                                "machine_verified": machine_verified_quotes(ctx, pid, v),
                            },
                            idempotency_key=key,
                            project_id=pid,
                            max_attempts=2,
                        )
                    )
            elif row["status"] in ("pending", "running", "awaiting_approval"):
                pending = True
        if pending:
            continue
        kept = [
            r["project_id"]
            for r in ctx.db.all(
                "SELECT project_id FROM research_decisions WHERE source=? AND decision IN "
                "('revise','advance') AND project_id IS NOT NULL",
                (src,),
            )
        ]
        rkey = f"{src}:reassess"
        ids = list(dict.fromkeys(kept + reassess))
        if len(ids) >= 2 and not ctx.db.one("SELECT 1 FROM tasks WHERE idempotency_key=?", (rkey,)):
            add(
                TaskSpec(
                    "campaign_compare",
                    "Comparative re-evaluation after evidence-pack reviews",
                    role="research_director",
                    priority=45,
                    payload={"project_ids": ids, "source": rkey},
                    idempotency_key=rkey,
                    max_attempts=2,
                )
            )


def plan_funnel_for(ctx: Context, add, st: dict) -> None:
    from .director import plan_funnel

    plan_funnel(
        ctx,
        add,
        run=st["run"],
        stop_after_scoring=True,
        harvest_payload=st.get("harvest", {}),
        screen_payload=st.get("screen", {}),
    )


# --- reporting ------------------------------------------------------------------------------------
def campaign_metrics(ctx: Context) -> dict[str, Any]:
    st = loads(ctx.db.get_state("campaign") or "{}", {})
    t0 = st.get("started_at", now() - 86400)
    q = lambda sql, args=(): ctx.db.scalar(sql, args, 0)
    return {
        "since": time.strftime("%Y-%m-%d %H:%M", time.localtime(t0)),
        "model_invocations": q("SELECT count(*) FROM provider_executions WHERE started_at>=?", (t0,)),
        "by_provider": {
            r["provider"]: r["n"]
            for r in ctx.db.all(
                "SELECT provider, count(*) n FROM provider_executions WHERE started_at>=? GROUP BY provider", (t0,)
            )
        },
        "failed_invocations": q(
            "SELECT count(*) FROM provider_executions WHERE started_at>=? AND outcome!='ok'", (t0,)
        ),
        "provider_seconds": round(
            q("SELECT COALESCE(sum(duration_s),0) FROM provider_executions WHERE started_at>=?", (t0,)) or 0
        ),
        "tasks_succeeded": q("SELECT count(*) FROM tasks WHERE finished_at>=? AND status='succeeded'", (t0,)),
        "tasks_failed": q("SELECT count(*) FROM tasks WHERE updated_at>=? AND status='failed'", (t0,)),
        "tasks_retried": q("SELECT count(*) FROM tasks WHERE updated_at>=? AND attempts>1", (t0,)),
        "tasks_pending": q("SELECT count(*) FROM tasks WHERE status IN ('pending','running')"),
        "needs_harvested": q("SELECT count(*) FROM needs WHERE created_at>=?", (t0,)),
        "deep_dossiers": q(
            "SELECT count(*) FROM tasks WHERE kind='deep_dossier' AND status='succeeded' AND finished_at>=?", (t0,)
        ),
        "reviews": q(
            "SELECT count(*) FROM tasks WHERE kind='cross_review' AND status='succeeded' AND finished_at>=?", (t0,)
        ),
        "verified_findings": q(
            "SELECT count(*) FROM findings WHERE evidence_level='verified_source' AND created_at>=?", (t0,)
        ),
        "experiments_executed": q("SELECT count(*) FROM experiments WHERE status='completed' AND created_at>=?", (t0,)),
        "experiments_validated": q("SELECT count(*) FROM experiments WHERE validated=1 AND created_at>=?", (t0,)),
        # executed != validated: tasks that ran to completion vs research deliverables that passed validation
        "deliverables_validated": q(
            "SELECT count(*) FROM tasks WHERE finished_at>=? AND status='succeeded' AND deliverable_status='validated'",
            (t0,),
        ),
        "succeeded_without_validated_deliverable": q(
            "SELECT count(*) FROM tasks WHERE finished_at>=? AND status='succeeded' "
            "AND deliverable_status IN ('invalid','blocked','unvalidated')",
            (t0,),
        ),
        "research_wall_s": round(
            q("SELECT COALESCE(sum(wall_s),0) FROM work_log WHERE category='research' AND created_at>=?", (t0,)) or 0
        ),
        "infrastructure_wall_s": round(
            q("SELECT COALESCE(sum(wall_s),0) FROM work_log WHERE category='infrastructure' AND created_at>=?", (t0,))
            or 0
        ),
        # internal ceilings vs what the providers actually did (rate limits are tracked separately from our own caps)
        "invocations_by_lane": {
            ln: int(
                q("SELECT COALESCE(sum(amount),0) FROM resource_usage WHERE kind=? AND ts>=?", (f"lane:{ln}", t0)) or 0
            )
            for ln in ("research", "review", "interactive", "audit")
        },
        "provider_outcomes": {
            f"{r['provider']}:{r['outcome']}": r["n"]
            for r in ctx.db.all(
                "SELECT provider, outcome, count(*) n FROM provider_executions WHERE started_at>=? GROUP BY provider, outcome",
                (t0,),
            )
        },
        "provider_rate_limited": q(
            "SELECT count(*) FROM provider_executions WHERE started_at>=? AND outcome='usage_limit'", (t0,)
        ),
        "internal_budget_blocks": q(
            "SELECT count(*) FROM gateway_events WHERE event='budget_blocked' AND ts>=?", (t0,)
        ),
        "lane_blocks": q("SELECT count(*) FROM gateway_events WHERE event='lane_blocked' AND ts>=?", (t0,)),
    }


def progress_text(ctx: Context) -> str:
    m = campaign_metrics(ctx)
    st = loads(ctx.db.get_state("campaign") or "{}", {}) or {}
    status = {
        "active": "ACTIVE",
        "resource_blocked": "ACTIVE, temporarily RESOURCE-BLOCKED (waiting for model capacity; "
        "deterministic work continues)",
        "completed": "COMPLETED",
    }.get(st.get("status", "active"), st.get("status", "active"))
    since = st.get("started_at", now() - 86400)
    q1 = lambda sql: ctx.db.scalar(sql, (since,), 0)
    progress = (
        f"Progress: uncertainties resolved {q1("SELECT count(*) FROM assumptions WHERE status IN ('validated','refuted') AND updated_at>=?")}; "
        f"hypotheses tested {q1('SELECT count(*) FROM experiments WHERE outcome IS NOT NULL AND updated_at>=?')}; "
        f"design decisions {q1('SELECT count(*) FROM design_decisions WHERE kind IS NOT NULL AND created_at>=?')}; "
        f"portfolio decisions {q1('SELECT count(*) FROM research_decisions WHERE created_at>=?')}"
    )
    lines = [
        f"{campaign_label(ctx)} campaign [{status}] ({time.strftime('%H:%M')})",
        progress,
        f"Calls {m['model_invocations']} ({m['by_provider']}), failed {m['failed_invocations']}; tasks ok {m['tasks_succeeded']}, "
        f"failed {m['tasks_failed']}, pending {m['tasks_pending']}",
        f"Needs harvested {m['needs_harvested']}; deep dossiers {m['deep_dossiers']}; reviews {m['reviews']}; "
        f"verified findings +{m['verified_findings']}; experiments validated {m['experiments_validated']}; deliverables validated "
        f"{m['deliverables_validated']} (succeeded but not validated: {m['succeeded_without_validated_deliverable']})",
    ]
    for r in ctx.db.all(
        "SELECT id, title, dossier FROM projects WHERE dossier LIKE '%\"deep\"%' ORDER BY updated_at DESC LIMIT 8"
    ):
        d = loads(r["dossier"], {}) or {}
        v = max(d.get("deep", {"0": None}), key=int)
        oa = d["deep"][v]["data"]["overall_assessment"]
        o, rd = A.latest_assessment(ctx, r["id"], "opportunity"), A.latest_assessment(ctx, r["id"], "readiness")
        lines.append(
            f"- P{r['id']} v{v} {oa['verdict']}: {r['title'][:50]} | opportunity {o['score'] if o else '-'} · "
            f"readiness {rd['score'] if rd else '-'} | weakness: {oa['biggest_weakness'][:70]}"
        )
    cmp_ = loads(ctx.db.get_state("campaign:compare") or "null", None)
    if cmp_:
        lines.append(
            "Ranking: " + ", ".join(f"P{r['project_id']}" for r in sorted(cmp_["ranking"], key=lambda r: r["rank"]))
        )
    blk = ctx.db.all(
        "SELECT kind, error FROM tasks WHERE status='failed' AND updated_at>=? LIMIT 3",
        (loads(ctx.db.get_state("campaign") or "{}", {}).get("started_at", 0),),
    )
    if blk:
        lines.append("Failures: " + "; ".join(f"{b['kind']}: {(b['error'] or '')[:60]}" for b in blk))
    return "\n".join(lines)[:3800]


def write_morning_report(ctx: Context) -> str:
    """Morning deliverable (brief section 15), assembled from persisted data only."""
    root = ctx.settings.root
    out = root / campaign_dir(ctx)
    out.mkdir(parents=True, exist_ok=True)
    st = loads(ctx.db.get_state("campaign") or "{}", {})
    m = campaign_metrics(ctx)
    cmp_ = loads(ctx.db.get_state("campaign:compare") or "null", None)
    pids = portfolio(ctx)
    md = [
        f"# {campaign_label(ctx)} research campaign: report ({st.get('status', 'active')})",
        "",
        f"Generated {time.strftime('%Y-%m-%d %H:%M')} from the task database (counts and rankings are queried, not written by a model). "
        "Model-generated analyses are labelled; only machine-checked quotes count as verified evidence.",
        "",
        "## 1. Executive summary",
    ]
    md += L.progress_md(ctx, st.get("started_at", now() - 86400)) + [""]
    if cmp_:
        md.append(f"**Comparative verdict ({cmp_['by']}, model judgement):** {cmp_['portfolio_verdict']}")
        md += [f"- Missing: {x}" for x in cmp_.get("what_is_missing", [])]
    else:
        md.append(
            "The comparative evaluation has not run yet (it needs at least two revised dossiers). See the portfolio status below."
        )
    md += ["", "## 2. Competition benchmark"]
    md.append(
        "See `competition_benchmark.md` (documented vs assumed, practical lessons)."
        if (out / "competition_benchmark.md").exists()
        else "See `competition_intelligence.md` (51 official past winners; ~15 with public detail)."
    )
    if (out / "clinical_mentors.md").exists():
        md.append(
            "Clinical mentorship: shortlist, outreach drafts (not sent; need director approval) and a non-leading interview "
            "guide in `clinical_mentors.md`."
        )
    # 3. opportunity database
    md += ["", "## 3. Clinical opportunity database"]
    for r in ctx.db.all("SELECT run, stage, count(*) n FROM needs GROUP BY run, stage ORDER BY run, stage"):
        md.append(f"- run {r['run']}: {r['stage']} = {r['n']}")
    csv_path = out / "clinical_needs.csv"
    import csv as _csv

    with csv_path.open("w", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow(
            [
                "need_id",
                "run",
                "setting",
                "lane",
                "stage",
                "screen_score",
                "det_score",
                "need_statement",
                "verbatim_source",
                "source",
                "project_id",
            ]
        )
        for r in ctx.db.all("SELECT * FROM needs WHERE stage!='pool' ORDER BY run, screen_score DESC"):
            sc = loads(r["screen"], {}) or {}
            w.writerow(
                [
                    r["id"],
                    r["run"],
                    r["setting"],
                    r["source_type"],
                    r["stage"],
                    r["screen_score"],
                    r["det_score"],
                    sc.get("need_statement", ""),
                    r["statement"],
                    r["source_ref"],
                    r["project_id"],
                ]
            )
    md.append(f"Full table: `{csv_path.name}` (every longlisted need with source, screening decision and status).")
    # 4. portfolio
    md += ["", "## 4. Ranked candidate portfolio"]
    order = [r["project_id"] for r in sorted(cmp_["ranking"], key=lambda r: r["rank"])] if cmp_ else pids
    rank_info = {r["project_id"]: r for r in (cmp_ or {}).get("ranking", [])}
    elim = {e.get("project_id"): e.get("reason") for e in (cmp_ or {}).get("eliminated", [])}
    for pid in order + [p for p in pids if p not in order]:
        row = ctx.db.one("SELECT title, score, dossier FROM projects WHERE id=?", (pid,))
        if not row:
            continue
        d = loads(row["dossier"], {}) or {}
        deep = d.get("deep") or {}
        v = max(deep, key=int) if deep else None
        md.append(f"### P{pid}: {row['title']}")
        md.append(
            f"{A.score_line(ctx, pid, row['score'])} · dossier version {v or 'none'} · verified findings "
            f"{ctx.db.scalar('SELECT count(*) FROM findings WHERE project_id=? AND evidence_level=?', (pid, 'verified_source'), 0)}"
            + (f" · **eliminated:** {elim[pid]}" if pid in elim else "")
        )
        if pid in rank_info:
            ri = rank_info[pid]
            md.append(f"- Rank {ri['rank']}, competitive now: {ri['competitive_now']}. {ri['rationale']}")
            md.append(f"- Key uncertainty: {ri['key_uncertainty']} · next experiment: {ri['next_experiment']}")
        if v:
            oa = deep[v]["data"]["overall_assessment"]
            md.append(
                f"- Dossier verdict: {oa['verdict']}; competitiveness {oa.get('competitiveness')}; biggest weakness: {oa['biggest_weakness']}"
            )
            md.append(f"- Differentiation: {deep[v]['data']['differentiation_assessment'][:500]}")
        md.append(f"- Full dossier: `dossiers/project_{pid}.md`")
    # 5. engineering
    md += ["", "## 5. Engineering deliverables (executed computations only)"]
    exps = ctx.db.all(
        "SELECT project_id, name, status, code_path, results, validated FROM experiments WHERE created_at>=? ORDER BY id",
        (st.get("started_at", 0),),
    )
    md += [
        f"- P{e['project_id']} [{e['status']}, {'VALIDATED' if e['validated'] else 'not validated'}] {e['name']} — code `{e['code_path']}`; "
        f"output: `{((loads(e['results'], {}) or {}).get('stdout_tail') or '')[-300:].strip()}`"
        for e in exps
    ] or ["- none yet"]
    extra = (
        sorted((root / "prototypes" / "campaign").glob("*/README.md"))
        if (root / "prototypes" / "campaign").is_dir()
        else []
    )
    md += [f"- See `{p.relative_to(root)}`" for p in extra]
    # 6. reviews
    md += ["", "## 6. Independent review results"]
    for r in ctx.db.all(
        "SELECT idempotency_key k, result FROM tasks WHERE kind='cross_review' AND status='succeeded' AND finished_at>=? "
        "ORDER BY finished_at",
        (st.get("started_at", 0),),
    ):
        res = loads(r["result"], {}) or {}
        md.append(
            f"- `{r['k']}`: {res.get('verdict')} by {res.get('reviewer')}, {res.get('n_findings')} findings ({res.get('report')})"
        )
    for pid in pids:
        d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)) or "{}", {}) or {}
        v2 = (d.get("deep") or {}).get("2")
        if v2:
            un = [x for x in v2["data"].get("response_to_review", []) if x["action"] in ("disagree", "needs_evidence")]
            md.append(
                f"- P{pid} revision: {len(v2['data'].get('response_to_review', []))} findings answered; unresolved: "
                + ("; ".join(f"[{x['action']}] {x['finding'][:100]}" for x in un) or "none")
            )
    # 7. resources
    md += ["", "## 7. Resource and reliability report", "```", json.dumps(m, indent=1), "```"]
    fails = ctx.db.all(
        "SELECT id, kind, error FROM tasks WHERE status='failed' AND updated_at>=?", (st.get("started_at", 0),)
    )
    md += [f"- failed task {f['id']} ({f['kind']}): {(f['error'] or '')[:160]}" for f in fails]
    # 8. decisions
    from .strategy import decisions_md

    md += ["", "## 8. Research decisions (persistent; consequential ones wait for director approval)"] + decisions_md(
        ctx
    )
    md += ["", "## 8b. Director decision queue"]
    md += [f"- approval #{x.id} [{x.action_type}] {x.summary}" for x in ctx.approvals.pending()]
    md += [f"- {x}" for x in st.get("director_questions", [])]
    # 9. backlog
    md += ["", "## 9. Next research campaign (backlog from evidence requests and unresolved review items)"]
    for pid in pids:
        d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)) or "{}", {}) or {}
        deep = d.get("deep") or {}
        if deep:
            x = deep[max(deep, key=int)]["data"]
            for e in x.get("evidence_requests", [])[:3]:
                md.append(f"- P{pid}: search {e['source']}: `{e['query'][:140]}`")
            if x["validation_plan"]:
                md.append(f"- P{pid}: run bench test — {x['validation_plan'][0]['hypothesis'][:160]}")
    pend = ctx.db.all(
        "SELECT kind, title FROM tasks WHERE status IN ('pending','running','awaiting_approval') LIMIT 20"
    )
    md += [f"- queued: {t['kind']}: {t['title'][:120]}" for t in pend]
    path = out / "MORNING_REPORT.md"
    path.write_text("\n".join(md) + "\n")
    return str(path.relative_to(root))


def prepare_bounded_campaign(
    ctx: Context,
    campaign_id: str,
    kill_gate_queries: list[str] | tuple[str, ...] = (),
    kill_gate_project: int | None = None,
) -> dict:
    """Bounded campaign continuing the previous campaign's lineage with small, decisive stage sizes.
    Changes NO budget: every gateway ceiling stays as configured. Idempotent per campaign_id.
    Each kill-gate query becomes a zero-model-call literature retrieval (a cheap test of a fundamental assumption)."""
    old = loads(ctx.db.get_state("campaign") or "{}", {})
    if old.get("id") == campaign_id:
        return old
    st = {
        "id": campaign_id,
        "name": "Pilot",
        "dir": f"research/campaign/{campaign_id}",
        "carryover": list(old.get("carryover", [])),
        "run": old.get("run", "f3"),
        "eliminated": old.get("eliminated", []),
        "queries": {},
        "focus": {},
        "harvest": {"settings": "broad", "longlist": 60, "per_query": 25},
        "screen": {"screened": 24, "concepts": 6},
        "new_deep": 3,
        "max_experiments_per_project": 2,
        "max_discovery_runs": 1,
        "compute_survivors": False,
        "allocation": {"new_needs": 0.75, "existing": 0.15, "infrastructure": 0.1},
        "previous_campaign": old.get("id"),
        "started_at": now(),
        "status": "prepared",
    }
    ctx.db.set_state(f"campaign_archive:{old.get('id', 'previous')}", dumps(old))
    ctx.db.set_state("campaign", dumps(st))
    pid = (
        kill_gate_project
        if kill_gate_project and ctx.db.one("SELECT 1 FROM projects WHERE id=?", (kill_gate_project,))
        else None
    )
    for i, query in enumerate(kill_gate_queries):
        ctx.queue.enqueue(
            TaskSpec(
                "literature_search",
                f"Kill gate {i + 1}: {query[:80]} (retrieval only)",
                priority=58,
                payload={"query": query, "max_results": 40, "with_abstracts": True},
                idempotency_key=f"{campaign_id}:killgate:{i}",
                project_id=pid,
                max_attempts=2,
            ),
            requested_by="director",
        )
    ctx.db.audit("director", "campaign.pilot_prepared", campaign_id, previous=old.get("id"))
    return st


def run_campaign(
    ctx: Context, hours: float, update_every_h: float = 2.0, chunk_s: float = 1800, idle_wait_s: float = 300
) -> dict:
    """Bounded campaign driver: plan -> run (bounded) -> wait for provider capacity -> repeat; periodic Telegram
    updates via the notifications queue; morning report at the end. Supervised-mode compatible (every run bounded)."""
    import signal

    from ..app import build_scheduler
    from ..scheduler import SchedulerLock
    from .director import plan_next

    sched = build_scheduler(ctx)
    terminate = {"flag": False}

    def _stop(signum, _frame):  # only a real signal ends the campaign; the scheduler's own stop (e.g. budget) does not
        terminate["flag"] = True
        sched.stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    lock = SchedulerLock(ctx.settings.root / "state" / "scheduler.lock")
    if not lock.acquire():
        raise RuntimeError("another scheduler holds the lock")
    prev_lane = os.environ.get("CBID_LANE")
    os.environ["CBID_LANE"] = "research"  # this process is the authorized campaign: its calls use the research lane
    end = time.time() + hours * 3600

    def _status(value: str) -> None:
        cur = loads(ctx.db.get_state("campaign") or "{}", {})
        cur.update({"status": value, "status_at": now()})
        ctx.db.set_state("campaign", dumps(cur))

    try:  # forecast before launching (deterministic; never blocks the campaign)
        rep = capacity_report(ctx, window_h=hours)
        cdir = ctx.settings.root / campaign_dir(ctx)
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "capacity_forecast.md").write_text(capacity_md(rep))
        ctx.db.audit("campaign", "capacity_forecast", None, binding=rep["binding_budget"], fits=rep["forecast"]["fits"])
    except Exception as e:
        ctx.db.audit("campaign", "capacity_forecast_failed", None, error=str(e)[:200])
    st = loads(ctx.db.get_state("campaign") or "{}", {})
    st.update({"driver_pid": os.getpid(), "ends_at": end, "status": "active"})
    ctx.db.set_state("campaign", dumps(st))
    next_update = time.time() + update_every_h * 3600
    cycles = 0
    try:
        while time.time() < end and not terminate["flag"]:
            cycles += 1
            sched.stop_event.clear()  # a budget/provider stop pauses one run, not the campaign
            created = plan_next(ctx, max_new=6)
            s = sched.run(duration_s=min(chunk_s, max(60, end - time.time())), holds_lock=True)
            ctx.db.audit(
                "campaign",
                "cycle",
                None,
                cycle=cycles,
                planned=len(created),
                ran=len(s.task_ids),
                stopped=s.stopped_reason,
            )
            blocked = bool(
                ctx.db.scalar("SELECT 1 FROM gateway_events WHERE event='budget_blocked' AND ts>=?", (now() - chunk_s,))
            ) and bool(ctx.db.scalar("SELECT 1 FROM tasks WHERE status='pending' AND not_before>?", (now(),)))
            _status("resource_blocked" if blocked else "active")
            if time.time() >= next_update:
                ctx.db.execute(
                    "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                    ("campaign_update", progress_text(ctx), f"campaign-update:{int(time.time() // 3600)}", now()),
                )
                next_update += update_every_h * 3600
            if (not created and not s.task_ids) or s.stopped_reason == "stop requested":
                sched.stop_event.clear()
                for _ in range(int(idle_wait_s)):  # wait for provider/budget capacity or deferred tasks
                    if terminate["flag"] or time.time() >= end:
                        break
                    time.sleep(1)  # waiting for provider/budget capacity or deferred tasks
    finally:
        lock.release()
        _status("completed" if time.time() >= end else "stopped")
        if prev_lane is None:
            os.environ.pop("CBID_LANE", None)
        else:
            os.environ["CBID_LANE"] = prev_lane
        path = write_morning_report(ctx)
        final = time.time() >= end
        ctx.db.execute(
            "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
            (
                "campaign_morning" if final else "campaign_checkpoint",
                progress_text(ctx)
                + (
                    f"\nFull report: {path}"
                    if final
                    else f"\nDriver stopped by signal before its end time: a checkpoint, NOT a completed campaign. "
                    f"Interim report: {path}"
                ),
                f"campaign-{'morning' if final else 'checkpoint'}:{int(end)}:{int(time.time())}",
                now(),
            ),
        )
    return {"cycles": cycles, "report": path}


# --- research opportunity score (separate from the competition-readiness score) ------------------------
OPPORTUNITY_WEIGHTS = {
    "clinical_importance": 25,
    "novelty_differentiation": 25,
    "engineering_feasibility": 20,
    "validation_feasibility": 15,
    "commercial_adoption": 10,
    "resource_access": 5,
}
OPPORTUNITY_CAP = {"verified": 5, "inference": 4, "assumption": 2}  # no credit for unsupported speculation


def latest_opportunity(ctx, pid: int) -> float | None:
    a = A.latest_assessment(ctx, pid, "opportunity")
    if a:
        return a["score"]
    d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)) or "{}", {}) or {}
    for v in sorted((d.get("deep") or {}), key=int, reverse=True):
        o = d["deep"][v].get("opportunity")
        if o:
            return o["score"]
    return None


def opportunity_score(assessment: dict | None, verified_ids: set[int] | None = None) -> dict | None:
    """Deterministic 0-100 score from model ratings. A 'verified' basis counts only if it cites at least one
    machine-verified source; otherwise it is treated as inference. Ratings above the basis cap are clipped."""
    if not assessment:
        return None
    total, detail = 0.0, {}
    for k, w in OPPORTUNITY_WEIGHTS.items():
        c = assessment.get(k) or {"score": 1, "basis": "assumption"}
        basis = c.get("basis", "assumption")
        if basis == "verified" and not (set(c.get("citation_ids") or []) & (verified_ids or set())):
            basis = "inference"
        s = min(int(c.get("score", 1)), OPPORTUNITY_CAP.get(basis, 2))
        detail[k] = {
            "score": s,
            "basis": basis,
            "uncertainty": c.get("uncertainty"),
            "clipped": s < int(c.get("score", 1)),
        }
        total += w * (s - 1) / 4
    return {"score": round(total, 2), "criteria": detail}


# --- capacity audit and forecast -------------------------------------------------------------------
# rough per-campaign workload model: model calls a planned task kind needs (deterministic stages need none)
_CALLS_PER_KIND = {
    "deep_dossier": 1,
    "cross_review": 1,
    "campaign_compare": 1,
    "engineering_compute": 1,
    "concept_develop": 1,
    "score_projects": 1,
    "funnel_screen": 2,
}


def capacity_report(ctx: Context, window_h: float = 8.0) -> dict[str, Any]:
    """All internal ceilings side by side, 24h usage, the binding budget and a forecast for the planned workload.
    Estimated tokens, provider-reported tokens, cached tokens, calls and provider seconds are kept separate."""
    pol, st_ = ctx.policy, ctx.settings
    t, day = now(), 86400
    use = lambda k, since=t - day: ctx.db.usage_since(k, since)
    ceil = {
        "invocations": int(pol.get("invocations.max_per_day")),
        "est_input_tokens": int(pol.get("context.max_input_tokens_est_per_day")),
        "provider_seconds": float(st_.get("budgets.max_provider_seconds_per_day", 14400)),
        "reviews": int(pol.get("review.max_reviews_per_day")),
    }
    used = {
        "invocations": use("invocation"),
        "est_input_tokens": use("est_input_tokens"),
        "provider_seconds": use("seconds"),
        "reviews": _reviews_last_24h(ctx),
    }
    # usage that rolls out of the 24h window before the forecast window ends
    frees = {
        "invocations": use("invocation") - ctx.db.usage_since("invocation", t - day + window_h * 3600),
        "est_input_tokens": use("est_input_tokens") - ctx.db.usage_since("est_input_tokens", t - day + window_h * 3600),
        "provider_seconds": use("seconds") - ctx.db.usage_since("seconds", t - day + window_h * 3600),
        "reviews": ctx.db.scalar(
            "SELECT count(*) FROM tasks WHERE kind='cross_review' AND created_at>=? AND created_at<?",
            (t - day, t - day + window_h * 3600),
            0,
        ),
    }
    # per-purpose observed costs (last 7 days)
    cost: dict[str, dict] = {}
    for r in ctx.db.all(
        "SELECT purpose, count(*) n, avg(est_input_tokens) tok FROM context_manifests WHERE outcome='invoked' "
        "AND created_at>=? GROUP BY purpose",
        (t - 7 * day,),
    ):
        cost[r["purpose"]] = {"n": r["n"], "est_tokens": round(r["tok"] or 0)}
    for r in ctx.db.all(
        "SELECT purpose, provider, avg(duration_s) s FROM provider_executions WHERE outcome='ok' AND started_at>=? "
        "GROUP BY purpose, provider",
        (t - 7 * day,),
    ):
        cost.setdefault(r["purpose"], {}).setdefault("seconds", {})[r["provider"]] = round(r["s"] or 0)
    avg_tok = sum(c.get("est_tokens", 0) * c.get("n", 0) for c in cost.values()) / max(
        1, sum(c.get("n", 0) for c in cost.values())
    )
    secs = [s for c in cost.values() for s in (c.get("seconds") or {}).values()]
    avg_s = sum(secs) / len(secs) if secs else 120
    # forecast: pending model tasks + what the campaign planner will still add
    st = loads(ctx.db.get_state("campaign") or "{}", {}) or {}
    pending = {
        r["kind"]: r["n"]
        for r in ctx.db.all("SELECT kind, count(*) n FROM tasks WHERE status IN ('pending','running') GROUP BY kind")
    }
    planned = dict(pending)
    pids = portfolio(ctx) if st else []
    pend_by = {
        (r["project_id"], r["kind"]): r["n"]
        for r in ctx.db.all(
            "SELECT project_id, kind, count(*) n FROM tasks WHERE status IN ('pending','running') GROUP BY project_id, kind"
        )
    }
    for pid in pids:  # still to come per candidate: review of v1 and the v2 revision (minus what is already queued)
        v = _latest_version(ctx, pid)
        planned["cross_review"] = planned.get("cross_review", 0) + max(
            0, (1 if v < 2 else 0) - pend_by.get((pid, "cross_review"), 0)
        )
        planned["deep_dossier"] = planned.get("deep_dossier", 0) + max(0, 2 - v - pend_by.get((pid, "deep_dossier"), 0))
    planned["campaign_compare"] = planned.get("campaign_compare", 0) + 1
    planned["engineering_compute"] = planned.get("engineering_compute", 0) + 3
    f_calls = sum(_CALLS_PER_KIND.get(k, 0) * n for k, n in planned.items())
    f_tok = sum(_CALLS_PER_KIND.get(k, 0) * n * cost.get(k, {}).get("est_tokens", avg_tok) for k, n in planned.items())
    f_sec = sum(
        _CALLS_PER_KIND.get(k, 0) * n * max((cost.get(k, {}).get("seconds") or {"x": avg_s}).values())
        for k, n in planned.items()
    )
    need = {
        "invocations": f_calls,
        "est_input_tokens": f_tok,
        "provider_seconds": f_sec,
        "reviews": planned.get("cross_review", 0),
    }
    avail = {k: ceil[k] - used[k] + frees.get(k, 0) for k in ceil}
    calls_allowed = {
        "invocations": avail["invocations"],
        "est_input_tokens": avail["est_input_tokens"] / max(avg_tok, 1),
        "provider_seconds": avail["provider_seconds"] / max(avg_s, 1),
    }
    binding = min(calls_allowed, key=calls_allowed.get)
    lane_cap = max(1, ceil["invocations"] - int(pol.get("lanes.reserve_for_research")))
    issues = []
    if ceil["est_input_tokens"] / ceil["invocations"] < avg_tok:
        issues.append(
            f"est-token ceiling allows {ceil['est_input_tokens'] / ceil['invocations']:.0f}/call on average, below the observed "
            f"{avg_tok:.0f}: tokens bind before calls"
        )
    if ceil["provider_seconds"] / ceil["invocations"] < avg_s:
        issues.append(
            f"provider-seconds ceiling allows {ceil['provider_seconds'] / ceil['invocations']:.0f}s/call, below the observed "
            f"{avg_s:.0f}s: time binds before calls"
        )
    longest = max(secs, default=0)
    if longest > 0.8 * int(pol.get("duration.max_task_seconds")):
        issues.append(f"slowest purpose averages {longest:.0f}s, close to duration.max_task_seconds")
    if need["reviews"] > ceil["reviews"] - used["reviews"]:
        issues.append(f"forecast needs {need['reviews']} reviews, only {ceil['reviews'] - used['reviews']} left in 24h")
    short = {k: round(need[k] - avail[k]) for k in need if need[k] > avail[k]}
    return {
        "ceilings": ceil,
        "used_24h": {k: round(v) for k, v in used.items()},
        "frees_within_window": {k: round(v) for k, v in frees.items()},
        "available_in_window": {k: round(v) for k, v in avail.items()},
        "other_limits": {
            "max_per_task": pol.get("invocations.max_per_task"),
            "max_concurrent": pol.get("invocations.max_concurrent"),
            "max_input_tokens_est_per_call": pol.get("context.max_input_tokens_est"),
            "max_task_seconds": pol.get("duration.max_task_seconds"),
            "interactive_plus_audit_cap": lane_cap,
            "reserved_for_research": pol.get("lanes.reserve_for_research"),
        },
        "reported_tokens_24h": {
            k: round(use(f"reported_{k}"))
            for k in ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")
        },
        "reported_tokens_note": "Claude reports input (incl. cache reads), cached and output tokens; Codex exec reports only a total, "
        "when its transcript contains it. Estimated tokens are our own chars/4 estimate of supplied context.",
        "by_lane_24h": {ln: round(use(f"lane:{ln}")) for ln in ("research", "review", "interactive", "audit")},
        "observed_cost_per_purpose_7d": cost,
        "avg_est_tokens_per_call": round(avg_tok),
        "avg_seconds_per_call": round(avg_s),
        "effective_calls_by_budget": {k: int(v) for k, v in calls_allowed.items()},
        "binding_budget": binding,
        "forecast": {
            "planned_tasks": planned,
            "calls": f_calls,
            "est_input_tokens": round(f_tok),
            "provider_seconds": round(f_sec),
            "reviews": need["reviews"],
            "fits": not short,
            "shortfall": short,
        },
        "inconsistencies": issues,
    }


def capacity_md(rep: dict) -> str:
    f = rep["forecast"]
    lines = [
        "# Capacity audit and forecast",
        f"Generated {time.strftime('%Y-%m-%d %H:%M')} from the DB and policy (deterministic).",
        "",
        "| Budget | Ceiling (24h) | Used (24h) | Frees in window | Available in window | Forecast need |",
        "|---|---|---|---|---|---|",
    ]
    for k in rep["ceilings"]:
        lines.append(
            f"| {k} | {rep['ceilings'][k]} | {rep['used_24h'][k]} | {rep['frees_within_window'].get(k, '-')} | "
            f"{rep['available_in_window'][k]} | {round({'invocations': f['calls'], 'est_input_tokens': f['est_input_tokens'], 'provider_seconds': f['provider_seconds'], 'reviews': f['reviews']}[k])} |"
        )
    lines += [
        "",
        f"**Binding budget:** {rep['binding_budget']} (calls allowed by each: {rep['effective_calls_by_budget']}). "
        f"Average observed call: {rep['avg_est_tokens_per_call']} est. tokens, {rep['avg_seconds_per_call']} s.",
        f"**Forecast fits:** {f['fits']}" + (f"; shortfall {f['shortfall']}" if f["shortfall"] else ""),
        f"Planned model tasks: {f['planned_tasks']}",
        "",
        f"Reported tokens (24h): {rep['reported_tokens_24h']}. {rep['reported_tokens_note']}",
        f"Calls by lane (24h): {rep['by_lane_24h']}. Other limits: {rep['other_limits']}",
        "",
        "## Inconsistencies",
    ]
    lines += [f"- {i}" for i in rep["inconsistencies"]] or ["- none found"]
    lines += ["", "## Observed cost per purpose (7 days)"] + [
        f"- {k}: {v}" for k, v in sorted(rep["observed_cost_per_purpose_7d"].items())
    ]
    return "\n".join(lines) + "\n"
