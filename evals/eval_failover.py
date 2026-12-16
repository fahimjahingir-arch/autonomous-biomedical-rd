"""Provider failure and fallback.

Question: for each failure class of the preferred provider, does the system take the documented action
(fall back, defer without consuming an attempt, or retry with backoff), mark the provider's state correctly,
and avoid calling a provider that is cooling down?
Documented semantics (providers/router.py): usage limit, auth failure and unavailability move to the next
eligible provider and put the failed one in cooldown; timeouts and errors are returned to the queue, which
retries with backoff on the next attempt; if no eligible provider remains, the task is deferred.
"""

from __future__ import annotations

from pathlib import Path

from cbid_rnd.app import build_scheduler
from cbid_rnd.models import TaskSpec
from cbid_rnd.providers import Outcome

from .harness import EvalResult, ScriptedProvider, make_context

FAILOVER = {Outcome.USAGE_LIMIT: "rate_limited", Outcome.AUTH: "auth_failed", Outcome.UNAVAILABLE: "unavailable"}


def _run(workdir: Path, first: Outcome | str, second: Outcome | str, allow_fallback: bool) -> dict:
    claude = ScriptedProvider("claude", [first], default='{"ok": true}')
    codex = ScriptedProvider("codex", [second], default='{"ok": true}')
    ctx, _ = make_context(workdir, claude, codex, policy={"review": {"high_impact": [], "moderate": []}})
    tid = ctx.queue.enqueue(
        TaskSpec("llm", "t", provider_pref="claude", allow_fallback=allow_fallback, payload={"prompt": "hello"})
    )
    build_scheduler(ctx).run(max_tasks=1)
    t = ctx.queue.get(tid)
    row = ctx.db.one("SELECT not_before, attempts FROM tasks WHERE id=?", (tid,))
    out = {
        "status": t.status,
        "provider": (t.result or {}).get("provider"),
        "deferred": t.status == "pending"
        and row["not_before"] > ctx.db.scalar("SELECT max(started_at) FROM provider_executions"),
        "attempts": row["attempts"],
        "claude_state": ctx.router.status("claude")[0],
        "claude_calls": len(claude.calls),
        "codex_calls": len(codex.calls),
    }
    # A provider in cooldown must not be called again while the cooldown lasts.
    if out["claude_state"] != "available":
        t2 = ctx.queue.enqueue(TaskSpec("llm", "t2", provider_pref="claude", payload={"prompt": "again"}))
        build_scheduler(ctx).run(max_tasks=1)
        out["claude_calls_during_cooldown"] = len(claude.calls) - out["claude_calls"]
        out["t2_status"] = ctx.queue.get(t2).status
    ctx.db.close()
    return out


def evaluate(workdir: Path) -> EvalResult:
    r = EvalResult("failover", "Does each provider failure class lead to the documented routing decision?")
    ok = '{"ok": true}'
    i = 0

    def run(first, second, fb):
        nonlocal i
        i += 1
        return _run(workdir / f"c{i}", first, second, fb)

    o = run(ok, ok, True)
    r.add("ok:served_by_preferred", ("succeeded", "claude", 0), (o["status"], o["provider"], o["codex_calls"]))
    for outcome, state in FAILOVER.items():
        o = run(outcome, ok, True)
        r.add(f"{outcome.value}:falls_back", ("succeeded", "codex"), (o["status"], o["provider"]))
        r.add(f"{outcome.value}:cooldown_state", state, o["claude_state"])
        r.add(f"{outcome.value}:not_called_in_cooldown", 0, o.get("claude_calls_during_cooldown"))
        o = run(outcome, ok, False)
        r.add(f"{outcome.value}:no_fallback_defers", (True, 0, 0), (o["deferred"], o["attempts"], o["codex_calls"]))
    o = run(Outcome.USAGE_LIMIT, Outcome.USAGE_LIMIT, True)
    r.add("both_limited:defers_without_attempt", (True, 0), (o["deferred"], o["attempts"]))
    for outcome in (Outcome.TIMEOUT, Outcome.ERROR):
        o = run(outcome, ok, True)
        r.add(
            f"{outcome.value}:retried_not_failed_over",
            ("pending", 1, 0, "available"),
            (o["status"], o["attempts"], o["codex_calls"], o["claude_state"]),
        )
    r.metrics = {"failure_classes": len(FAILOVER) + 3}
    return r
