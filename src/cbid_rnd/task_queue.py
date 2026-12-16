"""Durable, idempotent priority task queue with dependencies, leases, retries and checkpoints."""

from __future__ import annotations

import builtins
import uuid
from dataclasses import dataclass
from typing import Any

from .approvals import ApprovalManager
from .config import Settings
from .db import Database, dumps, loads, now
from .models import TERMINAL_STATUSES, TaskSpec, ValidationError


class QueueError(RuntimeError):
    pass


@dataclass
class Task:
    id: str
    kind: str
    role: str | None
    title: str
    payload: dict
    status: str
    priority: int
    provider_pref: str | None
    allow_fallback: bool
    attempts: int
    max_attempts: int
    timeout_s: int | None
    depth: int
    parent_id: str | None
    project_id: int | None
    result: Any
    error: str | None

    @classmethod
    def from_row(cls, r) -> Task:
        return cls(
            r["id"],
            r["kind"],
            r["role"],
            r["title"],
            loads(r["payload"], {}),
            r["status"],
            r["priority"],
            r["provider_pref"],
            bool(r["allow_fallback"]),
            r["attempts"],
            r["max_attempts"],
            r["timeout_s"],
            r["depth"],
            r["parent_id"],
            r["project_id"],
            loads(r["result"]),
            r["error"],
        )


class TaskQueue:
    def __init__(self, db: Database, settings: Settings, approvals: ApprovalManager | None = None):
        self.db = db
        self.settings = settings
        self.approvals = approvals or ApprovalManager(db, settings.get("approvals.default_ttl_hours", 72))

    # --- submission -----------------------------------------------------------------
    def enqueue(self, spec: TaskSpec, *, requested_by: str = "system") -> str:
        spec.validate()
        max_depth = int(self.settings.get("scheduler.max_delegation_depth", 3))
        max_children = int(self.settings.get("scheduler.max_children_per_task", 10))
        with self.db.tx():
            if spec.idempotency_key:
                row = self.db.one("SELECT id FROM tasks WHERE idempotency_key=?", (spec.idempotency_key,))
                if row:
                    return row["id"]  # idempotent: same key -> same task, never a duplicate
            depth = 0
            if spec.parent_id:
                parent = self.db.one("SELECT depth FROM tasks WHERE id=?", (spec.parent_id,))
                if parent is None:
                    raise ValidationError(f"parent task {spec.parent_id} not found")
                depth = parent["depth"] + 1
                if depth > max_depth:
                    raise QueueError(f"delegation depth {depth} exceeds max {max_depth} (loop guard)")
                n_children = self.db.scalar("SELECT count(*) FROM tasks WHERE parent_id=?", (spec.parent_id,), 0)
                if n_children >= max_children:
                    raise QueueError(
                        f"parent {spec.parent_id} already has {n_children} children (limit {max_children})"
                    )
            for dep in spec.depends_on:
                if self.db.one("SELECT 1 FROM tasks WHERE id=?", (dep,)) is None:
                    raise ValidationError(f"dependency {dep} not found")
            task_id = uuid.uuid4().hex[:12]
            status = "pending"
            approval_id = None
            if spec.requires_approval:
                spec.max_attempts = 1  # a failed approved action needs a fresh human decision (audit B6)
                approval_id = self.approvals.request(
                    spec.requires_approval,
                    f"Run task: {spec.title}",
                    {"task_id": task_id, "kind": spec.kind, "payload": spec.payload},
                    requested_by=requested_by,
                    idempotency_key=f"task:{spec.idempotency_key or task_id}",
                )
                status = "awaiting_approval"
            ts = now()
            self.db.execute(
                "INSERT INTO tasks(id,kind,role,title,payload,status,priority,provider_pref,allow_fallback,"
                "idempotency_key,max_attempts,not_before,timeout_s,depth,parent_id,project_id,approval_id,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    spec.kind,
                    spec.role,
                    spec.title,
                    dumps(spec.payload),
                    status,
                    spec.priority,
                    spec.provider_pref,
                    int(spec.allow_fallback),
                    spec.idempotency_key,
                    spec.max_attempts or int(self.settings.get("scheduler.max_attempts", 3)),
                    spec.not_before,
                    spec.timeout_s,
                    depth,
                    spec.parent_id,
                    spec.project_id,
                    approval_id,
                    ts,
                    ts,
                ),
            )
            for dep in spec.depends_on:
                self.db.execute("INSERT INTO task_deps(task_id,depends_on) VALUES(?,?)", (task_id, dep))
            self.db.audit(requested_by, "task.enqueued", f"task:{task_id}", kind=spec.kind, title=spec.title)
        return task_id

    # --- claiming --------------------------------------------------------------------
    def claim(self, worker: str, lease_s: float | None = None, kinds: list[str] | None = None) -> Task | None:
        """Atomically take the highest-priority runnable task. Returns None if nothing is runnable."""
        if self.is_paused():
            return None
        lease_s = lease_s or float(self.settings.get("scheduler.lease_s", 1800))
        with self.db.tx():
            self._block_failed_dependents()
            rows = self.db.all(
                "SELECT t.* FROM tasks t WHERE t.status='pending' AND t.not_before<=? "
                "AND NOT EXISTS (SELECT 1 FROM task_deps d JOIN tasks u ON u.id=d.depends_on "
                "                WHERE d.task_id=t.id AND u.status!='succeeded') "
                # approval-gated tasks need a live, unconsumed approval (audit B5)
                "AND (t.approval_id IS NULL OR EXISTS (SELECT 1 FROM approvals a WHERE a.id=t.approval_id "
                "     AND a.status='approved' AND a.expires_at>?)) "
                + ("AND t.kind IN (%s) " % ",".join("?" * len(kinds)) if kinds else "")  # audit B14
                + "ORDER BY t.priority DESC, t.created_at ASC LIMIT 20",
                (now(), now(), *(kinds or [])),
            )
            for r in rows:
                ts = now()
                cur = self.db.execute(
                    "UPDATE tasks SET status='running', lease_owner=?, lease_expires=?, started_at=?, updated_at=? "
                    "WHERE id=? AND status='pending'",
                    (worker, ts + lease_s, ts, ts, r["id"]),
                )
                if cur.rowcount == 1:
                    if r["approval_id"] is not None:
                        # Consume the approval: one approved run, never a silent re-run (audit B6).
                        self.db.execute(
                            "UPDATE approvals SET status='executed', executed_at=? WHERE id=?", (ts, r["approval_id"])
                        )
                        self.db.audit(worker, "approval.consumed", f"approval:{r['approval_id']}", task=r["id"])
                    return Task.from_row(self.db.one("SELECT * FROM tasks WHERE id=?", (r["id"],)))
        return None

    def _block_failed_dependents(self) -> None:
        self.db.execute(
            "UPDATE tasks SET status='blocked', error='a dependency failed or was cancelled', updated_at=? "
            "WHERE status='pending' AND EXISTS (SELECT 1 FROM task_deps d JOIN tasks u ON u.id=d.depends_on "
            "WHERE d.task_id=tasks.id AND u.status IN ('failed','cancelled','blocked'))",
            (now(),),
        )

    def heartbeat(self, task_id: str, worker: str, lease_s: float) -> bool:
        cur = self.db.execute(
            "UPDATE tasks SET lease_expires=?, updated_at=? WHERE id=? AND lease_owner=? AND status='running'",
            (now() + lease_s, now(), task_id, worker),
        )
        return cur.rowcount == 1

    # --- outcomes -----------------------------------------------------------------------
    def complete(self, task_id: str, result: Any, worker: str | None = None) -> None:
        # executed != validated: handlers report the state of their research deliverable separately
        deliv: dict[str, Any] = (
            result["deliverable"] if isinstance(result, dict) and isinstance(result.get("deliverable"), dict) else {}
        )
        with self.db.tx():
            cur = self.db.execute(
                "UPDATE tasks SET status='succeeded', result=?, error=NULL, lease_owner=NULL, lease_expires=NULL, "
                "finished_at=?, updated_at=?, deliverable_status=?, deliverable_note=? WHERE id=? AND status='running'"
                + (" AND lease_owner=?" if worker else ""),
                (dumps(result), now(), now(), deliv.get("status"), (deliv.get("note") or "")[:1000] or None, task_id)
                + ((worker,) if worker else ()),
            )
            if cur.rowcount != 1:
                raise QueueError(f"task {task_id} not running under this worker (lease lost?)")
            self.db.audit(worker or "system", "task.succeeded", f"task:{task_id}")

    def fail(
        self, task_id: str, error: str, *, retryable: bool = True, delay_s: float = 0, worker: str | None = None
    ) -> str:
        """Record a failure. Returns the new status ('pending' for retry, else 'failed')."""
        with self.db.tx():
            row = self.db.one("SELECT attempts, max_attempts, status, lease_owner FROM tasks WHERE id=?", (task_id,))
            if row is None:
                raise QueueError(f"task {task_id} not found")
            if row["status"] != "running" or (worker and row["lease_owner"] != worker):
                raise QueueError(f"task {task_id} not running under this worker")
            attempts = row["attempts"] + 1
            status = "pending" if retryable and attempts < row["max_attempts"] else "failed"
            self.db.execute(
                "UPDATE tasks SET status=?, attempts=?, error=?, not_before=?, lease_owner=NULL, lease_expires=NULL, "
                "updated_at=?, finished_at=CASE WHEN ?='failed' THEN ? ELSE finished_at END WHERE id=?",
                (status, attempts, error[:4000], now() + delay_s, now(), status, now(), task_id),
            )
            self.db.record_failure("task", "retry" if status == "pending" else "failed", error, task_id)
            self.db.audit(
                worker or "system",
                f"task.{'retry_scheduled' if status == 'pending' else 'failed'}",
                f"task:{task_id}",
                attempts=attempts,
                error=error[:300],
            )
        return status

    def defer(self, task_id: str, until: float, reason: str, worker: str | None = None) -> None:
        """Put a running task back without consuming an attempt (e.g. all providers unavailable).
        Approval-gated tasks consumed their approval at claim, so they fail closed instead."""
        if self.db.scalar("SELECT approval_id FROM tasks WHERE id=?", (task_id,)) is not None:
            self.fail(
                task_id,
                f"approval-gated task could not run ({reason}); request a new approval",
                retryable=False,
                worker=worker,
            )
            return
        self.db.execute(
            "UPDATE tasks SET status='pending', not_before=?, error=?, lease_owner=NULL, lease_expires=NULL, updated_at=? "
            "WHERE id=? AND status='running'" + (" AND lease_owner=?" if worker else ""),
            (until, f"deferred: {reason}"[:4000], now(), task_id) + ((worker,) if worker else ()),
        )

    # --- recovery -------------------------------------------------------------------------
    def recover_stale(self, all_orphans: bool = False) -> list[str]:
        """Return expired-lease tasks (crashed worker, closed terminal, reboot) to the queue.
        all_orphans=True: caller holds the exclusive scheduler lock, so every 'running' task is orphaned."""
        max_int = int(self.settings.get("scheduler.max_interruptions", 3))
        recovered = []
        with self.db.tx():
            for r in self.db.all(
                "SELECT id, interruptions FROM tasks WHERE status='running' AND "
                "(lease_expires IS NULL OR lease_expires < ? OR ?)",
                (now(), int(all_orphans)),
            ):
                n = r["interruptions"] + 1
                status = "pending" if n <= max_int else "failed"
                self.db.execute(
                    "UPDATE tasks SET status=?, interruptions=?, lease_owner=NULL, lease_expires=NULL, updated_at=?, "
                    "error=CASE WHEN ?='failed' THEN 'too many interruptions' ELSE error END WHERE id=?",
                    (status, n, now(), status, r["id"]),
                )
                self.db.audit("system", "task.recovered", f"task:{r['id']}", interruptions=n, new_status=status)
                recovered.append(r["id"])
        return recovered

    def release_worker(self, worker: str) -> int:
        """Graceful shutdown: hand back tasks still leased by this worker without penalty."""
        cur = self.db.execute(
            "UPDATE tasks SET status='pending', lease_owner=NULL, lease_expires=NULL, updated_at=? "
            "WHERE status='running' AND lease_owner=?",
            (now(), worker),
        )
        return cur.rowcount

    # --- control --------------------------------------------------------------------------
    def set_status(self, task_id: str, status: str, actor: str = "human") -> None:
        allowed = {
            "paused": ("pending", "blocked"),
            "pending": ("paused", "failed", "blocked", "cancelled"),
            "cancelled": ("pending", "paused", "blocked", "awaiting_approval", "failed"),
        }
        if status not in allowed:
            raise QueueError(f"cannot set status {status}")
        with self.db.tx():
            row = self.db.one("SELECT status FROM tasks WHERE id=?", (task_id,))
            if row is None:
                raise QueueError(f"task {task_id} not found")
            if row["status"] not in allowed[status]:
                raise QueueError(f"cannot move task from {row['status']} to {status}")
            extra = (
                ", attempts=0, not_before=0" if status == "pending" and row["status"] in ("failed", "cancelled") else ""
            )
            self.db.execute(f"UPDATE tasks SET status=?{extra}, updated_at=? WHERE id=?", (status, now(), task_id))
            self.db.audit(actor, f"task.{status}", f"task:{task_id}", previous=row["status"])

    def pause_all(self, actor: str = "human") -> None:
        with self.db.tx():
            self.db.set_state("paused", "1")
            self.db.audit(actor, "system.paused")

    def resume_all(self, actor: str = "human") -> None:
        with self.db.tx():
            self.db.set_state("paused", "0")
            self.db.audit(actor, "system.resumed")

    def is_paused(self) -> bool:
        return self.db.get_state("paused", "0") == "1"

    # --- queries ----------------------------------------------------------------------------
    def get(self, task_id: str) -> Task:
        row = self.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if row is None:
            raise QueueError(f"task {task_id} not found")
        return Task.from_row(row)

    def list(self, status: str | None = None, limit: int = 50) -> list[Task]:
        if status:
            rows = self.db.all(
                "SELECT * FROM tasks WHERE status=? ORDER BY priority DESC, created_at LIMIT ?", (status, limit)
            )
        else:
            rows = self.db.all("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
        return [Task.from_row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.db.all("SELECT status, count(*) n FROM tasks GROUP BY status")}

    def runnable_count(self) -> int:
        return int(self.db.scalar("SELECT count(*) FROM tasks WHERE status='pending' AND not_before<=?", (now(),), 0))

    def is_terminal(self, task_id: str) -> bool:
        return self.get(task_id).status in TERMINAL_STATUSES

    # --- checkpoints ------------------------------------------------------------------------
    def save_checkpoint(self, task_id: str, step: str, data: Any) -> None:
        self.db.execute(
            "INSERT INTO checkpoints(task_id,step,data,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(task_id,step) DO UPDATE SET data=excluded.data, created_at=excluded.created_at",
            (task_id, step, dumps(data), now()),
        )

    def checkpoint(self, task_id: str, step: str) -> Any:
        row = self.db.one("SELECT data FROM checkpoints WHERE task_id=? AND step=?", (task_id, step))
        return loads(row["data"]) if row else None

    # --- recurring --------------------------------------------------------------------------
    def add_recurring(self, name: str, interval_s: int, template: TaskSpec, first_run: float | None = None) -> int:
        template.validate()
        self.db.execute(
            "INSERT INTO recurring_tasks(name,interval_s,template,next_run,created_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET interval_s=excluded.interval_s, template=excluded.template",
            (name, interval_s, dumps(template.to_dict()), first_run if first_run is not None else now(), now()),
        )
        return int(self.db.scalar("SELECT id FROM recurring_tasks WHERE name=?", (name,)))

    def materialize_recurring(self) -> builtins.list[str]:
        """Enqueue due recurring tasks. Slot-based idempotency keys make this safe to call repeatedly."""
        created = []
        for r0 in self.db.all("SELECT id FROM recurring_tasks WHERE enabled=1 AND next_run<=?", (now(),)):
            with self.db.tx():  # check, enqueue, associate and advance atomically (audit B11)
                r = self.db.one("SELECT * FROM recurring_tasks WHERE id=? AND next_run<=?", (r0["id"], now()))
                if r is None:
                    continue
                slot = int(r["next_run"] // r["interval_s"])
                fields = loads(r["template"])
                fields["idempotency_key"] = f"recurring:{r['name']}:{slot}"
                spec = TaskSpec(**fields)
                created.append(self.enqueue(spec))
                self.db.execute("UPDATE tasks SET recurring_id=? WHERE id=?", (r["id"], created[-1]))
                # Skip missed slots after downtime rather than flooding the queue.
                nxt = r["next_run"] + r["interval_s"]
                while nxt <= now():
                    nxt += r["interval_s"]
                self.db.execute("UPDATE recurring_tasks SET next_run=? WHERE id=?", (nxt, r["id"]))
        return created
