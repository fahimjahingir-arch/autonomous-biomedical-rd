# Architecture

The system is a single Python process plus a SQLite database. It runs research work as durable tasks,
and every model call goes through one policy-enforcing gateway. The model providers are the `claude` and
`codex` command-line tools, invoked as subprocesses with their own subscription logins; no API keys are used.
The runtime uses only the standard library.

```
            cbid CLI · Telegram bot (allowlisted)             human control surface
                         │
   ┌──────────── Scheduler (scheduler.py) ───────────────┐   worker pool, leases, heartbeats,
   │ claims runnable tasks from TaskQueue, runs handlers, │   single-instance lock, graceful stop,
   │ maps errors to retry/defer/fail, routes reviews       │   bounded runs (supervised mode)
   └───────────────┬──────────────────────────────────────┘
                   │ handler(ctx, task)
   workflows/  research · evaluation · funnel · review · strategy · research_loop · campaign · reporting
        │ deterministic work                         │ model work: common.call_model()
        ▼                                            ▼
   sources.py: PubMed, Europe PMC,          ModelGateway (gateway.py) ◄── context policy (policy.py)
   Crossref, ClinicalTrials.gov, openFDA    ContextCompiler · checkpoints · dedup · cache · budgets
   (rate-limited, size-capped, cached)      · schema validation · bounded repair · manifests
                                                     │ capability token
                                            ProviderRouter (providers/router.py)
                                            role → provider, cooldowns, fallback, exclusion
                                              │                          │
                                      ClaudeProvider              CodexProvider
                                      `claude -p` (JSON)          `codex exec -s read-only`
                                              └── runner.py: argv only, prompt on stdin, process-group
                                                  kill on timeout, API keys and secrets stripped
   SQLite (db.py, migrations/) ── tasks, deps, checkpoints, approvals, audit log, citations, findings,
                                   projects, assessments, decisions, assumptions, experiments, cache,
                                   context manifests, provider executions, gateway events, usage
   ApprovalManager (approvals.py) ── expiry, payload-hash binding, execute-at-most-once, audit
   sandbox.py + _jail.py ── OS jail for model-written analysis code (namespaces, no network, rlimits)
```

## Module map

| Module | Responsibility |
|---|---|
| `config.py` | Settings: packaged `defaults/default.toml`, then `<root>/config/{default,local}.toml`, then `$CBID_CONFIG`. Secrets come only from the environment or `<root>/.env`. |
| `policy.py` | Strict loader for the context and execution policy (`defaults/context_policy.toml`). Unknown keys, wrong types or out-of-range values abort startup. |
| `db.py` | Thread-local SQLite connections (WAL), ordered migrations, integrity check, online backup, typed `insert()` |
| `models.py` | `TaskSpec` validation, a JSON-schema subset validator, JSON extraction from model replies |
| `task_queue.py` | Idempotent enqueue, priority/FIFO claim with leases, dependencies, retries with backoff, deferral, stale-lease recovery, recurring tasks, checkpoints, delegation limits |
| `scheduler.py` | Worker pool, error-to-outcome mapping, automatic review routing by impact tier, run bounds |
| `gateway.py` | `ModelGateway`, `ContextCompiler`, `Cache`, usage lanes and efficiency metrics |
| `providers/` | CLI adapters, failure classification, router with cooldowns and fallback, subprocess runner |
| `approvals.py` | Human approvals for consequential actions |
| `workflows/` | Task handlers ("roles as workflows, not processes"). `roles.py` holds role instructions and the evidence standard. |
| `sandbox.py`, `_jail.py` | Static gate and OS-enforced jail for model-written analysis scripts |
| `integrations/` | Gmail outreach (dry-run by default, approval-gated) and the Telegram bot |
| `demo.py` | Offline demonstration with mock providers and synthetic data |
| `cli.py` | Management CLI (`cbid --help`) |

## Model gateway

`workflows/common.call_model()` is the only model entry point available to workflows. It builds an
`InvokeSpec` and calls `ModelGateway.invoke()`, which runs these steps in order:

1. **Deterministic eligibility.** Task kinds listed as deterministic (retrieval, reports, planning, harvest) may
   not call a model at all.
2. **Permissions.** Requested tools must be in the policy allow-list, which is empty by default.
3. **Context compilation.** `ContextCompiler` deduplicates instructions, orders items by priority and drops
   non-essential items when the estimated size exceeds `context.max_input_tokens_est`, or rejects the task in
   `reject` mode. Every invocation records a **context manifest**: items, estimated tokens and what was dropped.
4. **Checkpoint lookup.** If a crashed earlier attempt already obtained this result, it is reused.
5. **In-flight deduplication** of identical concurrent requests.
6. **Cache lookup**, keyed by the compiled context, with a TTL per namespace.
7. **Budgets.** Rolling 24-hour invocation and estimated-token ceilings, per-task invocation caps and usage
   lanes (part of the daily ceiling is reserved for research work), all reserved atomically before the call.
8. **Timeout clamping** to `duration.max_task_seconds`.
9. **Provider selection and execution** through the router, under a concurrency semaphore. The router holds
   a capability token. Provider adapters refuse to run without it, and a static test asserts that no
   workflow, integration or CLI module references it.
10. **Output validation**: size ceiling and JSON-schema validation. One bounded repair is allowed for
    malformed output (`retries.max_malformed_repairs`), counted against the per-task cap.
11. **Usage recording** (`provider_executions`, `resource_usage`, `gateway_events`).
12. **Checkpoint and cache write.**

Provider-side context (the CLI's own system prompt and auto-loaded instruction files) cannot be measured
from outside, so token figures are estimates and lower bounds. The reports say so.

## Policy

`defaults/context_policy.toml` is the single source of truth for runtime limits: invocations per day and per
task, concurrency, context size per call and per day, output size, retries, delegation depth, task duration,
reviews per day and review tiers, cache TTLs, repeated-query limits, deterministic kinds, tool permissions and
usage lanes. Override it per deployment in `<root>/config/context_policy.local.toml`. An invalid policy stops
startup rather than being ignored.

## Providers and routing

`ProviderRouter.candidates()` orders providers by the task's preference, then the role's configured
provider, then the default order. Excluding a provider is how independence is enforced: a scorer or
reviewer is never the provider that produced the work. Failure handling:

| Outcome | Action |
|---|---|
| usage limit, auth failure, unavailable | provider enters a cooldown (`rate_limited`, `auth_failed`, `unavailable`); the next eligible provider runs |
| no eligible provider left | task is deferred to the earliest cooldown end; no attempt is consumed |
| timeout, error | returned to the queue: retry with exponential backoff, up to the attempt limit |
| malformed output | bounded repair, then retry via the queue |

`runner.py` passes argv lists (never a shell) and sends the prompt on stdin. It strips API-key and
secret-like environment variables, so a stray key cannot switch billing to a paid API. It runs each CLI in
its own process group, which is killed on timeout. Claude runs with no tools by default; Codex runs with
`-s read-only`.

## Durable execution

Tasks live in SQLite. A worker claims a task with a lease and renews it while working; if the process dies,
`recover_stale()` returns the task to `pending` and counts an interruption (capped). Model results are
checkpointed before the task completes, so a crash after an expensive call does not repeat it. Dependencies
are explicit (`task_deps`): a task runs only after all dependencies succeed, and the descendants of a failed
or cancelled task become `blocked`. Idempotency keys make enqueueing safe to repeat. Recurring tasks use
slot-based keys.

Lifecycle: `pending → running → succeeded | failed | pending (retry with backoff, or deferral)`;
`awaiting_approval → pending | cancelled`; `paused`; `blocked`.

## Evidence model

`findings.evidence_level` is one of `verified_source`, `clinician_feedback`, `computational_result`,
`reported_unverified` or `model_hypothesis`. A model-extracted finding is stored as `verified_source` only
when its quote occurs verbatim (case- and whitespace-insensitive, at least 12 characters) in the abstract or
record of the citation it names, and that citation was among the sources supplied in the prompt. Citations
are stored only from sources of record (PubMed, Europe PMC, ClinicalTrials.gov, openFDA). DOIs can be
cross-checked against Crossref. Retrieved text reaches models wrapped in `<untrusted_source>` delimiters
that the content cannot close. See [limitations](limitations.md) for what quote verification does not prove.

## Independent review

Task kinds are assigned to impact tiers in the policy. After a high-impact task succeeds, the scheduler
enqueues a `cross_review` whose reviewer must be the other provider, subject to a daily review budget. When
the budget is exhausted, the gap is reported as a notification rather than silently skipped. Reviewers see
the reviewed output plus a reviewer evidence pack containing the machine-verified quotes. A deterministic
post-check stops a reviewer from labelling a machine-verified quote as fabricated.

## Research loop and decisions

`workflows/research_loop.py` runs, per project: ranked critical assumptions → value-of-information choice of
the next action → a **preregistered** experiment (hypothesis, comparator, parameter sources, success and
failure criteria, decision implications) → execution in the sandbox → a deterministic criteria check plus an
independent model analysis → an outcome of supported, contradicted or inconclusive → a decision (follow-up,
redesign, termination proposal or escalation) → persistent updates.

`workflows/strategy.py` deterministically converts comparative evaluations into recorded decisions.
`advance`, `terminate` and `reopen` are consequential: they are stored as proposals, request a human
approval, and take effect only after approval.

## Human approvals

`approvals.py` defines action types that always require a human decision: spending, external communication,
public disclosure, sharing sensitive information, external commitments, competition submissions,
human/animal research, clinical testing, destructive operations and permission expansion. An approval is
bound to a SHA-256 hash of the exact payload, expires, and executes at most once. If execution fails, the
approval is never re-armed automatically. Approvals are made with `cbid approvals` or the allowlisted
Telegram bot.

## Sandbox

Model-written analysis scripts pass a static AST gate (allow-listed imports; no dynamic code, dunder access or
path literals) and then run in an OS jail. `_jail.py` uses fresh user, mount, network, PID, IPC and UTS
namespaces, a tmpfs root reached with `pivot_root`, read-only `/usr` and interpreter, one fresh writable run
directory, no network interfaces, no capabilities, `no_new_privs`, and rlimits on CPU, memory, file size,
processes and open files. If the isolation probe fails, the script does not run (fail closed). A result
counts only if a fresh, strict-JSON `results.json` was produced inside the run directory by that run.

## Observability

Structured JSON logs with secret redaction (`logs/system.jsonl`), an append-only audit log, context manifests,
provider executions with outcome and duration, and gateway events (cache hits, budget blocks, repairs, review
routing). `cbid metrics`, `cbid status`, `cbid audit` and `cbid report daily` read from these tables.
