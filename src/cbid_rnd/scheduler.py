"""Persistent scheduler: worker pool, retries with backoff, recurring tasks, recovery, graceful shutdown."""

from __future__ import annotations

import fcntl
import logging
import os
import signal
import socket
import threading
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from .approvals import ApprovalManager
from .config import Settings
from .db import Database, now
from .gateway import ContextTooLarge, DeterministicViolation, PermissionDenied, RetryCapReached
from .logging_setup import get_logger, log_event
from .providers import AllProvidersUnavailable, BudgetExceeded, ProviderRouter, backoff_delay
from .task_queue import Task, TaskQueue

log = get_logger("scheduler")


class PermanentTaskError(Exception):
    """Handler signals that retrying cannot help (bad input, policy refusal)."""


class RetryableTaskError(Exception):
    """Handler signals a transient failure (timeout, malformed model output, network)."""


@dataclass
class Context:
    settings: Settings
    db: Database
    queue: TaskQueue
    router: ProviderRouter
    approvals: ApprovalManager
    extras: dict[str, Any] = field(default_factory=dict)  # injectable clients (http, gmail, telegram)
    policy: Any = None  # cbid_rnd.policy.ContextPolicy  (controls runtime limits)
    gateway: Any = None  # cbid_rnd.gateway.ModelGateway  (the only route to providers)
    cache: Any = None  # cbid_rnd.gateway.Cache


Handler = Callable[[Context, Task], Any]


class SchedulerLock:
    """Prevents two schedulers from running against the same database."""

    def __init__(self, path: Path):
        self.path = path
        self._fh: TextIO | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")  # held open for the lock's lifetime; closed in release()
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None


@dataclass
class RunSummary:
    executed: int = 0
    succeeded: int = 0
    failed: int = 0
    retried: int = 0
    deferred: int = 0
    stopped_reason: str = ""
    task_ids: list[str] = field(default_factory=list)


class Scheduler:
    def __init__(self, ctx: Context, handlers: dict[str, Handler]):
        self.ctx = ctx
        self.handlers = handlers
        self.stop_event = threading.Event()
        self.worker_prefix = f"{socket.gethostname()}:{os.getpid()}"
        s = ctx.settings
        self.concurrency = int(s.get("scheduler.concurrency", 2))
        self.lease_s = float(s.get("scheduler.lease_s", 1800))
        self.poll_s = float(s.get("scheduler.poll_interval_s", 5))
        self.base_s = float(s.get("scheduler.backoff_base_s", 30))
        self.max_backoff_s = float(s.get("scheduler.backoff_max_s", 3600))

    # --- signals ---------------------------------------------------------------------
    def install_signal_handlers(self) -> None:
        def _stop(signum, _frame):
            log_event(log, "shutdown signal received; finishing in-flight tasks", signal=signum)
            self.stop_event.set()

        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)

    # --- one task --------------------------------------------------------------------
    def run_task(self, task: Task, worker: str) -> str:
        q = self.ctx.queue
        handler = self.handlers.get(task.kind)
        if handler is None:
            q.fail(task.id, f"no handler for kind {task.kind!r}", retryable=False, worker=worker)
            return "failed"
        try:
            result = handler(self.ctx, task)
        except AllProvidersUnavailable as e:
            q.defer(task.id, e.retry_at, str(e), worker=worker)
            self.ctx.db.record_failure("scheduler", "providers_unavailable", str(e), task.id)
            return "deferred"
        except BudgetExceeded as e:
            q.defer(task.id, now() + 3600, str(e), worker=worker)
            self.stop_event.set()  # stop pulling more work this run
            return "deferred"
        except (PermanentTaskError, DeterministicViolation, PermissionDenied, ContextTooLarge, RetryCapReached) as e:
            q.fail(task.id, f"permanent: {type(e).__name__}: {e}", retryable=False, worker=worker)
            return "failed"
        except Exception as e:  # RetryableTaskError, InvocationFailed or unexpected bug: retry with backoff
            delay = backoff_delay(task.attempts + 1, self.base_s, self.max_backoff_s)
            status = q.fail(task.id, f"{type(e).__name__}: {e}", retryable=True, delay_s=delay, worker=worker)
            log_event(
                log,
                "task failed",
                logging.WARNING,
                task_id=task.id,
                kind=task.kind,
                error=str(e)[:300],
                new_status=status,
                retry_in_s=round(delay),
            )
            return "retry" if status == "pending" else "failed"
        q.complete(task.id, result, worker=worker)
        log_event(log, "task succeeded", task_id=task.id, kind=task.kind)
        try:
            self._after_success(task)
        except Exception as e:  # the task DID succeed; report the lost obligation instead (audit B10)
            self.ctx.db.record_failure("review_policy", "obligation_not_enqueued", str(e), task.id)
            self.ctx.db.execute(
                "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                (
                    "review_backlog",
                    f"Could not enqueue required review for {task.id}: {e}",
                    f"review-fail:{task.id}",
                    now(),
                ),
            )
        return "succeeded"

    def _after_success(self, task: Task) -> None:
        """Policy hooks: deterministic-bypass accounting and impact-based review routing."""
        policy, gw = self.ctx.policy, self.ctx.gateway
        if policy is None or gw is None:
            return
        if policy.is_deterministic(task.kind):
            gw.event("deterministic_bypass", task.id, kind=task.kind)
            return
        if policy.impact(task.kind) != "high_impact":
            return  # routine/moderate: deterministic validation or a single model only
        implementer = self.ctx.db.scalar(
            "SELECT provider FROM provider_executions WHERE task_id=? AND outcome='ok' ORDER BY id DESC LIMIT 1",
            (task.id,),
        )
        if implementer is None:
            gw.event("review_not_needed_no_new_model_output", task.id)
            return
        n_today = self.ctx.db.scalar(
            "SELECT count(*) FROM tasks WHERE kind='cross_review' AND created_at>=?", (now() - 86400,), 0
        )
        if n_today >= int(policy.get("review.max_reviews_per_day")):
            gw.event("review_skipped_budget", task.id)
            self.ctx.db.execute(
                "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                (
                    "review_backlog",
                    f"High-impact task {task.id} ({task.kind}) lacks independent review: daily review budget reached",
                    f"review-skip:{task.id}",
                    now(),
                ),
            )
            return
        from .workflows.review import enqueue_required_review

        rid = enqueue_required_review(self.ctx, task)
        gw.event("review_enqueued", task.id, review_task=rid, implementer=implementer)

    # --- loop ------------------------------------------------------------------------
    def run(
        self,
        *,
        max_tasks: int | None = None,
        duration_s: float | None = None,
        until_idle: bool = True,
        forever: bool = False,
        holds_lock: bool = False,
    ) -> RunSummary:
        """Run tasks. Supervised mode requires a bound (max_tasks or duration_s)."""
        if forever and self.ctx.settings.mode != "unattended":
            raise RuntimeError("`forever` requires system.mode = 'unattended' (see docs/deployment.md)")
        cap = int(self.ctx.settings.get("budgets.max_tasks_per_run", 25))
        max_tasks = min(max_tasks or cap, cap) if not forever else None
        deadline = now() + duration_s if duration_s else None
        summary = RunSummary()
        q = self.ctx.queue
        if holds_lock:
            killed = self.ctx.router.kill_orphaned_executions()
            if killed:
                log_event(log, "terminated orphaned provider processes", pgids=killed)
                self.ctx.db.audit("scheduler", "orphans.killed", None, pgids=killed)
        recovered = q.recover_stale(all_orphans=holds_lock)
        if recovered:
            log_event(log, "recovered interrupted tasks", task_ids=recovered)
        self.ctx.approvals.expire_old()
        in_flight: dict[Future, tuple[str, str]] = {}
        started = 0
        last_maintenance = now()
        with ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="cbid-worker") as pool:
            try:
                while True:
                    if self.stop_event.is_set():
                        summary.stopped_reason = summary.stopped_reason or "stop requested"
                        break
                    if deadline and now() >= deadline:
                        summary.stopped_reason = "duration reached"
                        break
                    if max_tasks is not None and started >= max_tasks:
                        summary.stopped_reason = f"max_tasks={max_tasks} reached"
                        break
                    q.materialize_recurring()
                    if now() - last_maintenance >= min(60.0, self.lease_s / 3):
                        # Renew leases of live tasks so recovery never steals them, then recover truly
                        # stale ones (crashed processes) during long runs (audit B2/B3).
                        for tid, w in in_flight.values():
                            q.heartbeat(tid, w, self.lease_s)
                        q.recover_stale()
                        self.ctx.approvals.expire_old()
                        last_maintenance = now()
                    claimed = None
                    if len(in_flight) < self.concurrency:
                        worker = f"{self.worker_prefix}:{started}"
                        claimed = q.claim(worker, self.lease_s)
                        if claimed:
                            started += 1
                            summary.task_ids.append(claimed.id)
                            fut = pool.submit(self._run_in_thread, claimed, worker)
                            in_flight[fut] = (claimed.id, worker)
                            continue
                    if in_flight:
                        done, _ = wait(list(in_flight), timeout=self.poll_s, return_when=FIRST_COMPLETED)
                        for fut in done:
                            self._tally(summary, fut.result())
                            in_flight.pop(fut)
                        continue
                    if q.is_paused():
                        summary.stopped_reason = "system paused"
                        if not forever:
                            break
                    elif until_idle and not forever:
                        summary.stopped_reason = "queue idle"
                        break
                    self.stop_event.wait(self.poll_s)
            finally:
                for fut in list(in_flight):
                    self._tally(summary, fut.result())
        return summary

    def _run_in_thread(self, task: Task, worker: str) -> str:
        try:
            return self.run_task(task, worker)
        except Exception as e:  # never let a worker exception kill the loop
            log.exception("worker crashed")
            try:
                self.ctx.queue.fail(task.id, f"worker crash: {e}", worker=worker)
            except Exception:
                pass
            return "failed"
        finally:
            self.ctx.db.close()  # thread-local connection

    @staticmethod
    def _tally(summary: RunSummary, outcome: str) -> None:
        summary.executed += 1
        if outcome == "succeeded":
            summary.succeeded += 1
        elif outcome == "retry":
            summary.retried += 1
        elif outcome == "deferred":
            summary.deferred += 1
        else:
            summary.failed += 1
