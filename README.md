# autonomous-biomedical-rd

[![ci](https://github.com/fahimjahingir-arch/autonomous-biomedical-rd/actions/workflows/ci.yml/badge.svg)](https://github.com/fahimjahingir-arch/autonomous-biomedical-rd/actions/workflows/ci.yml)

A durable, policy-enforced orchestrator that runs Claude Code and OpenAI Codex as a research team for early-stage
medical-device R&D. Every model call passes one gateway that enforces budgets, schema validation and independent
cross-model review. Claims are kept only when backed by retrieved sources, and consequential actions wait for a human.

## The problem it addresses

Turning LLMs loose on open-ended research produces confident text, fabricated citations, runaway cost and
unreviewed decisions. This project treats models as fallible, rate-limited workers inside a conventional system:

- a persistent task queue that survives crashes;
- a single gateway that compiles context, enforces budgets and validates output;
- deterministic evidence checks against sources of record (PubMed, ClinicalTrials.gov, openFDA);
- review by a different model than the author;
- human approval for anything with external or irreversible effect.

It was built to support a student team's work toward the JHU CBID Healthcare Design Competition; the
research it produced there is not part of this repository.

## Architecture

```
 cbid CLI / Telegram (allowlisted)
              │
   Scheduler ─┴─ TaskQueue (SQLite: leases, deps, retries, checkpoints, approvals, audit)
      │
   workflows ── deterministic: literature retrieval, citation checks, screening, reports, decisions
      │
      └─ call_model() ─► ModelGateway ─► ProviderRouter ─► claude -p | codex exec -s read-only
                         context compiler    cooldowns,       (subprocess, prompt on stdin,
                         budgets · cache     fallback,         API keys stripped,
                         schema + repair     independence      process-group timeout)
                         manifests · checkpoints
   sandbox: model-written analysis code → AST gate → OS jail (namespaces, no network, rlimits)
```

Details: [docs/architecture.md](docs/architecture.md).

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). The runtime has no third-party dependencies.

```bash
git clone https://github.com/fahimjahingir-arch/autonomous-biomedical-rd
cd autonomous-biomedical-rd
uv sync
uv run cbid demo          # offline: mock providers, synthetic data, about 2 seconds
uv run pytest             # 240 tests + 8 evaluations, offline (5 live tests excluded)
uv run python -m evals    # evaluation summary table
```

Real runs need the `claude` and `codex` CLIs logged in with their subscriptions; see
[docs/getting-started.md](docs/getting-started.md).

## Offline demonstration

`cbid demo` runs the production scheduler, gateway, router, queue, quote verification, review routing, crash
recovery and approval system. The two model providers are in-process **mocks**, and the PubMed corpus is
**synthetic** (including one abstract that carries a prompt injection). Failures are injected deliberately.
Output from a real run:

```
[scheduler] 4 task runs (incl. an auto-enqueued review that was deferred); stop: queue idle
  literature_search      succeeded  no model (deterministic)
  extract_evidence       succeeded  codex
  opportunity_discovery  succeeded  codex

[retrieval] 3 synthetic citations stored; HTTP calls: 3
[evidence] accepted 3 findings; rejected 1 (quote not found in cited abstract)
[schema] codex returned non-JSON once during extraction; gateway repairs within policy: 1
[fallback] discovery preferred claude; claude returned usage_limit -> executed by codex (claude status: rate_limited)
[review] cross_review auto-enqueued for the high-impact discovery output; status now: pending
         (the only independent reviewer, claude, is cooling down; codex may not review itself)

[scoring] proposed by codex, scored by claude; score 30.0 with penalties {'saturated_competition': 10, 'weak_evidence': 10} (weak_evidence is forced deterministically: <2 verified citations)
[review] after cooldown: succeeded; reviewer=claude verdict=accept_with_changes

[cache] repeat search served_from=cache; new HTTP calls: 0
[recovery] claimed=True recovered=True final=succeeded interruptions=1

[guard] draft refused: message implies unverifiable familiarity/affiliation: [...]
[approval] send before approval refused: communication 1 is not approved (approval #1)
[approval] after approval #1: sent via dry-run transport (nothing left the machine)
[approval] second send: already_sent; transport sends recorded: 1 (execute-once)
```

## Engineering capabilities, and where to read them

| Capability | Implementation |
|---|---|
| Multi-provider orchestration with role routing, cooldowns, fallback and enforced independence (scorer/reviewer ≠ author) | `providers/router.py` |
| Single model gateway: deterministic-task refusal, tool permissions, context compilation with manifests, checkpoints, dedup, cache, atomic budgets, bounded repair of malformed output | `gateway.py` |
| Strictly validated, machine-readable execution policy (startup fails on unknown keys or out-of-range values) | `policy.py`, `defaults/context_policy.toml` |
| Durable execution: leases, heartbeats, dependency DAGs, retries with backoff, deferral, crash recovery from checkpoints, idempotency keys | `task_queue.py`, `scheduler.py` |
| Structured outputs: JSON-schema validation of every model reply, strict JSON (no NaN) | `models.py` |
| Evidence provenance: citations only from sources of record; findings stored as verified only when the quote occurs in the cited source | `workflows/research.py`, `workflows/sources.py` |
| Independent adversarial review routed by impact tier, with a deterministic check that reviewers cannot call a verified quote fabricated | `scheduler.py`, `workflows/review.py` |
| Preregistered computational experiments run in an OS jail that fails closed | `workflows/research_loop.py`, `sandbox.py`, `_jail.py` |
| Outcome-driven planning: ranked assumptions, value-of-information action choice, approval-gated terminate/advance decisions | `workflows/research_loop.py`, `workflows/strategy.py` |
| Human-in-the-loop approvals bound to payload hashes, expiring, executed at most once | `approvals.py` |
| Observability: structured logs with redaction, audit log, per-invocation context manifests, gateway events | `logging_setup.py`, `cbid metrics` |

## Evaluation results

Offline, deterministic, fixed seeds; each eval drives production code paths. Known gaps are reported, not
counted as passes. Full description: [docs/evaluation.md](docs/evaluation.md).

| Eval | Cases | Passed | Known gaps |
|---|---:|---:|---:|
| Citation accuracy and unsupported claims | 21 | 18 | 3 |
| Malformed model responses | 21 | 21 | 0 |
| Provider failure and fallback | 16 | 16 | 0 |
| Budget enforcement | 15 | 15 | 0 |
| Task dependencies and crash recovery (168 tasks, 25 crashes) | 8 | 8 | 0 |
| Research decision consistency | 8 | 8 | 0 |
| Prompt-injection resistance | 17 | 17 | 0 |
| Sandbox enforcement (14 attack scripts) | 18 | 18 | 0 |

The evaluations found two defects that are fixed in this release: `NaN` passed schema validation, and
case variants of the untrusted-content delimiter were not escaped. The three known gaps are all in quote
verification: selective quoting that drops a negation, text planted inside a source, and a false rejection
on inserted whitespace. Live-model evaluations exist (`pytest -m live`) but were not run for this release.

## Operational record

From the private deployment's database, queried read-only on 2026-12-15 for activity between 2026-12-11
and 2026-12-15. These are operational counts, not research results; the research content is not published.

| | |
|---|---:|
| Clinical need records collected | 389 |
| Concept records (27 research concepts + 4 pipeline-demo) | 31 |
| Tasks completed (27 without any model call) | 142 |
| Model invocations (Claude 65, Codex 88), 3.96 h provider time | 153 |
| Independent cross-model reviews | 26 |
| Citations stored from PubMed, openFDA, Europe PMC, ClinicalTrials.gov | 995 |
| Findings with machine-verified quotes | 643 |
| Computational experiments completed / passing result validation | 9 / 6 |
| Clinically validated findings | 0 |

Computational experiments are engineering estimates, not clinical validation. Open reliability issues from
that deployment are listed in [docs/evaluation.md](docs/evaluation.md#unresolved-evidence-verification-and-reliability-issues-in-that-deployment).

## Limitations

- No clinical validation. Quote verification shows that a quote exists in a source, not that the claim follows from it.
- Coupled to the `claude` and `codex` CLIs; token usage is estimated; one scheduler per SQLite database.
- The OS sandbox needs Linux with unprivileged user namespaces; elsewhere, experiments do not run.
- Prompts and scoring are written for one design competition.

More: [docs/limitations.md](docs/limitations.md) · Security model: [docs/security.md](docs/security.md) ·
Operations: [docs/deployment.md](docs/deployment.md), [docs/recovery.md](docs/recovery.md)

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest --cov
CBID_REQUIRE_SANDBOX=1 uv run pytest   # fail, rather than skip, if the OS jail is unavailable
```

See [CONTRIBUTING.md](CONTRIBUTING.md). CI runs lint, type checks, tests with coverage on Python 3.12 and
3.13, the evaluations, the demo, a wheel build with a clean-environment install, and a secret scan.

## License

No license has been granted yet. The code is publicly visible, but all rights are reserved until a license
is added.
