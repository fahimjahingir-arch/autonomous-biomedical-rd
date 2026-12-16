"""Runtime enforcement of the context and execution policy (each section maps to a listed acceptance test)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time

import pytest

from cbid_rnd.app import build_scheduler
from cbid_rnd.db import now
from cbid_rnd.gateway import ContextCompiler, ContextItem, ContextTooLarge, InvokeSpec, efficiency_metrics
from cbid_rnd.models import TaskSpec
from cbid_rnd.policy import PolicyError, load_policy
from cbid_rnd.providers import GatewayBypassError, Outcome, ProviderRequest
from cbid_rnd.workflows import HANDLERS
from cbid_rnd.workflows.common import call_model
from conftest import ROOT, ScriptedProvider, make_ctx
from test_workflows import SCORES, FakeWeb

PKG = ROOT / "src" / "cbid_rnd"


def providers(claude=None, codex=None, cdefault='{"ok": true}', xdefault='{"ok": true}'):
    return {"claude": ScriptedProvider("claude", claude, cdefault), "codex": ScriptedProvider("codex", codex, xdefault)}


def n_calls(c) -> int:
    return sum(len(p.calls) for p in c.router.providers.values())


def run(c, n=10):
    return build_scheduler(c).run(max_tasks=n)


# --- machine-readable policy validated at startup ------------------------------------------------
@pytest.mark.parametrize(
    "override, msg",
    [
        ({"invocations": {"max_per_day": -1}}, "outside"),
        ({"invocations": {"bogus": 1}}, "unknown key"),
        ({"context": {"on_excess": "ignore"}}, "restructure|reject"),
        ({"review": {"routine": ["feasibility_analysis"]}}, "more than one review tier"),
        ({"deterministic": {"kinds": ["score_projects"]}}, "deterministic kinds"),
        ({"retries": {"max_attempts": "3"}}, "must be int"),
        ({"surprise": {}}, "unknown section"),
    ],
)
def test_invalid_policy_rejected_at_startup(root, override, msg):
    with pytest.raises(PolicyError, match=msg):
        load_policy(root, override)
    with pytest.raises(PolicyError):
        make_ctx(root, providers(), policy=override)


def test_policy_controls_runtime_limits(root):
    c = make_ctx(root, providers(), policy={"retries": {"max_attempts": 2}, "delegation": {"max_depth": 1}})
    assert c.queue.get(c.queue.enqueue(TaskSpec("echo", "x"))).max_attempts == 2
    assert c.settings.get("scheduler.max_delegation_depth") == 1


# --- 1. duplicate tasks do not trigger unnecessary invocations -----------------------------------------
def test_duplicate_tasks_single_invocation(root):
    c = make_ctx(root, providers())
    a = c.queue.enqueue(TaskSpec("llm", "q", payload={"prompt": "same question"}, idempotency_key="dup"))
    b = c.queue.enqueue(TaskSpec("llm", "q", payload={"prompt": "same question"}, idempotency_key="dup"))
    other = c.queue.enqueue(
        TaskSpec("llm", "q again", payload={"prompt": "same question"})
    )  # different task, same content
    run(c)
    assert a == b and n_calls(c) == 1
    assert c.queue.get(other).status == "succeeded" and c.queue.get(other).result["text"] == '{"ok": true}'
    m = efficiency_metrics(c.db)["measured"]
    assert m["invocations_avoided_cache"] + m["invocations_avoided_dedup"] == 1


def test_concurrent_identical_requests_deduplicated(root):
    class Slow(ScriptedProvider):
        def run(self, req, _token=None, on_start=None):
            time.sleep(0.4)
            return super().run(req, _token)

    c = make_ctx(root, {"claude": Slow("claude"), "codex": Slow("codex")})
    spec = InvokeSpec(purpose="p", instructions="identical", system="s")
    results = []

    def call():
        try:
            results.append(c.gateway.invoke(spec))
        finally:
            c.db.close()  # each thread closes its own connection

    threads = [threading.Thread(target=call) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 3 and all(r.result.ok for r in results)
    assert n_calls(c) == 1
    assert c.db.scalar("SELECT count(*) FROM gateway_events WHERE event='dedup_hit'") == 2


# --- 2. caching prevents redundant work; invalidation on change / staleness ----------------------------------
def test_source_and_research_caching(root):
    web = FakeWeb()
    from cbid_rnd.workflows.sources import HttpClient

    c = make_ctx(root, providers(), extras={})
    pol = c.policy
    c.extras["http"] = HttpClient(
        "ua",
        0,
        5,
        fetcher=web,
        db=c.db,
        cache=c.cache,
        ttls={
            "source_retrieval": pol.get("cache.source_retrieval_ttl_s"),
            "citation_metadata": pol.get("cache.citation_metadata_ttl_s"),
        },
    )
    c.queue.enqueue(TaskSpec("literature_search", "a", payload={"query": "sepsis"}))
    run(c)
    first = len(web.urls)
    c.queue.enqueue(TaskSpec("literature_search", "b", payload={"query": "sepsis"}))  # completed-research cache
    run(c)
    assert len(web.urls) == first
    c.cache.invalidate("research_task")
    c.queue.enqueue(TaskSpec("literature_search", "c", payload={"query": "sepsis"}))  # HTTP-level cache
    run(c)
    assert len(web.urls) == first
    assert c.db.scalar("SELECT count(*) FROM gateway_events WHERE event='http_cache_hit'") >= 3


def test_repeated_research_query_limit(root):
    web = FakeWeb()
    from cbid_rnd.workflows.sources import HttpClient

    c = make_ctx(
        root,
        providers(),
        extras={"http": HttpClient("ua", 0, 5, fetcher=web)},
        policy={"research": {"max_repeat_query_per_week": 1}, "cache": {"source_retrieval_ttl_s": 0}},
    )
    c.queue.enqueue(TaskSpec("literature_search", "a", payload={"query": "sepsis"}))
    run(c)
    first = len(web.urls)
    tid = c.queue.enqueue(TaskSpec("literature_search", "b", payload={"query": "sepsis"}))
    run(c)
    assert len(web.urls) == first and "repeat-query limit" in c.queue.get(tid).result["served_from"]
    assert len(c.queue.get(tid).result["citation_ids"]) == 2


def test_code_analysis_cache_invalidated_by_edit(root):
    review = {"verdict": "accept", "findings": []}
    c = make_ctx(root, providers(codex=[review, review]))
    (root / "m.py").write_text("x = 1\n")
    spec = lambda k: TaskSpec(
        "cross_review",
        "rev",
        payload={
            "implementer": "claude",
            "paths": ["m.py"],
            "criteria": ["c"],
        },
        idempotency_key=k,
    )
    c.queue.enqueue(spec("r1"))
    run(c)
    c.queue.enqueue(spec("r2"))  # unchanged file -> cache
    run(c)
    assert len(c.router.providers["codex"].calls) == 1
    (root / "m.py").write_text("x = 2\n")
    c.queue.enqueue(spec("r3"))  # edited -> new analysis
    run(c)
    assert len(c.router.providers["codex"].calls) == 2


def test_cache_expiry(root):
    c = make_ctx(root, providers(), policy={"cache": {"model_result_ttl_s": 1}})
    spec = InvokeSpec(purpose="p", instructions="q", system="s")
    c.gateway.invoke(spec)
    c.gateway.invoke(spec)
    assert n_calls(c) == 1
    c.db.execute("UPDATE cache_entries SET expires_at=?", (now() - 1,))
    c.gateway.invoke(spec)
    assert n_calls(c) == 2


# --- 3. deterministic tasks bypass AI providers ---------------------------------------------------------
def test_deterministic_tasks_never_call_providers(root):
    c = make_ctx(root, providers())
    for kind in ("daily_report", "weekly_report", "verify_citations", "echo"):  # offline deterministic kinds
        c.queue.enqueue(TaskSpec(kind, kind))
    run(c, 4)
    assert n_calls(c) == 0
    assert efficiency_metrics(c.db)["measured"]["invocations_avoided_deterministic"] == 4


def test_deterministic_kind_cannot_invoke_model(root, monkeypatch):
    def sneaky(ctx, task):
        return call_model(ctx, task, "please think").result.text

    monkeypatch.setitem(HANDLERS, "daily_report", sneaky)
    c = make_ctx(root, providers())
    tid = c.queue.enqueue(TaskSpec("daily_report", "sneaky"))
    run(c, 1)
    assert c.queue.get(tid).status == "failed" and "DeterministicViolation" in c.queue.get(tid).error
    assert n_calls(c) == 0


# --- 4. exhausted budgets prevent additional model execution -----------------------------------------------
def test_invocation_budget_exhaustion(root):
    c = make_ctx(root, providers(), policy={"invocations": {"max_per_day": 1}})
    a = c.queue.enqueue(TaskSpec("llm", "a", payload={"prompt": "one"}))
    b = c.queue.enqueue(TaskSpec("llm", "b", payload={"prompt": "two"}))
    summary = run(c)
    assert n_calls(c) == 1 and summary.deferred == 1
    assert {c.queue.get(a).status, c.queue.get(b).status} == {"succeeded", "pending"}
    assert c.db.scalar("SELECT count(*) FROM context_manifests WHERE outcome='budget_blocked'") == 1


def test_context_token_budget_exhaustion(root):
    c = make_ctx(root, providers(), policy={"context": {"max_input_tokens_est_per_day": 500}})
    c.queue.enqueue(TaskSpec("llm", "big", payload={"prompt": "x" * 4000}))
    assert run(c).deferred == 1 and n_calls(c) == 0


# --- 5. excessive context triggers appropriate handling ----------------------------------------------------
def test_context_restructured_by_dropping_low_priority(root):
    c = make_ctx(root, providers(), policy={"context": {"max_input_tokens_est": 3000}})
    items = [ContextItem(f"src{i}", f"source {i} " + "w" * 4000, source="evidence", priority=100 - i) for i in range(5)]
    out = c.gateway.invoke(InvokeSpec(purpose="p", instructions="summarize", system="s", items=items))
    assert out.result.ok
    prompt = c.router.providers["claude"].calls[0].prompt
    assert "source 0" in prompt and "source 4" not in prompt  # kept most relevant, dropped least
    m = json.loads(c.db.scalar("SELECT items FROM context_manifests WHERE outcome='invoked'"))
    assert sorted(i["id"] for i in m if not i["included"]) == ["src2", "src3", "src4"]


def test_essential_context_overflow_fails_without_invocation(root):
    c = make_ctx(root, providers(), policy={"context": {"max_input_tokens_est": 1000}})
    tid = c.queue.enqueue(
        TaskSpec("competition_requirements", "comp", payload={"source_file": "page.html"}, max_attempts=3)
    )
    (root / "page.html").write_text("<p>" + "rule " * 3000 + "</p>")
    run(c, 1)
    t = c.queue.get(tid)
    assert t.status == "failed" and "ContextTooLarge" in t.error and t.attempts == 1 and n_calls(c) == 0
    assert c.db.scalar("SELECT count(*) FROM context_manifests WHERE outcome='rejected_context'") == 1


def test_reject_mode_and_dedup_of_instructions(root):
    pol = load_policy(root, {"context": {"on_excess": "reject", "max_input_tokens_est": 500}})
    comp = ContextCompiler(pol)
    with pytest.raises(ContextTooLarge):
        comp.compile(
            system="s",
            instructions="i",
            items=[ContextItem("a", "z" * 5000)],
            schema=None,
            purpose="p",
            role=None,
            tools=[],
            writable=False,
        )
    rule = "Never fabricate citations, numbers or clinical feedback."
    cc = ContextCompiler(load_policy(root)).compile(
        system=rule,
        instructions=rule + "\nDo the task.",
        items=[ContextItem("m", rule)],
        schema=None,
        purpose="p",
        role=None,
        tools=[],
        writable=False,
    )
    assert (cc.system + cc.prompt).count(rule) == 1


# --- 6. delegation cannot recurse indefinitely ---------------------------------------------------------------
def test_self_delegating_handler_is_bounded(root, monkeypatch):
    def recurse(ctx, task):
        ctx.queue.enqueue(TaskSpec("recurse", "again", parent_id=task.id))
        return {}

    monkeypatch.setitem(HANDLERS, "recurse", recurse)
    c = make_ctx(root, providers(), policy={"delegation": {"max_depth": 3}})
    c.queue.enqueue(TaskSpec("recurse", "root"))
    run(c, 25)
    assert c.db.scalar("SELECT max(depth) FROM tasks") == 3
    assert c.db.scalar("SELECT count(*) FROM tasks") == 4
    assert "depth" in c.db.scalar("SELECT error FROM tasks WHERE depth=3")


# --- 7. provider failures do not produce uncontrolled retries ------------------------------------------------
def test_failing_provider_retries_bounded(root):
    c = make_ctx(
        root,
        providers(claude=[Outcome.TIMEOUT] * 20, codex=[Outcome.TIMEOUT] * 20),
        policy={"retries": {"max_attempts": 3}, "invocations": {"max_per_task": 10}},
    )
    tid = c.queue.enqueue(TaskSpec("llm", "doomed", payload={"prompt": "x"}))
    for _ in range(5):
        c.db.execute("UPDATE tasks SET not_before=0 WHERE id=?", (tid,))
        run(c, 3)
    assert c.queue.get(tid).status == "failed" and c.queue.get(tid).attempts == 3 and n_calls(c) == 3


def test_per_task_invocation_cap(root):
    c = make_ctx(
        root,
        providers(claude=["bad"] * 20),
        policy={"invocations": {"max_per_task": 3}, "retries": {"max_attempts": 10}},
    )
    tid = c.queue.enqueue(
        TaskSpec(
            "llm",
            "malformed forever",
            provider_pref="claude",
            allow_fallback=False,
            payload={"prompt": "x", "schema": {"type": "object", "required": ["a"]}},
        )
    )
    for _ in range(6):
        c.db.execute("UPDATE tasks SET not_before=0 WHERE id=?", (tid,))
        run(c, 3)
    t = c.queue.get(tid)
    assert t.status == "failed" and "RetryCapReached" in t.error and n_calls(c) == 3


def test_rate_limited_provider_not_hammered(root):
    c = make_ctx(
        root,
        providers(cdefault=Outcome.USAGE_LIMIT, xdefault=Outcome.USAGE_LIMIT),
        extra={"scheduler": {"concurrency": 1}},
    )
    for i in range(5):
        c.queue.enqueue(TaskSpec("llm", f"t{i}", payload={"prompt": f"q{i}"}))
    run(c, 5)
    assert n_calls(c) == 2  # one probe each; everything else deferred until cooldown


# --- 8. high-impact tasks receive required independent review -------------------------------------------------
def test_high_impact_task_gets_independent_review(root):
    review = {
        "verdict": "accept_with_changes",
        "findings": [{"severity": "minor", "location": "rationale", "issue": "thin", "evidence": "one line"}],
    }
    # review mechanism under test; tier membership pinned (default policy reviews only funnel finalists)
    c = make_ctx(
        root,
        providers(codex=[SCORES], claude=[review]),
        policy={
            "review": {
                "moderate": ["extract_evidence", "opportunity_discovery", "concept_develop"],
                "high_impact": ["score_projects", "feasibility_analysis", "competition_requirements"],
            }
        },
    )
    c.db.execute(
        "INSERT INTO projects(slug,title,status,dossier,created_at,updated_at) VALUES('p','P','candidate',"
        '\'{"proposed_by": "claude"}\',0,0)'
    )
    sid = c.queue.enqueue(TaskSpec("score_projects", "score"))
    run(c, 5)
    rv = c.db.one("SELECT * FROM tasks WHERE kind='cross_review'")
    assert rv is not None and json.loads(rv["payload"])["reviewed_task"] == sid and rv["status"] == "succeeded"
    text = json.loads(rv["payload"])["text"]
    assert "PROJECT" in text and "DOSSIER" in text and "SCORE BREAKDOWN" in text  # reviewer sees the substance
    res = json.loads(rv["result"])
    assert res["reviewer"] == "claude" and json.loads(rv["payload"])["implementer"] == "codex"  # independent


def test_routine_tasks_not_duplicated_across_providers(root):
    c = make_ctx(root, providers())
    c.queue.enqueue(TaskSpec("llm", "routine", payload={"prompt": "x"}))
    run(c, 5)
    assert n_calls(c) == 1 and c.db.scalar("SELECT count(*) FROM tasks WHERE kind='cross_review'") == 0


def test_review_frequency_limit(root):
    pol = {
        "review": {
            "moderate": ["extract_evidence", "opportunity_discovery", "concept_develop"],
            "high_impact": ["score_projects", "feasibility_analysis", "competition_requirements"],
        }
    }
    pol["review"]["max_reviews_per_day"] = 0
    c = make_ctx(root, providers(codex=[SCORES]), policy=pol)
    c.db.execute(
        "INSERT INTO projects(slug,title,status,dossier,created_at,updated_at) VALUES('p','P','candidate','{}',0,0)"
    )
    c.queue.enqueue(TaskSpec("score_projects", "score", provider_pref="codex"))
    run(c, 3)
    assert c.db.scalar("SELECT count(*) FROM tasks WHERE kind='cross_review'") == 0
    assert c.db.scalar("SELECT count(*) FROM notifications WHERE event_type='review_backlog'") == 1


# --- 9. ordinary workflows cannot bypass the gateway -----------------------------------------------------------
def test_router_refuses_direct_calls(root):
    c = make_ctx(root, providers())
    with pytest.raises(GatewayBypassError):
        c.router.execute(ProviderRequest(prompt="x"))
    assert n_calls(c) == 0


def test_handler_using_router_directly_fails(root, monkeypatch):
    monkeypatch.setitem(HANDLERS, "rogue", lambda ctx, task: ctx.router.execute(ProviderRequest(prompt="x")))
    c = make_ctx(root, providers())
    tid = c.queue.enqueue(TaskSpec("rogue", "rogue", max_attempts=1))
    run(c, 1)
    assert c.queue.get(tid).status == "failed" and "GatewayBypassError" in c.queue.get(tid).error and n_calls(c) == 0


def test_static_no_bypass_in_supported_interfaces():
    """Workflows, integrations, scheduler and CLI never touch providers except via the gateway."""
    forbidden = [
        r"router\.execute\(",
        r"_GATEWAY_TOKEN",
        r"ClaudeProvider\(",
        r"CodexProvider\(",
        r"\.check\(\)",
        r"import subprocess",
        r"run_process\(",
        r"\bclaude -p\b",
        r"codex exec",
    ]
    files = (
        list((PKG / "workflows").glob("*.py"))
        + list((PKG / "integrations").glob("*.py"))
        + [PKG / "scheduler.py", PKG / "cli.py", PKG / "task_queue.py", PKG / "approvals.py"]
    )
    hits = [(f.name, p) for f in files for p in forbidden if re.search(p, f.read_text())]
    assert hits == []
    # gateway.py is the sole holder of the token outside the router itself
    holders = [f.name for f in PKG.rglob("*.py") if "_GATEWAY_TOKEN" in f.read_text()]
    assert sorted(holders) == ["base.py", "gateway.py", "router.py"]  # base.py only verifies it


def test_every_invocation_has_manifest(root):
    c = make_ctx(root, providers())
    for i in range(3):
        c.queue.enqueue(TaskSpec("llm", f"t{i}", payload={"prompt": f"distinct {i}"}))
    run(c)
    assert c.db.scalar("SELECT count(*) FROM provider_executions") == 3
    assert (
        c.db.scalar(
            "SELECT count(*) FROM context_manifests WHERE outcome='invoked' AND provider_execution_id IS NOT NULL"
        )
        == 3
    )


def test_permission_validation(root):
    c = make_ctx(root, providers())
    from cbid_rnd.gateway import PermissionDenied

    with pytest.raises(PermissionDenied):
        c.gateway.invoke(InvokeSpec(purpose="p", instructions="x", system="s", tools=["Bash"]))
    with pytest.raises(PermissionDenied):
        c.gateway.invoke(InvokeSpec(purpose="p", instructions="x", system="s", writable=True))
    assert n_calls(c) == 0


def test_timeout_clamped_by_policy(root):
    c = make_ctx(root, providers(), policy={"duration": {"max_task_seconds": 60, "default_task_seconds": 30}})
    c.gateway.invoke(InvokeSpec(purpose="p", instructions="x", system="s", timeout_s=5000))
    assert c.router.providers["claude"].calls[0].timeout_s == 60


# --- 10. state survives interruption and restart -----------------------------------------------------------------
def test_model_result_survives_crash_before_completion(root):
    """Process A gets a model result (checkpointed) and dies before marking the task done. Process B
    recovers the task and finishes it WITHOUT a new model invocation."""
    c = make_ctx(root, providers())
    tid = c.queue.enqueue(TaskSpec("llm", "expensive", payload={"prompt": "costly analysis"}))
    script = (
        "import sys, os; sys.path.insert(0, %r)\n"
        "from pathlib import Path\n"
        "from conftest import make_ctx, ScriptedProvider\n"
        "from cbid_rnd.workflows import HANDLERS\n"
        "c = make_ctx(Path(%r), {'claude': ScriptedProvider('claude', default='expensive answer'),"
        " 'codex': ScriptedProvider('codex')})\n"
        "t = c.queue.claim('doomed', lease_s=1)\n"
        "HANDLERS['llm'](c, t)\n"
        "os._exit(9)\n" % (str(ROOT / "tests"), str(root))
    )
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert out.returncode == 9, out.stderr
    assert c.db.scalar("SELECT count(*) FROM provider_executions") == 1
    time.sleep(1.1)
    run(c, 2)
    t = c.queue.get(tid)
    assert t.status == "succeeded" and t.result["text"] == "expensive answer"
    assert n_calls(c) == 0 and c.db.scalar("SELECT count(*) FROM provider_executions") == 1
    assert c.db.scalar("SELECT count(*) FROM gateway_events WHERE event='checkpoint_hit'") == 1


def test_gateway_state_persists_across_restart(root):
    c1 = make_ctx(root, providers())
    c1.gateway.invoke(InvokeSpec(purpose="p", instructions="persist me", system="s"))
    c1.db.close()
    c2 = make_ctx(root, providers())  # "restart": new process objects, same DB
    c2.gateway.invoke(InvokeSpec(purpose="p", instructions="persist me", system="s"))
    assert n_calls(c2) == 0
    m = efficiency_metrics(c2.db)["measured"]
    assert m["model_invocations"] == 1 and m["invocations_avoided_cache"] == 1


def test_interactive_lane_cannot_consume_research_reserve(root, monkeypatch):
    """Usage lanes: interactive/audit calls stop at max_per_day - reserve_for_research; the campaign lane does not."""
    c = make_ctx(root, providers(), policy={"invocations": {"max_per_day": 3}, "lanes": {"reserve_for_research": 2}})
    monkeypatch.delenv("CBID_LANE", raising=False)
    for i in range(2):
        c.queue.enqueue(
            TaskSpec("llm", f"interactive {i}", payload={"prompt": f"question {i}"}, idempotency_key=f"i{i}")
        )
    run(c)
    assert n_calls(c) == 1  # interactive lane cap = 3 - 2 = 1; the second call is deferred, not run
    assert c.db.scalar("SELECT count(*) FROM gateway_events WHERE event='lane_blocked'") >= 1
    monkeypatch.setenv("CBID_LANE", "research")
    c.queue.enqueue(TaskSpec("llm", "campaign work", payload={"prompt": "hello"}, idempotency_key="r1"))
    run(c)
    assert c.db.usage_since("lane:research", 0) == 1
    assert c.db.usage_since("lane:interactive", 0) == 1
