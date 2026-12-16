"""Provider selection, availability tracking, fallback, budgets and execution records."""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings
from ..db import Database, dumps, now
from ..logging_setup import get_logger, log_event, redact
from .base import Outcome, Provider, ProviderRequest, ProviderResult
from .claude import ClaudeProvider
from .codex import CodexProvider

log = get_logger("router")


# Capability token: only cbid_rnd.gateway.ModelGateway holds it. Calling execute() without it raises,
# so no workflow can reach a provider except through the gateway's policy enforcement.
_GATEWAY_TOKEN = object()


class GatewayBypassError(RuntimeError):
    pass


class AllProvidersUnavailable(RuntimeError):
    def __init__(self, retry_at: float, reasons: dict[str, str]):
        super().__init__(f"no provider available; retry at {retry_at:.0f}: {reasons}")
        self.retry_at = retry_at
        self.reasons = reasons


class BudgetExceeded(RuntimeError):
    pass


def backoff_delay(
    attempt: int, base_s: float, max_s: float, jitter: float = 0.1, rng: random.Random | None = None
) -> float:
    """Exponential backoff: base * 2^(attempt-1), capped, with +/-jitter fraction."""
    delay = min(max_s, base_s * (2 ** max(0, attempt - 1)))
    r = (rng or random).uniform(-jitter, jitter)
    return max(0.0, delay * (1 + r))


@dataclass
class ExecutionOutcome:
    result: ProviderResult
    provider: str
    attempts_by_provider: list[tuple[str, str]]  # [(provider, outcome)]


def build_providers(settings: Settings) -> dict[str, Provider]:
    strip = bool(settings.get("providers.strip_api_keys", True))
    out: dict[str, Provider] = {}
    c = settings.get("providers.claude", {})
    if c.get("enabled", True):
        out["claude"] = ClaudeProvider(
            c.get("binary", "claude"),
            model=c.get("model", ""),
            strip_api_keys=strip,
            default_timeout_s=c.get("default_timeout_s", 600),
        )
    x = settings.get("providers.codex", {})
    if x.get("enabled", True):
        out["codex"] = CodexProvider(
            x.get("binary", "codex"),
            model=x.get("model", ""),
            strip_api_keys=strip,
            default_timeout_s=x.get("default_timeout_s", 900),
            sandbox=x.get("sandbox", "read-only"),
        )
    return out


class ProviderRouter:
    def __init__(self, settings: Settings, db: Database, providers: dict[str, Provider] | None = None):
        self.settings = settings
        self.db = db
        self.providers = providers if providers is not None else build_providers(settings)

    # --- availability state ----------------------------------------------------
    def status(self, name: str) -> tuple[str, float, str | None]:
        row = self.db.one("SELECT state, until, reason FROM provider_status WHERE provider=?", (name,))
        if name not in self.providers:
            return ("disabled", 0.0, "not configured/enabled")
        if row is None:
            return ("available", 0.0, None)
        if row["state"] != "available" and row["until"] and row["until"] <= now():
            return ("available", 0.0, f"cooldown over (was {row['state']})")
        return (row["state"], row["until"], row["reason"])

    def is_available(self, name: str) -> bool:
        return self.status(name)[0] == "available"

    def mark(self, name: str, state: str, cooldown_s: float = 0, reason: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO provider_status(provider,state,until,reason,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(provider) DO UPDATE SET state=excluded.state, until=excluded.until, "
            "reason=excluded.reason, updated_at=excluded.updated_at",
            (name, state, now() + cooldown_s if cooldown_s else 0, redact((reason or "")[:500]), now()),
        )
        if state != "available":
            log_event(log, "provider marked unavailable", logging.WARNING, provider=name, state=state, reason=reason)
            self._notify(
                f"provider_{state}",
                f"Provider {name} is {state}: {reason}",
                dedupe=f"{name}:{state}:{int(now() // 3600)}",
            )

    def _notify(self, event_type: str, text: str, dedupe: str) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
            (event_type, text, dedupe, now()),
        )

    # --- orphan cleanup -----------------------------------------------------------------
    def kill_orphaned_executions(self) -> list[int]:
        """Call ONLY while holding the exclusive scheduler lock: any unfinished execution belongs to a dead
        scheduler. Its provider process group (verified by cmdline) is terminated and the row closed."""
        import os
        import signal

        killed = []
        for r in self.db.all("SELECT id, pgid FROM provider_executions WHERE finished_at IS NULL"):
            pg = r["pgid"]
            if pg:
                try:
                    cmd = Path(f"/proc/{pg}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                except OSError:
                    cmd = ""
                binaries = [p.binary for p in self.providers.values()]
                if cmd and any(os.path.basename(b) in cmd for b in binaries):
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(pg, sig)
                        except ProcessLookupError:
                            break
                    killed.append(pg)
            self.db.execute(
                "UPDATE provider_executions SET finished_at=?, outcome='interrupted' WHERE id=?", (now(), r["id"])
            )
        return killed

    # --- selection -----------------------------------------------------------------
    def candidates(
        self,
        role: str | None = None,
        preferred: str | None = None,
        allow_fallback: bool = True,
        exclude: str | None = None,
    ) -> list[str]:
        order: list[str] = list(self.settings.get("providers.default_order", ["claude", "codex"]))
        first = preferred or (self.settings.get(f"roles.{role}") if role else None)
        if first in order:
            order.remove(first)
            order.insert(0, first)
        order = [p for p in order if p in self.providers and p != exclude]
        if not allow_fallback:
            order = order[:1]
        return order

    # --- budgets -------------------------------------------------------------------
    def check_time_budget(self) -> None:
        secs = self.db.usage_since("seconds", now() - 86400)
        if secs >= self.settings.get("budgets.max_provider_seconds_per_day", 14400):
            raise BudgetExceeded(f"daily provider time budget reached ({secs:.0f}s)")

    # --- execution -----------------------------------------------------------------
    def execute(
        self,
        req: ProviderRequest,
        *,
        role: str | None = None,
        preferred: str | None = None,
        allow_fallback: bool = True,
        exclude: str | None = None,
        task_id: str | None = None,
        budget_check=None,
        _gateway_token: object = None,
    ) -> ExecutionOutcome:
        """Run on the best available provider. Falls back on usage-limit/auth/unavailable.

        Timeouts / errors / malformed output are returned (not retried here); the queue applies
        backoff-based retries so that a single task cannot monopolise a provider.
        """
        if _gateway_token is not _GATEWAY_TOKEN:
            raise GatewayBypassError("model invocations must go through cbid_rnd.gateway.ModelGateway")
        names = self.candidates(role, preferred, allow_fallback, exclude)
        if not names:
            raise AllProvidersUnavailable(now() + 300, {"*": "no eligible provider configured"})
        tried: list[tuple[str, str]] = []
        reasons: dict[str, str] = {}
        for name in names:
            state, until, reason = self.status(name)
            if state != "available":
                reasons[name] = f"{state} until {until:.0f}: {reason}"
                continue
            self.check_time_budget()
            if budget_check is not None:
                budget_check()  # gateway policy budgets, re-checked before every (fallback) invocation
            started = now()
            result = self._run_one(name, req, task_id, budget_check is None)
            tried.append((name, result.outcome.value))
            if result.outcome == Outcome.USAGE_LIMIT:
                self.mark(
                    name, "rate_limited", self.settings.get("providers.usage_limit_cooldown_s", 1800), result.detail
                )
                reasons[name] = "usage limit"
                continue
            if result.outcome == Outcome.AUTH:
                self.mark(
                    name, "auth_failed", self.settings.get("providers.auth_failure_cooldown_s", 21600), result.detail
                )
                reasons[name] = "auth failure"
                continue
            if result.outcome == Outcome.UNAVAILABLE:
                self.mark(
                    name, "unavailable", self.settings.get("providers.unavailable_cooldown_s", 300), result.detail
                )
                reasons[name] = "unavailable"
                continue
            if result.ok and self.status(name)[0] != "available":
                # Only clear a cooldown that was set BEFORE this execution started; a concurrent
                # usage-limit/auth signal set meanwhile must stand (Phase D audit A7).
                set_at = self.db.scalar("SELECT updated_at FROM provider_status WHERE provider=?", (name,), 0)
                if set_at < started:
                    self.mark(name, "available")
            return ExecutionOutcome(result, name, tried)
        # Nothing usable ran to completion.
        untils = [u for u in (self.status(n)[1] for n in names) if u > 0]
        retry_at = min(untils) if untils else now() + 300
        raise AllProvidersUnavailable(retry_at, reasons)

    def _run_one(
        self, name: str, req: ProviderRequest, task_id: str | None, record_invocation: bool = True
    ) -> ProviderResult:
        provider = self.providers[name]
        started = now()
        exec_id = self.db.insert(
            "INSERT INTO provider_executions(task_id,provider,model,purpose,started_at,prompt_sha256) "
            "VALUES(?,?,?,?,?,?)",
            (task_id, name, req.model or provider.model or "default", req.purpose, started, req.prompt_sha256),
        )
        try:
            result = provider.run(
                req,
                _GATEWAY_TOKEN,
                on_start=lambda pid: self.db.execute(
                    "UPDATE provider_executions SET pgid=? WHERE id=?", (pid, exec_id)
                ),
            )
        except Exception as e:  # adapter bug or OS error: record, do not crash the scheduler
            result = ProviderResult(name, Outcome.ERROR, detail=f"{type(e).__name__}: {e}")
        self.db.execute(
            "UPDATE provider_executions SET finished_at=?, duration_s=?, exit_code=?, outcome=?, "
            "output_excerpt=?, meta=? WHERE id=?",
            (
                now(),
                result.duration_s,
                result.exit_code,
                result.outcome.value,
                redact((result.text or result.detail)[:1500]),
                dumps({**result.meta, "detail": redact(result.detail[:500])}),
                exec_id,
            ),
        )
        result.meta = {**(result.meta or {}), "execution_id": exec_id}
        if record_invocation:  # otherwise the gateway reserved it atomically in budget_check
            self.db.record_usage("invocation", 1, name, task_id)
        self.db.record_usage("seconds", result.duration_s, name, task_id)
        if not result.ok:
            self.db.record_failure(
                f"provider.{name}", result.outcome.value, redact(result.detail or "(no detail)"), task_id
            )
        log_event(
            log,
            "provider execution",
            provider=name,
            outcome=result.outcome.value,
            duration_s=round(result.duration_s, 2),
            purpose=req.purpose,
            task_id=task_id,
        )
        return result
