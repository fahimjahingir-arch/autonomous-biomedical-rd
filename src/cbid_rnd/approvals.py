"""Centralized human-approval mechanism with expiry, audit trail and execute-once semantics."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .db import Database, dumps, loads, now

# Actions that ALWAYS require an explicit human decision (docs/security.md#human-approvals).
APPROVAL_REQUIRED = {
    "financial_expenditure",
    "external_communication",
    "public_disclosure",
    "share_sensitive_information",
    "external_commitment",
    "competition_submission",
    "human_animal_research",
    "clinical_testing",
    "destructive_operation",
    "permission_expansion",
}
# Routine work that never needs approval.
ROUTINE = {"literature_research", "local_development", "public_dataset_analysis", "computational_experiment"}


class ApprovalError(RuntimeError):
    pass


@dataclass
class Approval:
    id: int
    action_type: str
    summary: str
    payload: dict
    status: str
    expires_at: float
    decided_by: str | None
    idempotency_key: str | None

    @classmethod
    def from_row(cls, r) -> Approval:
        return cls(
            r["id"],
            r["action_type"],
            r["summary"],
            loads(r["payload"], {}),
            r["status"],
            r["expires_at"],
            r["decided_by"],
            r["idempotency_key"],
        )


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(dumps(payload).encode()).hexdigest()


def requires_approval(action_type: str) -> bool:
    if action_type in ROUTINE:
        return False
    # Unknown action types are treated conservatively.
    return True


class ApprovalManager:
    def __init__(self, db: Database, default_ttl_hours: float = 72):
        self.db = db
        self.default_ttl_s = default_ttl_hours * 3600

    def request(
        self,
        action_type: str,
        summary: str,
        payload: dict,
        *,
        requested_by: str,
        idempotency_key: str | None = None,
        ttl_s: float | None = None,
    ) -> int:
        if not summary:
            raise ApprovalError("summary required")
        with self.db.tx():
            if idempotency_key:
                row = self.db.one("SELECT id FROM approvals WHERE idempotency_key=?", (idempotency_key,))
                if row:
                    return row["id"]
            aid = self.db.execute(
                "INSERT INTO approvals(action_type,summary,payload,payload_sha256,status,requested_by,expires_at,"
                "idempotency_key,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    action_type,
                    summary,
                    dumps(payload),
                    payload_hash(payload),
                    "pending",
                    requested_by,
                    now() + (ttl_s or self.default_ttl_s),
                    idempotency_key,
                    now(),
                ),
            ).lastrowid
            self.db.audit(
                requested_by, "approval.requested", f"approval:{aid}", action_type=action_type, summary=summary
            )
            self.db.execute(
                "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                ("approval_request", f"Approval #{aid} needed [{action_type}]: {summary}", f"approval:{aid}", now()),
            )
        return aid

    def get(self, approval_id: int) -> Approval:
        row = self.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if row is None:
            raise ApprovalError(f"approval {approval_id} not found")
        return Approval.from_row(row)

    def pending(self) -> list[Approval]:
        self.expire_old()
        return [Approval.from_row(r) for r in self.db.all("SELECT * FROM approvals WHERE status='pending' ORDER BY id")]

    def _decide(self, approval_id: int, status: str, actor: str, note: str | None) -> Approval:
        self.expire_old()
        with self.db.tx():
            row = self.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
            if row is None:
                raise ApprovalError(f"approval {approval_id} not found")
            if row["status"] != "pending":
                raise ApprovalError(f"approval {approval_id} is {row['status']}, not pending")
            if row["expires_at"] <= now():  # checked inside the deciding transaction (audit B8)
                raise ApprovalError(f"approval {approval_id} has expired")
            self.db.execute(
                "UPDATE approvals SET status=?, decided_by=?, decision_note=?, decided_at=? WHERE id=?",
                (status, actor, note, now(), approval_id),
            )
            self.db.audit(actor, f"approval.{status}", f"approval:{approval_id}", note=note)
            # Release or cancel tasks gated on this approval.
            if status == "approved":
                self.db.execute(
                    "UPDATE tasks SET status='pending', updated_at=? WHERE approval_id=? AND status='awaiting_approval'",
                    (now(), approval_id),
                )
            else:
                self.db.execute(
                    "UPDATE tasks SET status='cancelled', error=?, updated_at=? WHERE approval_id=? "
                    "AND status='awaiting_approval'",
                    (f"approval {status}: {note or ''}", now(), approval_id),
                )
                self.db.execute(
                    "UPDATE communications SET status='rejected', updated_at=? WHERE approval_id=? "
                    "AND status='pending_approval'",
                    (now(), approval_id),
                )
        return self.get(approval_id)

    def approve(self, approval_id: int, actor: str, note: str | None = None) -> Approval:
        return self._decide(approval_id, "approved", actor, note)

    def reject(self, approval_id: int, actor: str, reason: str | None = None) -> Approval:
        return self._decide(approval_id, "rejected", actor, reason)

    def expire_old(self) -> int:
        with self.db.tx():
            rows = self.db.all(
                "SELECT id FROM approvals WHERE status IN ('pending','approved') AND expires_at < ?", (now(),)
            )
            for r in rows:
                self.db.execute("UPDATE approvals SET status='expired' WHERE id=?", (r["id"],))
                self.db.execute(
                    "UPDATE tasks SET status='cancelled', error='approval expired', updated_at=? "
                    "WHERE approval_id=? AND status IN ('awaiting_approval','pending')",
                    (now(), r["id"]),
                )
                self.db.audit("system", "approval.expired", f"approval:{r['id']}")
        return len(rows)

    def is_approved(self, approval_id: int, payload: dict | None = None) -> bool:
        self.expire_old()
        row = self.db.one("SELECT status, payload_sha256 FROM approvals WHERE id=?", (approval_id,))
        if row is None or row["status"] != "approved":
            return False
        # The approved content must be exactly what will be executed.
        return payload is None or payload_hash(payload) == row["payload_sha256"]

    def execute_once(self, approval_id: int, payload: dict, fn: Callable[[], Any], actor: str = "system") -> Any:
        """Run fn AT MOST once for an approved action. Raises if not approved, expired, changed, or already
        consumed. A crash between consuming the approval and finishing fn leaves the approval 'executing'
        (never re-armed): the guarantee is at-most-once; a human reconciles via the audit log."""
        if self.db.conn.in_transaction:  # an outer rollback could otherwise repeat an external effect (audit B7)
            raise ApprovalError("execute_once must not run inside an open transaction")
        self.expire_old()
        with self.db.tx():
            row = self.db.one("SELECT status, payload_sha256 FROM approvals WHERE id=?", (approval_id,))
            if row is None:
                raise ApprovalError(f"approval {approval_id} not found")
            if row["status"] != "approved":
                raise ApprovalError(f"approval {approval_id} is {row['status']}; refusing to execute")
            if self.db.scalar("SELECT expires_at FROM approvals WHERE id=?", (approval_id,)) <= now():
                raise ApprovalError(f"approval {approval_id} has expired")
            if row["payload_sha256"] != payload_hash(payload):
                raise ApprovalError("payload differs from what was approved; refusing to execute")
            self.db.execute("UPDATE approvals SET status='executing' WHERE id=?", (approval_id,))
        try:
            result = fn()
        except Exception as e:
            # Unknown whether the side effect happened -> do NOT re-arm automatically.
            with self.db.tx():
                self.db.execute(
                    "UPDATE approvals SET status='failed', decision_note=? WHERE id=?", (str(e)[:500], approval_id)
                )
                self.db.audit(actor, "approval.execution_failed", f"approval:{approval_id}", error=str(e)[:500])
            raise
        with self.db.tx():
            self.db.execute("UPDATE approvals SET status='executed', executed_at=? WHERE id=?", (now(), approval_id))
            self.db.audit(actor, "approval.executed", f"approval:{approval_id}")
        return result
