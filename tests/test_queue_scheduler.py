"""Task queue, scheduler, approvals, persistence and recovery."""

from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from cbid_rnd.app import build_scheduler
from cbid_rnd.approvals import ApprovalError
from cbid_rnd.db import now
from cbid_rnd.models import TaskSpec
from cbid_rnd.providers import Outcome
from cbid_rnd.task_queue import QueueError
from conftest import ROOT, ScriptedProvider, make_ctx


def add(ctx, title="t", **kw):
    return ctx.queue.enqueue(TaskSpec(kw.pop("kind", "echo"), title, **kw))


# --- queue ------------------------------------------------------------------------------------
def test_idempotent_enqueue(ctx):
    a = add(ctx, idempotency_key="k1")
    b = add(ctx, "different title", idempotency_key="k1")
    assert a == b and ctx.db.scalar("SELECT count(*) FROM tasks") == 1


def test_priority_and_fifo(ctx):
    low = add(ctx, "low", priority=10)
    hi1 = add(ctx, "hi1", priority=90)
    hi2 = add(ctx, "hi2", priority=90)
    assert [ctx.queue.claim("w").id for _ in range(3)] == [hi1, hi2, low]
    assert ctx.queue.claim("w") is None


def test_dependencies_and_blocking(ctx):
    a = add(ctx, "a")
    b = add(ctx, "b", depends_on=[a], priority=99)
    t = ctx.queue.claim("w")
    assert t.id == a  # b waits despite higher priority
    ctx.queue.fail(a, "x", retryable=False, worker="w")
    assert ctx.queue.claim("w") is None
    assert ctx.queue.get(b).status == "blocked"


def test_retry_backoff_and_max_attempts(ctx):
    tid = add(ctx, max_attempts=2)
    ctx.queue.claim("w")
    assert ctx.queue.fail(tid, "e1", delay_s=60, worker="w") == "pending"
    assert ctx.queue.claim("w") is None  # delayed retry not yet due
    ctx.db.execute("UPDATE tasks SET not_before=0 WHERE id=?", (tid,))
    ctx.queue.claim("w")
    assert ctx.queue.fail(tid, "e2", worker="w") == "failed"
    assert ctx.queue.get(tid).attempts == 2


def test_defer_does_not_consume_attempt(ctx):
    tid = add(ctx)
    ctx.queue.claim("w")
    ctx.queue.defer(tid, now() + 100, "providers down")
    t = ctx.queue.get(tid)
    assert t.status == "pending" and t.attempts == 0


def test_lease_ownership_enforced(ctx):
    tid = add(ctx)
    ctx.queue.claim("w1")
    with pytest.raises(QueueError):
        ctx.queue.complete(tid, {}, worker="w2")


def test_concurrent_claims_never_duplicate(root):
    c = make_ctx(root)
    ids = {add(c, f"t{i}") for i in range(30)}
    claimed: list[str] = []
    lock = threading.Lock()

    def worker(n):
        while (t := c.queue.claim(f"w{n}")) is not None:
            with lock:
                claimed.append(t.id)
        c.db.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(claimed) == sorted(ids)  # each exactly once


def test_delegation_loop_guards(root):
    c = make_ctx(root, policy={"delegation": {"max_depth": 2, "max_children_per_task": 2}})
    t0 = add(c)
    t1 = add(c, parent_id=t0)
    t2 = add(c, parent_id=t1)
    with pytest.raises(QueueError, match="depth"):
        add(c, parent_id=t2)
    add(c, parent_id=t0)
    with pytest.raises(QueueError, match="children"):
        add(c, parent_id=t0)


def test_global_pause(ctx):
    add(ctx)
    ctx.queue.pause_all()
    assert ctx.queue.claim("w") is None
    ctx.queue.resume_all()
    assert ctx.queue.claim("w") is not None


def test_task_pause_resume_cancel(ctx):
    tid = add(ctx)
    ctx.queue.set_status(tid, "paused")
    assert ctx.queue.claim("w") is None
    ctx.queue.set_status(tid, "pending")
    ctx.queue.set_status(tid, "cancelled")
    with pytest.raises(QueueError):
        ctx.queue.set_status(tid, "paused")


def test_recurring_idempotent_and_skips_missed_slots(ctx):
    ctx.queue.add_recurring("r", 3600, TaskSpec("echo", "rec"), first_run=now() - 5 * 3600)
    first = ctx.queue.materialize_recurring()
    second = ctx.queue.materialize_recurring()
    assert len(first) == 1 and second == []  # no flood after 5h of downtime
    nxt = ctx.db.scalar("SELECT next_run FROM recurring_tasks WHERE name='r'")
    assert now() < nxt <= now() + 3600


def test_checkpoints(ctx):
    tid = add(ctx)
    ctx.queue.save_checkpoint(tid, "step1", {"a": 1})
    ctx.queue.save_checkpoint(tid, "step1", {"a": 2})
    assert ctx.queue.checkpoint(tid, "step1") == {"a": 2}
    assert ctx.queue.checkpoint(tid, "nope") is None


# --- recovery -----------------------------------------------------------------------------------
def test_recovery_after_hard_kill(root):
    """A separate process claims a task and dies without cleanup (like closing the terminal)."""
    c = make_ctx(root)
    tid = add(c, "survive me")
    script = (
        "import sys, os; sys.path.insert(0, %r)\n"
        "from conftest import make_ctx\n"
        "from pathlib import Path\n"
        "c = make_ctx(Path(%r), extra={'scheduler': {'lease_s': 1}})\n"
        "t = c.queue.claim('doomed', lease_s=1)\n"
        "print(t.id, flush=True)\n"
        "os._exit(9)\n" % (str(ROOT / "tests"), str(root))
    )
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert out.stdout.strip() == tid, out.stderr
    assert c.queue.get(tid).status == "running"
    time.sleep(1.2)  # lease expires
    summary = build_scheduler(c).run(max_tasks=5)
    t = c.queue.get(tid)
    assert t.status == "succeeded" and summary.succeeded == 1
    assert c.db.scalar("SELECT interruptions FROM tasks WHERE id=?", (tid,)) == 1
    assert c.db.integrity_check() == []


def test_too_many_interruptions_fails(root):
    c = make_ctx(root, extra={"scheduler": {"max_interruptions": 1}})
    tid = add(c)
    for _ in range(2):
        c.db.execute("UPDATE tasks SET status='running', lease_expires=? WHERE id=?", (now() - 1, tid))
        c.queue.recover_stale()
    assert c.queue.get(tid).status == "failed"


# --- scheduler --------------------------------------------------------------------------------------
def test_scheduler_runs_and_retries(ctx):
    ok = add(ctx, payload={"message": "hi"})
    flaky = add(ctx, payload={"fail_times": 1})
    perm = add(ctx, payload={"permanent_fail": True})
    summary = build_scheduler(ctx).run(max_tasks=10)
    assert ctx.queue.get(ok).result == {"echo": "hi"}
    assert ctx.queue.get(flaky).status == "succeeded" and ctx.queue.get(flaky).attempts == 1
    assert ctx.queue.get(perm).status == "failed" and ctx.queue.get(perm).attempts == 1
    assert summary.retried == 1


def test_scheduler_unknown_kind_fails_permanently(ctx):
    tid = add(ctx, kind="nonexistent_kind")
    build_scheduler(ctx).run(max_tasks=2)
    assert ctx.queue.get(tid).status == "failed"


def test_scheduler_defers_when_all_providers_down(root):
    c = make_ctx(
        root,
        {
            "claude": ScriptedProvider("claude", [Outcome.USAGE_LIMIT]),
            "codex": ScriptedProvider("codex", [Outcome.USAGE_LIMIT]),
        },
    )
    tid = c.queue.enqueue(TaskSpec("llm", "think", payload={"prompt": "hello"}))
    summary = build_scheduler(c).run(max_tasks=3)
    t = c.queue.get(tid)
    assert summary.deferred == 1 and t.status == "pending" and t.attempts == 0
    assert c.db.scalar("SELECT not_before FROM tasks WHERE id=?", (tid,)) > now() + 1000


def test_malformed_output_repaired_once_within_policy(root):
    cl = ScriptedProvider("claude", ["not json", {"answer": 4}])
    c = make_ctx(root, {"claude": cl, "codex": ScriptedProvider("codex")})
    schema = {"type": "object", "required": ["answer"], "properties": {"answer": {"type": "integer"}}}
    tid = c.queue.enqueue(
        TaskSpec("llm", "q", payload={"prompt": "2+2", "schema": schema}, provider_pref="claude", allow_fallback=False)
    )
    build_scheduler(c).run(max_tasks=5)
    t = c.queue.get(tid)
    assert t.status == "succeeded" and t.result["data"] == {"answer": 4} and t.attempts == 0
    assert len(cl.calls) == 2 and "previous reply was invalid" in cl.calls[1].prompt


def test_checkpoint_prevents_repeat_model_call(root):
    cl = ScriptedProvider("claude")
    c = make_ctx(root, {"claude": cl, "codex": ScriptedProvider("codex")})
    tid = c.queue.enqueue(TaskSpec("llm", "q", payload={"prompt": "x"}))
    c.queue.save_checkpoint(tid, "llm", {"provider": "claude", "text": "cached", "data": None})
    build_scheduler(c).run(max_tasks=1)
    assert c.queue.get(tid).result["text"] == "cached" and cl.calls == []


def test_budget_stops_run_and_defers(root):
    c = make_ctx(root, policy={"invocations": {"max_per_day": 0}})
    tid = c.queue.enqueue(TaskSpec("llm", "q", payload={"prompt": "x"}))
    summary = build_scheduler(c).run(max_tasks=5)
    assert summary.deferred == 1 and c.queue.get(tid).status == "pending"


def test_supervised_mode_refuses_forever(ctx):
    with pytest.raises(RuntimeError, match="unattended"):
        build_scheduler(ctx).run(forever=True)


def test_graceful_stop(ctx):
    for i in range(5):
        add(ctx, f"t{i}")
    s = build_scheduler(ctx)
    s.stop_event.set()
    summary = s.run(max_tasks=5)
    assert summary.executed == 0 and summary.stopped_reason == "stop requested"
    assert ctx.queue.counts().get("running", 0) == 0


def test_max_tasks_cap_from_budget(root):
    c = make_ctx(root, extra={"budgets": {"max_tasks_per_run": 2}})
    for i in range(5):
        add(c, f"t{i}")
    assert build_scheduler(c).run(max_tasks=100).executed == 2


# --- approvals ---------------------------------------------------------------------------------------
def test_approval_gated_task(ctx):
    tid = ctx.queue.enqueue(TaskSpec("echo", "submit", requires_approval="competition_submission"))
    assert ctx.queue.get(tid).status == "awaiting_approval"
    assert ctx.queue.claim("w") is None
    aid = ctx.approvals.pending()[0].id
    ctx.approvals.approve(aid, "human")
    assert ctx.queue.claim("w").id == tid
    assert ctx.db.scalar("SELECT count(*) FROM audit_log WHERE action='approval.approved'") == 1


def test_rejection_cancels_task(ctx):
    tid = ctx.queue.enqueue(TaskSpec("echo", "spend", requires_approval="financial_expenditure"))
    ctx.approvals.reject(ctx.approvals.pending()[0].id, "human", "no")
    assert ctx.queue.get(tid).status == "cancelled"
    with pytest.raises(ApprovalError, match="not pending"):
        ctx.approvals.approve(ctx.db.scalar("SELECT id FROM approvals"), "human")


def test_approval_expiry(ctx):
    aid = ctx.approvals.request("external_commitment", "x", {"a": 1}, requested_by="t", ttl_s=0.01)
    time.sleep(0.05)
    assert ctx.approvals.pending() == []
    assert ctx.approvals.get(aid).status == "expired"
    with pytest.raises(ApprovalError):
        ctx.approvals.approve(aid, "human")


def test_execute_once_and_payload_binding(ctx):
    payload = {"to": "x@example.org", "body": "hi"}
    aid = ctx.approvals.request("external_communication", "mail", payload, requested_by="t", idempotency_key="m1")
    assert (
        ctx.approvals.request("external_communication", "mail", payload, requested_by="t", idempotency_key="m1") == aid
    )
    with pytest.raises(ApprovalError, match="pending"):
        ctx.approvals.execute_once(aid, payload, lambda: 1)
    ctx.approvals.approve(aid, "human")
    with pytest.raises(ApprovalError, match="differs"):
        ctx.approvals.execute_once(aid, {**payload, "body": "changed"}, lambda: 1)
    calls = []
    ctx.approvals.execute_once(aid, payload, lambda: calls.append(1))
    with pytest.raises(ApprovalError, match="executed"):
        ctx.approvals.execute_once(aid, payload, lambda: calls.append(1))
    assert calls == [1]


def test_failed_execution_not_rearmed(ctx):
    aid = ctx.approvals.request("destructive_operation", "rm", {"p": 1}, requested_by="t")
    ctx.approvals.approve(aid, "human")
    with pytest.raises(RuntimeError):
        ctx.approvals.execute_once(aid, {"p": 1}, lambda: (_ for _ in ()).throw(RuntimeError("half done")))
    assert ctx.approvals.get(aid).status == "failed"
    with pytest.raises(ApprovalError):
        ctx.approvals.execute_once(aid, {"p": 1}, lambda: None)


def test_lock_holder_recovers_orphans_immediately(root):
    c = make_ctx(root)
    tid = add(c)
    c.queue.claim("dead-process", lease_s=3600)  # lease far in the future, owner is gone
    summary = build_scheduler(c).run(max_tasks=2, holds_lock=True)
    assert c.queue.get(tid).status == "succeeded" and summary.succeeded == 1


def test_cancelled_task_can_be_restored(root):
    c = make_ctx(root)
    tid = add(c)
    c.queue.set_status(tid, "cancelled")
    c.queue.set_status(tid, "pending")
    assert c.queue.get(tid).status == "pending" and c.queue.get(tid).attempts == 0
