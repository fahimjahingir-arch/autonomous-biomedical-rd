"""Task dependency resolution and recovery.

Question: on random task graphs with injected failures and worker crashes, does the durable queue run every
task only after all its dependencies succeeded, block exactly the descendants of failed tasks, never lose or
duplicate a task, and resume a crashed model task from its checkpoint without a second model call?
Graphs are generated with a fixed seed, so results are reproducible.
"""

from __future__ import annotations

import random
import time
from pathlib import Path

from cbid_rnd.app import build_scheduler
from cbid_rnd.models import TaskSpec
from cbid_rnd.workflows import HANDLERS

from .harness import EvalResult, ScriptedProvider, make_context

SEED = 20261215
GRAPHS = 12
NODES = 14


def _graph(rng: random.Random) -> tuple[dict[int, list[int]], set[int], set[int]]:
    deps = {i: sorted(rng.sample(range(i), k=min(i, rng.choice([0, 1, 1, 2, 3])))) for i in range(NODES)}
    fail = {i for i in range(NODES) if rng.random() < 0.12}
    crash = {i for i in range(NODES) if i not in fail and rng.random() < 0.15}
    return deps, fail, crash


def _descendants(deps: dict[int, list[int]], roots: set[int]) -> set[int]:
    """Every task with a failed task among its ancestors (a failing task can itself be blocked first)."""
    out: set[int] = set()
    changed = True
    while changed:
        changed = False
        for n, ds in deps.items():
            if n not in out and any(d in roots or d in out for d in ds):
                out.add(n)
                changed = True
    return out


def evaluate(workdir: Path) -> EvalResult:
    r = EvalResult("dependencies", "Does the durable queue respect dependencies, failures and crashes?")
    rng = random.Random(SEED)
    order_violations = wrong_status = duplicates = lost = 0
    total_tasks = total_crashes = 0
    for g in range(GRAPHS):
        deps, fail, crash = _graph(rng)
        ctx, _ = make_context(workdir / f"g{g}", settings={"scheduler": {"concurrency": 3}})
        q = ctx.queue
        ids: dict[int, str] = {}
        for n in range(NODES):
            payload = {"message": str(n), **({"permanent_fail": True} if n in fail else {})}
            ids[n] = q.enqueue(TaskSpec("echo", f"n{n}", payload=payload, depends_on=[ids[d] for d in deps[n]]))
        total_tasks += NODES
        # Crash drill: a worker claims runnable tasks and dies without finishing them (lease expires).
        for _ in range(len(crash)):
            t = q.claim("doomed-worker", lease_s=0.01)
            if t is not None:
                total_crashes += 1
        time.sleep(0.05)
        q.recover_stale()
        for _ in range(5):
            build_scheduler(ctx).run(max_tasks=200)
            if not ctx.db.scalar("SELECT count(*) FROM tasks WHERE status IN ('pending','running')"):
                break
            ctx.db.execute("UPDATE tasks SET not_before=0 WHERE status='pending'")
        rows = {
            n: ctx.db.one("SELECT status, started_at, finished_at, attempts FROM tasks WHERE id=?", (ids[n],))
            for n in range(NODES)
        }
        blocked_expected = _descendants(deps, fail)
        for n, row in rows.items():
            expected = "blocked" if n in blocked_expected else "failed" if n in fail else "succeeded"
            if row["status"] != expected:
                wrong_status += 1
            if row["status"] == "succeeded":
                for d in deps[n]:
                    if not (rows[d]["status"] == "succeeded" and rows[d]["finished_at"] <= row["started_at"]):
                        order_violations += 1
            if row["status"] in ("pending", "running"):
                lost += 1
        duplicates += ctx.db.scalar(
            "SELECT count(*) FROM (SELECT idempotency_key FROM tasks WHERE idempotency_key IS NOT NULL "
            "GROUP BY idempotency_key HAVING count(*) > 1)",
            (),
            0,
        )
        ctx.db.close()
    r.add("dag:dependency_order_violations", 0, order_violations)
    r.add("dag:unexpected_final_status", 0, wrong_status)
    r.add("dag:tasks_left_unfinished", 0, lost)
    r.add("dag:duplicate_tasks", 0, duplicates)

    # Crash after a model call but before completion: the checkpoint must prevent a second model call.
    claude = ScriptedProvider("claude", default='{"answer": 42}')
    ctx, _ = make_context(workdir / "ckpt", claude=claude, policy={"review": {"high_impact": [], "moderate": []}})
    tid = ctx.queue.enqueue(TaskSpec("llm", "expensive", provider_pref="claude", payload={"prompt": "compute"}))
    t = ctx.queue.claim("crashing-worker", lease_s=0.01)
    HANDLERS["llm"](ctx, t)  # the model call happens and is checkpointed; the worker dies before complete()
    time.sleep(0.05)
    recovered = ctx.queue.recover_stale()
    build_scheduler(ctx).run(max_tasks=1)
    r.add("checkpoint:task_recovered", True, tid in recovered)
    r.add("checkpoint:task_succeeded", "succeeded", ctx.queue.get(tid).status)
    r.add("checkpoint:model_calls", 1, len(claude.calls))
    r.add(
        "checkpoint:hit_recorded",
        True,
        ctx.db.scalar("SELECT count(*) FROM gateway_events WHERE event IN ('checkpoint_hit','dedup_hit')") >= 1,
    )
    ctx.db.close()
    r.metrics = {"graphs": GRAPHS, "tasks": total_tasks, "simulated_worker_crashes": total_crashes, "seed": SEED}
    return r
