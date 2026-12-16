"""Staged research funnel: ~100 needs -> ~30 screened -> ~10 concepts -> 3-5 finalists -> 1-2 advanced.

Cost is concentrated at the narrow end. Stage 1 (harvest) is fully deterministic: PubMed need-statement
mining across clinical settings and evidence lanes, FDA recalls with design root causes, MAUDE magnitude,
past competition winners, deduplication and rule-based scoring. Stage 2 (screen) is two batched model
calls for ~100 items. Stage 3 (concepts) is targeted deterministic retrieval plus one model call per concept.
Only finalists get expensive engineering-feasibility analysis and independent cross-model review.

Every verbatim statement here comes from a retrieved source. Model ratings and need rewrites are stored as
model hypotheses, never as evidence.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..db import dumps, loads, now
from ..gateway import ContextItem
from ..models import TaskSpec
from ..scheduler import Context, PermanentTaskError
from ..task_queue import Task
from .common import call_model, sources
from .evaluation import DOSSIER_FIELDS, store_opportunity
from .roles import untrusted
from .sources import Citation, SourceError, log_search, store_citation

# --- harvest configuration -----------------------------------------------------------------------
CUE = (
    '("unmet need" OR workaround* OR "remains a challenge" OR "remains challenging" OR "no reliable" OR '
    '"lack of a reliable" OR "time-consuming" OR cumbersome OR "difficult to" OR "near miss" OR dislodg* OR '
    'misplacement OR malfunction* OR "use error" OR "underrecognized" OR "overlooked")'
)
SETTINGS: list[tuple[str, str]] = [
    ("intensive care nursing", '("intensive care" OR ICU OR "critical care") AND nurs*'),
    ("operating room", '("operating room" OR intraoperative OR perioperative OR "surgical team")'),
    ("emergency department", '("emergency department" OR "emergency medicine" OR prehospital OR paramedic*)'),
    ("obstetrics", '(obstetric* OR "labor and delivery" OR intrapartum OR postpartum OR cesarean)'),
    ("neonatal care", "(neonat* OR NICU OR preterm OR newborn)"),
    ("pediatrics", "(pediatric* OR paediatric* OR children) AND (hospital OR clinic*)"),
    (
        "vascular access",
        '("peripheral intravenous" OR "vascular access" OR PICC OR "central venous catheter" OR cannulation)',
    ),
    ("airway and anesthesia", '(intubation OR "airway management" OR tracheostomy OR anesthesi* OR anaesthe*)'),
    (
        "wound and ostomy",
        '("pressure injur*" OR "pressure ulcer*" OR ostomy OR stoma OR "wound care" OR "negative pressure wound")',
    ),
    ("urology and continence", '("urinary catheter*" OR "indwelling catheter" OR incontinence OR urolog*)'),
    ("endoscopy and GI", '(endoscop* OR colonoscop* OR "feeding tube" OR "nasogastric" OR gastrostomy)'),
    ("orthopedics and trauma", '(fracture* OR cast OR splint* OR "external fixation" OR orthopaedic* OR orthopedic*)'),
    ("ophthalmology", '(ophthalm* OR "eye drop*" OR glaucoma OR cataract OR retina*)'),
    ("home and long-term care", '("home care" OR "home dialysis" OR "nursing home" OR "long-term care" OR caregiver*)'),
    ("low-resource settings", '("low-resource" OR "low- and middle-income" OR LMIC OR "resource-limited")'),
    (
        "diagnostics and sampling",
        '("specimen collection" OR "blood sampling" OR venipuncture OR "point-of-care testing" OR phlebotomy)',
    ),
]
LANES: list[tuple[str, str, str]] = [  # (source_type, setting, query)
    (
        "workflow",
        "cross-setting: workflow",
        '("time and motion" OR "time-motion" OR workaround* OR interruption*) AND (nurse* OR nursing OR clinician*) AND (device* OR equipment)',
    ),
    (
        "clinician_perspective",
        "cross-setting: clinician_perspective",
        '(qualitative[tiab] OR "focus group*" OR "semi-structured interview*") AND (nurse* OR physician* OR clinician* OR midwi*) AND (equipment OR device*) AND (barrier* OR frustrat* OR challeng*)',
    ),
    (
        "guideline_gap",
        "cross-setting: guideline_gap",
        '(guideline[pt] OR "practice guideline"[pt] OR "consensus statement"[tiab]) AND ("knowledge gap*" OR "research gap*" OR "insufficient evidence" OR "no device") AND (device* OR procedure* OR technique*)',
    ),
    (
        "device_limitation",
        "cross-setting: device_limitation",
        '("device-related" OR "equipment failure" OR "device failure" OR malfunction*) AND (complication* OR "adverse event*") AND (nurs* OR bedside OR ward)',
    ),
    (
        "patient_safety",
        "cross-setting: patient_safety",
        '("medical device*" AND ("patient safety" OR "adverse event*")) AND ("root cause" OR "incident report*" OR "near miss*")',
    ),
]
DESIGN_ROOT_CAUSES = (
    "Device Design",
    "Software design",
    "Component design/selection",
    "Use error",
    "Labeling design",
    "Process design",
)

STRONG = [
    r"unmet (?:clinical )?need",
    r"\bno (?:reliable|standard(?:ized)?|effective|validated|accurate|objective|simple|practical) "
    r"(?:method|way|tool|device|technique|means|approach|test)",
    r"there (?:is|remains) (?:a|an) (?:urgent |critical |clear |pressing )?need",
    r"remains? (?:a )?(?:major |significant |common |persistent |considerable )?(?:challenge|problem|unsolved|unresolved|difficult)",
    r"workaround",
    r"near[- ]miss",
    r"\b(?:nurses|clinicians|participants|staff|midwives|physicians|caregivers|patients) "
    r"(?:reported|described|expressed|identified|struggled|perceived)",
    r"under-?(?:recogni[sz]ed|diagnosed|reported)",
    r"overlooked",
    r"lack of (?:a |an )?(?:reliable|standard(?:ized)?|validated|objective|accurate|practical|simple|dedicated|suitable)",
]
MEDIUM = [
    r"time[- ]consuming",
    r"labou?r[- ]intensive",
    r"cumbersome",
    r"difficult(?:y)? (?:to|in)",
    r"frequently (?:fail|dislodg|occlud|misplac|leak)",
    r"failure rates?",
    r"dislodg",
    r"misplace",
    r"malfunction",
    r"(?:use|user) error",
    r"inadvertent",
    r"accidental",
    r"\bbarriers?\b",
    r"suboptimal",
    r"inaccura",
    r"\bdelay",
    r"\bfrustrat",
    r"\bburdensome",
]
WEAK = [r"complication", r"adverse event", r"\berror", r"\blimitation"]
ARTIFACT = r"\b(catheter|tube|tubing|line|drain|cannula|needle|syringe|pump|splint|cast|brace|dressing|suture|stoma|ostomy|mask|cuff|probe|electrode|bed|mattress|stretcher|wheelchair|incubator|ventilator|endoscope|scope|speculum|retractor|clamp|tourniquet|swab|specimen|bag|valve|port|glove|tape|bandage|pessary|stent|implant|prosthes\w*|alarm|label|wristband|eye ?drops?|inhaler|nebuli[sz]er|oximeter|thermometer|scale|lancet|forceps|trocar|sheath|guidewire|bottle|nipple|warmer|positioner|restraint|commode|hoist|lift|sling|instrument|stapler|drill|screw|plate|lens|shunt|assay|kit|test strip|microscope|slide|laryngoscope|otoscope|tonometer|monitor|cooler|autoinjector|insulin pen|patch|cartridge|reagent|drape|gown|transducer|balloon|coil|clip|mesh|graft|laser|ultrasound|bassinet|crutch|walker|orthosis|hearing aid)s?\b"
PROCEDURE = r"\b(insertion|placement|removal|positioning|transfer|steriliz|reprocess|cleaning|hand-?off|handover|transport|sampling|irrigation|suction|intubation|cannulation|catheteri[sz]ation|venipuncture|injection|dosing|measurement|securement|fixation|turning|feeding|bathing|monitoring|screening|detection|diagnos|resuscitation|anastomosis|closure|biopsy|dilation|ablation|implantation|transfusion|administration|reconstitution|titration|triage|hemostasis|haemostasis|delivery|staining|imaging)\w*"
GENERIC = r"\b(leading cause|global burden|prevalence of|incidence of|worldwide|public health|economic burden|mortality rate)\b"
OBVIOUS_TECH = r"\b(artificial intelligence|machine learning|deep learning|neural network|smartphone|mobile app|\bapp\b|wearable|internet of things|telemedicine|telehealth|digital health|chatbot|large language model|blockchain)\b"
RESEARCH_GAP = r"\b(further research|more research|future studies|further studies|more studies) (?:is|are)? ?(?:needed|required|warranted)"

STOP = set(
    [
        "about",
        "above",
        "after",
        "again",
        "against",
        "also",
        "among",
        "and",
        "another",
        "any",
        "are",
        "around",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "cannot",
        "could",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "from",
        "further",
        "have",
        "having",
        "here",
        "into",
        "itself",
        "more",
        "most",
        "must",
        "other",
        "over",
        "same",
        "should",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "until",
        "very",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "whom",
        "with",
        "would",
        "your",
        "among",
        "within",
        "without",
        "patients",
        "patient",
        "study",
        "studies",
        "results",
        "using",
        "used",
        "use",
        "however",
        "among",
        "across",
        "care",
        "clinical",
        "health",
        "hospital",
        "rate",
        "rates",
        "high",
        "higher",
        "lower",
        "among",
        "associated",
        "significant",
        "significantly",
        "may",
        "also",
        "well",
        "including",
        "need",
        "needs",
        "remains",
        "remain",
        "challenge",
        "challenging",
        "difficult",
        "common",
        "major",
    ]
)


def _sentences(abstract: str) -> list[str]:
    out = []
    for line in abstract.splitlines():
        line = re.sub(r"^[A-Z][A-Za-z /&-]{2,40}:\s+", "", line.strip())  # drop structured-abstract labels
        for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z(])", line):
            sent = re.sub(r"^[A-Z][A-Z /&-]{2,40}:\s+", "", sent.strip())  # inline section labels
            if 40 <= len(sent) <= 420:
                out.append(sent)
    return out


REPORTING = re.compile(
    r"^(?:results?\b|we\b|our\b|this (?:study|review|article|manuscript|case|paper|report|approach|letter)|"
    r"the (?:aim|purpose|objective|goal)s?\b|in this\b|secondary|primary (?:outcome|end ?point)|balancing|"
    r"methods?\b|participants were|data were|a total of|compared with|conclusions?\b|in [A-Z][a-z]+ (?:et al|letter)|"
    r"here(?:in)?,? we|a (?:comprehensive|systematic|narrative|scoping) (?:search|review)|to (?:describe|evaluate|assess|"
    r"determine|investigate|compare|examine|explore)\b)",
    re.I,
)
OFF_SCOPE = re.compile(
    r"\b(?:dogs?|cats?|canine|feline|horses?|equine|veterinar\w*|livestock|food safety|crops?)\b", re.I
)
# Recalls that are one-off manufacturing/QA/IT defects say little about an unmet clinical need.
QA_DEFECT = re.compile(
    r"firmware|software (?:version|defect|anomal|issue|update)|cybersecurity|label|ifu\b|instructions for use|"
    r"open seal|seal(?:s)? (?:may|were|was)|steril|packag|printed circuit|diode|lot(?:s)? |manufactur|contaminat|"
    r"\buid|dhcp|proxy|windows|bluetooth|post market surveillance|retrospectively reported",
    re.I,
)


def problem_framed(sentence: str, sig: dict[str, Any]) -> bool:
    """A need statement must frame a problem, not report a result."""
    if REPORTING.match(sentence.strip()):
        return False
    return sig["strong"] > 0 or (sig["medium"] > 0 and bool(sig["artifacts"] or sig["procedures"]))


def need_signal(sentence: str) -> dict[str, Any]:
    s = sentence.lower()
    strong = [p for p in STRONG if re.search(p, s)]
    medium = [p for p in MEDIUM if re.search(p, s)]
    weak = [p for p in WEAK if re.search(p, s)]
    artifacts = sorted({m.group(1) for m in re.finditer(ARTIFACT, s)})
    procedures = sorted({m.group(1) for m in re.finditer(PROCEDURE, s)})
    generic = bool(re.search(GENERIC, s))
    obvious = bool(re.search(OBVIOUS_TECH, s))
    gap_only = bool(re.search(RESEARCH_GAP, s))
    score = 3 * min(len(strong), 2) + 1.5 * min(len(medium), 3) + 0.5 * min(len(weak), 2)
    score += 1.5 * min(len(artifacts), 2) + 1.0 * min(len(procedures), 2)
    score -= 2.0 * generic + 2.5 * obvious + 1.5 * gap_only
    return {
        "cue_score": round(score, 2),
        "strong": len(strong),
        "medium": len(medium),
        "artifacts": artifacts,
        "procedures": procedures,
        "generic": generic,
        "obvious_tech": obvious,
        "research_gap_only": gap_only,
    }


def tokens(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z][a-z\-]{3,}", text.lower()) if w not in STOP}


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _fingerprint(text: str) -> str:
    return " ".join(sorted(tokens(text)))[:400]


def past_winners(root: Path) -> list[str]:
    """Names of previous competition winners, parsed from the verified official page copy."""
    page = root / "research" / "competition" / "page.txt"
    if not page.is_file():
        return []
    return [m.group(1).strip() for m in re.finditer(r"^\d(?:st|nd|rd) Place:\s*(.+?)\s+[–-]\s", page.read_text(), re.M)]


def _log_work(ctx: Context, task: Task, activity: str, started: float, deliverables: int, note: str) -> None:
    n = ctx.db.scalar("SELECT count(*) FROM provider_executions WHERE task_id=?", (task.id,), 0)
    ctx.db.execute(
        "INSERT INTO work_log(category,activity,started_at,ended_at,wall_s,model_invocations,deliverables,"
        "note,created_at) VALUES('research',?,?,?,?,?,?,?,?)",
        (activity, started, time.time(), round(time.time() - started, 1), n, deliverables, note, now()),
    )


def _out_dir(ctx: Context, run: str) -> Path:
    d = ctx.settings.root / "research" / "funnel" / run
    d.mkdir(parents=True, exist_ok=True)
    return d


def _md_cell(text: Any, n: int = 220) -> str:
    return str(text or "").replace("|", "/").replace("\n", " ")[:n]


# --- stage 1: deterministic harvest ------------------------------------------------------------
def funnel_harvest(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {run, per_query?: 60, mindate?: '2019', longlist?: 100}. No model calls."""
    started = time.time()
    p = task.payload
    run, per_query, mindate = p.get("run", "f1"), int(p.get("per_query", 60)), str(p.get("mindate", "2019"))
    target = int(p.get("longlist", 100))
    src = sources(ctx)
    pubmed, fda = src["pubmed"], src["openfda"]
    if p.get("settings") == "broad":
        from .campaign import BROAD_SETTINGS

        settings = BROAD_SETTINGS
    else:
        settings = SETTINGS
    depri = set(p.get("deprioritize", []))  # domains that produced failures: searched last and shallower
    settings = sorted(settings, key=lambda st: st[0] in depri)
    queries = [("literature_need", name, f"({terms}) AND {CUE} AND hasabstract") for name, terms in settings]
    queries += [(st, setting, f"({q}) AND hasabstract") for st, setting, q in LANES]
    pmid_meta: dict[str, tuple[str, str]] = {}
    lane_counts: dict[str, int] = {}
    for st, setting, q in queries:
        try:
            count, ids = pubmed.search(q, per_query // 2 if setting in depri else per_query, mindate=mindate)
        except SourceError as e:
            lane_counts[f"{st}:{setting}"] = -1
            ctx.db.audit("funnel", "harvest.query_failed", task.id, query=q[:200], error=str(e)[:200])
            continue
        log_search(ctx.db, "pubmed", q, {"retmax": per_query, "mindate": mindate}, count, ids, task.id)
        lane_counts[f"{st}:{setting}"] = len(ids)
        for pmid in ids:
            pmid_meta.setdefault(pmid, (st, setting))
    pmids = list(pmid_meta)
    candidates: list[dict[str, Any]] = []
    for i in range(0, len(pmids), 150):
        batch = pmids[i : i + 150]
        try:
            cits = {c.pmid: c for c in pubmed.summaries(batch)}
            abstracts = pubmed.abstracts(batch)
        except SourceError as e:
            ctx.db.audit("funnel", "harvest.fetch_failed", task.id, error=str(e)[:200])
            continue
        for pmid, abstract in abstracts.items():
            c = cits.get(pmid)
            if c is None:
                continue
            c.abstract = abstract
            framed = [(sig, s) for s in _sentences(abstract) for sig in [need_signal(s)] if problem_framed(s, sig)]
            best = max(framed, key=lambda x: x[0]["cue_score"], default=None)
            if best is None or best[0]["cue_score"] < 4.0:
                continue
            cid = store_citation(ctx.db, c, verified=True, note="retrieved directly from PubMed E-utilities")
            st, setting = pmid_meta[pmid]
            sig = best[0] | {"year": c.year, "lanes": [st]}
            candidates.append(
                {
                    "source_type": st,
                    "setting": setting,
                    "statement": best[1],
                    "context": c.title,
                    "source_ref": f"PMID {pmid}",
                    "source_url": c.url,
                    "citation_id": cid,
                    "signals": sig,
                }
            )
    # FDA recalls with design-related root causes, grouped by product code
    recall_groups: dict[str, list[dict]] = {}
    seen_recalls: set[str] = set()
    for rc in DESIGN_ROOT_CAUSES:
        rows = []
        for skip in (0, 25, 50, 75):  # recall records embed long 510(k) lists: page in small batches
            try:
                d = fda._query(
                    "recall",
                    {
                        "search": f'root_cause_description:"{rc}" AND event_date_posted:[20220101 TO 20261231]',
                        "limit": 25,
                        "skip": skip,
                    },
                )
            except SourceError as e:
                ctx.db.audit("funnel", "harvest.fda_failed", task.id, error=str(e)[:200])
                break
            rows += d.get("results", [])
            if len(d.get("results", [])) < 25:
                break
        for r in rows:
            rid = r.get("cfres_id") or r.get("res_event_number") or dumps(r)[:200]
            if r.get("product_code") and rid not in seen_recalls:  # a record can match several queries
                seen_recalls.add(rid)
                recall_groups.setdefault(r["product_code"], []).append(r)
    for code, rows in sorted(recall_groups.items(), key=lambda kv: -len(kv[1]))[:60]:
        firms = {r.get("recalling_firm") for r in rows}
        if len(firms) < 2 and len(rows) < 3:
            continue  # one firm, one-off: a company defect, not a recurring limitation of the device type
        reasons = sorted(
            {
                (r.get("reason_for_recall") or "").strip()
                for r in rows
                if r.get("reason_for_recall") and not QA_DEFECT.search(r["reason_for_recall"])
            },
            key=lambda x: -len(x),
        )
        reason = next((x for x in reasons if 60 <= len(x) <= 450), reasons[0] if reasons else "")
        if not reason:
            continue
        r0 = next(r for r in rows if (r.get("reason_for_recall") or "").strip() == reason)
        of = r0.get("openfda") or {}
        dev = (of.get("device_name") or r0.get("product_description") or code)[:150]
        cit = Citation(
            "openfda_recall",
            str(r0.get("cfres_id") or r0.get("res_event_number") or code),
            f"FDA recall: {dev}",
            year=int(str(r0.get("event_date_posted", "0"))[:4] or 0) or None,
            url=f"https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfRES/res.cfm?id={r0.get('cfres_id')}",
            abstract=f"Product: {r0.get('product_description', '')}\nReason for recall: {reason}\n"
            f"Root cause: {r0.get('root_cause_description', '')}\nProduct code: {code}",
        )
        cid = store_citation(ctx.db, cit, verified=True, note="retrieved directly from openFDA device/recall")
        try:
            maude_total, _ = fda.search(
                "event", f"device.device_report_product_code:{code} AND date_received:[20240101 TO 20251231]", 1
            )
        except SourceError:
            maude_total = None
        sig = need_signal(reason) | {
            "recalls": len(rows),
            "firms": len(firms),
            "maude_reports_2024_2025": maude_total,
            "root_causes": sorted({rc for r in rows if (rc := r.get("root_cause_description"))}),
            "lanes": ["fda_recall"],
        }
        sig["cue_score"] = round(
            sig["cue_score"]
            + min(2.0, math.log10(1 + len(rows)) + (0.25 * math.log10(1 + maude_total) if maude_total else 0)),
            2,
        )
        candidates.append(
            {
                "source_type": "fda_recall",
                "setting": of.get("medical_specialty_description") or "device (FDA)",
                "statement": reason,
                "context": dev,
                "source_ref": f"FDA recall {r0.get('res_event_number')} ({code})",
                "source_url": cit.url,
                "citation_id": cid,
                "signals": sig,
            }
        )
    # Deduplicate near-identical needs; merged entries accumulate their lanes (triangulation)
    merged: list[dict[str, Any]] = []
    for c in sorted(candidates, key=lambda c: -c["signals"]["cue_score"]):
        tk = tokens(c["statement"])
        dup = next((m for m in merged if jaccard(tk, m["_tk"]) >= 0.45), None)
        if dup:
            dup["signals"].setdefault("merged_refs", []).append(c["source_ref"])
            dup["signals"]["lanes"] = sorted(set(dup["signals"]["lanes"]) | set(c["signals"]["lanes"]))
            continue
        merged.append(c | {"_tk": tk})
    prior = [
        tokens(r["statement"]) for r in ctx.db.all("SELECT statement FROM needs WHERE run!=? AND stage!='pool'", (run,))
    ]
    if prior:  # do not re-discover needs already longlisted by an earlier run
        merged = [m for m in merged if not any(jaccard(m["_tk"], t) >= 0.45 for t in prior)]
    excluded = [tokens(t) for t in p.get("exclude_texts", [])]  # terminated/suspended concepts (strategy layer)
    if excluded:
        before = len(merged)
        merged = [m for m in merged if not any(jaccard(m["_tk"], t) >= 0.35 for t in excluded)]
        ctx.db.audit("funnel", "harvest.excluded_terminated_concepts", task.id, removed=before - len(merged))
    winners = past_winners(ctx.settings.root)
    for m in merged:
        sig = m["signals"]
        m["det_score"] = round(
            sig["cue_score"] + 1.5 * (len(sig["lanes"]) - 1) + (0.5 if (sig.get("year") or 0) >= 2022 else 0), 2
        )
    with ctx.db.tx():
        for m in merged:
            ctx.db.execute(
                "INSERT INTO needs(run,fingerprint,setting,source_type,statement,context,source_ref,source_url,citation_id,"
                "signals,det_score,stage,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,'pool',?,?) "
                "ON CONFLICT(run,fingerprint) DO NOTHING",
                (
                    run,
                    _fingerprint(m["statement"]),
                    m["setting"],
                    m["source_type"],
                    m["statement"],
                    m["context"][:300],
                    m["source_ref"],
                    m["source_url"],
                    m["citation_id"],
                    dumps(m["signals"]),
                    m["det_score"],
                    now(),
                    now(),
                ),
            )
    select_longlist(ctx, run, target)
    ctx.db.set_state(f"funnel:{run}:past_winners", dumps(winners))
    rows = write_longlist(
        ctx,
        run,
        f"Abstracts screened: {len(pmids)} PubMed records; FDA recall product codes: "
        f"{len(recall_groups)}; candidates with need cues: {len(candidates)}; after dedup: {len(merged)}.",
    )
    _log_work(
        ctx,
        task,
        "funnel stage 1: harvest",
        started,
        len(rows),
        f"{len(pmids)} abstracts, {len(recall_groups)} recall codes",
    )
    return {
        "run": run,
        "abstracts": len(pmids),
        "recall_product_codes": len(recall_groups),
        "candidates": len(candidates),
        "deduplicated": len(merged),
        "longlist": len(rows),
        "past_winners": len(winners),
        "lane_counts": lane_counts,
    }


def write_longlist(ctx: Context, run: str, header: str = "") -> list:
    rows = ctx.db.all("SELECT * FROM needs WHERE run=? AND stage='longlist' ORDER BY det_score DESC", (run,))
    md = [
        f"# Funnel {run} - stage 1 longlist ({len(rows)} needs, deterministic, 0 model calls)",
        "",
        header,
        "Statements are verbatim source sentences/records. Scores are rule-based (see funnel.py).",
        "",
        "| # | Score | Setting | Lane | Verbatim statement | Source |",
        "|---|---|---|---|---|---|",
    ]
    md += [
        f"| {r['id']} | {r['det_score']} | {_md_cell(r['setting'], 40)} | {r['source_type']} | {_md_cell(r['statement'], 300)} | "
        f"{r['source_ref']} |"
        for r in rows
    ]
    (_out_dir(ctx, run) / "1_longlist.md").write_text("\n".join(md) + "\n")
    return rows


def select_longlist(ctx: Context, run: str, target: int = 100) -> int:
    """Deterministic longlist from stored needs: best rule-based score, at most ~10% per clinical setting and
    15% FDA recalls (company-specific signals). Re-runnable without re-fetching sources."""
    rows = [
        r
        for r in ctx.db.all(
            "SELECT id, setting, source_type, det_score, statement FROM needs WHERE run=? AND "
            "stage IN ('pool','longlist') ORDER BY det_score DESC, id",
            (run,),
        )
    ]
    excluded = [r["id"] for r in rows if OFF_SCOPE.search(r["statement"]) or REPORTING.match(r["statement"].strip())]
    if excluded:
        with ctx.db.tx():
            for i in excluded:
                ctx.db.execute("UPDATE needs SET stage='dropped', updated_at=? WHERE id=?", (now(), i))
        rows = [r for r in rows if r["id"] not in excluded]
    cap_setting, cap_recall = max(4, target // 10), max(5, int(target * 0.15))
    per_setting, n_recall, chosen = Counter(), 0, []
    for r in rows:
        if len(chosen) >= target:
            break
        if per_setting[r["setting"]] >= cap_setting or (r["source_type"] == "fda_recall" and n_recall >= cap_recall):
            continue
        per_setting[r["setting"]] += 1
        n_recall += r["source_type"] == "fda_recall"
        chosen.append(r["id"])
    with ctx.db.tx():
        for r in rows:
            ctx.db.execute(
                "UPDATE needs SET stage=?, updated_at=? WHERE id=?",
                ("longlist" if r["id"] in chosen else "pool", now(), r["id"]),
            )
    return len(chosen)


# --- stage 2: batched screening -----------------------------------------------------------------
SCREEN_SCHEMA = {
    "type": "object",
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "id",
                    "need_statement",
                    "clinical_significance",
                    "solution_limitations",
                    "engineering_opportunity",
                    "specificity",
                    "obvious_ai_or_sensor",
                ],
                "properties": {
                    "id": {"type": "integer"},
                    "need_statement": {"type": "string"},
                    "clinical_significance": {"type": "integer", "minimum": 1, "maximum": 5},
                    "solution_limitations": {"type": "integer", "minimum": 1, "maximum": 5},
                    "engineering_opportunity": {"type": "integer", "minimum": 1, "maximum": 5},
                    "specificity": {"type": "integer", "minimum": 1, "maximum": 5},
                    "obvious_ai_or_sensor": {"type": "boolean"},
                    "duplicate_of": {"type": ["integer", "null"]},
                    "note": {"type": "string"},
                },
            },
        }
    },
}
SCREEN_PROMPT = (
    "Screen these clinical-need signals for a student medical-device design competition. Each has a verbatim "
    "source statement. For EVERY id: rewrite it as a specific need statement ('A way to <outcome> in <population/"
    "setting> so that <benefit>', <=30 words, no solution named). Rate 1-5: clinical_significance (harm/frequency), "
    "solution_limitations (how poorly current tools/practice handle it), engineering_opportunity (a physical or "
    "engineered solution a student team could prototype and test within ~8 weeks), specificity (5 = concrete, overlooked "
    "problem at a specific step/device/user; 1 = generic disease category). obvious_ai_or_sensor = true if the obvious answer "
    "is 'add AI / an app / a wearable sensor'. duplicate_of = id of an earlier item describing the same need, else null. "
    "note <= 15 words. Base ratings only on the statement and general clinical knowledge; do not invent statistics."
)


FAILURE_MODES = [
    ("dislodgement", r"dislodg|decannulat|accidental(?:ly)? remov|unplanned remov|pull(?:ed)? out|extubat"),
    (
        "misplacement",
        r"misplac|tip position|(?:confirm|verif)\w*.{0,40}(?:placement|position)|placement.{0,20}(?:confirm|verif)|position",
    ),
    ("occlusion", r"occlu|block|clog|kink|obstruct"),
    ("leak", r"leak|seal|air entry|air ingress|embol"),
    ("alarm", r"alarm"),
    ("bleeding", r"bleed|hemosta|haemosta|puncture"),
    ("infection", r"infect|contamin|steril"),
    ("power", r"battery|power"),
    ("skin injury", r"pressure injur|skin|ulcer"),
]
DEVICE_CLASSES = [
    ("chest tube", r"chest tube"),
    ("airway tube", r"tracheost|endotracheal|airway|intubat|laryn"),
    ("enteral tube", r"nasogastric|feeding tube|gastrostom|j-tube|enteral|peg\b|ng tube|ngt"),
    ("vascular line", r"catheter|picc|cvc|arterial line|a-line|cannula|venous|sheath|dilator|infusion set|iv\b"),
    ("ostomy", r"ostomy|stoma|urostomy"),
    ("ventilator", r"ventilat"),
    ("pump", r"pump"),
    ("implant", r"implant"),
]


def need_theme(text: str) -> tuple[str, str]:
    """(device class, failure mode) from a need statement: the unit of differentiation between concepts."""
    t = text.lower()
    dev = next((name for name, rx in DEVICE_CLASSES if re.search(rx, t)), "other device")
    fail = next((name for name, rx in FAILURE_MODES if re.search(rx, t)), "other problem")
    return dev, fail


def choose_concepts(screened: list[tuple], n: int) -> list[int]:
    """Deterministic, differentiated pick: one concept per (device class, failure mode); <=3 per failure mode and
    per device class; <=2 per setting; no near-duplicate need statements. Input: (score, need_row, rating), best first."""
    chosen: list[int] = []
    themes: set = set()
    per_fail, per_dev, per_setting, toks = Counter(), Counter(), Counter(), []
    for _, r, rt in screened:
        text = f"{rt['need_statement']} {r['statement']}"
        theme = need_theme(text)
        tk = tokens(rt["need_statement"])
        if len(chosen) >= n:
            break
        if (
            theme in themes
            or per_fail[theme[1]] >= 3
            or (theme[0] != "other device" and per_dev[theme[0]] >= 3)
            or per_setting[r["setting"]] >= 2
            or any(jaccard(tk, t) >= 0.35 for t in toks)
        ):
            continue
        chosen.append(r["id"])
        themes.add(theme)
        per_fail[theme[1]] += 1
        per_dev[theme[0]] += 1
        per_setting[r["setting"]] += 1
        toks.append(tk)
    return chosen


def _norm(x: float, lo: float, hi: float) -> float:
    return 0.0 if hi <= lo else max(0.0, min(1.0, (x - lo) / (hi - lo)))


def funnel_screen(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {run, screened?: 30, concepts?: 10, batch?: 50}. Two batched model calls for ~100 needs."""
    started = time.time()
    p = task.payload
    run, n_screen, n_concepts, batch = (
        p.get("run", "f1"),
        int(p.get("screened", 30)),
        int(p.get("concepts", 10)),
        int(p.get("batch", 50)),
    )
    rows = ctx.db.all("SELECT * FROM needs WHERE run=? AND stage='longlist' ORDER BY det_score DESC", (run,))
    if not rows:
        done = {
            r["stage"]: r["n"]
            for r in ctx.db.all("SELECT stage, count(*) n FROM needs WHERE run=? GROUP BY stage", (run,))
        }
        if done.get("screened") or done.get("selected") or done.get("concept"):
            # idempotent re-run (e.g. a retry after the screening was already committed): report it, don't fail
            return {"run": run, "already_screened": True, "stages": done}
        raise PermanentTaskError(f"no longlist for run {run}; run funnel_harvest first")
    ratings: dict[int, dict] = {}
    providers = set()
    for i in range(0, len(rows), batch):
        chunk = rows[i : i + batch]
        lines = "\n".join(
            dumps(
                {
                    "id": r["id"],
                    "setting": r["setting"],
                    "lane": r["source_type"],
                    "statement": r["statement"][:350],
                    "context": (r["context"] or "")[:120],
                }
            )
            for r in chunk
        )
        item = ContextItem(f"needs:{i}", untrusted("need_signals", lines, 60000), source="evidence", essential=True)
        items = [item]
        if p.get("lessons") or p.get("exclude_texts"):
            items.append(
                ContextItem(
                    "lessons",
                    "LESSONS FROM PREVIOUS CANDIDATES (recorded research decisions; prefer needs "
                    "that avoid these failure patterns):\n"
                    + dumps(p.get("lessons", {}))[:3000]
                    + "\nPREVIOUSLY TERMINATED/SUSPENDED CONCEPTS (do not re-propose):\n"
                    + "\n".join(f"- {t[:200]}" for t in p.get("exclude_texts", [])[:40]),
                    source="summary",
                    essential=True,
                )
            )
        out = call_model(
            ctx, task, SCREEN_PROMPT, items=items, schema=SCREEN_SCHEMA, role="clinical_needs", checkpoint=f"screen:{i}"
        )
        providers.add(out.provider)
        valid = {r["id"] for r in chunk}
        for it in out.result.data["items"]:
            if it.get("id") in valid:
                ratings[it["id"]] = it | {"rated_by": out.provider}
    if len(ratings) < 0.5 * len(rows):  # never present a half-screened list as a screening result
        raise PermanentTaskError(f"screening returned ratings for only {len(ratings)}/{len(rows)} needs")
    excl = [tokens(t) for t in p.get("exclude_texts", [])]
    dets = [r["det_score"] for r in rows]
    lo, hi = min(dets), max(dets)
    scored = []
    for r in rows:
        rt = ratings.get(r["id"])
        if rt is None or rt.get("duplicate_of") in {x["id"] for x in rows if x["id"] != r["id"]}:
            s = None
        else:
            model = (
                rt["clinical_significance"]
                + rt["solution_limitations"]
                + rt["engineering_opportunity"]
                + 1.5 * rt["specificity"]
                - 4.5
            ) / (4 * 4.5)
            s = round(
                100 * (0.3 * _norm(r["det_score"], lo, hi) + 0.7 * model) - (12 if rt["obvious_ai_or_sensor"] else 0), 1
            )
            if any(jaccard(tokens(f"{rt.get('need_statement', '')} {r['statement']}"), x) >= 0.35 for x in excl):
                s -= 40  # resembles a terminated/suspended concept: not re-investigated without new evidence
        scored.append((s, r, rt))
    ranked = sorted([x for x in scored if x[0] is not None], key=lambda x: -x[0])
    per_setting: Counter = Counter()
    screened = []
    for s, r, rt in ranked:
        if len(screened) >= n_screen:
            break
        if per_setting[r["setting"]] >= 4:
            continue
        per_setting[r["setting"]] += 1
        screened.append((s, r, rt))
    selected = choose_concepts([(s, r, rt) for s, r, rt in screened], n_concepts)
    sids = {r["id"] for _, r, _ in screened}
    with ctx.db.tx():
        for s, r, rt in scored:
            stage = "selected" if r["id"] in selected else "screened" if r["id"] in sids else "screened_out"
            ctx.db.execute(
                "UPDATE needs SET screen=?, screen_score=?, stage=?, updated_at=? WHERE id=?",
                (dumps(rt) if rt else None, s, stage, now(), r["id"]),
            )
    created = []
    for nid in selected:
        need = ctx.db.one("SELECT * FROM needs WHERE id=?", (nid,))
        created.append(
            ctx.queue.enqueue(
                TaskSpec(
                    "concept_develop",
                    f"Develop concept for need {nid}",
                    role="clinical_needs",
                    priority=55,
                    payload={"run": run, "need_id": nid},
                    parent_id=task.id,
                    idempotency_key=f"funnel:{run}:concept:{nid}",
                ),
                requested_by="funnel_screen",
            )
        )
        del need
    out_dir = _out_dir(ctx, run)
    md = [
        f"# Funnel {run} - stage 2 screening ({len(rows)} -> {len(screened)} screened -> {len(selected)} selected)",
        "",
        f"Ratings by {', '.join(sorted(providers))} (model judgement, labelled hypothesis). Score = 30% rule-based "
        "signal + 70% ratings (specificity weighted 1.5x), minus 12 if the obvious answer is AI/app/wearable.",
        "",
        "| Need | Score | Stage | Setting | Need statement (model rewrite) | Sig/Lim/Opp/Spec | Verbatim source | Source |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s, r, rt in screened:
        md.append(
            f"| {r['id']} | {s} | {'SELECTED' if r['id'] in selected else 'screened'} | {_md_cell(r['setting'], 30)} | "
            f"{_md_cell(rt['need_statement'])} | {rt['clinical_significance']}/{rt['solution_limitations']}/"
            f"{rt['engineering_opportunity']}/{rt['specificity']} | {_md_cell(r['statement'], 200)} | {r['source_ref']} |"
        )
    (out_dir / "2_screened.md").write_text("\n".join(md) + "\n")
    _log_work(
        ctx, task, "funnel stage 2: screen", started, len(screened), f"{len(ratings)} rated, {len(selected)} selected"
    )
    return {
        "run": run,
        "rated": len(ratings),
        "screened": len(screened),
        "selected": selected,
        "concept_tasks": created,
    }


# --- stage 3: concept development (targeted retrieval + one model call) ---------------------------
CONCEPT_SCHEMA = {
    "type": "object",
    "required": ["concept"],
    "properties": {
        "concept": {
            "type": "object",
            "required": ["title", "area", *DOSSIER_FIELDS, "why_overlooked", "differentiation", "evidence"],
            "properties": {
                "title": {"type": "string"},
                "area": {"type": "string"},
                **{f: {"type": ["string", "array"]} for f in DOSSIER_FIELDS},
                "why_overlooked": {"type": "string"},
                "differentiation": {"type": "string"},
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
        }
    },
}
GENERIC_TERMS = STOP | set(
    [
        "way",
        "reduce",
        "improve",
        "outcome",
        "outcomes",
        "setting",
        "settings",
        "adult",
        "adults",
        "person",
        "people",
        "risk",
        "without",
    ]
)


def _key_terms(text: str, n: int = 4) -> list[str]:
    words = [w for w in re.findall(r"[a-z][a-z\-]{3,}", text.lower()) if w not in GENERIC_TERMS]
    return [w for w, _ in Counter(words).most_common(n)]


def fda_relevant(device_name: str, need_text: str, artifact: str) -> bool:
    """A classification hit is relevant only if its name shares a word with the need besides the artifact noun
    (e.g. 'Clamp, Line' is not relevant to an airway-adapter need just because both mention 'line')."""
    nouns = {a.rstrip("s") for a in need_signal(need_text)["artifacts"]} | {artifact.rstrip("s")}
    return bool((tokens(device_name) & tokens(need_text)) - nouns - {"device", "tube", "line", ""})


def fda_relevant_classifications(fda, need_text: str) -> list[dict]:
    """Search openFDA classification by noun phrase ('tracheostomy tube'), then by the artifact noun, keeping
    only hits relevant to the need text."""
    out: list[dict] = []
    for art in need_signal(need_text)["artifacts"][:2]:
        prev = re.findall(rf"\b([a-z]{{4,}})\s+{re.escape(art)}", need_text.lower())
        queries = [f"device_name:{p}+AND+device_name:{art}" for p in prev[:2] if p not in STOP] + [f"device_name:{art}"]
        for q in queries:
            try:
                _, hits = fda.search("classification", q, 10)
            except SourceError:
                continue
            for h in hits:
                if fda_relevant(h.get("device_name") or "", need_text, art) and h.get("product_code") not in {
                    o.get("product_code") for o in out
                }:
                    out.append(h)
            if out:
                return out[:3]
    return out


def concept_develop(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {run, need_id}. Targeted PubMed, FDA (classification, 510(k), recalls, MAUDE), ClinicalTrials;
    then one model call to write a differentiated, quote-verified concept dossier."""
    started = time.time()
    p = task.payload
    need = ctx.db.one("SELECT * FROM needs WHERE id=?", (p["need_id"],))
    if need is None:
        raise PermanentTaskError(f"need {p['need_id']} not found")
    screen = loads(need["screen"], {}) or {}
    need_text = screen.get("need_statement") or need["statement"]
    src = sources(ctx)
    pubmed, fda, ct = src["pubmed"], src["openfda"], src["clinicaltrials"]
    cit_ids: list[int] = [need["citation_id"]] if need["citation_id"] else []
    landscape: dict[str, Any] = {
        "pubmed_query": None,
        "fda": [],
        "clinical_trials": 0,
        "patents": "not searched: no patent API configured (PatentsView needs a free key)",
    }
    terms = _key_terms(f"{need_text} {need['statement']}")
    for k in range(len(terms), 1, -1):
        q = " AND ".join(f"{t}[tiab]" for t in terms[:k])
        try:
            count, ids = pubmed.search(q, 10, mindate="2015")
        except SourceError:
            break
        if count >= 4 or k == 2:
            landscape["pubmed_query"], landscape["pubmed_hits"] = q, count
            log_search(ctx.db, "pubmed", q, {"retmax": 10}, count, ids, task.id)
            cits = pubmed.summaries(ids)
            abstracts = pubmed.abstracts(ids)
            for c in cits:
                if c.pmid in abstracts:
                    c.abstract = abstracts[c.pmid]
                    cit_ids.append(
                        store_citation(ctx.db, c, verified=True, note="retrieved directly from PubMed E-utilities")
                    )
            break
    full = f"{need['statement']} {need_text}"
    cls = fda_relevant_classifications(fda, full)
    if not cls:
        landscape["fda_note"] = "no FDA product code whose name matches the need was found (keyword lookup)"
    if cls:
        for c in cls[:3]:
            code = c.get("product_code")
            if not code:
                continue
            entry = {"device_name": c.get("device_name"), "product_code": code, "class": c.get("device_class")}
            try:
                n510, recent = fda.search("510k", f"product_code:{code}", 3, sort="decision_date:desc")
                entry["510k_total"] = n510
                for k in recent:
                    cit = Citation(
                        "openfda_510k",
                        k.get("k_number", ""),
                        f"510(k) {k.get('k_number')}: {k.get('device_name')}",
                        year=int(str(k.get("decision_date", "0"))[:4] or 0) or None,
                        url=f"https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfpmn/pmn.cfm?ID={k.get('k_number')}",
                        abstract=f"Device: {k.get('device_name')}. Applicant: {k.get('applicant')}. Decision date: "
                        f"{k.get('decision_date')}. Product code: {code}. Decision: {k.get('decision_description')}.",
                    )
                    if k.get("k_number"):
                        cit_ids.append(
                            store_citation(
                                ctx.db, cit, verified=True, note="retrieved directly from openFDA device/510k"
                            )
                        )
                entry["maude_reports_2024_2025"], _ = fda.search(
                    "event", f"device.device_report_product_code:{code} AND date_received:[20240101 TO 20251231]", 1
                )
                entry["recalls_since_2022"], _ = fda.search(
                    "recall", f"product_code:{code} AND event_date_posted:[20220101 TO 20261231]", 1
                )
            except SourceError as e:
                entry["error"] = str(e)[:120]
            landscape["fda"].append(entry)
    try:
        n_ct, trials = ct.search(" ".join(terms[:2]), " ".join(terms[2:4]) or None, 5)
        landscape["clinical_trials"] = n_ct
        for c in trials[:5]:
            cit_ids.append(store_citation(ctx.db, c, verified=True, note="retrieved directly from ClinicalTrials.gov"))
    except (SourceError, Exception):
        pass
    winners = loads(ctx.db.get_state(f"funnel:{p.get('run', 'f1')}:past_winners") or "[]", [])
    cit_ids = list(dict.fromkeys(cit_ids))[:16]
    rows = (
        ctx.db.all(
            f"SELECT id, source, title, abstract, year FROM citations WHERE id IN ({','.join('?' * len(cit_ids))}) "
            "AND abstract IS NOT NULL",
            tuple(cit_ids),
        )
        if cit_ids
        else []
    )
    by_id = {r["id"]: r for r in rows}
    items = [
        ContextItem(
            "need",
            f"NEED (model rewrite of a verbatim source signal): {need_text}\nVERBATIM SOURCE "
            f"[citation {need['citation_id']}]: {need['statement']}\nSETTING: {need['setting']}",
            source="task",
            essential=True,
        ),
        ContextItem(
            "landscape",
            "MEASURED LANDSCAPE (deterministic retrieval; counts are exact query results):\n"
            + dumps(landscape)
            + f"\nPrevious competition winners (names only): {', '.join(winners)[:1500]}",
            source="summary",
            essential=True,
        ),
    ]
    items += [
        ContextItem(
            f"citation:{r['id']}",
            untrusted(f"citation:{r['id']}", f"[{r['source']}] {r['title']} ({r['year']})\n{r['abstract']}", 2500),
            source="evidence",
            priority=100 - i,
        )
        for i, r in enumerate(rows)
    ]
    prompt = (
        "Develop ONE differentiated medical-device concept for this need for an undergraduate BME team (JHU CBID "
        "competition; rubric: problem 25%, solution 25%, reduction to practice 25%, pathway 25%; proposal due in ~7 "
        "weeks, so a bench proof of concept must be feasible within that time with student resources). Use ONLY the "
        "sources for factual claims; evidence = citation_id + EXACT verbatim quote from that source + what it supports. "
        "competitive_landscape must use the measured FDA/510(k)/trial counts given. why_overlooked: why existing products "
        "and research have not solved it. differentiation: how this differs from existing products and from previous "
        "winners. Avoid generic 'add AI/an app/a wearable' answers unless clearly essential. Put all speculation in "
        "unresolved_assumptions. Write 'unknown' where sources are silent."
    )
    out = call_model(ctx, task, prompt, items=items, schema=CONCEPT_SCHEMA, role="clinical_needs", checkpoint="concept")
    opp = out.result.data["concept"]
    extra = {
        "why_overlooked": opp.get("why_overlooked"),
        "differentiation": opp.get("differentiation"),
        "landscape": landscape,
        "need_id": need["id"],
        "funnel_run": p.get("run", "f1"),
    }
    created = store_opportunity(ctx, task, opp, by_id, out.provider, need["setting"] or "general", extra)
    with ctx.db.tx():
        ctx.db.execute(
            "UPDATE projects SET funnel_stage='concept', need_id=? WHERE id=?", (need["id"], created["project_id"])
        )
        ctx.db.execute(
            "UPDATE needs SET stage='concept', project_id=?, updated_at=? WHERE id=?",
            (created["project_id"], now(), need["id"]),
        )
    _log_work(ctx, task, "funnel stage 3: concept", started, 1, f"need {need['id']} -> project {created['project_id']}")
    return {"provider": out.provider, **created, "landscape": landscape}


# --- stage 4: finalists (deterministic) + engineering feasibility (expensive, reviewed) -------------
def funnel_finalize(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {run, min?: 3, max?: 5}. Picks finalists from independently scored concepts; no model call."""
    started = time.time()
    p = task.payload
    run, lo, hi = p.get("run", "f1"), int(p.get("min", 3)), int(p.get("max", 5))
    rows = ctx.db.all(
        "SELECT p.*, n.setting FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? "
        "AND p.funnel_stage='concept' AND p.score IS NOT NULL ORDER BY p.score DESC",
        (run,),
    )
    finalists, seen_settings = [], Counter()
    for r in rows:
        if len(finalists) >= hi:
            break
        if seen_settings[r["setting"]] >= 1 and len(rows) - len(finalists) > lo:
            continue  # differentiation: one finalist per clinical setting while alternatives remain
        rec = (loads(r["score_breakdown"], {}) or {}).get("recommendation")
        if rec == "terminate":
            continue
        finalists.append(r["id"])
        seen_settings[r["setting"]] += 1
    created = []
    with ctx.db.tx():
        for r in rows:
            ctx.db.execute(
                "UPDATE projects SET funnel_stage=?, updated_at=? WHERE id=?",
                ("finalist" if r["id"] in finalists else "parked", now(), r["id"]),
            )
    for pid in finalists:
        created.append(
            ctx.queue.enqueue(
                TaskSpec(
                    "feasibility_analysis",
                    f"Engineering feasibility: project {pid}",
                    role="biomedical_engineering",
                    priority=52,
                    payload={"run": run, "project_id": pid},
                    parent_id=task.id,
                    idempotency_key=f"funnel:{run}:feasibility:{pid}",
                ),
                requested_by="funnel_finalize",
            )
        )
    _log_work(ctx, task, "funnel stage 4: finalists", started, len(finalists), f"{len(rows)} scored concepts")
    return {
        "run": run,
        "finalists": finalists,
        "parked": [r["id"] for r in rows if r["id"] not in finalists],
        "feasibility_tasks": created,
    }


FEASIBILITY_SCHEMA = {
    "type": "object",
    "required": [
        "subsystems",
        "key_risks",
        "proof_of_concept",
        "weeks_to_bench_poc",
        "est_poc_cost_usd",
        "verdict",
        "assumptions",
    ],
    "properties": {
        "subsystems": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "function", "build_approach"],
                "properties": {
                    "name": {"type": "string"},
                    "function": {"type": "string"},
                    "build_approach": {"type": "string"},
                    "off_the_shelf_parts": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "key_risks": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["risk", "severity", "bench_test"],
                "properties": {
                    "risk": {"type": "string"},
                    "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                    "bench_test": {"type": "string"},
                },
            },
        },
        "proof_of_concept": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["experiment", "endpoint", "success_criterion"],
                "properties": {
                    "experiment": {"type": "string"},
                    "endpoint": {"type": "string"},
                    "success_criterion": {"type": "string"},
                    "materials": {"type": "string"},
                },
            },
        },
        "weeks_to_bench_poc": {"type": "number"},
        "est_poc_cost_usd": {"type": "number"},
        "needs_clinical_or_human_data": {"type": "boolean"},
        "regulatory_path_guess": {"type": "string"},
        "verdict": {"type": "string", "enum": ["feasible", "feasible_with_risks", "infeasible"]},
        "assumptions": {"type": "array", "items": {"type": "string"}},
    },
}


def _weeks_to_deadline(ctx: Context) -> float | None:
    path = ctx.settings.root / "research" / "competition" / "requirements.json"
    if not path.is_file():
        return None
    for d in loads(path.read_text(), {}).get("deadlines", []):
        if "proposal" in d.get("event", "").lower() and d.get("year_inferred"):
            when = datetime.strptime(f"{d['date_as_written']} {d['year_inferred']}", "%B %d %Y").replace(tzinfo=UTC)
            return round((when.timestamp() - time.time()) / (7 * 86400), 1)
    return None


def feasibility_analysis(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {project_id}. Engineering breakdown + bench proof-of-concept plan. High impact: cross-reviewed."""
    started = time.time()
    pid = task.payload["project_id"]
    row = ctx.db.one("SELECT * FROM projects WHERE id=?", (pid,))
    if row is None:
        raise PermanentTaskError(f"project {pid} not found")
    weeks = _weeks_to_deadline(ctx)
    prompt = (
        f"Engineering feasibility for an undergraduate BME team. Weeks until the two-page proposal is due: {weeks} "
        "(the 'reduction to practice' criterion, 25%, needs bench proof-of-concept results or prototype photos by then). "
        "Break the concept into subsystems with a realistic build approach and off-the-shelf parts; list the key "
        "technical risks, each with a bench test; design proof-of-concept experiments with measurable endpoints and "
        "success criteria that need NO human subjects; estimate weeks and cost. Be skeptical: verdict 'infeasible' if a "
        "credible bench proof of concept cannot be done in time with student resources."
    )
    dossier = ContextItem(
        f"project:{pid}",
        f"PROJECT: {row['title']}\nDOSSIER (model-generated; verified quotes are in findings):\n"
        + (row["dossier"] or "")[:9000],
        source="summary",
        essential=True,
    )
    out = call_model(
        ctx,
        task,
        prompt,
        items=[dossier],
        schema=FEASIBILITY_SCHEMA,
        role="biomedical_engineering",
        checkpoint="feasibility",
    )
    data = out.result.data | {"analysed_by": out.provider, "weeks_available": weeks}
    d = loads(row["dossier"], {}) or {}
    d["feasibility"] = data
    with ctx.db.tx():
        ctx.db.execute("UPDATE projects SET dossier=?, updated_at=? WHERE id=?", (dumps(d), now(), pid))
        ctx.db.execute(
            "INSERT INTO findings(project_id,task_id,statement,evidence_level,provider,created_at) VALUES(?,?,?,?,?,?)",
            (
                pid,
                task.id,
                f"Feasibility verdict: {data['verdict']}; bench PoC ~{data['weeks_to_bench_poc']} weeks, "
                f"~${data['est_poc_cost_usd']}",
                "model_hypothesis",
                out.provider,
                now(),
            ),
        )
    _log_work(ctx, task, "funnel stage 4: feasibility", started, 1, f"project {pid}: {data['verdict']}")
    return {
        "project_id": pid,
        "provider": out.provider,
        "verdict": data["verdict"],
        "weeks_to_bench_poc": data["weeks_to_bench_poc"],
        "weeks_available": weeks,
    }


def funnel_advance(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {run, advance?: 2}. Deterministic recommendation from score + feasibility + independent review.
    Recommends only; starting prototyping (and any spending) is the director's decision."""
    started = time.time()
    p = task.payload
    run, n = p.get("run", "f1"), int(p.get("advance", 2))
    rows = ctx.db.all(
        "SELECT p.* FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? AND p.funnel_stage IN "
        "('finalist','advance_recommended')",
        (run,),
    )
    table = []
    for r in rows:
        d = loads(r["dossier"], {}) or {}
        fe = d.get("feasibility") or {}
        ftask = ctx.db.scalar("SELECT id FROM tasks WHERE idempotency_key=?", (f"funnel:{run}:feasibility:{r['id']}",))
        review = (
            ctx.db.one("SELECT result FROM tasks WHERE idempotency_key=? AND status='succeeded'", (f"review:{ftask}",))
            if ftask
            else None
        )
        verdict = (loads(review["result"], {}) or {}).get("verdict") if review else None
        pts = (r["score"] or 0) + {"feasible": 15, "feasible_with_risks": 5, "infeasible": -50}.get(
            fe.get("verdict"), -20
        )
        pts += {"accept": 10, "accept_with_changes": 0, "reject": -25}.get(verdict, -10)
        wa, wp = fe.get("weeks_available"), fe.get("weeks_to_bench_poc")
        late = wa is not None and wp is not None and wp > wa
        pts -= 30 if late else 0
        # Only independently reviewed finalists can be recommended (a skipped/pending review is not a pass).
        eligible = (
            fe.get("verdict") not in (None, "infeasible") and verdict in ("accept", "accept_with_changes") and not late
        )
        table.append(
            {
                "project_id": r["id"],
                "title": r["title"],
                "score": r["score"],
                "feasibility": fe.get("verdict"),
                "weeks_to_poc": wp,
                "weeks_available": wa,
                "review": verdict,
                "points": round(pts, 1),
                "eligible": eligible,
            }
        )
    # Explicit tie-break: faster bench proof of concept, then more distinct verified sources.
    from .evaluation import verified_citation_count

    for t in table:
        t["verified_sources"] = verified_citation_count(ctx.db, t["project_id"])
    table.sort(
        key=lambda x: (-x["points"], x["weeks_to_poc"] if x["weeks_to_poc"] is not None else 99, -x["verified_sources"])
    )
    advance = [t["project_id"] for t in table if t["eligible"]][:n]
    with ctx.db.tx():
        for t in table:
            ctx.db.execute(
                "UPDATE projects SET funnel_stage=?, updated_at=? WHERE id=?",
                ("advance_recommended" if t["project_id"] in advance else "finalist", now(), t["project_id"]),
            )
        ctx.db.execute(
            "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
            (
                "decision_needed",
                f"Funnel {run}: {len(advance)} project(s) recommended for prototyping: {advance}. "
                f"Director decision required before any prototyping or spending.",
                f"funnel-advance:{run}",
                now(),
            ),
        )
    ctx.db.set_state(f"funnel:{run}:decision_table", dumps(table))
    write_funnel_report(ctx, run, table)
    _log_work(ctx, task, "funnel stage 5: advance", started, len(advance), f"recommended {advance}")
    return {"run": run, "recommended": advance, "table": table}


# --- reporting -------------------------------------------------------------------------------------
def funnel_status(ctx: Context, run: str) -> dict[str, Any]:
    stages = {
        r["stage"]: r["n"] for r in ctx.db.all("SELECT stage, count(*) n FROM needs WHERE run=? GROUP BY stage", (run,))
    }
    lanes = {
        r["source_type"]: r["n"]
        for r in ctx.db.all(
            "SELECT source_type, count(*) n FROM needs WHERE run=? AND stage NOT IN ('pool','dropped') GROUP BY source_type",
            (run,),
        )
    }
    proj = {
        r["funnel_stage"]: r["n"]
        for r in ctx.db.all(
            "SELECT p.funnel_stage, count(*) n FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? GROUP BY p.funnel_stage",
            (run,),
        )
    }
    longlist = sum(v for k, v in stages.items() if k not in ("pool", "dropped"))
    return {
        "run": run,
        "harvest_pool": stages.get("pool", 0),
        "longlist": longlist,
        "screened": stages.get("screened", 0) + stages.get("selected", 0) + stages.get("concept", 0),
        "screened_out": stages.get("screened_out", 0),
        "filtered_out": stages.get("dropped", 0),
        "concepts": sum(proj.values()),
        "finalists": proj.get("finalist", 0) + proj.get("advance_recommended", 0),
        "advance_recommended": proj.get("advance_recommended", 0),
        "longlist_by_lane": lanes,
        "projects_by_stage": proj,
    }


def write_funnel_report(ctx: Context, run: str, table: list[dict] | None = None) -> Path:
    st = funnel_status(ctx, run)
    if table is None:
        table = loads(ctx.db.get_state(f"funnel:{run}:decision_table") or "null", None)
    md = [
        f"# Research funnel {run}",
        "",
        f"Generated {datetime.now().isoformat(timespec='minutes')}",
        "",
        "| Stage | Count |",
        "|---|---|",
    ]
    md += [
        f"| {k} | {st[k]} |"
        for k in ("longlist", "screened_out", "screened", "concepts", "finalists", "advance_recommended")
    ]
    md += ["", f"Longlist by evidence lane: {st['longlist_by_lane']}", ""]
    rows = ctx.db.all(
        "SELECT p.id, p.title, p.score, p.funnel_stage, n.setting, n.statement, n.source_ref FROM projects p "
        "JOIN needs n ON n.id=p.need_id WHERE n.run=? ORDER BY p.score IS NULL, p.score DESC",
        (run,),
    )
    md += [
        "## Concepts",
        "| Project | Stage | Score | Setting | Title | Originating verbatim signal |",
        "|---|---|---|---|---|---|",
    ]
    md += [
        f"| {r['id']} | {r['funnel_stage']} | {r['score'] if r['score'] is not None else '-'} | {_md_cell(r['setting'], 30)} | "
        f"{_md_cell(r['title'], 120)} | {_md_cell(r['statement'], 160)} ({r['source_ref']}) |"
        for r in rows
    ]
    if table:
        md += [
            "",
            "## Finalist decision table (deterministic; see funnel_advance)",
            "| Project | Points | Score | Feasibility | Weeks PoC / available | Independent review | Eligible |",
            "|---|---|---|---|---|---|---|",
        ]
        md += [
            f"| {t['project_id']} | {t['points']} | {t['score']} | {t['feasibility']} | {t['weeks_to_poc']} / "
            f"{t['weeks_available']} | {t['review']} | {t['eligible']} |"
            for t in table
        ]
    md += [
        "",
        "## Effort on funnel stages (research only; stage 1 includes the f1 calibration harvest; scoring is "
        "counted in `cbid effort`)",
    ]
    w = ctx.db.all(
        "SELECT activity, sum(wall_s) s, sum(model_invocations) m, sum(deliverables) d FROM work_log "
        "WHERE category='research' AND activity LIKE 'funnel%' GROUP BY activity ORDER BY min(id)"
    )
    md += ["| Activity | Wall-clock (s) | Model invocations | Deliverables |", "|---|---|---|---|"]
    md += [f"| {r['activity']} | {round(r['s'])} | {r['m']} | {r['d']} |" for r in w]
    path = _out_dir(ctx, run) / "funnel_report.md"
    path.write_text("\n".join(md) + "\n")
    return path
