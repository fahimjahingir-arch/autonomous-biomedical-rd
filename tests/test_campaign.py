"""Overnight campaign: deep dossier claim verification, review -> revision loop, comparison, sandboxed compute."""

from __future__ import annotations

import json
import os
import re

from cbid_rnd.app import build_scheduler
from cbid_rnd.db import dumps, now
from cbid_rnd.providers.base import Outcome, ProviderResult
from cbid_rnd.sandbox import check_script
from cbid_rnd.workflows.director import plan_next
from cbid_rnd.workflows.sources import HttpClient
from conftest import ScriptedProvider, make_ctx
from test_funnel import FunnelWeb

SOURCE = "Accidental gastrostomy tube dislodgement occurred in 12% of children within 30 days of placement."
SCRIPT = (
    "import json\nimport numpy as np\nx = np.linspace(0, 10, 11)  # ASSUMED range\n"
    "json.dump({'max': float(x.max())}, open('results.json', 'w'))\nprint('ok', x.sum())\n"
)


def opp_assessment(cid: int) -> dict:
    """Six criteria; the same prevalence source is offered for clinical importance AND novelty (novelty must be rejected)."""
    ev = [{"citation_id": cid, "quote": "dislodgement occurred in 12% of children", "supports": "frequency"}]
    out = {
        k: {"score": 3, "basis": "inference", "evidence": [], "assumptions": "a", "uncertainty": "medium"}
        for k in ("engineering_feasibility", "validation_feasibility", "commercial_adoption", "resource_access")
    }
    out["clinical_importance"] = {
        "score": 5,
        "basis": "verified",
        "evidence": ev,
        "assumptions": "",
        "uncertainty": "low",
    }
    out["novelty_differentiation"] = {
        "score": 5,
        "basis": "verified",
        "evidence": ev,
        "assumptions": "",
        "uncertainty": "low",
    }
    return out


class CampaignResponder(ScriptedProvider):
    def run(self, req, _token=None, on_start=None):
        props = (req.output_schema or {}).get("properties", {})
        p = req.prompt
        if "need_validation" in props:
            cid = int(re.search(r"citation:(\d+)", p).group(1))
            claim = lambda s, q: {"statement": s, "status": "verified", "citation_id": cid, "quote": q}
            nv = {k: [] for k in props["need_validation"]["required"]}
            nv["frequency"] = [
                claim("12% dislodge in 30 days", "dislodgement occurred in 12% of children"),
                claim("invented", "this sentence is not in any source"),
            ]
            nv["who"] = [claim("children with gastrostomy", "gastrostomy tube dislodgement occurred")]
            nv["standard_of_care"] = [{"statement": "tape and education", "status": "inference"}]
            reply = {
                "need_validation": nv,
                "closest_alternatives": [
                    {
                        "name": "Breakaway connector X",
                        "kind": "commercial",
                        "how_concept_differs": "d",
                        "clinically_meaningful": True,
                    }
                ],
                "differentiation_assessment": "d",
                "fda_evidence_interpretation": "counts are not incidence",
                "engineering_requirements": [{"requirement": "release force", "target": "15-25 N", "basis": "assumed"}],
                "validation_plan": [
                    {
                        "hypothesis": "h",
                        "metric": "m",
                        "comparator": "standard extension set",
                        "comparator_is_current_practice": True,
                        "conditions": "c",
                        "sample_size": "n=30",
                        "sample_size_justification": "precision",
                        "success_criterion": "s",
                        "failure_conditions": "f",
                        "limitations": "l",
                    }
                ],
                "computational_model_spec": {
                    "question": "q",
                    "approach": "a",
                    "parameters": [],
                    "outputs": "o",
                    "decision_relevance": "r",
                },
                "overall_assessment": {
                    "verdict": "revise",
                    "competitiveness": {"problem": 3},
                    "biggest_weakness": "w",
                    "what_would_change_mind": "x",
                },
                "evidence_requests": [{"source": "pubmed", "query": "gastrostomy[tiab] AND dislodgement[tiab]"}],
                "opportunity_assessment": opp_assessment(cid),
                "critical_assumptions": [
                    {
                        "statement": "release force window exists",
                        "importance": 5,
                        "uncertainty": "high",
                        "criterion": "engineering_feasibility",
                        "architecture": "A",
                        "decision_if_false": "switch architecture",
                    }
                ],
                "response_to_review": (
                    [{"finding": "f", "action": "revised", "detail": "fixed"}] if "INDEPENDENT REVIEW" in p else []
                ),
            }
        elif "success_criteria" in props:
            reply = {
                "hypothesis": "h",
                "comparator": "standard extension set",
                "parameters": [{"name": "f", "value": "1", "source": "ASSUMED"}],
                "success_criteria": [{"metric": "max", "op": ">=", "threshold": 5}],
                "failure_criteria": [{"metric": "max", "op": "<", "threshold": 0}],
                "measurement_uncertainty": "u",
                "method": "m",
                "decision_implications": {"if_supported": "s", "if_contradicted": "c", "if_inconclusive": "i"},
                "script": SCRIPT,
            }
        elif "architecture_implication" in props:
            reply = {
                "outcome": "supported",
                "interpretation": "i",
                "threats_to_validity": [],
                "architecture_implication": "keep",
            }
        elif "ranking" in props:
            ids = sorted({int(i) for i in re.findall(r'"project_id": (\d+)', p)})
            reply = {
                "ranking": [
                    {
                        "project_id": i,
                        "rank": k + 1,
                        "rationale": "r",
                        "competitive_now": False,
                        "key_uncertainty": "u",
                        "next_experiment": "e",
                    }
                    for k, i in enumerate(ids)
                ],
                "eliminated": [],
                "portfolio_verdict": "none competitive yet",
            }
        elif "script" in props:
            reply = {"script": SCRIPT, "assumptions": ["a"], "limitations": ["l"], "interpretation_guide": "g"}
        elif "verdict" in props:
            reply = {
                "verdict": "accept_with_changes",
                "findings": [
                    {
                        "severity": "major",
                        "location": "validation_plan[0]",
                        "issue": "straw-man comparator",
                        "evidence": "e",
                    }
                ],
            }
        else:
            return ProviderResult(self.name, Outcome.MALFORMED, detail="unexpected schema")
        self.script = [reply]
        return super().run(req, _token, on_start)


def _project(c, title: str, proposer: str) -> int:
    with c.db.tx():
        cur = c.db.execute(
            "INSERT INTO projects(slug,title,area,status,dossier,score,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                title.lower(),
                title,
                "x",
                "candidate",
                dumps({"problem_statement": "p", "proposed_by": proposer}),
                25.0,
                now(),
                now(),
            ),
        )
        pid = cur.lastrowid
        cit = c.db.execute(
            "INSERT INTO citations(source,external_id,title,abstract,year,verified,retrieved_at) VALUES(?,?,?,?,?,?,?)",
            ("pubmed", f"9{pid}", "Study", SOURCE, 2022, 1, now()),
        ).lastrowid
        c.db.execute(
            "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
            (pid, "claim", "verified_source", json.dumps([cit]), json.dumps({"quote": "dislodgement occurred"}), now()),
        )
    return pid


def test_static_gate_rejects_unsafe_scripts():
    assert check_script(SCRIPT) == []
    assert check_script("import os\nos.system('x')")
    assert check_script("import socket")
    assert check_script("open('/etc/passwd')")
    assert check_script("eval('1')")
    assert check_script("x = ().__class__.__bases__")


def test_campaign_loop_dossier_then_research_loop_then_compare(root):
    """v1 dossier (claims verified, invented quote downgraded) -> the iterative loop (preregistered experiment, isolated
    run, independent analysis) instead of the fixed review/v2 stages -> comparison once >= 2 projects have evidence."""
    provs = {"claude": CampaignResponder("claude"), "codex": CampaignResponder("codex")}
    c = make_ctx(root, provs, extras={"http": HttpClient("test-agent", 0, 5, fetcher=FunnelWeb())})
    a, b = _project(c, "Alpha", "claude"), _project(c, "Beta", "claude")
    c.db.set_state("campaign", json.dumps({"carryover": [a, b], "started_at": now() - 1}))
    for _ in range(12):
        plan_next(c, max_new=6)
        build_scheduler(c).run(max_tasks=40)
    for pid in (a, b):
        d = json.loads(c.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)))
        v1 = d["deep"]["1"]
        assert v1["verified_claims"] == 2 and v1["downgraded_claims"] == 1  # invented quote downgraded
        bad = [x for x in v1["data"]["need_validation"]["frequency"] if x["statement"] == "invented"][0]
        assert bad["status"] == "hypothesis"
        e = c.db.all(
            "SELECT outcome, preregistration, analysis FROM experiments WHERE project_id=? AND preregistration IS NOT NULL",
            (pid,),
        )
        assert e and e[0]["outcome"] in ("supported", "contradicted", "inconclusive")
        an = json.loads(e[0]["analysis"])
        assert an["analyst"] != json.loads(e[0]["preregistration"])["designed_by"]  # independent analysis
    assert c.db.get_state("campaign:compare")


def test_driver_runs_bounded_and_writes_report(root):
    from cbid_rnd.workflows.campaign import run_campaign

    provs = {"claude": CampaignResponder("claude"), "codex": CampaignResponder("codex")}
    c = make_ctx(root, provs, extras={"http": HttpClient("test-agent", 0, 5, fetcher=FunnelWeb())})
    a, b = _project(c, "Alpha", "claude"), _project(c, "Beta", "claude")
    c.db.set_state("campaign", json.dumps({"carryover": [a, b], "started_at": now() - 1}))
    out = run_campaign(c, hours=0.004, update_every_h=0.0, chunk_s=5, idle_wait_s=0.2)
    assert out["cycles"] >= 1
    text = (root / out["report"]).read_text()
    assert "Ranked candidate portfolio" in text and "Resource and reliability" in text
    assert c.db.scalar("SELECT count(*) FROM notifications WHERE event_type='campaign_morning'") == 1
    st = json.loads(c.db.get_state("campaign"))
    assert st["status"] == "completed"
    assert c.db.usage_since("lane:research", 0) >= 1 and c.db.usage_since("lane:interactive", 0) == 0
    assert "CBID_LANE" not in os.environ


def test_static_gate_allows_slashes_in_text_but_not_paths():
    assert check_script("print(f'{1}/{2}')") == []
    assert check_script("open('../x.txt')") and check_script("open('/home/x')")


def test_driver_survives_budget_exhaustion(root):
    """Regression: BudgetExceeded sets the scheduler's stop event; the campaign must keep cycling, not end."""
    from cbid_rnd.workflows.campaign import run_campaign

    provs = {"claude": CampaignResponder("claude"), "codex": CampaignResponder("codex")}
    c = make_ctx(
        root,
        provs,
        extras={"http": HttpClient("test-agent", 0, 5, fetcher=FunnelWeb())},
        policy={"invocations": {"max_per_day": 1}},
    )
    a, b = _project(c, "Alpha", "claude"), _project(c, "Beta", "claude")
    c.db.set_state("campaign", json.dumps({"carryover": [a, b], "started_at": now() - 1}))
    out = run_campaign(c, hours=0.0015, update_every_h=1.0, chunk_s=1, idle_wait_s=1)
    assert out["cycles"] >= 2  # kept going after the budget stop
    assert (
        c.db.scalar(
            "SELECT count(*) FROM tasks WHERE kind='deep_dossier' AND status='pending' AND error LIKE 'deferred:%'"
        )
        >= 1
    )


def test_capacity_report_names_binding_budget_and_forecast(root):
    from cbid_rnd.workflows.campaign import capacity_md, capacity_report

    provs = {"claude": CampaignResponder("claude"), "codex": CampaignResponder("codex")}
    c = make_ctx(root, provs, policy={"invocations": {"max_per_day": 5}})
    a = _project(c, "Alpha", "claude")
    c.db.set_state("campaign", json.dumps({"carryover": [a], "started_at": now() - 1}))
    c.db.record_usage("invocation", 4, "claude", None)
    rep = capacity_report(c, window_h=1)
    assert rep["available_in_window"]["invocations"] == 1 and rep["binding_budget"] == "invocations"
    assert (
        rep["forecast"]["calls"] >= 2 and not rep["forecast"]["fits"]
    )  # v1 dossier + review + v2 + compare + compute > 1
    assert "Binding budget" in capacity_md(rep)


def test_opportunity_score_weights_and_evidence_caps():
    from cbid_rnd.workflows.campaign import opportunity_score

    full = {
        k: {"score": 5, "basis": "verified", "citation_ids": [1]}
        for k in (
            "clinical_importance",
            "novelty_differentiation",
            "engineering_feasibility",
            "validation_feasibility",
            "commercial_adoption",
            "resource_access",
        )
    }
    assert opportunity_score(full, {1})["score"] == 100.0
    # 'verified' without a machine-verified citation counts as inference (cap 4); assumptions are capped at 2
    r = opportunity_score(full, set())
    assert r["score"] == 75.0 and r["criteria"]["clinical_importance"]["basis"] == "inference"
    spec = dict(full, novelty_differentiation={"score": 5, "basis": "assumption"})
    r = opportunity_score(spec, {1})
    assert r["criteria"]["novelty_differentiation"] == {
        "score": 2,
        "basis": "assumption",
        "uncertainty": None,
        "clipped": True,
    }
    assert r["score"] == 100 - 25 * 3 / 4
    assert opportunity_score(None) is None
