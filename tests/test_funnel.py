"""Staged research funnel: deterministic harvest, batched screening, concepts, finalists, recommendation."""

from __future__ import annotations

import hashlib
import json
import re

from cbid_rnd.app import build_scheduler
from cbid_rnd.providers.base import Outcome, ProviderResult
from cbid_rnd.workflows.director import plan_next
from cbid_rnd.workflows.funnel import funnel_status, need_signal
from cbid_rnd.workflows.sources import HttpClient
from conftest import ScriptedProvider, make_ctx

SETTING_WORDS = [
    "catheter",
    "splint",
    "feeding tube",
    "pessary",
    "tourniquet",
    "stoma bag",
    "eye drops",
    "cast",
    "incubator",
    "suction",
    "tracheostomy",
    "lancet",
    "drain",
    "speculum",
    "sling",
    "cuff",
    "warmer",
    "nebulizer",
    "wristband",
    "pump",
    "electrode",
]


VOCAB = [
    "ward",
    "night",
    "shift",
    "transfer",
    "bathing",
    "turning",
    "mobilising",
    "toileting",
    "feeding",
    "sampling",
    "flushing",
    "priming",
    "labelling",
    "storage",
    "cleaning",
    "drying",
    "reprocessing",
    "alignment",
    "tension",
    "leakage",
    "kinking",
    "occlusion",
    "migration",
    "infiltration",
    "extravasation",
    "pressure",
    "moisture",
    "friction",
    "adhesive",
    "skin",
    "bleeding",
    "pain",
    "anxiety",
    "delirium",
    "dementia",
    "obesity",
    "infant",
    "toddler",
    "adolescent",
    "pregnant",
    "postpartum",
    "dialysis",
    "oncology",
    "burns",
    "trauma",
    "stroke",
    "spinal",
    "orthopaedic",
]


def _abstract(pmid: str) -> str:
    h = int(hashlib.sha1(pmid.encode()).hexdigest(), 16)
    w = SETTING_WORDS[h % len(SETTING_WORDS)]
    words = [VOCAB[(h >> (6 * k)) % len(VOCAB)] for k in range(7)]
    return (
        f"BACKGROUND: Nurses manage {w}s daily. RESULTS: Unplanned {w} {words[0]} during {words[1]} with "
        f"{words[2]} {words[3]} remains a major problem; {words[4]} {words[5]} {words[6]} is time-consuming for staff. "
        f"CONCLUSIONS: Further work."
    )


class FunnelWeb:
    def __init__(self):
        self.urls: list[str] = []

    def __call__(self, url: str, headers: dict) -> tuple[int, bytes]:
        self.urls.append(url)
        if "esearch.fcgi" in url:
            base = int(hashlib.sha1(url.encode()).hexdigest(), 16) % 9000 + 1000
            ids = [str(base * 10 + i) for i in range(3)]
            return 200, json.dumps({"esearchresult": {"count": "40", "idlist": ids}}).encode()
        ids = re.search(r"[?&]id=([0-9%C,]+)", url)
        ids = ids.group(1).replace("%2C", ",").split(",") if ids else []
        if "esummary.fcgi" in url:
            return 200, json.dumps(
                {
                    "result": {
                        "uids": ids,
                        **{i: {"title": f"Study {i}", "pubdate": "2023", "authors": [], "articleids": []} for i in ids},
                    }
                }
            ).encode()
        if "efetch.fcgi" in url:
            arts = "".join(
                f"<PubmedArticle><MedlineCitation><PMID>{i}</PMID><Article><Abstract><AbstractText>"
                f"{_abstract(i)}</AbstractText></Abstract></Article></MedlineCitation></PubmedArticle>"
                for i in ids
            )
            return 200, f"<PubmedArticleSet>{arts}</PubmedArticleSet>".encode()
        one = re.search(r"[?&]limit=1(&|$)", url) is not None
        if "api.fda.gov/device/recall" in url and not one:
            rows = [
                {
                    "product_code": "FPA",
                    "recalling_firm": f"Firm{i}",
                    "cfres_id": f"20{i}",
                    "res_event_number": f"9{i}",
                    "event_date_posted": "2024-02-01",
                    "root_cause_description": "Device Design",
                    "product_description": "Infusion set",
                    "openfda": {
                        "device_name": "Set, Administration, Intravascular",
                        "medical_specialty_description": "General Hospital",
                    },
                    "reason_for_recall": "The infusion set clamp may fail to occlude the tubing, which could result in "
                    "free-flow of medication and overdose.",
                }
                for i in range(3)
            ]
            return 200, json.dumps({"meta": {"results": {"total": 3}}, "results": rows}).encode()
        if "api.fda.gov/device/" in url and one:
            return 200, json.dumps({"meta": {"results": {"total": 1234}}, "results": [{}]}).encode()
        if "api.fda.gov/device/classification" in url:
            return 200, json.dumps(
                {
                    "meta": {"results": {"total": 1}},
                    "results": [
                        {"device_name": "Catheter securement device", "product_code": "KMK", "device_class": "1"}
                    ],
                }
            ).encode()
        if "api.fda.gov/device/510k" in url:
            return 200, json.dumps(
                {
                    "meta": {"results": {"total": 57}},
                    "results": [
                        {
                            "k_number": "K240001",
                            "device_name": "StatLock-like securement",
                            "applicant": "Acme",
                            "decision_date": "2024-05-01",
                            "decision_description": "Substantially Equivalent",
                        }
                    ],
                }
            ).encode()
        if "clinicaltrials.gov" in url:
            return 200, json.dumps({"totalCount": 0, "studies": []}).encode()
        return 404, b""


class Responder(ScriptedProvider):
    """Builds schema-valid replies from the prompt (ids, citations), like a cooperative model would."""

    def __init__(self, name):
        super().__init__(name)

    def run(self, req, _token=None, on_start=None):
        props = (req.output_schema or {}).get("properties", {})
        p = req.prompt
        if "items" in props:
            rows = [json.loads(ln) for ln in p.splitlines() if ln.startswith("{") and '"id":' in ln]
            stm = {r["id"]: r["statement"] for r in rows}
            ids = list(stm)
            reply = {
                "items": [
                    {
                        "id": i,
                        "need_statement": "A way to address " + " ".join(stm[i].split()[1:14]),
                        "clinical_significance": 3 + i % 3,
                        "solution_limitations": 4,
                        "engineering_opportunity": 4,
                        "specificity": 3 + i % 3,
                        "obvious_ai_or_sensor": i % 5 == 0,
                        "duplicate_of": None,
                        "note": "n",
                    }
                    for i in ids
                ]
            }
        elif "concept" in props:
            m = re.search(r"VERBATIM SOURCE \[citation (\d+)\]: (.{40})", p)
            fields = {
                f: "unknown"
                for f in (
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
                )
            }
            title = "Concept " + hashlib.sha1(p.encode()).hexdigest()[:8]
            reply = {
                "concept": {
                    "title": title,
                    "area": "x",
                    **fields,
                    "unresolved_assumptions": ["a"],
                    "why_overlooked": "w",
                    "differentiation": "d",
                    "evidence": [
                        {"citation_id": int(m.group(1)), "quote": m.group(2), "supports": "need"},
                        {"citation_id": int(m.group(1)), "quote": "invented quote not in source", "supports": "x"},
                    ],
                }
            }
        elif "criteria" in props:
            n = int(hashlib.sha1(p.encode()).hexdigest(), 16)
            reply = {
                "criteria": {c: 2 + (n >> k) % 4 for k, c in enumerate(props["criteria"]["required"])},
                "flags": {},
                "rationale": {},
                "recommendation": "investigate",
                "opportunity_assessment": {
                    k: {
                        "score": 2 + (n >> (k_i + 9)) % 4,
                        "basis": "inference",
                        "evidence": [],
                        "assumptions": "a",
                        "uncertainty": "medium",
                    }
                    for k_i, k in enumerate(props["opportunity_assessment"]["required"])
                },
            }
        elif "subsystems" in props:
            reply = {
                "subsystems": [{"name": "clip", "function": "hold", "build_approach": "3D print"}],
                "key_risks": [{"risk": "slip", "severity": "medium", "bench_test": "pull test"}],
                "proof_of_concept": [{"experiment": "pull", "endpoint": "N", "success_criterion": ">10 N"}],
                "weeks_to_bench_poc": 4,
                "est_poc_cost_usd": 150,
                "verdict": "feasible_with_risks",
                "assumptions": ["x"],
            }
        elif "verdict" in props:
            reply = {"verdict": "accept_with_changes", "findings": []}
        else:
            return ProviderResult(self.name, Outcome.MALFORMED, detail="unexpected schema")
        self.script = [reply]
        return super().run(req, _token, on_start)


def fctx(root, web):
    provs = {"claude": Responder("claude"), "codex": Responder("codex")}
    return make_ctx(root, provs, extras={"http": HttpClient("test-agent", 0, 5, fetcher=web)})


def test_need_signal_prefers_specific_overlooked_problems():
    specific = need_signal(
        "Unplanned nasogastric tube dislodgement remains a major problem and re-insertion is time-consuming."
    )
    generic = need_signal("Sepsis is a leading cause of death worldwide and machine learning may improve outcomes.")
    assert specific["cue_score"] > 6 > generic["cue_score"]
    assert generic["generic"] and generic["obvious_tech"] and "tube" in specific["artifacts"]


def test_harvest_is_deterministic_deduplicated_and_logged(root):
    web = FunnelWeb()
    c = fctx(root, web)
    tid = c.queue.enqueue(
        __import__("cbid_rnd.models", fromlist=["TaskSpec"]).TaskSpec(
            "funnel_harvest", "h", payload={"run": "t", "per_query": 3, "longlist": 30}
        )
    )
    build_scheduler(c).run(max_tasks=1)
    t = c.queue.get(tid)
    assert t.status == "succeeded", t.error
    assert c.router.providers["claude"].calls == [] and c.router.providers["codex"].calls == []
    r = t.result
    assert r["abstracts"] > 40 and r["recall_product_codes"] == 1
    assert r["deduplicated"] < r["candidates"]  # near-identical need sentences merged
    assert r["longlist"] <= 30
    # every stored statement is verbatim from its source record
    for n in c.db.all(
        "SELECT n.statement, c.abstract FROM needs n JOIN citations c ON c.id=n.citation_id WHERE run='t'"
    ):
        assert n["statement"] in n["abstract"]
    fda = c.db.one("SELECT * FROM needs WHERE run='t' AND source_type='fda_recall'")
    assert (
        fda
        and json.loads(fda["signals"])["recalls"] == 3
        and json.loads(fda["signals"])["maude_reports_2024_2025"] == 1234
    )
    w = c.db.one("SELECT * FROM work_log WHERE activity LIKE 'funnel stage 1%'")
    assert w["category"] == "research" and w["model_invocations"] == 0 and w["deliverables"] == r["longlist"]
    assert (root / "research" / "funnel" / "t" / "1_longlist.md").is_file()


def test_full_funnel_through_planner(root):
    web = FunnelWeb()
    c = fctx(root, web)
    c.db.set_state("funnel_run", "t")
    c.db.set_state("competition_requirements_summary", "VERIFIED (test)")
    # shrink stage sizes for the test via the harvest/screen defaults: run planner rounds until advance
    from cbid_rnd.workflows import funnel as F

    for _ in range(12):
        plan_next(c, max_new=5)
        build_scheduler(c).run(max_tasks=40)
        if c.db.one("SELECT 1 FROM tasks WHERE kind='funnel_advance' AND status='succeeded'"):
            break
    st = funnel_status(c, "t")
    assert st["longlist"] >= 30 and 10 <= st["screened"] <= 30
    assert st["longlist"] == st["screened"] + st["screened_out"]
    assert st["concepts"] == 10 and 3 <= st["finalists"] <= 5 and 1 <= st["advance_recommended"] <= 2
    calls = c.db.all(
        "SELECT t.kind, count(*) n FROM provider_executions e JOIN tasks t ON t.id=e.task_id GROUP BY t.kind"
    )
    by_kind = {r["kind"]: r["n"] for r in calls}
    assert "funnel_harvest" not in by_kind and "funnel_finalize" not in by_kind and "funnel_advance" not in by_kind
    assert by_kind["funnel_screen"] <= 3 and by_kind["concept_develop"] == 10
    # expensive independent review only for finalists' feasibility, never for concepts/scoring/screening
    reviewed = [
        json.loads(r["payload"])["reviewed_task"]
        for r in c.db.all("SELECT payload FROM tasks WHERE kind='cross_review'")
    ]
    kinds = {c.queue.get(t).kind for t in reviewed}
    assert kinds == {"feasibility_analysis"} and len(reviewed) == st["finalists"]
    # reviewers exclude the implementer
    for r in c.db.all("SELECT payload FROM tasks WHERE kind='cross_review'"):
        assert json.loads(r["payload"])["implementer"] == "codex"
    # fabricated quotes never become verified findings
    assert c.db.scalar("SELECT count(*) FROM findings WHERE quantitative LIKE '%invented quote%'") == 0
    assert c.db.one("SELECT 1 FROM notifications WHERE event_type='decision_needed'")
    report = (root / "research" / "funnel" / "t" / "funnel_report.md").read_text()
    assert "Finalist decision table" in report and "funnel stage 3: concept" in report
    assert F.SCREEN_SCHEMA  # module import sanity


def test_reporting_sentences_and_qa_recalls_filtered():
    from cbid_rnd.workflows.funnel import QA_DEFECT, problem_framed

    rep = "Results showed the device detected misplacement 100% of the time and was time-consuming."
    assert not problem_framed(rep, need_signal(rep))
    prob = "Nurses described securing the feeding tube overnight as cumbersome and frequently failing."
    assert problem_framed(prob, need_signal(prob))
    from cbid_rnd.workflows.funnel import OFF_SCOPE, REPORTING

    assert OFF_SCOPE.search("pneumothorax after nasogastric tube misplacement in six dogs")
    assert REPORTING.match("A comprehensive search was conducted using PubMed")
    assert QA_DEFECT.search("Firmware issue may result in loss of powered functionality")
    assert QA_DEFECT.search("Reports of open seals on the header bags")
    assert not QA_DEFECT.search(
        "Upstream occlusion alarm may sound when no occlusion exists, and the device will stop pumping"
    )


def test_concept_selection_is_differentiated():
    from cbid_rnd.workflows.funnel import choose_concepts, need_theme

    assert need_theme("A way to confirm nasogastric tube tip position") == ("enteral tube", "misplacement")

    def item(i, need, setting="s"):
        return (100 - i, {"id": i, "statement": need, "setting": f"{setting}{i}"}, {"need_statement": need})

    items = [
        item(1, "prevent accidental tracheostomy tube dislodgement in children"),
        item(2, "prevent accidental decannulation of tracheostomy during transport"),  # same theme as 1
        item(3, "confirm feeding tube gastric placement at the bedside"),
        item(4, "confirm nasogastric tube tip position after insertion"),  # same theme as 3
        item(5, "maintain an ostomy appliance seal under skin folds"),
    ]
    assert choose_concepts(items, 10) == [1, 3, 5]


def test_fda_relevance_filter():
    from cbid_rnd.workflows.funnel import fda_relevant

    need = "A way to separate capnography airway adapters from endotracheal tubes"
    assert not fda_relevant("Clamp, Line", need, "line")
    assert fda_relevant("Tube, Tracheal (W/Wo Connector)", "prevent tracheal tube dislodgement", "tube")


def test_unreviewed_finalist_cannot_be_recommended(root):
    provs = {"claude": Responder("claude"), "codex": Responder("codex")}
    c = make_ctx(
        root,
        provs,
        extras={"http": HttpClient("test-agent", 0, 5, fetcher=FunnelWeb())},
        policy={"review": {"max_reviews_per_day": 0}},
    )  # every feasibility review is skipped
    c.db.set_state("funnel_run", "t")
    for _ in range(12):
        plan_next(c, max_new=5)
        build_scheduler(c).run(max_tasks=40)
        if c.db.one("SELECT 1 FROM tasks WHERE kind='funnel_advance' AND status='succeeded'"):
            break
    assert funnel_status(c, "t")["advance_recommended"] == 0
    assert c.db.scalar("SELECT count(*) FROM notifications WHERE event_type='review_backlog'") >= 3


def test_screen_rerun_after_commit_is_idempotent(root):
    """A retried screen task whose work was already committed must succeed, not fail permanently."""
    from types import SimpleNamespace

    from cbid_rnd.workflows.funnel import funnel_screen
    from conftest import make_ctx
    from test_enforcement import providers

    c = make_ctx(root, providers())
    c.db.execute(
        "INSERT INTO needs(run,fingerprint,setting,source_type,stage,statement,created_at,updated_at) VALUES('fx','f1','s','literature_need','screened','n',0,0)"
    )
    out = funnel_screen(c, SimpleNamespace(payload={"run": "fx"}, id="t", role=None))
    assert out["already_screened"] and out["stages"]["screened"] == 1
