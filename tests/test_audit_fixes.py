"""Regression tests for the defects reproduced from the 2026-12-12 independent audit (mocked providers only)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from cbid_rnd import sandbox
from cbid_rnd.db import dumps, now
from cbid_rnd.workflows import assessment as A
from cbid_rnd.workflows import strategy as S
from cbid_rnd.workflows.sources import HttpClient, PubMed, ResponseTooLarge, SourceError
from conftest import jail_required_or_skip, make_ctx


def _project(c, title="Alpha", status="candidate", dossier=None) -> int:
    with c.db.tx():
        return c.db.execute(
            "INSERT INTO projects(slug,title,area,status,dossier,score,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (title.lower(), title, "x", status, dumps(dossier or {"problem_statement": "p"}), 25.0, now(), now()),
        ).lastrowid


def _cit(c, abstract, source="pubmed", ext=None, title="Study") -> int:
    with c.db.tx():
        return c.db.execute(
            "INSERT INTO citations(source,external_id,title,abstract,year,url,verified,retrieved_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                source,
                ext or str(abs(hash(abstract)) % 10**9),
                title,
                abstract,
                2022,
                "https://pubmed.ncbi.nlm.nih.gov/1/",
                1,
                now(),
            ),
        ).lastrowid


LONG = (
    ("Background filler sentence about hospital care. " * 20)
    + "Unplanned gastrostomy dislodgement occurred in 14.8 percent of infants within thirty days. "
    + ("More filler. " * 40)
)


# --- defect 2: reviewer context -------------------------------------------------------------------------------
def test_evidence_pack_includes_quote_beyond_700_chars_with_passage_url_and_machine_check(ctx):
    cid = _cit(ctx, LONG)
    q = "dislodgement occurred in 14.8 percent of infants"
    assert LONG.find(q) > 700  # the old reviewer context (abstract[:700]) could never contain it
    data = {
        "need_validation": {
            "frequency": [{"statement": "14.8% dislodge", "status": "verified", "citation_id": cid, "quote": q}],
            "consequences": [
                {
                    "statement": "verified_source: re-operation follows",
                    "status": "hypothesis",
                    "citation_id": cid,
                    "quote": "this text is not in the source",
                    "verification": "downgraded",
                }
            ],
        },
        "closest_alternatives": [],
    }
    text, machine = A.review_evidence_pack(ctx, data)
    assert A.PACK_MARKER in text and q in text
    assert "MACHINE CHECK: quote found verbatim" in text and "https://pubmed.ncbi.nlm.nih.gov/1/" in text
    assert f"SOURCE cit {cid}" in text and "EXCERPT" in text  # long abstract: windowed, quote fully included
    assert "does NOT prove that the claim interprets them correctly" in text  # quotation check != interpretation
    assert "context_unavailable" in text
    assert "MACHINE CHECK FAILED" in text and "verified_source: re-operation" not in text  # contradictory label removed
    assert machine == {cid: [q]}


def test_old_review_material_regression_quote_now_reaches_reviewer(ctx):
    from cbid_rnd.workflows.campaign import deep_review_material

    cid = _cit(ctx, LONG)
    q = "dislodgement occurred in 14.8 percent of infants"
    pid = _project(
        ctx,
        dossier={
            "deep": {
                "1": {
                    "data": {
                        "need_validation": {
                            "frequency": [{"statement": "s", "status": "verified", "citation_id": cid, "quote": q}]
                        },
                        "closest_alternatives": [],
                    },
                    "by": "codex",
                    "measured": {},
                }
            }
        },
    )
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
            (pid, "[frequency] s", "verified_source", json.dumps([cid]), json.dumps({"quote": q}), now()),
        )
    text = deep_review_material(ctx, pid, 1)
    pack = text.split(A.PACK_MARKER, 1)[1]
    assert q in pack  # the quote is in the SOURCE section, not only in the dossier body


def test_downgrade_strips_verified_label_from_free_text():
    assert (
        A.clean_claim_label("verified_source: Early dislodgement causes re-operation.")
        == "Early dislodgement causes re-operation."
    )
    assert A.clean_claim_label("[Verified] x (verified) y") == "x y"
    assert A.clean_claim_label("Unverified prevalence estimate") == "Unverified prevalence estimate"


def test_reviewer_cannot_call_machine_verified_quote_fabricated():
    from cbid_rnd.workflows.review import annotate_with_machine_checks

    findings = [
        {
            "severity": "critical",
            "location": "need_validation.frequency",
            "category": "fabricated_quote",
            "issue": "Quote attributed to cit 12 does not appear in the supplied source text",
            "evidence": "excerpt",
        },
        {
            "severity": "major",
            "location": "x",
            "issue": "Interpretation overreaches cit 12",
            "evidence": "e",
            "category": "unsupported_interpretation",
        },
    ]
    assert annotate_with_machine_checks(findings, {"12": ["dislodgement occurred in 14.8 percent"]}) == 1
    assert findings[0]["category"] == "context_unavailable" and "machine check" in findings[0]["machine_check"]
    assert findings[1]["category"] == "unsupported_interpretation" and "machine_check" not in findings[1]


# --- defect 3: opportunity score -------------------------------------------------------------------------------
def _assessment(ev_clin, ev_nov):
    base = {
        k: {"score": 4, "basis": "inference", "evidence": [], "assumptions": "a", "uncertainty": "medium"}
        for k in A.OPPORTUNITY_WEIGHTS
    }
    base["clinical_importance"] = {
        "score": 5,
        "basis": "verified",
        "evidence": ev_clin,
        "assumptions": "",
        "uncertainty": "low",
    }
    base["novelty_differentiation"] = {
        "score": 5,
        "basis": "verified",
        "evidence": ev_nov,
        "assumptions": "",
        "uncertainty": "low",
    }
    return base


def test_prevalence_citation_cannot_establish_novelty_but_prior_art_can(ctx):
    prev = _cit(ctx, "Dislodgement occurred in 12% of children within 30 days.")
    pat = _cit(
        ctx,
        "A breakaway enteral connector separates at a predetermined axial load.",
        source="patent_europepmc",
        ext="EP1",
    )
    cits = A.verified_citations(ctx, [prev, pat])
    ev_prev = [{"citation_id": prev, "quote": "Dislodgement occurred in 12% of children", "supports": "x"}]
    r = A.opportunity_v2(_assessment(ev_prev, ev_prev), cits)
    assert (
        r["criteria"]["clinical_importance"]["basis"] == "verified"
        and r["criteria"]["clinical_importance"]["score"] == 5
    )
    nov = r["criteria"]["novelty_differentiation"]
    assert nov["basis"] == "inference" and nov["score"] == 4 and nov["uncertain"] and nov["uncertainty"] == "high"
    assert "cannot establish novelty_differentiation" in nov["rejected_evidence"][0]["reason"]
    ev_pat = [{"citation_id": pat, "quote": "separates at a predetermined axial load", "supports": "closest prior art"}]
    r2 = A.opportunity_v2(_assessment(ev_prev, ev_pat), cits)
    assert r2["criteria"]["novelty_differentiation"]["basis"] == "verified" and r2["score"] > r["score"]
    # weights unchanged (director-approved 25/25/20/15/10/5)
    assert A.OPPORTUNITY_WEIGHTS == {
        "clinical_importance": 25,
        "novelty_differentiation": 25,
        "engineering_feasibility": 20,
        "validation_feasibility": 15,
        "commercial_adoption": 10,
        "resource_access": 5,
    }


def test_fabricated_opportunity_quote_and_missing_criteria_are_uncertain(ctx):
    prev = _cit(ctx, "Dislodgement occurred in 12% of children within 30 days.")
    cits = A.verified_citations(ctx, [prev])
    a = _assessment([{"citation_id": prev, "quote": "invented words not in the abstract", "supports": "x"}], [])
    del a["resource_access"]
    r = A.opportunity_v2(a, cits)
    assert r["complete"] is False and r["criteria"]["resource_access"]["uncertain"]
    assert r["criteria"]["clinical_importance"]["basis"] == "inference"
    assert r["criteria"]["clinical_importance"]["rejected_evidence"][0]["reason"].startswith("quote not found")


def test_opportunity_mandatory_in_dossier_and_scoring_schemas():
    from cbid_rnd.workflows.campaign import DEEP_SCHEMA
    from cbid_rnd.workflows.evaluation import SCORING_SCHEMA

    for sch in (DEEP_SCHEMA, SCORING_SCHEMA):
        assert "opportunity_assessment" in sch["required"]
        assert set(sch["properties"]["opportunity_assessment"]["required"]) == set(A.OPPORTUNITY_WEIGHTS)


# --- defect 4: readiness ---------------------------------------------------------------------------------------
def test_readiness_counts_demonstrated_evidence_only_and_updates_after_milestones(ctx):
    data = {
        "need_validation": {},
        "closest_alternatives": [],
        "engineering_requirements": [{"requirement": "r"}],
        "validation_plan": [{"hypothesis": "bench test will show 15 points better"}],
        "overall_assessment": {"verdict": "revise"},
    }
    pid = _project(ctx, dossier={"deep": {"1": {"data": data}}})
    r0 = A.update_readiness(ctx, pid, "dossier_v1")
    assert (
        r0["method"] == "readiness-v2" and r0["components"]["reduction_to_practice"]["score"] == 0
    )  # plans earn nothing
    assert set(r0["components"]) == {"problem", "solution", "reduction_to_practice", "pathway"}
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO experiments(project_id,name,status,created_at,updated_at,validated) VALUES(?,?,?,?,?,?)",
            (pid, "Computational model: x", "completed", now(), now(), 0),
        )  # ran, but results invalid
    assert A.update_readiness(ctx, pid, "experiment")["components"]["reduction_to_practice"]["score"] == 0
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO experiments(project_id,name,status,created_at,updated_at,validated) VALUES(?,?,?,?,?,?)",
            (pid, "Computational model: y", "completed", now(), now(), 1),
        )
    r2 = A.update_readiness(ctx, pid, "experiment")
    assert r2["components"]["reduction_to_practice"]["score"] == 5 and r2["score"] > r0["score"]
    hist = ctx.db.all(
        "SELECT trigger, score FROM score_assessments WHERE project_id=? AND kind='readiness' ORDER BY id", (pid,)
    )
    assert [h["trigger"] for h in hist] == ["dossier_v1", "experiment"]  # unchanged recomputation adds no row
    assert ctx.db.scalar("SELECT score FROM projects WHERE id=?", (pid,)) == 25.0  # legacy score preserved


# --- defect 1: strategic decisions -------------------------------------------------------------------------------
CMP = {
    "by": "claude",
    "key": "campaign:compare:test",
    "portfolio_verdict": "none competitive",
    "what_is_missing": ["a sponsor"],
    "ranking": [
        {
            "project_id": 0,
            "rank": 1,
            "rationale": "r",
            "competitive_now": False,
            "key_uncertainty": "u",
            "next_experiment": "week-1 kill gate",
        }
    ],
    "eliminated": [],
}


def _cmp(keep, elim):
    c = json.loads(json.dumps(CMP))
    c["ranking"][0]["project_id"] = keep
    c["eliminated"] = [{"project_id": p, "reason": "prior art already solved it"} for p in elim]
    return c


def _review(ctx, pid, text):
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO tasks(id,kind,title,status,priority,payload,project_id,created_at,updated_at,finished_at,result) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"rv{pid}",
                "cross_review",
                "r",
                "succeeded",
                1,
                json.dumps({"text": text}),
                pid,
                now(),
                now(),
                now(),
                json.dumps({"verdict": "reject"}),
            ),
        )


def test_compare_becomes_persistent_decisions_with_human_authority(ctx):
    keep, gone, gap = _project(ctx, "Keep"), _project(ctx, "Gone"), _project(ctx, "Gap")
    cid = _cit(ctx, LONG)
    q = "dislodgement occurred in 14.8 percent of infants"
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
            (gap, "[frequency] s", "verified_source", json.dumps([cid]), json.dumps({"quote": q}), now()),
        )
    _review(ctx, gap, f'dossier "quote": "{q}" SOURCE TEXTS (only the citations the dossier relies on): ' + LONG[:700])
    _review(ctx, gone, "EVIDENCE PACK v2 complete context")
    S.decisions_from_compare(ctx, _cmp(keep, [gone, gap]), "campaign:compare:test")
    dec = {r["project_id"]: dict(r) for r in ctx.db.all("SELECT * FROM research_decisions")}
    assert (
        dec[keep]["decision"] == "revise"
        and dec[keep]["status"] == "applied"
        and "kill gate" in dec[keep]["conditions"]
    )
    # review lacked citation context -> suspended for reassessment, NOT terminated
    assert dec[gap]["decision"] == "suspend" and "incomplete citation context" in dec[gap]["rationale"]
    # termination is proposed only; the director decides; meanwhile it is no longer an active candidate
    assert dec[gone]["decision"] == "terminate" and dec[gone]["status"] == "proposed" and dec[gone]["approval_id"]
    st = dict(ctx.db.all("SELECT id, status FROM projects"))
    assert st[gone] == "paused" and st[gap] == "paused" and st[keep] == "candidate"
    assert json.loads(dec[gone]["evidence"])["eliminated_reason"]  # evidence recorded
    ctx.approvals.approve(dec[gone]["approval_id"], "director")
    assert S.sync_decisions(ctx) == {"applied": 1}
    assert ctx.db.scalar("SELECT status FROM projects WHERE id=?", (gone,)) == "terminated"
    # idempotent
    S.decisions_from_compare(ctx, _cmp(keep, [gone, gap]), "campaign:compare:test")
    assert ctx.db.scalar("SELECT count(*) FROM research_decisions") == 3


def test_terminated_concepts_are_not_reinvestigated_without_new_evidence(ctx):
    from cbid_rnd.workflows.campaign import portfolio

    a, b = _project(ctx, "A"), _project(ctx, "B")
    old = _cit(ctx, "Old evidence sentence about dislodgement rates.")
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
            (b, "s", "verified_source", json.dumps([old]), "{}", now()),
        )
    ctx.db.set_state("campaign", json.dumps({"carryover": [a, b]}))
    _review(ctx, b, "EVIDENCE PACK v2")
    S.decisions_from_compare(ctx, _cmp(a, [b]), "k1")
    assert portfolio(ctx) == [a]  # blocked while the termination is proposed and after it is applied
    with pytest.raises(ValueError, match="no new"):
        S.request_reopen(ctx, b, [old], "same evidence again")
    new = _cit(ctx, "A new registry reports 9% early dislodgement with a denominator of 4,000 procedures.")
    did = S.request_reopen(ctx, b, [new], "new denominator data")
    r = ctx.db.one("SELECT decision, status, approval_id FROM research_decisions WHERE id=?", (did,))
    assert r["decision"] == "reopen" and r["status"] == "proposed" and r["approval_id"]  # still needs the director
    assert portfolio(ctx) == [a]
    ctx.approvals.approve(r["approval_id"], "director")
    S.sync_decisions(ctx)
    assert portfolio(ctx) == [a, b]


def test_exhausted_portfolio_produces_new_discovery_tasks_not_zero(ctx):
    """Reproduces the audit: after a comparison rejects 7 of 8, the planner produced zero tasks."""
    from cbid_rnd.workflows.director import plan_next

    ctx.db.set_state("competition_requirements_summary", "VERIFIED test")
    pids = [_project(ctx, f"P{i}") for i in range(4)]
    with ctx.db.tx():
        for p in pids:
            ctx.db.execute(
                "UPDATE projects SET dossier=? WHERE id=?", (dumps({"deep": {"1": {"data": {}}, "2": {"data": {}}}}), p)
            )
            ctx.db.execute(
                "INSERT INTO tasks(id,kind,title,status,priority,payload,project_id,created_at,updated_at,idempotency_key) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    f"cmp{p}",
                    "engineering_compute",
                    "c",
                    "succeeded",
                    1,
                    "{}",
                    p,
                    now(),
                    now(),
                    f"campaign:compute:{p}:v1",
                ),
            )
        ctx.db.execute(
            "INSERT INTO tasks(id,kind,title,status,priority,payload,created_at,updated_at,idempotency_key) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "cmpx",
                "campaign_compare",
                "c",
                "succeeded",
                1,
                json.dumps({"project_ids": pids}),
                now(),
                now(),
                "campaign:compare:v1",
            ),
        )
    for p in pids[1:]:
        _review(ctx, p, "EVIDENCE PACK v2")
    cmp_ = _cmp(pids[0], pids[1:]) | {"key": "campaign:compare:v1"}
    ctx.db.set_state("campaign:compare", json.dumps(cmp_))
    ctx.db.set_state("campaign", json.dumps({"carryover": pids, "run": "f3", "harvest": {"settings": "broad"}}))
    created = plan_next(ctx, max_new=6)
    harvests = [ctx.queue.get(t) for t in created if ctx.queue.get(t).kind == "funnel_harvest"]
    assert any(h.payload["run"] == "f4" for h in harvests)  # a new discovery campaign, not zero tasks
    st = json.loads(ctx.db.get_state("campaign"))
    assert st["run"] == "f4" and st["carryover"] == [pids[0]]
    h = next(x.payload for x in harvests if x.payload["run"] == "f4")
    assert h["run"] == "f4" and h["exclude_texts"] and "P1" in h["exclude_texts"]  # failures inform the new run
    d = ctx.db.one("SELECT evidence FROM research_decisions WHERE decision='new_discovery'")
    assert json.loads(d["evidence"])["lessons"]["recurring_failures"].get("prior_art_or_already_solved") == 3
    # bounded: re-planning does not open another direction or re-compare the same candidates
    plan_next(ctx, max_new=6)
    assert ctx.db.scalar("SELECT count(*) FROM research_decisions WHERE decision='new_discovery'") == 1


def test_discovery_runs_are_capped_and_escalated(ctx):
    st = {"history": [{"run": "f4"}, {"run": "f5"}], "carryover": []}
    assert S.open_discovery_direction(ctx, st, CMP, "src-x") is None
    assert ctx.db.scalar("SELECT count(*) FROM notifications WHERE event_type='director_decision'") == 1


# --- defect 5: OS-enforced isolation --------------------------------------------------------------------------
needs_jail = jail_required_or_skip("OS isolation unavailable on this host (the sandbox fails closed)")


@needs_jail
def test_ast_bypass_cannot_read_host_files_or_reach_network(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOKEN-123")
    work = tmp_path / "w"
    work.mkdir()
    codes = [ord(ch) for ch in str(secret)]
    (work / "model.py").write_text(
        "import json\n"
        f"p = ''.join(chr(c) for c in {codes})\n"
        "out = {}\n"
        "try:\n    out['leak'] = open(p).read()\nexcept OSError as e:\n    out['leak'] = 'blocked'\n"
        "d = ''.join(chr(c) for c in [47, 104, 111, 109, 101, 47, 120])\n"
        "try:\n    out['home'] = open(d).read()\nexcept OSError:\n    out['home'] = 'blocked'\n"
        "json.dump(out, open('results.json', 'w'))\n"
    )
    assert sandbox.check_script((work / "model.py").read_text()) == []  # the AST gate alone would allow this
    run = sandbox.run_sandboxed(Path(__file__).resolve().parents[1], work)
    ok, why, data = sandbox.validate_results(run)
    assert ok, why
    assert data == {"leak": "blocked", "home": "blocked"}
    res = sandbox.isolation_check(Path(__file__).resolve().parents[1], max_age_s=0)
    assert res["observed"]["network"] == "blocked" and res["observed"]["cap_eff"] == "0000000000000000"


@needs_jail
def test_resource_limits_and_fresh_results(tmp_path):
    root = Path(__file__).resolve().parents[1]
    work = tmp_path / "w"
    work.mkdir()
    (work / "results.json").write_text('{"stale": true}')  # left over from an earlier run: must not count
    (work / "model.py").write_text("print('did nothing')\n")
    run = sandbox.run_sandboxed(root, work)
    assert run["exit_code"] == 0
    ok, why, _ = sandbox.validate_results(run)
    assert not ok and "not produced by this run" in why
    (work / "model.py").write_text("x = bytearray(3 * 1024 ** 3)\n")
    assert sandbox.run_sandboxed(root, work)["status"] == "limit_exceeded"
    (work / "model.py").write_text("x = 0\nwhile True:\n    x += 1\n")
    assert sandbox.run_sandboxed(root, work, timeout=2)["status"] == "timeout"
    (work / "model.py").write_text("import json\njson.dump({'v': float('nan')}, open('results.json', 'w'))\n")
    assert not sandbox.validate_results(sandbox.run_sandboxed(root, work))[0]  # NaN is not a valid result


def test_fails_closed_when_isolation_unavailable(tmp_path, monkeypatch):
    work = tmp_path / "w"
    work.mkdir()
    (work / "model.py").write_text("import json\njson.dump({'a': 1}, open('results.json', 'w'))\n")
    monkeypatch.setitem(
        sandbox._probe_cache, "result", {"at": 1e18, "ok": False, "problems": ["unshare not permitted"]}
    )
    run = sandbox.run_sandboxed(tmp_path, work)
    assert run["status"] == "isolation_unavailable" and run["exit_code"] is None
    assert not (work / "results.json").exists() and not sandbox.validate_results(run)[0]


def test_compute_task_records_blocked_deliverable_when_isolation_unavailable(root, monkeypatch):
    from cbid_rnd.app import build_scheduler
    from cbid_rnd.models import TaskSpec
    from test_campaign import CampaignResponder

    c = make_ctx(root, {"claude": CampaignResponder("claude"), "codex": CampaignResponder("codex")})
    pid = _project(
        c,
        dossier={
            "deep": {
                "1": {
                    "data": {
                        "computational_model_spec": {
                            "question": "q",
                            "approach": "a",
                            "parameters": [],
                            "outputs": "o",
                            "decision_relevance": "r",
                        },
                        "engineering_requirements": [],
                    }
                }
            }
        },
    )
    monkeypatch.setitem(sandbox._probe_cache, "result", {"at": 1e18, "ok": False, "problems": ["no userns"]})
    tid = c.queue.enqueue(TaskSpec("engineering_compute", "c", payload={"project_id": pid}, project_id=pid))
    build_scheduler(c).run(max_tasks=3)
    t = c.db.one("SELECT status, deliverable_status FROM tasks WHERE id=?", (tid,))
    assert t["status"] == "succeeded" and t["deliverable_status"] == "blocked"  # executed task != validated deliverable
    e = c.db.one("SELECT status, validated FROM experiments")
    assert e["status"] == "failed" and e["validated"] == 0


# --- defect 6: HTTP truncation and caching --------------------------------------------------------------------
def test_oversized_response_is_rejected_not_truncated(monkeypatch):
    import urllib.request

    from cbid_rnd.workflows import sources

    class Resp(io.BytesIO):
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: Resp(b"x" * 101))
    with pytest.raises(ResponseTooLarge):
        sources.urllib_fetch("https://example.org/", {}, max_bytes=100)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: Resp(b"x" * 100))
    assert len(sources.urllib_fetch("https://example.org/", {}, max_bytes=100)[1]) == 100


def test_incomplete_response_detected_by_content_length(monkeypatch):
    import urllib.request

    from cbid_rnd.workflows import sources

    class Resp(io.BytesIO):
        status = 200
        headers = {"Content-Length": "500"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: Resp(b"{}"))
    with pytest.raises(sources.IncompleteResponse):
        sources.urllib_fetch("https://example.org/", {})


def test_malformed_response_is_never_cached_and_poisoned_entries_are_dropped(ctx):
    calls = []
    good = b'{"esearchresult": {"count": "1", "idlist": ["1"]}}'
    bodies = [b'{"esearchresult": {"count": "3", "idlist": ["1"', b'{"esearchresult"', good]

    def fetch(url, h):
        calls.append(url)
        return 200, bodies.pop(0) if bodies else good

    http = HttpClient("ua", 0, fetcher=fetch, db=ctx.db, cache=ctx.cache, ttls={"source_retrieval": 3600}, retries=2)
    assert (
        http.get_json("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", {"term": "x"})["esearchresult"][
            "count"
        ]
        == "1"
    )
    assert len(calls) == 3  # two malformed bodies retried, not cached
    http.get_json("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", {"term": "x"})
    assert len(calls) == 3  # the complete body is cached
    # an entry cached before this fix (truncated) is discarded and refetched
    import base64

    from cbid_rnd.gateway import cache_key

    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?term=y"
    ctx.cache.put("source", cache_key("source", url=url), base64.b64encode(b'{"trunc').decode(), 3600)
    assert http.get_json("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", {"term": "y"})
    assert len(calls) == 4
    bad = HttpClient(
        "ua",
        0,
        fetcher=lambda u, h: (200, b"{"),
        db=ctx.db,
        cache=ctx.cache,
        ttls={"source_retrieval": 3600},
        retries=1,
    )
    with pytest.raises(SourceError):
        bad.get_json("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", {"term": "z"})


def test_pubmed_requests_are_bounded_batches():
    urls = []

    def fetch(url, h):
        urls.append(url)
        return 200, b"<PubmedArticleSet></PubmedArticleSet>"

    PubMed(HttpClient("ua", 0, fetcher=fetch)).abstracts([str(i) for i in range(250)])
    assert len(urls) == 3


def test_review_material_never_silently_drops_sections_or_unresolved_claims():
    """Audit 2026-12-12 night: dumps(data)[:30000] cut off the architectures, validation plan and verdict of 18 dossier
    versions. Every section must reach the reviewer; oversize sections are shortened in place with a marker; every
    unresolved (non-verified) claim is listed in the evidence pack."""
    from cbid_rnd.workflows.campaign import dossier_for_review

    data = {
        "need_validation": {
            "frequency": [{"statement": "s", "status": "verified", "citation_id": 1, "quote": "q" * 5000}]
        },
        "engineering_requirements": [{"requirement": "r" * 200}] * 200,
        "solution_architectures": [{"name": "A"}],
        "validation_plan": [{"step": "v" * 30000}],
        "overall_assessment": {"verdict": "revise"},
    }
    body, cut = dossier_for_review(data, budget=20000)
    for k in data:
        assert f'"{k}":' in body
    assert "validation_plan" in cut and "SECTION validation_plan SHORTENED FOR LENGTH" in body
    assert '"verdict": "revise"' in body and "q" * 100 not in body  # quote lives in the evidence pack, not twice
    assert len(body) < 21000


def test_evidence_pack_lists_every_unresolved_claim(root):
    c = make_ctx(root, {})
    data = {
        "need_validation": {
            "frequency": [
                {"statement": "hypothesis: x happens weekly", "status": "hypothesis"},
                {"statement": "y", "status": "inference"},
            ],
            "who": [{"statement": "z", "status": "unknown"}],
        }
    }
    pack, _ = A.review_evidence_pack(c, data)
    assert "UNRESOLVED CLAIMS (3" in pack and "x happens weekly" in pack and "[need_validation.who] unknown: z" in pack


def test_decisions_recorded_under_fallback_key_are_not_duplicated_by_the_planner(ctx):
    """Live finding 2026-12-12 night: the CLI recorded decisions under 'campaign:compare:v1' while the planner used the
    compare task's key -> every decision (and both termination approvals) would have been recorded twice."""
    keep, gone = _project(ctx, "Keep"), _project(ctx, "Gone")
    _review(ctx, gone, "EVIDENCE PACK v2")
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO tasks(id,kind,title,status,priority,payload,created_at,updated_at,finished_at,idempotency_key) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("cx", "campaign_compare", "c", "succeeded", 1, "{}", now(), now(), now(), "campaign:compare:daytime-x"),
        )
    cmp_ = _cmp(keep, [gone])
    cmp_.pop("key")
    assert S.compare_source(ctx, cmp_) == "campaign:compare:daytime-x"
    S.decisions_from_compare(ctx, cmp_, "campaign:compare:v1")
    S.decisions_from_compare(ctx, cmp_, S.compare_source(ctx, cmp_))
    assert ctx.db.scalar("SELECT count(*) FROM research_decisions") == 2
    assert ctx.db.scalar("SELECT count(*) FROM approvals WHERE action_type='research_decision'") == 1


def test_closed_run_does_not_refill_blocked_slots_with_weak_undeveloped_concepts(ctx):
    """Live finding: blocking 7 projects made portfolio() pull in the run's weakest never-developed concepts (legacy 3-14)."""
    from cbid_rnd.workflows.campaign import portfolio

    strong, weak = _project(ctx, "Strong"), _project(ctx, "Weak")
    with ctx.db.tx():
        for p, sc, dossier in ((strong, 30.0, {"deep": {"1": {"data": {}}}}), (weak, 4.0, {})):
            nid = ctx.db.execute(
                "INSERT INTO needs(run,fingerprint,source_type,statement,stage,project_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("f3", f"fp{p}", "workflow", f"need {p}", "concept", p, now(), now()),
            ).lastrowid
            ctx.db.execute("UPDATE projects SET need_id=?, score=?, dossier=? WHERE id=?", (nid, sc, dumps(dossier), p))
        ctx.db.execute(
            "INSERT INTO tasks(id,kind,title,status,priority,payload,created_at,updated_at,finished_at,idempotency_key) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("sc", "funnel_screen", "s", "succeeded", 1, "{}", now() - 10, now(), now() - 10, "funnel:f3:screen"),
        )
    ctx.db.set_state("campaign", json.dumps({"carryover": [], "run": "f3", "new_deep": 5}))
    assert portfolio(ctx) == [strong, weak]  # before any comparison the run's candidates are eligible
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO tasks(id,kind,title,status,priority,payload,created_at,updated_at,finished_at,idempotency_key) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "co",
                "campaign_compare",
                "c",
                "succeeded",
                1,
                json.dumps({"project_ids": [999]}),
                now(),
                now(),
                now(),
                "campaign:compare:other",
            ),
        )
    assert portfolio(ctx) == [
        strong,
        weak,
    ]  # a comparison of OTHER projects (e.g. a reassessment) does not close this run
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO tasks(id,kind,title,status,priority,payload,created_at,updated_at,finished_at,idempotency_key) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                "cc",
                "campaign_compare",
                "c",
                "succeeded",
                1,
                json.dumps({"project_ids": [strong]}),
                now(),
                now(),
                now(),
                "campaign:compare:x",
            ),
        )
    assert portfolio(ctx) == [
        strong
    ]  # after its own comparison the run is closed: no rehabilitation of undeveloped concepts


def test_comparison_applied_once_and_superseded_proposals_withdraw_their_approval(ctx):
    """Simulation finding: after evidence-pack reassessment, re-applying the ORIGINAL comparison proposed 5 terminations
    (5 approval requests) before the re-comparison decided; superseded proposals stayed in the director's queue."""
    keep, gap = _project(ctx, "Keep"), _project(ctx, "Gap")
    q = "dislodgement occurred in 14.8 percent of infants"
    cid = _cit(ctx, LONG)
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
            (gap, "[frequency] s", "verified_source", json.dumps([cid]), json.dumps({"quote": q}), now()),
        )
    _review(ctx, gap, f'dossier "quote": "{q}" SOURCE TEXTS (only the citations the dossier relies on): ' + LONG[:700])
    S.decisions_from_compare(ctx, _cmp(keep, [gap]), "cmp:1")
    assert S.active_decision(ctx, gap)["decision"] == "suspend"
    with ctx.db.tx():
        ctx.db.execute(
            "UPDATE tasks SET payload=? WHERE id=?", (json.dumps({"text": "EVIDENCE PACK v2 full"}), f"rv{gap}")
        )
    S.decisions_from_compare(ctx, _cmp(keep, [gap]), "cmp:1")  # same comparison again after the reassessment review
    assert S.active_decision(ctx, gap)["decision"] == "suspend"
    assert ctx.db.scalar("SELECT count(*) FROM approvals") == 0
    # a proposal superseded by a later decision withdraws its approval request (and tells the director)
    S.decisions_from_compare(ctx, _cmp(keep, [gap]), "cmp:2")  # now without a context gap -> terminate proposed
    aid = ctx.db.scalar(
        "SELECT approval_id FROM research_decisions WHERE project_id=? AND decision='terminate'", (gap,)
    )
    assert ctx.db.scalar("SELECT status FROM approvals WHERE id=?", (aid,)) == "pending"
    S.decisions_from_compare(ctx, _cmp(gap, []), "cmp:3")  # a later comparison keeps it: revise (applied) supersedes
    assert ctx.db.scalar("SELECT status FROM approvals WHERE id=?", (aid,)) == "expired"
    assert ctx.db.one("SELECT 1 FROM notifications WHERE event_type='approval_withdrawn'")


def test_reassessment_completes_even_after_a_later_comparison_replaced_the_state(ctx):
    """Simulation finding: a newer comparison (of a new discovery run) overwrote the stored comparison, so the
    re-comparison of the evidence-pack reassessed projects was never planned and they stayed suspended forever."""
    from cbid_rnd.workflows.campaign import plan_reassessment

    keep, gap = _project(ctx, "Keep"), _project(ctx, "Gap")
    with ctx.db.tx():
        ctx.db.execute(
            "UPDATE projects SET dossier=? WHERE id=?",
            (dumps({"deep": {"2": {"data": {}, "by": "codex", "measured": {}}}}), gap),
        )
    q = "dislodgement occurred in 14.8 percent of infants"
    cid = _cit(ctx, LONG)
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
            (gap, "[frequency] s", "verified_source", json.dumps([cid]), json.dumps({"quote": q}), now()),
        )
    _review(ctx, gap, f'dossier "quote": "{q}" SOURCE TEXTS (only the citations the dossier relies on): ' + LONG[:700])
    S.decisions_from_compare(ctx, _cmp(keep, [gap]), "campaign:compare:old")
    ctx.db.set_state("campaign:compare", json.dumps(_cmp(keep, []) | {"key": "campaign:compare:newer"}))
    planned = []
    plan_reassessment(ctx, planned.append, cap=16)
    assert [t.idempotency_key for t in planned] == [f"campaign:review:{gap}:v2:pack"]
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO tasks(id,kind,title,status,priority,payload,project_id,created_at,updated_at,idempotency_key) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("rp", "cross_review", "r", "succeeded", 1, "{}", gap, now(), now(), f"campaign:review:{gap}:v2:pack"),
        )
    planned = []
    plan_reassessment(ctx, planned.append, cap=16)
    assert [t.idempotency_key for t in planned] == ["campaign:compare:old:reassess"]
    assert set(planned[0].payload["project_ids"]) == {keep, gap}


def test_review_with_no_source_section_is_a_context_gap_and_its_termination_is_corrected(ctx):
    """Live finding 2026-12-12 night: P9/P12 review payloads had NO source section (cut off by the old length cap); the gap
    check then treated the whole payload as 'source' and found no gap, so terminations were proposed on reviews that saw
    no source text at all."""
    pid = _project(ctx, "NoSources")
    q = "dislodgement occurred in 14.8 percent of infants"
    cid = _cit(ctx, LONG)
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO findings(project_id,statement,evidence_level,citation_ids,quantitative,created_at) VALUES(?,?,?,?,?,?)",
            (pid, "[frequency] s", "verified_source", json.dumps([cid]), json.dumps({"quote": q}), now()),
        )
    _review(ctx, pid, f'dossier "quote": "{q}" ... (payload ends before any source text)')
    gap = S.review_context_gap(ctx, pid)
    assert gap["source_section_absent"] and gap["missing"] == gap["checked"] == 1
    # a termination recorded before the fix is corrected: suspend for reassessment; the approval request is withdrawn
    did = S.record_decision(
        ctx, pid, "terminate", "eliminated", {"verified_citation_ids": []}, source="campaign:compare:z"
    )
    aid = ctx.db.scalar("SELECT approval_id FROM research_decisions WHERE id=?", (did,))
    fixed = S.recheck_context(ctx, "campaign:compare:z")
    assert len(fixed) == 1 and S.active_decision(ctx, pid)["decision"] == "suspend"
    assert ctx.db.scalar("SELECT status FROM approvals WHERE id=?", (aid,)) == "expired"
    assert ctx.db.scalar("SELECT status FROM research_decisions WHERE id=?", (did,)) == "superseded"
    assert S.recheck_context(ctx, "campaign:compare:z") == []  # idempotent


def test_prepare_pilot_is_idempotent_keeps_budgets_and_queues_zero_call_kill_gate(ctx):
    from cbid_rnd.workflows.campaign import prepare_bounded_campaign

    pilot_id = "pilot-test"
    query = "synthetic AND (assumption OR test)"
    before = json.dumps(ctx.policy.data, sort_keys=True)
    ctx.db.set_state("campaign", json.dumps({"id": "daytime-x", "carryover": [15], "run": "f3", "status": "completed"}))
    st = prepare_bounded_campaign(ctx, pilot_id, [query])
    assert (
        st["id"] == pilot_id
        and st["run"] == "f3"
        and st["compute_survivors"] is False
        and st["max_experiments_per_project"] == 2
    )
    assert st["carryover"] == [15]  # lineage carried over from the previous campaign, not hard-coded
    assert json.loads(ctx.db.get_state("campaign_archive:daytime-x"))["status"] == "completed"  # history preserved
    assert prepare_bounded_campaign(ctx, pilot_id, [query])["started_at"] == st["started_at"]  # idempotent
    kg = ctx.db.one("SELECT kind, project_id, payload FROM tasks WHERE idempotency_key=?", (f"{pilot_id}:killgate:0",))
    assert kg["kind"] == "literature_search" and json.loads(kg["payload"])["query"] == query
    assert ctx.policy.is_deterministic("literature_search")  # the kill gate makes no model call
    assert json.dumps(ctx.policy.data, sort_keys=True) == before  # no budget changed
