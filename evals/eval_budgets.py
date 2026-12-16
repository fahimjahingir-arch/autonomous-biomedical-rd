"""Budget enforcement.

Question: are the policy ceilings (daily invocations, research-lane reservation, per-task invocations,
per-call and per-day context, concurrency, daily reviews) hard limits under load, and does exceeding one defer
or fail work rather than call a provider?
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from cbid_rnd.app import build_scheduler
from cbid_rnd.models import TaskSpec

from .harness import EvalResult, ScriptedProvider, make_context

NO_REVIEW = {"high_impact": [], "moderate": []}


def _llm(ctx, n: int, prefix: str, **kw) -> list[str]:
    return [
        ctx.queue.enqueue(TaskSpec("llm", f"{prefix}{i}", payload={"prompt": f"{prefix} {i}"}, **kw)) for i in range(n)
    ]


def _calls(ctx) -> int:
    return int(ctx.db.scalar("SELECT count(*) FROM provider_executions", (), 0))


def evaluate(workdir: Path) -> EvalResult:
    r = EvalResult("budgets", "Do policy ceilings hold as hard limits under load?")

    # A. daily invocation ceiling
    ctx, _ = make_context(
        workdir / "a",
        policy={"invocations": {"max_per_day": 3}, "lanes": {"reserve_for_research": 0}, "review": NO_REVIEW},
    )
    ids = _llm(ctx, 6, "a")
    build_scheduler(ctx).run(max_tasks=10)
    done = sum(ctx.queue.get(i).status == "succeeded" for i in ids)
    blocked = ctx.db.scalar("SELECT count(*) FROM gateway_events WHERE event='budget_blocked'")
    r.add("daily_cap:provider_calls", 3, _calls(ctx))
    r.add("daily_cap:tasks_succeeded", 3, done)
    r.add("daily_cap:blocked_recorded", True, blocked >= 1)
    r.add("daily_cap:rest_not_failed", 0, sum(ctx.queue.get(i).status == "failed" for i in ids))
    ctx.db.close()

    # B. research-lane reservation: interactive work cannot consume the reserved capacity
    ctx, _ = make_context(
        workdir / "b",
        policy={"invocations": {"max_per_day": 5}, "lanes": {"reserve_for_research": 3}, "review": NO_REVIEW},
    )
    prev = os.environ.pop("CBID_LANE", None)
    _llm(ctx, 4, "interactive")
    build_scheduler(ctx).run(max_tasks=10)
    r.add("lanes:interactive_limited_to_unreserved", 2, _calls(ctx))
    os.environ["CBID_LANE"] = "research"
    try:
        _llm(ctx, 4, "research")
        build_scheduler(ctx).run(max_tasks=10)
    finally:
        os.environ.pop("CBID_LANE", None)
        if prev is not None:
            os.environ["CBID_LANE"] = prev
    r.add("lanes:research_uses_reserve_up_to_ceiling", 5, _calls(ctx))
    ctx.db.close()

    # C. per-task invocation cap across retries and malformed repairs
    bad = ScriptedProvider("claude", default="not json")
    ctx, _ = make_context(
        workdir / "c",
        claude=bad,
        policy={"invocations": {"max_per_task": 2}, "retries": {"max_attempts": 5}, "review": NO_REVIEW},
    )
    tid = ctx.queue.enqueue(
        TaskSpec(
            "llm",
            "c",
            provider_pref="claude",
            allow_fallback=False,
            payload={"prompt": "x", "schema": {"type": "object"}},
        )
    )
    for _ in range(6):
        build_scheduler(ctx).run(max_tasks=1)
        ctx.db.execute("UPDATE tasks SET not_before=0 WHERE id=?", (tid,))  # skip backoff waits
    r.add("per_task_cap:calls", 2, len(bad.calls))
    r.add("per_task_cap:task_failed", "failed", ctx.queue.get(tid).status)
    ctx.db.close()

    # D. per-call context ceiling (reject mode): no provider call
    big = ScriptedProvider("claude")
    ctx, _ = make_context(
        workdir / "d",
        claude=big,
        policy={"context": {"max_input_tokens_est": 500, "on_excess": "reject"}, "review": NO_REVIEW},
    )
    tid = ctx.queue.enqueue(TaskSpec("llm", "d", payload={"prompt": "word " * 4000}))
    build_scheduler(ctx).run(max_tasks=1)
    r.add("context_cap:task_failed_permanently", "failed", ctx.queue.get(tid).status)
    r.add("context_cap:no_provider_call", 0, len(big.calls))
    ctx.db.close()

    # E. daily estimated-token ceiling
    ctx, _ = make_context(
        workdir / "e", policy={"context": {"max_input_tokens_est_per_day": 3500}, "review": NO_REVIEW}
    )
    for i in range(4):
        ctx.queue.enqueue(TaskSpec("llm", f"e{i}", payload={"prompt": f"{i} " + "token " * 900}))
    build_scheduler(ctx).run(max_tasks=10)
    # each call is estimated at ~1,560 tokens (prompt + role instructions): two fit under 3,500, a third does not
    r.add("daily_tokens:calls_within_budget", 2, _calls(ctx))
    r.add(
        "daily_tokens:blocked_recorded",
        True,
        ctx.db.scalar("SELECT count(*) FROM gateway_events WHERE event='budget_blocked'") >= 1,
    )
    ctx.db.close()

    # F. concurrent model processes
    lock, state = threading.Lock(), {"now": 0, "max": 0}

    def slow(_req):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.15)
        with lock:
            state["now"] -= 1
        return '{"ok": true}'

    ctx, _ = make_context(
        workdir / "f",
        claude=ScriptedProvider("claude", default=slow),
        codex=ScriptedProvider("codex", default=slow),
        settings={"scheduler": {"concurrency": 4}},
        policy={"invocations": {"max_concurrent": 1}, "review": NO_REVIEW},
    )
    _llm(ctx, 4, "f")
    build_scheduler(ctx).run(max_tasks=4)
    r.add("concurrency:max_simultaneous_calls", 1, state["max"])
    ctx.db.close()

    # G. daily review ceiling: excess high-impact work is flagged, not silently unreviewed
    review_ok = {"verdict": "accept", "findings": []}
    ctx, _ = make_context(
        workdir / "g",
        codex=ScriptedProvider("codex", default=review_ok),
        policy={"review": {"max_reviews_per_day": 1, "high_impact": ["llm"], "moderate": [], "routine": ["echo"]}},
    )
    _llm(ctx, 2, "g", provider_pref="claude", allow_fallback=False)
    build_scheduler(ctx).run(max_tasks=5)
    r.add("reviews:enqueued", 1, ctx.db.scalar("SELECT count(*) FROM tasks WHERE kind='cross_review'"))
    r.add(
        "reviews:skip_notified",
        1,
        ctx.db.scalar("SELECT count(*) FROM notifications WHERE event_type='review_backlog'"),
    )
    ctx.db.close()
    r.metrics = {"ceilings_tested": 7}
    return r
