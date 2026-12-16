"""ModelGateway: the ONLY path from workflows to Claude/Codex (docs/architecture.md#model-gateway).

Per invocation, in order:
 1 deterministic-eligibility check  2 permission validation  3 context compilation (+manifest)
 4 checkpoint lookup  5 in-flight deduplication  6 cache lookup  7 budget checks
 8 timeout clamping  9 provider selection & execution (router, concurrency-limited)
 10 output validation (+bounded malformed repair)  11 usage recording  12 checkpoint + cache write
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any

from .db import Database, dumps, loads, now
from .policy import ContextPolicy
from .providers import BudgetExceeded, Outcome, ProviderRequest, ProviderResult, ProviderRouter
from .providers.router import _GATEWAY_TOKEN, ExecutionOutcome


class GatewayError(Exception):
    pass


class DeterministicViolation(GatewayError):
    """A deterministic task kind attempted a model call."""


class PermissionDenied(GatewayError):
    pass


class ContextTooLarge(GatewayError):
    pass


class RetryCapReached(GatewayError):
    pass


class InvocationFailed(GatewayError):
    """Provider ran but did not produce valid output; retryable at the queue level."""


# --------------------------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------------------------
def cache_key(namespace: str, **params: Any) -> str:
    return hashlib.sha256(f"{namespace}|{dumps(params)}".encode()).hexdigest()


class Cache:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _k(namespace: str, key: str) -> str:
        return f"{namespace}:{key}"  # namespace-scoped so namespaces can never overwrite each other (audit A13)

    def get(self, namespace: str, key: str, input_version: str | None = None) -> Any:
        key = self._k(namespace, key)
        row = self.db.one(
            "SELECT value, expires_at, input_version FROM cache_entries WHERE key=? AND namespace=?", (key, namespace)
        )
        if row is None:
            return None
        if row["expires_at"] <= now() or (input_version is not None and row["input_version"] != input_version):
            self.db.execute("DELETE FROM cache_entries WHERE key=?", (key,))  # stale or inputs changed
            return None
        self.db.execute("UPDATE cache_entries SET hits=hits+1 WHERE key=?", (key,))
        return loads(row["value"])

    def put(self, namespace: str, key: str, value: Any, ttl_s: float, input_version: str | None = None) -> None:
        if ttl_s <= 0:
            return
        key = self._k(namespace, key)
        self.db.execute(
            "INSERT INTO cache_entries(key,namespace,value,input_version,created_at,expires_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "input_version=excluded.input_version, created_at=excluded.created_at, "
            "expires_at=excluded.expires_at",
            (key, namespace, dumps(value), input_version, now(), now() + ttl_s),
        )

    def invalidate(self, namespace: str | None = None, key: str | None = None) -> int:
        if key and namespace:
            return self.db.execute("DELETE FROM cache_entries WHERE key=?", (self._k(namespace, key),)).rowcount
        if namespace:
            return self.db.execute("DELETE FROM cache_entries WHERE namespace=?", (namespace,)).rowcount
        return 0

    def purge_expired(self) -> int:
        return self.db.execute("DELETE FROM cache_entries WHERE expires_at<=?", (now(),)).rowcount


# --------------------------------------------------------------------------------------------
# Context compiler
# --------------------------------------------------------------------------------------------
@dataclass
class ContextItem:
    id: str
    text: str
    source: str = "memory"  # policy | task | evidence | memory | file | summary
    essential: bool = False  # essential items (policy, task, safety, core evidence) are never dropped
    priority: int = 50  # higher = kept longer when restructuring


@dataclass
class CompiledContext:
    system: str
    prompt: str
    est_tokens: int
    manifest: list[dict]
    dropped: int
    key: str
    restructured: bool = False


class ContextCompiler:
    def __init__(self, policy: ContextPolicy):
        self.policy = policy
        self.cpt = float(policy.get("context.chars_per_token"))
        self.limit = int(policy.get("context.max_input_tokens_est"))

    def estimate(self, text: str) -> int:
        return int(len(text) / self.cpt) + 1

    DEDUPABLE = ("policy", "task", "memory")

    @staticmethod
    def _dedupe(texts: list[str], dedupable: list[bool]) -> list[str]:
        """Remove repeated instruction lines (>= 25 chars) from instruction-type texts only. Files, evidence
        and summaries are passed through verbatim: deduping them corrupted code under review (Phase D)."""
        seen: set[str] = set()
        out = []
        for t, can in zip(texts, dedupable, strict=True):
            if not can:
                out.append(t)
                continue
            lines = []
            for line in t.splitlines():
                norm = re.sub(r"\s+", " ", line.strip().lower())
                if len(norm) >= 25 and norm in seen:
                    continue
                seen.add(norm)
                lines.append(line)
            out.append("\n".join(lines))
        return out

    def compile(
        self,
        *,
        system: str,
        instructions: str,
        items: list[ContextItem],
        schema: dict | None,
        purpose: str,
        role: str | None,
        tools: list[str],
        writable: bool,
        routing: dict | None = None,
    ) -> CompiledContext:
        ordered = sorted(items, key=lambda i: (not i.essential, -i.priority))
        texts = self._dedupe(
            [system, instructions] + [i.text for i in ordered],
            [True, True] + [i.source in self.DEDUPABLE for i in ordered],
        )
        system_d, instr_d, item_texts = texts[0], texts[1], texts[2:]
        schema_text = json.dumps(schema) if schema else ""
        fixed = self.estimate(system_d + instr_d + schema_text)
        included = [True] * len(ordered)
        sizes = [self.estimate(t) for t in item_texts]
        total = fixed + sum(sizes)
        restructured = False
        if total > self.limit:
            if self.policy.get("context.on_excess") == "reject":
                raise ContextTooLarge(f"estimated {total} tokens > limit {self.limit} (policy: reject)")
            # restructure: drop non-essential items, lowest priority first
            for idx in sorted(range(len(ordered)), key=lambda i: ordered[i].priority):
                if total <= self.limit:
                    break
                if not ordered[idx].essential:
                    included[idx] = False
                    total -= sizes[idx]
                    restructured = True
            if total > self.limit:
                raise ContextTooLarge(
                    f"estimated {total} tokens > limit {self.limit} even after dropping "
                    "non-essential items; task must be split or summarized"
                )
        body = [instr_d] + [t for t, inc in zip(item_texts, included, strict=True) if inc and t.strip()]
        prompt = "\n\n".join(body)
        manifest = [
            {
                "id": "system",
                "source": "policy",
                "chars": len(system_d),
                "est_tokens": self.estimate(system_d),
                "essential": True,
                "included": True,
            },
            {
                "id": "instructions",
                "source": "task",
                "chars": len(instr_d),
                "est_tokens": self.estimate(instr_d),
                "essential": True,
                "included": True,
            },
        ]
        manifest += [
            {
                "id": it.id,
                "source": it.source,
                "chars": len(t),
                "est_tokens": s,
                "essential": it.essential,
                "included": inc,
                **({} if inc else {"reason": "dropped: context limit"}),
            }
            for it, t, s, inc in zip(ordered, item_texts, sizes, included, strict=True)
        ]
        key = hashlib.sha256(
            dumps(
                {
                    "purpose": purpose,
                    "role": role,
                    "system": system_d,
                    "prompt": prompt,
                    "schema": schema,
                    "tools": sorted(tools),
                    "writable": writable,
                    # provider identity/constraints change who may answer (audit A11)
                    "routing": routing or {},
                }
            ).encode()
        ).hexdigest()
        return CompiledContext(system_d, prompt, total, manifest, included.count(False), key, restructured)


# --------------------------------------------------------------------------------------------
# Gateway
# --------------------------------------------------------------------------------------------
@dataclass
class InvokeSpec:
    purpose: str
    instructions: str
    system: str
    items: list[ContextItem] = field(default_factory=list)
    schema: dict | None = None
    role: str | None = None
    preferred: str | None = None
    exclude: str | None = None
    allow_fallback: bool = True
    tools: list[str] = field(default_factory=list)
    writable: bool = False
    checkpoint: str | None = None
    cache_namespace: str = "model_result"  # model_result | code_analysis | none
    timeout_s: float | None = None


class ModelGateway:
    def __init__(
        self,
        db: Database,
        policy: ContextPolicy,
        router: ProviderRouter,
        cache: Cache | None = None,
        checkpoint_store: Any = None,
    ):
        self.db = db
        self.policy = policy
        self.router = router
        self.cache = cache or Cache(db)
        self.compiler = ContextCompiler(policy)
        self.checkpoints = checkpoint_store  # TaskQueue (save_checkpoint / checkpoint)
        self._sem = threading.BoundedSemaphore(int(policy.get("invocations.max_concurrent")))
        self._inflight: dict[str, threading.Event] = {}
        self._inflight_lock = threading.Lock()
        self._budget_lock = threading.Lock()

    def _reserve(self, task_id: str | None, est_tokens: int, provider_hint: str | None = None) -> None:
        """Atomic check-and-reserve of invocation count AND estimated tokens, called by the router immediately
        before each provider run (including fallbacks and repairs). Phase D audit A2/A3/A5."""
        with self._budget_lock:
            self._check_budget(task_id, est_tokens)
            lane = self.lane_for(task_id)
            self._check_lane(lane)
            with self.db.tx():
                self.db.record_usage("invocation", 1, provider_hint, task_id)
                self.db.record_usage(f"lane:{lane}", 1, provider_hint, task_id)
                self.db.record_usage("est_input_tokens", est_tokens, provider_hint, task_id)

    # --- events / metrics --------------------------------------------------------------------
    def event(self, event: str, task_id: str | None = None, **detail: Any) -> None:
        self.db.execute(
            "INSERT INTO gateway_events(ts,task_id,event,detail) VALUES(?,?,?,?)",
            (now(), task_id, event, dumps(detail) if detail else None),
        )

    def _manifest(
        self,
        task_id,
        purpose,
        cc: CompiledContext | None,
        outcome: str,
        exec_id: int | None = None,
        key: str = "",
        items: list | None = None,
        est: int = 0,
    ) -> None:
        self.db.execute(
            "INSERT INTO context_manifests(task_id,purpose,request_key,items,est_input_tokens,dropped_items,"
            "outcome,provider_execution_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                purpose,
                cc.key if cc else key,
                dumps(cc.manifest if cc else items or []),
                cc.est_tokens if cc else est,
                cc.dropped if cc else 0,
                outcome,
                exec_id,
                now(),
            ),
        )

    # --- budget --------------------------------------------------------------------------------
    def lane_for(self, task_id: str | None) -> str:
        """Attribute an invocation to a usage lane (see [lanes] in context_policy.toml)."""
        kind = self.db.scalar("SELECT kind FROM tasks WHERE id=?", (task_id,)) if task_id else None
        if kind == "cross_review":
            return "review"
        env = os.environ.get("CBID_LANE", "").strip().lower()
        if kind in set(self.policy.get("lanes.audit_kinds")) or env == "audit":
            return "audit"
        return "research" if env == "research" else "interactive"

    def _check_lane(self, lane: str) -> None:
        if lane in ("research", "review"):
            return
        since = now() - 86400
        # never zero: a reserve larger than the ceiling still leaves interactive work one call
        cap = max(
            1, int(self.policy.get("invocations.max_per_day")) - int(self.policy.get("lanes.reserve_for_research"))
        )
        used = self.db.usage_since("lane:interactive", since) + self.db.usage_since("lane:audit", since)
        if used >= cap:
            self.event("lane_blocked", None, lane=lane, used=used, cap=cap)
            raise BudgetExceeded(
                f"{lane} lane cap reached ({used:.0f}/{cap}); the rest is reserved for autonomous "
                "research (lanes.reserve_for_research)"
            )

    def _check_budget(self, task_id: str | None, est_tokens: int) -> None:
        since = now() - 86400
        used = self.db.usage_since("invocation", since)
        if used >= int(self.policy.get("invocations.max_per_day")):
            raise BudgetExceeded(f"policy invocations.max_per_day reached ({used:.0f})")
        tok = self.db.usage_since("est_input_tokens", since)
        if tok + est_tokens > int(self.policy.get("context.max_input_tokens_est_per_day")):
            raise BudgetExceeded(
                f"policy context.max_input_tokens_est_per_day would be exceeded ({tok:.0f}+{est_tokens})"
            )
        if task_id is not None:
            n = self.db.scalar(
                "SELECT count(*) FROM resource_usage WHERE kind='invocation' AND task_id=?", (task_id,), 0
            )
            if n >= int(self.policy.get("invocations.max_per_task")):
                self.event("retry_cap_reached", task_id, invocations=n)
                raise RetryCapReached(f"task already used {n} invocations (policy invocations.max_per_task)")

    # --- main entry point ------------------------------------------------------------------------
    def invoke(
        self, spec: InvokeSpec, *, task_id: str | None = None, task_kind: str | None = None, workdir=None
    ) -> ExecutionOutcome:
        # 1. deterministic eligibility
        if task_kind and self.policy.is_deterministic(task_kind):
            self.event("deterministic_violation", task_id, kind=task_kind)
            raise DeterministicViolation(f"task kind {task_kind!r} is deterministic; model calls are not permitted")
        # 2. permissions
        allowed = set(self.policy.get("permissions.allowed_tools"))
        if not set(spec.tools) <= allowed:
            self.event("permission_denied", task_id, tools=spec.tools)
            self._manifest(task_id, spec.purpose, None, "permission_denied", key="-")
            raise PermissionDenied(f"tools {sorted(set(spec.tools) - allowed)} not permitted by policy")
        if spec.writable and not self.policy.get("permissions.allow_writable_workspace"):
            self.event("permission_denied", task_id, writable=True)
            self._manifest(task_id, spec.purpose, None, "permission_denied", key="-")
            raise PermissionDenied("writable workspace not permitted by policy")
        # 3. context compilation
        try:
            cc = self.compiler.compile(
                system=spec.system,
                instructions=spec.instructions,
                items=spec.items,
                schema=spec.schema,
                purpose=spec.purpose,
                role=spec.role,
                tools=spec.tools,
                writable=spec.writable,
                routing=self._routing(spec),
            )
        except ContextTooLarge as e:
            self.event("context_rejected", task_id, error=str(e))
            self._manifest(
                task_id,
                spec.purpose,
                None,
                "rejected_context",
                key="-",
                items=[{"id": i.id, "chars": len(i.text)} for i in spec.items],
            )
            raise
        if cc.restructured:
            self.event("context_restructured", task_id, dropped=cc.dropped, est_tokens=cc.est_tokens)
        # 4. checkpoint (resume after interruption without repeating paid work)
        if task_id and spec.checkpoint and self.checkpoints is not None:
            saved = self.checkpoints.checkpoint(task_id, spec.checkpoint)
            if saved is not None and saved.get("request_key") not in (None, cc.key):
                self.event("checkpoint_stale", task_id, step=spec.checkpoint)  # inputs changed (audit A12)
                saved = None
            if saved is not None:
                self.event("checkpoint_hit", task_id, step=spec.checkpoint)
                return self._from_saved(saved, "checkpoint")
        # 5. dedupe identical concurrent requests
        with self._inflight_lock:
            waiter = self._inflight.get(cc.key)
            if waiter is None:
                self._inflight[cc.key] = threading.Event()
        if waiter is not None:
            waiter.wait(timeout=float(self.policy.get("duration.max_task_seconds")) + 60)
            hit = self._cache_lookup(spec, cc)
            if hit is not None:
                self.event("dedup_hit", task_id, purpose=spec.purpose)
                self._manifest(task_id, spec.purpose, cc, "dedup_hit")
                return self._finish_hit(hit, spec, task_id, "dedup", cc.key)
            return self.invoke(
                spec, task_id=task_id, task_kind=task_kind, workdir=workdir
            )  # original failed: try ourselves
        try:
            # 6. cache
            hit = self._cache_lookup(spec, cc)
            if hit is not None:
                self.event("cache_hit", task_id, purpose=spec.purpose, namespace=spec.cache_namespace)
                self._manifest(task_id, spec.purpose, cc, "cache_hit")
                return self._finish_hit(hit, spec, task_id, "cache", cc.key)
            return self._execute(spec, cc, task_id, workdir)
        finally:
            with self._inflight_lock:
                ev = self._inflight.pop(cc.key, None)
            if ev:
                ev.set()

    @staticmethod
    def _routing(spec: InvokeSpec) -> dict:
        return {"preferred": spec.preferred, "exclude": spec.exclude, "fallback": spec.allow_fallback}

    def _clamp_to_time_budget(self, timeout: float) -> float:
        """Never start a call whose timeout exceeds the remaining daily provider-seconds budget (audit A4)."""
        limit = float(self.router.settings.get("budgets.max_provider_seconds_per_day", 14400))
        remaining = limit - self.db.usage_since("seconds", now() - 86400)
        if remaining < 30:
            raise BudgetExceeded(f"daily provider time budget nearly exhausted ({remaining:.0f}s left)")
        return min(timeout, remaining)

    def _cache_ttl(self, ns: str) -> int:
        return {
            "model_result": int(self.policy.get("cache.model_result_ttl_s")),
            "code_analysis": int(self.policy.get("cache.code_analysis_ttl_s")),
        }.get(ns, 0)

    def _cache_lookup(self, spec: InvokeSpec, cc: CompiledContext) -> dict | None:
        if spec.cache_namespace == "none" or self._cache_ttl(spec.cache_namespace) <= 0:
            return None
        return self.cache.get(spec.cache_namespace, cc.key)

    def _from_saved(self, saved: dict, source: str) -> ExecutionOutcome:
        return ExecutionOutcome(
            ProviderResult(
                saved["provider"],
                Outcome.OK,
                text=saved.get("text", ""),
                data=saved.get("data"),
                meta={"served_from": source},
            ),
            saved["provider"],
            [(source, "ok")],
        )

    def _finish_hit(
        self, hit: dict, spec: InvokeSpec, task_id: str | None, source: str, request_key: str | None = None
    ) -> ExecutionOutcome:
        if task_id and spec.checkpoint and self.checkpoints is not None:
            self.checkpoints.save_checkpoint(task_id, spec.checkpoint, {**hit, "request_key": request_key})
        return self._from_saved(hit, source)

    def _execute(self, spec: InvokeSpec, cc: CompiledContext, task_id: str | None, workdir) -> ExecutionOutcome:
        max_t = float(self.policy.get("duration.max_task_seconds"))
        timeout = min(float(spec.timeout_s or self.policy.get("duration.default_task_seconds")), max_t)  # 8
        repairs_left = int(self.policy.get("retries.max_malformed_repairs"))
        prompt = cc.prompt
        while True:
            est = self.compiler.estimate(cc.system + prompt + (json.dumps(spec.schema) if spec.schema else ""))
            timeout = self._clamp_to_time_budget(timeout)
            try:
                self._check_budget(task_id, est)  # 7
            except BudgetExceeded as e:
                self.event("budget_blocked", task_id, error=str(e))
                self._manifest(task_id, spec.purpose, cc, "budget_blocked")
                raise
            req = ProviderRequest(
                prompt=prompt,
                purpose=spec.purpose,
                system=cc.system,
                output_schema=spec.schema,
                timeout_s=timeout,
                cwd=workdir,
                tools=list(spec.tools),
                writable=spec.writable,
            )
            try:
                with self._sem:  # concurrency
                    out = self.router.execute(
                        req,
                        role=spec.role,
                        preferred=spec.preferred,  # 9
                        allow_fallback=spec.allow_fallback,
                        exclude=spec.exclude,
                        task_id=task_id,
                        budget_check=lambda est=est: self._reserve(task_id, est),
                        _gateway_token=_GATEWAY_TOKEN,
                    )
            except BudgetExceeded as e:
                self.event("budget_blocked", task_id, error=str(e))
                self._manifest(task_id, spec.purpose, cc, "budget_blocked")
                raise
            res = out.result
            # 10. output validation beyond schema
            if res.ok and len(res.text or "") > int(self.policy.get("output.max_output_chars")):
                res.outcome, res.detail = Outcome.MALFORMED, "output exceeds policy output.max_output_chars"
            # 11. usage
            toks = (res.meta or {}).get("tokens") or {}
            for k in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens"):
                if isinstance(toks.get(k), (int, float)):
                    self.db.record_usage(f"reported_{k}", toks[k], out.provider, task_id)
            self.event("invoked", task_id, provider=out.provider, outcome=res.outcome.value, purpose=spec.purpose)
            self._manifest(task_id, spec.purpose, cc, "invoked", (res.meta or {}).get("execution_id"))
            if res.ok:
                payload = {"provider": out.provider, "text": res.text, "data": res.data}
                if task_id and spec.checkpoint and self.checkpoints is not None:  # 12
                    self.checkpoints.save_checkpoint(task_id, spec.checkpoint, {**payload, "request_key": cc.key})
                if spec.cache_namespace != "none":
                    self.cache.put(spec.cache_namespace, cc.key, payload, self._cache_ttl(spec.cache_namespace))
                return out
            if res.outcome == Outcome.MALFORMED and repairs_left > 0:
                repairs_left -= 1
                self.event("malformed_repair", task_id, detail=res.detail[:200])
                prompt = (
                    cc.prompt
                    + "\n\nYour previous reply was invalid: "
                    + res.detail[:300]
                    + "\nReply again with ONLY valid JSON matching the schema."
                )
                continue
            raise InvocationFailed(f"{out.provider} {res.outcome.value}: {res.detail[:300]}")

    # --- health check (CLI doctor) through the gateway --------------------------------------------
    def probe(self, provider: str, timeout_s: float = 120) -> ProviderResult:
        spec = InvokeSpec(
            purpose="health_check",
            instructions='Reply with exactly {"ok": true}',
            system="",
            schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
            preferred=provider,
            allow_fallback=False,
            cache_namespace="none",
            timeout_s=timeout_s,
        )
        try:
            return self.invoke(spec).result
        except InvocationFailed as e:
            return ProviderResult(provider, Outcome.ERROR, detail=str(e))


# --------------------------------------------------------------------------------------------
# Efficiency metrics (measured vs estimated clearly separated)
# --------------------------------------------------------------------------------------------
def efficiency_metrics(db: Database, since: float | None = None) -> dict[str, Any]:
    since = since or 0.0
    ev = {
        r["event"]: r["n"]
        for r in db.all("SELECT event, count(*) n FROM gateway_events WHERE ts>=? GROUP BY event", (since,))
    }
    execs = db.all(
        "SELECT outcome, count(*) n, sum(duration_s) s FROM provider_executions WHERE started_at>=? GROUP BY outcome",
        (since,),
    )
    total = sum(r["n"] for r in execs)
    failed = sum(r["n"] for r in execs if r["outcome"] != "ok")
    hits = ev.get("cache_hit", 0) + ev.get("dedup_hit", 0) + ev.get("checkpoint_hit", 0)
    lookups = hits + ev.get("invoked", 0)
    retried = db.scalar("SELECT count(*) FROM failures WHERE error_type='retry' AND created_at>=?", (since,), 0)
    reviews = db.scalar("SELECT count(*) FROM tasks WHERE kind='cross_review' AND created_at>=?", (since,), 0)
    return {
        "measured": {
            "model_invocations": total,
            "failed_invocations": failed,
            "provider_execution_seconds": round(sum((r["s"] or 0) for r in execs), 1),
            "invocations_avoided_cache": ev.get("cache_hit", 0),
            "invocations_avoided_dedup": ev.get("dedup_hit", 0),
            "invocations_avoided_checkpoint": ev.get("checkpoint_hit", 0),
            "invocations_avoided_deterministic": ev.get("deterministic_bypass", 0),
            "http_cache_hits": ev.get("http_cache_hit", 0),
            "cache_hit_rate": round(hits / lookups, 3) if lookups else None,
            "task_retries": retried,
            "cross_model_reviews": reviews,
            "reviews_skipped_budget": ev.get("review_skipped_budget", 0),
            "budget_blocks": ev.get("budget_blocked", 0),
            "context_restructured": ev.get("context_restructured", 0),
            "context_rejected": ev.get("context_rejected", 0),
            "permission_denied": ev.get("permission_denied", 0),
            "completed_deliverables": db.scalar(
                "SELECT count(*) FROM tasks WHERE status='succeeded' AND finished_at>=?", (since,), 0
            ),
            "reported_input_tokens": db.usage_since("reported_input_tokens", since) or None,
            "reported_output_tokens": db.usage_since("reported_output_tokens", since) or None,
        },
        "estimated": {
            "input_context_tokens_est": int(db.usage_since("est_input_tokens", since)),
            "note": "chars/token estimate of context WE supply; excludes unmeasured provider-side context "
            "(CLI system prompt, auto-loaded instruction files, tool definitions).",
        },
    }


def budget_utilization(db: Database, policy: ContextPolicy) -> dict[str, Any]:
    since = now() - 86400
    inv = db.usage_since("invocation", since)
    tok = db.usage_since("est_input_tokens", since)
    lanes = {ln: int(db.usage_since(f"lane:{ln}", since)) for ln in ("research", "review", "interactive", "audit")}
    return {
        "invocations_24h": f"{inv:.0f}/{policy.get('invocations.max_per_day')}",
        "by_lane_24h": lanes,
        "reserve_for_research": policy.get("lanes.reserve_for_research"),
        "est_input_tokens_24h": f"{tok:.0f}/{policy.get('context.max_input_tokens_est_per_day')} (estimate)",
    }
