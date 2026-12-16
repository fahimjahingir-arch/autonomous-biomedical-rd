"""Regression tests for defects confirmed from the Phase D independent Codex audit
(reports/reviews/review-5a41ff51457a.md (A), review-54f546b4e30e.md (B), review-93a9815719be.md (C))."""

from __future__ import annotations

import os
import threading
import time

import pytest

from cbid_rnd.app import build_scheduler
from cbid_rnd.approvals import ApprovalError
from cbid_rnd.db import now
from cbid_rnd.gateway import ContextCompiler, ContextItem, InvokeSpec
from cbid_rnd.integrations.gmail import MockGmailTransport, OutreachError, OutreachManager
from cbid_rnd.integrations.telegram import MockTelegramTransport, TelegramBot
from cbid_rnd.models import TaskSpec
from cbid_rnd.policy import load_policy
from cbid_rnd.providers import ClaudeProvider, GatewayBypassError, Outcome, ProviderRequest
from cbid_rnd.providers.router import _GATEWAY_TOKEN
from cbid_rnd.providers.runner import child_env
from cbid_rnd.workflows import HANDLERS
from conftest import FAKES, ScriptedProvider, make_ctx


def P(**kw):
    return {
        "claude": ScriptedProvider("claude", kw.get("claude"), kw.get("cdefault", '{"ok": true}')),
        "codex": ScriptedProvider("codex", kw.get("codex"), kw.get("xdefault", '{"ok": true}')),
    }


# --- A: gateway / providers ---------------------------------------------------------------------------
def test_A1_provider_run_requires_gateway_token(tmp_path):
    with pytest.raises(GatewayBypassError):
        ClaudeProvider(str(FAKES / "fake_claude")).run(ProviderRequest(prompt="x", cwd=tmp_path))


def test_A2_A5_tokens_reserved_per_attempt_including_fallback(root):
    c = make_ctx(root, P(claude=[Outcome.USAGE_LIMIT]))
    c.gateway.invoke(InvokeSpec(purpose="p", instructions="hello " * 100, system="s"))
    rows = c.db.all("SELECT provider FROM resource_usage WHERE kind='est_input_tokens' ORDER BY id")
    assert len(rows) == 2  # claude attempt (usage limit) AND codex attempt both accounted


def test_A2_concurrent_token_budget_not_exceeded(root):
    class Slow(ScriptedProvider):
        def run(self, req, _token=None, on_start=None):
            time.sleep(0.3)
            return super().run(req, _token)

    c = make_ctx(
        root,
        {"claude": Slow("claude"), "codex": Slow("codex")},
        policy={"context": {"max_input_tokens_est_per_day": 1500}, "invocations": {"max_concurrent": 4}},
    )
    errors = []

    def go(i):
        try:
            c.gateway.invoke(InvokeSpec(purpose="p", instructions=f"q{i} " + "x" * 4000, system="s"))
        except Exception as e:
            errors.append(type(e).__name__)
        finally:
            c.db.close()

    ts = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert c.db.usage_since("est_input_tokens", 0) <= 1500
    assert errors.count("BudgetExceeded") == 3


def test_A4_timeout_clamped_to_remaining_time_budget(root):
    c = make_ctx(root, P(), extra={"budgets": {"max_provider_seconds_per_day": 100}})
    c.db.record_usage("seconds", 40)
    c.gateway.invoke(InvokeSpec(purpose="p", instructions="x", system="s", timeout_s=600))
    assert c.router.providers["claude"].calls[0].timeout_s == pytest.approx(60, abs=1)


def test_A6_plaintext_usage_limit_with_exit_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "plain_limit")
    r = ClaudeProvider(str(FAKES / "fake_claude")).run(
        ProviderRequest(prompt="x", cwd=tmp_path, timeout_s=20), _GATEWAY_TOKEN
    )
    assert r.outcome == Outcome.USAGE_LIMIT


def test_A7_success_does_not_clear_cooldown_set_meanwhile(root):
    c = make_ctx(root, P())
    router = c.router

    class Racing(ScriptedProvider):
        def run(self, req, _token=None, on_start=None):
            res = super().run(req, _token)
            router.mark("claude", "rate_limited", 3600, "set by a concurrent call")  # arrives mid-flight
            return res

    router.providers["claude"] = Racing("claude")
    router.mark("claude", "rate_limited", 0.001, "old")
    time.sleep(0.01)
    c.gateway.invoke(InvokeSpec(purpose="p", instructions="x", system="s", preferred="claude", allow_fallback=False))
    assert router.status("claude")[0] == "rate_limited"


def test_A8_stubborn_descendant_killed(tmp_path, monkeypatch):
    pidfile = tmp_path / "pid"
    monkeypatch.setenv("FAKE_MODE", "timeout_stubborn")
    monkeypatch.setenv("FAKE_PIDFILE", str(pidfile))
    r = ClaudeProvider(str(FAKES / "fake_claude")).run(
        ProviderRequest(prompt="x", cwd=tmp_path, timeout_s=2), _GATEWAY_TOKEN
    )
    assert r.outcome == Outcome.TIMEOUT
    time.sleep(0.3)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_A9_generic_secrets_stripped(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "y")
    monkeypatch.setenv("MY_SERVICE_API_KEY", "z")
    env = child_env(True)
    assert not {"GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "MY_SERVICE_API_KEY"} & set(env)
    assert "PATH" in env and "HOME" in env


def test_A11_cache_respects_routing_constraints(root):
    c = make_ctx(root, P())
    base = dict(purpose="review", instructions="same review", system="s")
    c.gateway.invoke(InvokeSpec(**base, exclude="claude"))  # answered by codex
    c.gateway.invoke(InvokeSpec(**base, exclude="codex"))  # must NOT reuse codex's answer
    assert len(c.router.providers["codex"].calls) == 1 and len(c.router.providers["claude"].calls) == 1


def test_A12_stale_checkpoint_ignored(root):
    c = make_ctx(root, P(cdefault="fresh"))
    tid = c.queue.enqueue(TaskSpec("llm", "t", payload={"prompt": "new prompt"}))
    c.queue.save_checkpoint(tid, "llm", {"provider": "claude", "text": "stale", "request_key": "old-key"})
    build_scheduler(c).run(max_tasks=1)
    assert c.queue.get(tid).result["text"] == "fresh"


def test_A13_cache_namespaces_isolated(root):
    c = make_ctx(root, P())
    c.cache.put("model_result", "k", {"v": 1}, 100)
    c.cache.put("code_analysis", "k", {"v": 2}, 100)
    assert c.cache.get("model_result", "k") == {"v": 1} and c.cache.get("code_analysis", "k") == {"v": 2}


def test_dedupe_never_alters_files_or_evidence(root):
    comp = ContextCompiler(load_policy(root))
    line = "from dataclasses import dataclass, field"
    items = [
        ContextItem("file:a.py", f"{line}\nA = 1", source="file", essential=True),
        ContextItem("file:b.py", f"{line}\nB = 2", source="file", essential=True),
    ]
    cc = comp.compile(
        system="s", instructions="review", items=items, schema=None, purpose="p", role=None, tools=[], writable=False
    )
    assert cc.prompt.count(line) == 2


# --- B: queue / scheduler / approvals / db ------------------------------------------------------------
def test_B2_long_task_not_stolen_after_lease_window(root, monkeypatch):
    runs = []

    def slow(ctx, task):
        runs.append(task.id)
        time.sleep(2.5)
        return {}

    monkeypatch.setitem(HANDLERS, "slow", slow)
    c = make_ctx(root, P(), extra={"scheduler": {"lease_s": 1, "concurrency": 2}})
    c.queue.enqueue(TaskSpec("slow", "long"))
    c.queue.enqueue(TaskSpec("echo", "filler"))
    build_scheduler(c).run(max_tasks=4)
    assert len(runs) == 1


def test_B4_defer_by_non_owner_ignored(root):
    c = make_ctx(root, P())
    tid = c.queue.enqueue(TaskSpec("echo", "x"))
    c.queue.claim("owner")
    c.queue.defer(tid, now() + 100, "x", worker="intruder")
    assert c.queue.get(tid).status == "running"


def test_B5_B6_expired_or_consumed_approval_blocks_execution(root):
    c = make_ctx(root, P())
    tid = c.queue.enqueue(TaskSpec("echo", "submit", requires_approval="competition_submission", max_attempts=3))
    assert c.queue.get(tid).max_attempts == 1
    aid = c.approvals.pending()[0].id
    c.approvals.approve(aid, "h")
    c.queue.set_status(tid, "paused")
    c.db.execute("UPDATE approvals SET expires_at=? WHERE id=?", (now() - 1, aid))
    c.queue.set_status(tid, "pending")
    assert c.queue.claim("w") is None  # expired approval cannot authorize execution
    c.db.execute("UPDATE approvals SET expires_at=? WHERE id=?", (now() + 999, aid))
    assert c.queue.claim("w").id == tid
    assert c.approvals.get(aid).status == "executed"  # consumed: a retry cannot reuse it
    c.queue.fail(tid, "boom", worker="w")
    assert c.queue.get(tid).status == "failed"


def test_B7_execute_once_refuses_inside_transaction(ctx):
    aid = ctx.approvals.request("destructive_operation", "rm", {"a": 1}, requested_by="t")
    ctx.approvals.approve(aid, "h")
    with pytest.raises(ApprovalError, match="transaction"), ctx.db.tx():
        ctx.approvals.execute_once(aid, {"a": 1}, lambda: None)


def test_B10_review_not_lost_at_max_depth(root):
    from test_workflows import SCORES

    pol = {
        "review": {
            "moderate": ["extract_evidence", "opportunity_discovery", "concept_develop"],
            "high_impact": ["score_projects", "feasibility_analysis", "competition_requirements"],
        }
    }
    pol["delegation"] = {"max_depth": 1}
    c = make_ctx(root, P(codex=[SCORES]), policy=pol)
    c.db.execute(
        "INSERT INTO projects(slug,title,status,dossier,created_at,updated_at) VALUES('p','P','candidate','{}',0,0)"
    )
    root_t = c.queue.enqueue(TaskSpec("echo", "root"))
    sid = c.queue.enqueue(TaskSpec("score_projects", "score", parent_id=root_t, provider_pref="codex", priority=99))
    summary = build_scheduler(c).run(max_tasks=1)
    assert c.queue.get(sid).status == "succeeded" and summary.succeeded == 1
    assert c.db.scalar("SELECT count(*) FROM tasks WHERE kind='cross_review'") == 1


def test_B13_nested_failure_rolls_back_inner_only(ctx):
    with ctx.db.tx():
        ctx.db.set_state("outer", "1")
        try:
            with ctx.db.tx():
                ctx.db.set_state("inner", "1")
                raise RuntimeError
        except RuntimeError:
            pass
    assert ctx.db.get_state("outer") == "1" and ctx.db.get_state("inner") is None


def test_B14_kind_filter_applied_in_sql(ctx):
    for i in range(25):
        ctx.queue.enqueue(TaskSpec("echo", f"e{i}", priority=90))
    target = ctx.queue.enqueue(TaskSpec("daily_report", "r", priority=10))
    assert ctx.queue.claim("w", kinds=["daily_report"]).id == target


# --- C: integrations ------------------------------------------------------------------------------------
def test_C3_duplicate_updates_in_one_batch_handled_once(root):
    c = make_ctx(root, P(), extra={"telegram": {"allowed_user_ids": [42]}})
    c.queue.enqueue(TaskSpec("echo", "x", requires_approval="external_commitment"))
    aid = c.approvals.pending()[0].id
    t = MockTelegramTransport()
    u = {
        "update_id": 5,
        "message": {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": f"/approve {aid}"},
    }
    t.updates = [u, dict(u)]
    TelegramBot(c, t).poll_once()
    assert len(t.sent) == 1


def test_C4_C5_group_chats_refused_and_raw_text_not_audited(root):
    c = make_ctx(root, P(), extra={"telegram": {"allowed_user_ids": [42]}})
    t = MockTelegramTransport()
    bot = TelegramBot(c, t)
    assert (
        bot.handle_update(
            {
                "update_id": 1,
                "message": {"from": {"id": 42}, "chat": {"id": -100, "type": "group"}, "text": "/approvals"},
            }
        )
        is None
    )
    bot.handle_update(
        {
            "update_id": 2,
            "message": {"from": {"id": 7}, "chat": {"id": 7, "type": "private"}, "text": "my password is hunter2"},
        }
    )
    assert t.sent == []
    assert "hunter2" not in "".join(str(r["details"]) for r in c.db.all("SELECT details FROM audit_log"))


def test_C6_unsubscribe_blocks_already_approved_send(root):
    c = make_ctx(root, P())
    tr = MockGmailTransport()
    om = OutreachManager(c.db, c.approvals, tr)
    k = om.add_contact("A", "a@h.example.org", "https://h.example.org/a")
    comm = om.propose_message(k, "Q", "A short, honest question about clinical workflow.")
    c.approvals.approve(c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,)), "h")
    om.mark_do_not_contact(k)
    with pytest.raises(OutreachError, match="do-not-contact"):
        om.send(comm)
    assert tr.sent == []


def test_orphaned_provider_process_killed_on_restart(root, monkeypatch):
    """Scheduler process SIGKILLed mid-call leaves the CLI running in its own session; the next
    lock-holding scheduler terminates it (found in the Phase G interruption drill)."""
    import subprocess
    import sys

    from conftest import ROOT

    monkeypatch.setenv("FAKE_MODE", "timeout")
    monkeypatch.setenv("FAKE_PIDFILE", str(root / "gc.pid"))
    script = (
        "import sys, os, threading; sys.path.insert(0, %r)\n"
        "from pathlib import Path\n"
        "from conftest import make_ctx, FAKES\n"
        "from cbid_rnd.providers import ClaudeProvider, CodexProvider\n"
        "c = make_ctx(Path(%r), {'claude': ClaudeProvider(str(FAKES / 'fake_claude')),"
        " 'codex': CodexProvider(str(FAKES / 'fake_codex'))})\n"
        "from cbid_rnd.gateway import InvokeSpec\n"
        "threading.Timer(3, lambda: os._exit(9)).start()\n"
        "c.gateway.invoke(InvokeSpec(purpose='p', instructions='x', system='s', timeout_s=600))\n"
        % (str(ROOT / "tests"), str(root))
    )
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert out.returncode == 9, out.stderr
    c = make_ctx(
        root,
        {
            "claude": ClaudeProvider(str(FAKES / "fake_claude")),
            "codex": __import__("cbid_rnd.providers", fromlist=["CodexProvider"]).CodexProvider(
                str(FAKES / "fake_codex")
            ),
        },
    )
    pg = c.db.scalar("SELECT pgid FROM provider_executions WHERE finished_at IS NULL")
    assert pg and os.path.exists(f"/proc/{pg}")  # orphan alive after parent death
    build_scheduler(c).run(max_tasks=1, holds_lock=True)
    time.sleep(0.5)
    assert not os.path.exists(f"/proc/{pg}") or open(f"/proc/{pg}/stat").read().split()[2] == "Z"
    assert c.db.scalar("SELECT outcome FROM provider_executions WHERE pgid=?", (pg,)) == "interrupted"
