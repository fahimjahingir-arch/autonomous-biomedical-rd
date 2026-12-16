"""Iterative research loop: mocked, reproducible end-to-end acceptance tests (director brief, 2026-12-12 evening).

1 failed experiment -> redesign or termination · 2 promising experiment -> more informative follow-up ·
3 exhausted portfolio -> new discovery (also tests/test_audit_fixes.py) · 4 rejected projects not re-investigated ·
5 conclusions update persistent state · 6 scores move with evidence · 7 loops stay bounded by policy."""

from __future__ import annotations

import json
import re

from cbid_rnd.app import build_scheduler
from cbid_rnd.db import dumps, now
from cbid_rnd.workflows import research_loop as L
from cbid_rnd.workflows import strategy as S
from cbid_rnd.workflows.assessment import latest_assessment
from cbid_rnd.workflows.director import plan_next
from cbid_rnd.workflows.sources import HttpClient
from conftest import ScriptedProvider, jail_required_or_skip, make_ctx
from test_funnel import FunnelWeb

pytestmark = jail_required_or_skip("OS isolation unavailable: computational experiments fail closed")
SOURCE = "Accidental gastrostomy tube dislodgement occurred in 12% of children within 30 days of placement in the ward."


class LoopResponder(ScriptedProvider):
    """margins: value the experiment script reports per architecture; challenger=False removes architecture B."""

    def __init__(self, name, margins=None, challenger=True, critical=5):
        super().__init__(name)
        self.margins = margins or {"A": 2.0, "B": 2.0}
        self.challenger, self.critical = challenger, critical

    def run(self, req, _token=None, on_start=None):
        props = (req.output_schema or {}).get("properties", {})
        p = req.prompt
        if "need_validation" in props:
            cid = int(re.search(r"citation:(\d+)", p).group(1))
            ver = lambda s, q: {"statement": s, "status": "verified", "citation_id": cid, "quote": q}
            nv = {k: [] for k in props["need_validation"]["required"]}
            qa = getattr(self, "_quote", None)  # simulations on real data quote the stored source instead
            nv["who"] = [
                ver("children with new gastrostomy", qa or "gastrostomy tube dislodgement occurred in 12% of children")
            ]
            nv["frequency"] = [ver("12% in 30 days", qa or "dislodgement occurred in 12% of children within 30 days")]
            nv["standard_of_care"] = [{"statement": "tape and education", "status": "inference"}]
            redesign = "EXPERIMENT RESULTS" in p
            sel = "B" if redesign else "A"
            archs = [
                {
                    "name": "A",
                    "principle": "breakaway magnet",
                    "key_risk": "r",
                    "origin": "adjacent_industry_transfer",
                    "closest_prior_art": "SafeBreak",
                    "status": "rejected" if redesign else "selected",
                }
            ]
            if self.challenger:
                archs.append(
                    {
                        "name": "B",
                        "principle": "strain-relief spiral",
                        "key_risk": "r",
                        "origin": "combination_of_established",
                        "closest_prior_art": "coiled tubing",
                        "status": "selected" if redesign else "challenger",
                    }
                )
            archs.append(
                {
                    "name": "C",
                    "principle": "quantum tether",
                    "key_risk": "r",
                    "origin": "new_principle",
                    "status": "rejected",
                }
            )
            crit = [
                {
                    "statement": f"release force window exists for {sel}",
                    "importance": self.critical,
                    "uncertainty": "high",
                    "criterion": "engineering_feasibility",
                    "architecture": sel,
                    "discriminates": True,
                    "decision_if_false": "switch architecture",
                }
            ]
            reply = {
                "need_validation": nv,
                "closest_alternatives": [
                    {
                        "name": "SafeBreak",
                        "kind": "commercial",
                        "how_concept_differs": "d",
                        "clinically_meaningful": True,
                    }
                ],
                "solution_architectures": archs,
                "differentiation_assessment": "d",
                "fda_evidence_interpretation": "f",
                "engineering_requirements": [{"requirement": "release force", "target": "15-25 N", "basis": "assumed"}],
                "failure_modes": [{"mode": "premature release", "effect": "feed stop", "mitigation": "detent"}],
                "materials_and_components": ["magnet", "housing"],
                "validation_plan": [],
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
                "evidence_requests": [],
                "opportunity_assessment": {
                    k: {"score": 4, "basis": "inference", "evidence": [], "assumptions": "a", "uncertainty": "medium"}
                    for k in props["opportunity_assessment"]["required"]
                },
                "critical_assumptions": crit,
            }
        elif "success_criteria" in props:
            arch = "B" if "exists for B" in p else "A"
            m = self.margins[arch]
            reply = {
                "hypothesis": f"margin of {arch} is positive",
                "comparator": "standard extension set",
                "parameters": [{"name": "pull", "value": "30 N", "source": "ASSUMED"}],
                "success_criteria": [{"metric": "outputs.margin", "op": ">=", "threshold": 1}],
                "failure_criteria": [{"metric": "outputs.margin", "op": "<", "threshold": 0}],
                "measurement_uncertainty": "+/-0.2 N",
                "method": "parameter sweep",
                "decision_implications": {
                    "if_supported": "test at higher fidelity",
                    "if_contradicted": "switch",
                    "if_inconclusive": "refine",
                },
                "script": f"import json\njson.dump({{'outputs': {{'margin': {m}}}}}, open('results.json', 'w'))\nprint('m', {m})\n",
                "bench_protocol": "pull-test rig, n=20",
                "bill_of_materials": ["force gauge"],
            }
        elif "architecture_implication" in props:
            reply = {
                "outcome": "supported",
                "interpretation": "i",
                "threats_to_validity": ["assumed pull"],  # deliberately naive
                "requirement_updates": [{"requirement": "release force", "target": "18-22 N", "basis": "sweep"}],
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
                "portfolio_verdict": "v",
            }
        elif "verdict" in props:
            reply = {"verdict": "accept_with_changes", "findings": []}
        elif "script" in props:
            reply = {
                "script": "import json\njson.dump({'x': 1}, open('results.json', 'w'))\n",
                "assumptions": [],
                "limitations": [],
                "interpretation_guide": "g",
            }
        else:
            from cbid_rnd.providers.base import Outcome, ProviderResult

            return ProviderResult(self.name, Outcome.MALFORMED, detail="unexpected schema")
        self.script = [reply]
        return super().run(req, _token, on_start)


def setup(root, n=1, policy=None, state=None, **kw):
    provs = {"claude": LoopResponder("claude", **kw), "codex": LoopResponder("codex", **kw)}
    c = make_ctx(root, provs, extras={"http": HttpClient("t", 0, 5, fetcher=FunnelWeb())}, policy=policy)
    c.db.set_state("competition_requirements_summary", "VERIFIED test")
    pids = []
    for i in range(n):
        with c.db.tx():
            pid = c.db.execute(
                "INSERT INTO projects(slug,title,area,status,dossier,score,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    f"p{i}",
                    f"Project {i}",
                    "x",
                    "candidate",
                    dumps({"problem_statement": "p", "proposed_by": "claude"}),
                    25.0,
                    now(),
                    now(),
                ),
            ).lastrowid
            cit = c.db.execute(
                "INSERT INTO citations(source,external_id,title,abstract,year,verified,retrieved_at) VALUES(?,?,?,?,?,?,?)",
                ("pubmed", f"7{pid}", "Study", SOURCE, 2022, 1, now()),
            ).lastrowid
            c.db.execute(
                "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
                (
                    pid,
                    "claim",
                    "verified_source",
                    json.dumps([cit]),
                    json.dumps({"quote": "dislodgement occurred"}),
                    now(),
                ),
            )
        pids.append(pid)
    c.db.set_state("campaign", json.dumps({"carryover": pids, "started_at": now() - 1, **(state or {})}))
    return c, pids


def cycle(c, n=10):
    for _ in range(n):
        plan_next(c, max_new=6)
        build_scheduler(c).run(max_tasks=30)


def exps(c, pid):
    return [
        dict(r)
        for r in c.db.all(
            "SELECT id, fidelity, outcome, status, parent_id, architecture, validated, analysis "
            "FROM experiments WHERE project_id=? ORDER BY id",
            (pid,),
        )
    ]


def test_failed_experiment_triggers_justified_redesign(root):
    c, (pid,) = setup(root, margins={"A": -1.0, "B": 2.0})
    cycle(c, 8)
    e = exps(c, pid)
    first = e[0]
    assert first["architecture"] == "A" and first["outcome"] == "contradicted" and first["validated"] == 1
    an = json.loads(first["analysis"])
    assert an["disagreement"] is True  # the analyst said 'supported'; the preregistered criteria decide
    sw = c.db.one("SELECT decision, rationale, experiment_id FROM design_decisions WHERE kind='architecture_switch'")
    assert sw and "to B" in sw["decision"] and sw["experiment_id"] == first["id"] and "contradicted" in sw["rationale"]
    d = json.loads(c.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)))
    assert "2" in d["deep"]  # the dossier was redesigned
    assert [a["name"] for a in d["deep"]["2"]["data"]["solution_architectures"] if a["status"] == "selected"] == ["B"]
    assert any(x["architecture"] == "B" for x in e)  # the new architecture's assumption is being tested
    st = {
        r["statement"]: r["status"]
        for r in c.db.all("SELECT statement, status FROM assumptions WHERE project_id=?", (pid,))
    }
    assert st["release force window exists for A"] == "refuted"


def test_failed_experiment_without_alternative_proposes_termination(root):
    c, (pid,) = setup(root, margins={"A": -1.0}, challenger=False)
    cycle(c, 6)
    r = c.db.one(
        "SELECT decision, status, approval_id, source FROM research_decisions WHERE project_id=? AND decision='terminate'",
        (pid,),
    )
    assert r and r["status"] == "proposed" and r["approval_id"] and r["source"].startswith("experiment:")
    assert c.db.scalar("SELECT status FROM projects WHERE id=?", (pid,)) == "paused"
    n = c.db.scalar("SELECT count(*) FROM experiments WHERE project_id=?", (pid,))
    cycle(c, 3)
    assert (
        c.db.scalar("SELECT count(*) FROM experiments WHERE project_id=?", (pid,)) == n
    )  # not re-investigated (criterion 4)


def test_promising_experiment_triggers_more_informative_follow_up_then_escalation(root):
    c, (pid,) = setup(root, margins={"A": 2.0, "B": 2.0})
    cycle(c, 10)
    e = exps(c, pid)
    assert [x["fidelity"] for x in e[:3]] == ["computational", "sensitivity", "bench"]
    assert e[1]["parent_id"] == e[0]["id"] and e[2]["parent_id"] == e[1]["id"]
    assert e[0]["outcome"] == e[1]["outcome"] == "supported"
    assert e[2]["status"] == "planned" and e[2]["outcome"] is None  # bench is never simulated ...
    assert (
        c.db.scalar(
            "SELECT count(*) FROM notifications WHERE event_type='director_decision' AND text LIKE '%equipment%'"
        )
        >= 1
    )
    fu = c.db.all("SELECT rationale FROM design_decisions WHERE kind='follow_up'")
    assert fu and "more informative" in fu[0]["rationale"]
    assert c.db.one(
        "SELECT 1 FROM artifacts WHERE project_id=? AND kind='bench_protocol'", (pid,)
    )  # ... it is escalated with a protocol


def test_conclusions_update_persistent_state_and_scores(root):
    c, (pid,) = setup(root, margins={"A": 2.0})
    cycle(c, 1)  # dossier v1 only
    r0 = latest_assessment(c, pid, "readiness")
    cycle(c, 4)
    a = c.db.one("SELECT status, evidence FROM assumptions WHERE project_id=? AND architecture='A'", (pid,))
    assert a["status"] == "validated" and json.loads(a["evidence"])[0]["outcome"] == "supported"
    req = c.db.all(
        "SELECT version, path, origin FROM artifacts WHERE project_id=? AND kind='requirements' ORDER BY version",
        (pid,),
    )
    assert len(req) >= 2 and req[-1]["origin"].startswith("experiment:")
    assert "18-22 N" in (root / req[-1]["path"]).read_text()
    assert c.db.one("SELECT 1 FROM design_decisions WHERE project_id=? AND kind='requirement_update'", (pid,))
    r1 = latest_assessment(c, pid, "readiness")
    assert r1["method"] == "readiness-v2" and r1["score"] > r0["score"]
    assert (
        "preregistered experiment supported its hypothesis"
        in r1["detail"]["components"]["reduction_to_practice"]["evidence"]
    )
    for kind in ("architecture", "fmea", "bom", "model"):
        assert c.db.one("SELECT 1 FROM artifacts WHERE project_id=? AND kind=?", (pid, kind)), kind
    flags = [
        x.get("novelty_flag")
        for x in json.loads(c.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)))["deep"]["1"]["data"][
            "solution_architectures"
        ]
        if x["name"] == "C"
    ]
    assert flags[0]  # 'new principle' without prior art is flagged, not rewarded
    acts = c.db.all("SELECT voi, components, status FROM research_actions WHERE project_id=?", (pid,))
    assert acts and json.loads(acts[0]["components"])["p_change_decision"] > 0  # transparent VOI recorded


def test_contradiction_lowers_opportunity_score(root):
    c, (pid,) = setup(root, margins={"A": -1.0}, challenger=False)
    cycle(c, 1)
    o0 = latest_assessment(c, pid, "opportunity")
    cycle(c, 4)
    o1 = latest_assessment(c, pid, "opportunity")
    assert o1["method"] == "opportunity-v2+experiments" and o1["score"] < o0["score"]
    assert o1["detail"]["criteria"]["engineering_feasibility"]["score"] == 2


def test_loop_is_bounded_by_experiment_cap_and_budget(root):
    c, (pid,) = setup(root, margins={"A": 0.5}, state={"max_experiments_per_project": 2})  # always inconclusive
    cycle(c, 10)
    assert c.db.scalar("SELECT count(*) FROM experiments WHERE project_id=?", (pid,)) == 2
    assert (
        c.db.scalar("SELECT count(*) FROM notifications WHERE event_type='director_decision' AND text LIKE '%cap%'")
        >= 1
    )
    c2, (p2,) = setup(root / "b", policy={"invocations": {"max_per_day": 2}})
    cycle(c2, 4)
    assert c2.db.scalar("SELECT count(*) FROM provider_executions") <= 2  # gateway budget still binds the loop
    assert c2.db.scalar("SELECT count(*) FROM tasks WHERE status='pending' AND error LIKE 'deferred:%'") >= 1


def test_need_first_gates(root):
    assert L.screen_gate({"clinical_significance": 4, "solution_limitations": 2, "specificity": 4})[0] is False
    assert L.screen_gate({"clinical_significance": 4, "solution_limitations": 3, "specificity": 3})[0] is True
    verdict, why = L.need_established({"need_validation": {"who": [{"status": "inference"}]}})
    assert verdict == "not_established"
    assert (
        L.need_established(
            {
                "need_validation": {"who": [{"status": "verified"}], "frequency": [{"status": "verified"}]},
                "closest_alternatives": [{"adequately_solves": True}],
            }
        )[0]
        == "already_solved"
    )
    c, (pid,) = setup(root)
    with c.db.tx():
        c.db.execute(
            "UPDATE projects SET dossier=? WHERE id=?", (dumps({"deep": {"1": {"data": {"need_validation": {}}}}}), pid)
        )
    L.store_assumptions(
        c, pid, [{"statement": "s", "importance": 5, "uncertainty": "high", "decision_if_false": "x"}], "t"
    )
    assert L.plan_project(c, lambda spec: None, pid) == "gate:not_established"
    assert pid in S.blocked_projects(c)  # suspended: no experiment investment before the need is established


def test_value_of_information_prefers_cheap_decisive_tests(root):
    c, (pid,) = setup(root)
    hi = {"importance": 5, "uncertainty": "high", "discriminates": 1}
    lo = {"importance": 2, "uncertainty": "low", "discriminates": 0}
    a = L.voi(c, hi, "computational", 2, 50)
    assert a["voi"] > L.voi(c, lo, "computational", 2, 50)["voi"]
    assert a["voi"] > L.voi(c, hi, "bench", 2, 50)["voi"]  # cheaper decisive test first
    assert L.voi(c, hi, "bench", 2, 5)["deadline_relevance"] < 1  # deadline-aware
