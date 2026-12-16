"""Telegram bot for remote monitoring/management.

Security: only numeric user IDs listed in telegram.allowed_user_ids are served; everyone else is
ignored (and audited). The bot token comes only from TELEGRAM_BOT_TOKEN (env or .env). The transport
is injectable so everything is testable without real credentials.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol

from ..approvals import ApprovalError
from ..db import now
from ..scheduler import Context
from ..task_queue import QueueError
from ..workflows.evaluation import rank_portfolio
from ..workflows.reporting import build_daily

MAX_MSG = 3900  # Telegram hard limit is 4096


class TelegramTransport(Protocol):
    def get_updates(self, offset: int | None, timeout: int) -> list[dict]: ...
    def send_message(self, chat_id: int, text: str) -> None: ...


class HttpTelegramTransport:
    def __init__(self, token: str, timeout_s: float = 40):
        if not token or ":" not in token:
            raise ValueError("TELEGRAM_BOT_TOKEN missing or malformed")
        self._base = f"https://api.telegram.org/bot{token}"
        self.timeout_s = timeout_s

    def _call(self, method: str, payload: dict) -> Any:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(  # noqa: S310 - fixed https base
            f"{self._base}/{method}", data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:  # noqa: S310 - fixed https base
                body = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            # Never include the URL (it contains the token) in errors.
            raise RuntimeError(f"Telegram API {method} HTTP {e.code}") from None
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API {method} error: {body.get('description')}")
        return body["result"]

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        p: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            p["offset"] = offset
        return self._call("getUpdates", p)

    def send_message(self, chat_id: int, text: str) -> None:
        self._call("sendMessage", {"chat_id": chat_id, "text": text[:MAX_MSG], "disable_web_page_preview": True})


class MockTelegramTransport:
    def __init__(self, updates: list[dict] | None = None):
        self.updates = list(updates or [])
        self.sent: list[tuple[int, str]] = []

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        out = [u for u in self.updates if offset is None or u["update_id"] >= offset]
        self.updates = []
        return out

    def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append((chat_id, text))


HELP = """Commands:
/status - system state & queue
/projects - ranked portfolio
/tasks - active tasks
/progress - recent completions
/report - today's report summary
/approvals - pending approvals
/approve <id> [note] - approve
/reject <id> [reason] - reject
/pause, /resume - pause/resume scheduler
/errors - recent failures
/providers - provider availability
/budget - usage vs budgets
/metrics - efficiency metrics (measured vs estimated)
/help - this message"""


class TelegramBot:
    def __init__(self, ctx: Context, transport: TelegramTransport):
        self.ctx = ctx
        self.transport = transport
        self.allowed = {int(x) for x in ctx.settings.get("telegram.allowed_user_ids", [])}
        self.commands: dict[str, Callable[[list[str], int], str]] = {
            "status": self.cmd_status,
            "projects": self.cmd_projects,
            "tasks": self.cmd_tasks,
            "progress": self.cmd_progress,
            "report": self.cmd_report,
            "approvals": self.cmd_approvals,
            "approve": self.cmd_approve,
            "reject": self.cmd_reject,
            "pause": self.cmd_pause,
            "resume": self.cmd_resume,
            "errors": self.cmd_errors,
            "providers": self.cmd_providers,
            "budget": self.cmd_budget,
            "metrics": self.cmd_metrics,
            "help": lambda a, u: HELP,
            "start": lambda a, u: HELP,
        }

    # --- dispatch ----------------------------------------------------------------------------
    def handle_update(self, update: dict) -> str | None:
        msg = update.get("message") or {}
        user = (msg.get("from") or {}).get("id")
        chat_obj = msg.get("chat") or {}
        chat = chat_obj.get("id")
        text = (msg.get("text") or "").strip()
        if user is None or chat is None:
            return None
        if int(user) not in self.allowed:
            # metadata only: raw text may contain secrets (audit C4)
            self.ctx.db.audit(f"telegram:{user}", "telegram.unauthorized", None, chat_type=chat_obj.get("type"))
            return None  # silent: do not confirm the bot's existence to strangers
        if chat_obj.get("type", "private") != "private" or int(chat) != int(user):
            # responses contain project/approval data: private chats with the authorized user only (audit C5)
            self.ctx.db.audit(
                f"telegram:{user}", "telegram.non_private_chat_refused", None, chat_type=chat_obj.get("type")
            )
            return None
        if not text.startswith("/"):
            reply = "Send /help for commands."
        else:
            parts = text.split()
            cmd = parts[0][1:].split("@")[0].lower()
            handler = self.commands.get(cmd)
            try:
                reply = handler(parts[1:], int(user)) if handler else f"Unknown command /{cmd}. /help"
            except (ApprovalError, QueueError, ValueError) as e:
                reply = f"Error: {e}"
            self.ctx.db.audit(
                f"telegram:{user}",
                "telegram.command",
                cmd if handler else "unknown",
                approval_id=parts[1].lstrip("#")
                if cmd in ("approve", "reject") and len(parts) > 1 and parts[1].lstrip("#").isdigit()
                else None,
            )
        self.transport.send_message(chat, reply[:MAX_MSG])
        return reply

    def poll_once(self, timeout: int = 30) -> int:
        offset = self.ctx.db.get_state("telegram_offset")
        updates = self.transport.get_updates(int(offset) if offset else None, timeout)
        for u in updates:
            uid = int(u["update_id"])
            # Atomically claim the update: skip anything at/below the stored offset (duplicates within a batch,
            # redeliveries) and persist the offset BEFORE handling so a crash never replays /approve (audit C3).
            with self.ctx.db.tx():
                current = int(self.ctx.db.get_state("telegram_offset") or 0)
                if uid < current:
                    continue
                self.ctx.db.set_state("telegram_offset", str(uid + 1))
            self.handle_update(u)
        return len(updates)

    def run_forever(self, stop: Callable[[], bool] = lambda: False) -> None:
        while not stop():
            try:
                self.poll_once()
                self.flush_notifications()
            except Exception as e:  # network blips: log and back off
                self.ctx.db.record_failure("telegram", type(e).__name__, str(e))
                time.sleep(10)

    def flush_notifications(self) -> int:
        """Deliver queued notifications to every authorized user (private chats: chat id == user id)."""
        rows = self.ctx.db.all("SELECT id, event_type, text FROM notifications WHERE delivered=0 ORDER BY id LIMIT 20")
        for r in rows:
            for uid in self.allowed:
                self.transport.send_message(uid, f"[{r['event_type']}] {r['text']}")
            self.ctx.db.execute("UPDATE notifications SET delivered=1 WHERE id=?", (r["id"],))
        return len(rows)

    # --- commands -----------------------------------------------------------------------------
    def cmd_status(self, a, u) -> str:
        c = self.ctx.queue.counts()
        paused = "PAUSED" if self.ctx.queue.is_paused() else "running"
        return f"System: {paused} ({self.ctx.settings.mode})\nTasks: " + ", ".join(
            f"{k}={v}" for k, v in sorted(c.items())
        )

    def cmd_projects(self, a, u) -> str:
        r = rank_portfolio(self.ctx.db)
        return (
            "\n".join(
                f"{p['rank']}. {p['title']} - {p['score'] if p['score'] is not None else 'unscored'}" for p in r[:10]
            )
            or "No projects yet."
        )

    def cmd_tasks(self, a, u) -> str:
        rows = self.ctx.db.all(
            "SELECT id, status, title FROM tasks WHERE status IN ('running','pending','awaiting_approval',"
            "'paused','blocked') ORDER BY priority DESC LIMIT 15"
        )
        return "\n".join(f"{r['id']} [{r['status']}] {r['title']}" for r in rows) or "No active tasks."

    def cmd_progress(self, a, u) -> str:
        rows = self.ctx.db.all(
            "SELECT title, finished_at FROM tasks WHERE status='succeeded' ORDER BY finished_at DESC LIMIT 10"
        )
        return "\n".join(f"- {r['title']}" for r in rows) or "Nothing completed yet."

    def cmd_report(self, a, u) -> str:
        return build_daily(self.ctx.db, now() - 86400)

    def cmd_approvals(self, a, u) -> str:
        rows = self.ctx.approvals.pending()
        return "\n".join(f"#{x.id} [{x.action_type}] {x.summary}" for x in rows) or "No pending approvals."

    def _id(self, a) -> int:
        if not a or not a[0].lstrip("#").isdigit():
            raise ValueError("usage: /approve <id> [note]")
        return int(a[0].lstrip("#"))

    def cmd_approve(self, a, u) -> str:
        ap = self.ctx.approvals.approve(self._id(a), f"telegram:{u}", " ".join(a[1:]) or None)
        return f"Approved #{ap.id}: {ap.summary}"

    def cmd_reject(self, a, u) -> str:
        ap = self.ctx.approvals.reject(self._id(a), f"telegram:{u}", " ".join(a[1:]) or None)
        return f"Rejected #{ap.id}: {ap.summary}"

    def cmd_pause(self, a, u) -> str:
        self.ctx.queue.pause_all(f"telegram:{u}")
        return "Scheduler paused. In-flight tasks will finish; no new tasks start."

    def cmd_resume(self, a, u) -> str:
        self.ctx.queue.resume_all(f"telegram:{u}")
        return "Scheduler resumed."

    def cmd_errors(self, a, u) -> str:
        rows = self.ctx.db.all("SELECT component, error_type, message FROM failures ORDER BY id DESC LIMIT 8")
        return "\n".join(f"- {r['component']}/{r['error_type']}: {r['message'][:150]}" for r in rows) or "No failures."

    def cmd_providers(self, a, u) -> str:
        out = []
        for name in ("claude", "codex"):
            state, until, reason = self.ctx.router.status(name)
            out.append(
                f"{name}: {state}"
                + (f" until {time.strftime('%H:%M', time.localtime(until))}" if until else "")
                + (f" ({reason[:80]})" if reason and state != "available" else "")
            )
        return "\n".join(out)

    def cmd_metrics(self, a, u) -> str:
        from ..gateway import efficiency_metrics

        m = efficiency_metrics(self.ctx.db, now() - 86400)
        meas, est = m["measured"], m["estimated"]
        return (
            "24h MEASURED: invocations {model_invocations} (failed {failed_invocations}); avoided: cache "
            "{invocations_avoided_cache}, dedup {invocations_avoided_dedup}, deterministic "
            "{invocations_avoided_deterministic}; hit rate {cache_hit_rate}; reviews {cross_model_reviews}; "
            "retries {task_retries}; deliverables {completed_deliverables}\n"
        ).format(
            **meas
        ) + f"ESTIMATED input context: ~{est['input_context_tokens_est']} tokens (excludes provider-side context)"

    def cmd_budget(self, a, u) -> str:
        since = now() - 86400
        s = self.ctx.settings
        return (
            f"24h provider invocations: {self.ctx.db.usage_since('invocation', since):.0f}/"
            f"{s.get('budgets.max_provider_invocations_per_day')}\n24h model seconds: "
            f"{self.ctx.db.usage_since('seconds', since):.0f}/{s.get('budgets.max_provider_seconds_per_day')}\n"
            "Spending: $0 (no paid APIs; any expenditure requires approval)"
        )
