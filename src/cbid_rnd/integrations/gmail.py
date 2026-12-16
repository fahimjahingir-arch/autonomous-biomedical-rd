"""Gmail outreach: contacts, individualized drafts, approval-gated sending, reply monitoring.

Defaults are safe: the dry-run transport sends nothing. Real Gmail requires the director to create
OAuth credentials (docs/getting-started.md) and explicitly enable it. Every send requires an approved
`external_communication` approval whose payload hash matches the exact message, and is executed at
most once. Only threads this system created are ever read.
"""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

from ..approvals import ApprovalManager
from ..db import Database, dumps, now

# Least-privilege scopes: compose (drafts + send) and readonly (needed to read replies in OUR threads only).
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.compose", "https://www.googleapis.com/auth/gmail.readonly"]

PHI_PATTERNS = {
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "mrn": re.compile(r"(?i)\b(MRN|medical record (number|no\.?))\s*[:#]?\s*\d{5,}"),
    "dob": re.compile(r"(?i)\b(DOB|date of birth)\s*[:#]?\s*\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"),
    "patient_name": re.compile(r"(?i)\bpatient(?:'s)? name\s*[:#]"),
}
# Phrases implying a relationship/credentials we cannot verify -> refuse to draft.
FABRICATION_PATTERNS = [
    r"(?i)\bas (we|you) discussed\b",
    r"(?i)\bgreat (to|meeting) (meet|you)\b",
    r"(?i)\bour (previous|last) (call|meeting|conversation)\b",
    r"(?i)\b(my|our) (colleague|mentor|advisor) .{0,40} (suggested|recommended) (I|we) (contact|reach)",
    r"(?i)\bon behalf of (johns hopkins|jhu|cbid)\b",
    # credentials a student sender does not hold
    r"(?i)\bI am (a|an) (physician|doctor|surgeon|professor|faculty member)\b",
]
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class OutreachError(RuntimeError):
    pass


def normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        raise OutreachError(f"invalid email address: {email!r}")
    return email


def detect_phi(text: str) -> list[str]:
    return [k for k, p in PHI_PATTERNS.items() if p.search(text or "")]


def redact_phi(text: str) -> str:
    for p in PHI_PATTERNS.values():
        text = p.sub("[REDACTED-PHI]", text)
    return text


def fabrication_flags(text: str, extra_patterns: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Patterns that imply familiarity, affiliation or credentials we cannot verify. extra_patterns comes from
    settings outreach.forbidden_patterns (e.g. a title wrongly attached to the sender's own name)."""
    return [p for p in (*FABRICATION_PATTERNS, *extra_patterns) if re.search(p, text or "")]


def categorize_reply(text: str) -> str:
    t = (text or "").lower()
    if re.search(r"unsubscribe|remove me|do not (contact|email)|stop emailing", t):
        return "unsubscribe"
    if re.search(r"out of (the )?office|on leave|auto.?reply|automatic reply|vacation", t):
        return "out_of_office"
    if re.search(r"not (interested|able|available)|decline|unfortunately|no bandwidth|too busy", t):
        return "declined"
    if re.search(
        r"happy to|glad to|would be (happy|glad)|let'?s (schedule|set up|find)|available (on|next|this)|sure[,!. ]", t
    ):
        return "interested"
    if "?" in t:
        return "question"
    return "other"


class GmailTransport(Protocol):
    name: str

    def create_draft(self, to: str, subject: str, body: str) -> str: ...
    def send_draft(self, draft_id: str) -> tuple[str, str]: ...
    def get_thread(self, thread_id: str) -> list[dict]: ...


class DryRunGmailTransport:
    """Records intent only. Nothing leaves the machine."""

    name = "dry_run"

    def __init__(self, log_dir: Path | None = None):
        self.log_dir = log_dir
        self.actions: list[dict] = []

    def _log(self, entry: dict) -> None:
        self.actions.append(entry)
        if self.log_dir:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with open(self.log_dir / "gmail_dry_run.jsonl", "a") as f:
                f.write(dumps({**entry, "ts": now()}) + "\n")

    def create_draft(self, to: str, subject: str, body: str) -> str:
        did = f"dryrun-draft-{uuid.uuid4().hex[:8]}"
        self._log({"action": "create_draft", "to": to, "subject": subject, "draft_id": did})
        return did

    def send_draft(self, draft_id: str) -> tuple[str, str]:
        self._log({"action": "send_draft (NOT SENT - dry run)", "draft_id": draft_id})
        return f"dryrun-msg-{draft_id[-8:]}", f"dryrun-thread-{draft_id[-8:]}"

    def get_thread(self, thread_id: str) -> list[dict]:
        return []


class MockGmailTransport:
    """In-memory fake of the Gmail API used by tests."""

    name = "mock"

    def __init__(self):
        self.drafts: dict[str, dict] = {}
        self.sent: list[dict] = []
        self.threads: dict[str, list[dict]] = {}
        self.fail_next_send = False

    def create_draft(self, to, subject, body):
        did = f"d{len(self.drafts) + 1}"
        self.drafts[did] = {"to": to, "subject": subject, "body": body}
        return did

    def send_draft(self, draft_id):
        if self.fail_next_send:
            self.fail_next_send = False
            raise RuntimeError("simulated Gmail 500")
        d = self.drafts.pop(draft_id)
        mid, tid = f"m{len(self.sent) + 1}", f"t{len(self.sent) + 1}"
        self.sent.append({**d, "id": mid, "thread_id": tid})
        self.threads[tid] = [{"id": mid, "from": "me", "body": d["body"]}]
        return mid, tid

    def get_thread(self, thread_id):
        return list(self.threads.get(thread_id, []))

    def add_reply(self, thread_id: str, sender: str, body: str) -> None:
        self.threads[thread_id].append({"id": f"r{uuid.uuid4().hex[:6]}", "from": sender, "body": body})


class GoogleGmailTransport:  # pragma: no cover - requires real credentials; exercised only after director setup
    name = "gmail"

    def __init__(self, credentials_dir: Path, sender: str):
        try:
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
        except ImportError as e:
            raise OutreachError(
                "Gmail libraries not installed. Run: .venv/bin/pip install -e '.[gmail]' (see docs/getting-started.md)"
            ) from e
        token = credentials_dir / "gmail_token.json"
        if not token.is_file():
            raise OutreachError(
                f"No OAuth token at {token}. See docs/getting-started.md#gmail (one-time OAuth consent by the director)"
            )
        creds = Credentials.from_authorized_user_file(str(token), GMAIL_SCOPES)
        self.svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        self.sender = sender

    def create_draft(self, to, subject, body):
        msg = EmailMessage()
        msg["To"], msg["From"], msg["Subject"] = to, self.sender, subject
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        return self.svc.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()["id"]

    def send_draft(self, draft_id):
        r = self.svc.users().drafts().send(userId="me", body={"id": draft_id}).execute()
        return r["id"], r["threadId"]

    def get_thread(self, thread_id):
        t = self.svc.users().threads().get(userId="me", id=thread_id, format="full").execute()
        out = []
        for m in t.get("messages", []):
            headers = {h["name"].lower(): h["value"] for h in m["payload"].get("headers", [])}
            body = _extract_plain(m["payload"])
            out.append({"id": m["id"], "from": headers.get("from", ""), "body": body})
        return out


def _extract_plain(payload: dict) -> str:  # pragma: no cover
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode(errors="replace")
    for part in payload.get("parts", []) or []:
        t = _extract_plain(part)
        if t:
            return t
    return ""


class OutreachManager:
    def __init__(
        self,
        db: Database,
        approvals: ApprovalManager,
        transport: GmailTransport,
        max_drafts_per_day: int = 5,
        own_address: str | None = None,
        forbidden_patterns: tuple[str, ...] | list[str] = (),
    ):
        self.db = db
        self.forbidden_patterns = tuple(forbidden_patterns)
        self.approvals = approvals
        self.transport = transport
        self.max_drafts_per_day = max_drafts_per_day
        self.own_address = (own_address or "").lower()

    # --- contacts ---------------------------------------------------------------------------
    def add_contact(
        self,
        name: str,
        email: str,
        source_url: str,
        *,
        affiliation: str | None = None,
        role: str | None = None,
        relevance: str | None = None,
        project_id: int | None = None,
    ) -> int:
        if not source_url.startswith("https://"):
            raise OutreachError("source_url must cite the public professional page (https) the contact info came from")
        em = normalize_email(email)
        with self.db.tx():
            row = self.db.one("SELECT id FROM contacts WHERE email_normalized=?", (em,))
            if row:
                return row["id"]  # dedupe
            cid = self.db.execute(
                "INSERT INTO contacts(name,email_normalized,affiliation,role,source_url,relevance,project_id,"
                "created_at) VALUES(?,?,?,?,?,?,?,?)",
                (name, em, affiliation, role, source_url, relevance, project_id, now()),
            ).lastrowid
            self.db.audit("system", "contact.added", f"contact:{cid}", source=source_url)
        return cid

    def mark_do_not_contact(self, contact_id: int) -> None:
        self.db.execute("UPDATE contacts SET do_not_contact=1 WHERE id=?", (contact_id,))

    # --- drafting ---------------------------------------------------------------------------
    def propose_message(
        self, contact_id: int, subject: str, body: str, requested_by: str = "clinical_validation"
    ) -> int:
        """Create a local draft + approval request. Nothing is sent or uploaded."""
        c = self.db.one("SELECT * FROM contacts WHERE id=?", (contact_id,))
        if c is None:
            raise OutreachError(f"contact {contact_id} not found")
        if c["do_not_contact"]:
            raise OutreachError("contact is marked do-not-contact")
        if phi := detect_phi(subject + "\n" + body):
            raise OutreachError(f"message appears to contain patient-identifiable information: {phi}")
        if flags := fabrication_flags(body, self.forbidden_patterns):
            raise OutreachError(f"message implies unverifiable familiarity/affiliation: {flags}")
        n_today = self.db.scalar(
            "SELECT count(*) FROM communications WHERE direction='outbound' AND created_at>=?", (now() - 86400,), 0
        )
        if n_today >= self.max_drafts_per_day:
            raise OutreachError(f"daily outreach draft cap reached ({self.max_drafts_per_day}); quality over volume")
        payload = {"to": c["email_normalized"], "subject": subject, "body": body}
        key = "comm:" + hashlib.sha256(dumps(payload).encode()).hexdigest()[:32]
        with self.db.tx():
            existing = self.db.one("SELECT id FROM communications WHERE idempotency_key=?", (key,))
            if existing:
                return existing["id"]
            aid = self.approvals.request(
                "external_communication",
                f"Email to {c['name']} <{c['email_normalized']}>: {subject}",
                payload,
                requested_by=requested_by,
                idempotency_key=f"approval:{key}",
            )
            comm_id = self.db.execute(
                "INSERT INTO communications(channel,direction,contact_id,subject,body,status,approval_id,idempotency_key,"
                "created_at,updated_at) VALUES('gmail','outbound',?,?,?,'pending_approval',?,?,?,?)",
                (contact_id, subject, body, aid, key, now(), now()),
            ).lastrowid
        return comm_id

    # --- sending (approval-gated, execute-once) ---------------------------------------------
    def send(self, comm_id: int, actor: str = "system") -> dict[str, Any]:
        row = self.db.one(
            "SELECT c.*, k.email_normalized FROM communications c JOIN contacts k ON k.id=c.contact_id WHERE c.id=?",
            (comm_id,),
        )
        if row is None:
            raise OutreachError(f"communication {comm_id} not found")
        if row["status"] == "sent":
            return {"status": "already_sent", "external_id": row["external_id"]}  # duplicate-send guard
        payload = {"to": row["email_normalized"], "subject": row["subject"], "body": row["body"]}
        k = self.db.one("SELECT do_not_contact FROM contacts WHERE id=?", (row["contact_id"],))
        if k is None or k["do_not_contact"]:  # unsubscribe after approval still blocks sending (audit C6)
            raise OutreachError("contact is marked do-not-contact; approved message will not be sent")
        if not self.approvals.is_approved(row["approval_id"], payload):
            raise OutreachError(f"communication {comm_id} is not approved (approval #{row['approval_id']})")

        def _do() -> tuple[str, str]:
            self.db.execute("UPDATE communications SET status='sending', updated_at=? WHERE id=?", (now(), comm_id))
            draft = self.transport.create_draft(payload["to"], payload["subject"], payload["body"])
            return self.transport.send_draft(draft)

        try:
            msg_id, thread_id = self.approvals.execute_once(row["approval_id"], payload, _do, actor=actor)
        except Exception:
            self.db.execute("UPDATE communications SET status='failed', updated_at=? WHERE id=?", (now(), comm_id))
            raise
        self.db.execute(
            "UPDATE communications SET status='sent', external_id=?, thread_id=?, updated_at=? WHERE id=?",
            (msg_id, thread_id, now(), comm_id),
        )
        return {"status": "sent", "external_id": msg_id, "thread_id": thread_id, "transport": self.transport.name}

    # --- replies --------------------------------------------------------------------------------
    def sync_replies(self) -> list[dict]:
        """Read ONLY threads we started. Store new inbound messages, categorize, notify the director."""
        new = []
        for t in self.db.all(
            "SELECT DISTINCT thread_id, contact_id FROM communications WHERE direction='outbound' "
            "AND status='sent' AND thread_id IS NOT NULL"
        ):
            for m in self.transport.get_thread(t["thread_id"]):
                sender = (m.get("from") or "").lower()
                if sender == "me" or (self.own_address and self.own_address in sender):
                    continue
                key = f"inbound:{m['id']}"
                if self.db.one("SELECT 1 FROM communications WHERE idempotency_key=?", (key,)):
                    continue
                body = m.get("body", "")
                phi = detect_phi(body)
                category = categorize_reply(body)  # classified in memory only
                # Inbound free text is NOT persisted: blacklist PHI redaction cannot be made complete
                # (Phase D audit C1/C2). The director reads the thread in Gmail and records de-identified
                # feedback with record_feedback().
                stored = f"[body not stored; read Gmail thread {t['thread_id']}, message {m['id']}]"
                cid = self.db.execute(
                    "INSERT INTO communications(channel,direction,contact_id,body,status,external_id,thread_id,"
                    "idempotency_key,category,created_at,updated_at) VALUES('gmail','inbound',?,?,'received',?,?,?,?,?,?)",
                    (t["contact_id"], stored, m["id"], t["thread_id"], key, category, now(), now()),
                ).lastrowid
                if category == "unsubscribe":
                    self.mark_do_not_contact(t["contact_id"])
                    self.db.execute(
                        "UPDATE communications SET status='rejected', updated_at=? WHERE contact_id=? "
                        "AND direction='outbound' AND status IN ('pending_approval','approved')",
                        (now(), t["contact_id"]),
                    )
                self.db.execute(
                    "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                    (
                        "clinical_reply",
                        f"Reply ({category}) from contact #{t['contact_id']}" + (" [PHI redacted]" if phi else ""),
                        key,
                        now(),
                    ),
                )
                new.append({"communication_id": cid, "category": category, "phi_redacted": bool(phi)})
        return new

    def record_feedback(self, inbound_comm_id: int, statements: list[str], project_id: int | None = None) -> list[int]:
        """Store clinician feedback extracted (by a human or model) from an actual received message."""
        row = self.db.one("SELECT * FROM communications WHERE id=? AND direction='inbound'", (inbound_comm_id,))
        if row is None:
            raise OutreachError("feedback must come from a received message")
        ids = []
        for s in statements:
            if detect_phi(s):
                raise OutreachError("feedback statement contains PHI")
            ids.append(
                self.db.execute(
                    "INSERT INTO findings(project_id,statement,evidence_level,quantitative,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (project_id, s, "clinician_feedback", dumps({"communication_id": inbound_comm_id}), now()),
                ).lastrowid
            )
        self.db.execute(
            "UPDATE communications SET extracted_feedback=? WHERE id=?", (dumps(statements), inbound_comm_id)
        )
        return ids
