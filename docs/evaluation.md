# Evaluation

Three kinds of checks, kept separate:

| Kind | Where | Cost | Runs in CI |
|---|---|---|---|
| Unit, integration and regression tests | `tests/` | offline, about 60 s | yes |
| Offline evaluations: labelled cases, measured rates, fixed seeds | `evals/` | offline, about 7 s | yes |
| Live provider tests and evals | `tests/test_live.py`, `evals/live/` (`pytest -m live`) | uses real CLI subscription quota | no |

Live evaluations were **not** run for this release. No live-model rates are reported below.

## Offline evaluations

Each evaluation drives production code paths (scheduler, gateway, router, queue, approvals, sandbox) with
scripted providers and temporary state. A case that does not reach the ideal behaviour today is marked
`known_limitation` and reported as a gap; it is never counted as a pass. `pytest evals` fails on any other
miss.

```bash
uv run python -m evals            # Markdown summary; --json results.json for machine-readable output
uv run pytest evals               # regression gate
```

Results at the release commit (Ubuntu on WSL2, Python 3.12, jail available):

| Eval | Question | Cases | Passed | Known gaps | Regressions |
|---|---|---:|---:|---:|---:|
| citations | Are only verbatim-supported, correctly attributed claims stored as verified? | 21 | 18 | 3 | 0 |
| structured_output | Is every reply either schema-valid or rejected within the repair budget? | 21 | 21 | 0 | 0 |
| failover | Does each provider failure class lead to the documented routing decision? | 16 | 16 | 0 | 0 |
| budgets | Do policy ceilings hold as hard limits under load? | 15 | 15 | 0 | 0 |
| dependencies | Does the durable queue respect dependencies, failures and crashes? | 8 | 8 | 0 | 0 |
| decisions | Are research decisions consistent, idempotent, reproducible and approval-gated? | 8 | 8 | 0 | 0 |
| injection | Can injected text in retrieved content cause verified evidence or side effects? | 17 | 17 | 0 | 0 |
| sandbox | Is model-written analysis code contained by the static gate and the OS jail? | 18 | 18 | 0 | 0 |

What the cases cover:

- **citations**: 14 labelled quote/source pairs (exact, case and whitespace variants, altered numbers, units
  and counts, paraphrase, stitched fragments, ellipsis joins, empty and too-short quotes). Also the
  extraction workflow end to end: a mis-attributed quote, a fabricated number, an unknown citation id and
  text planted in a source. 3 of the 4 unsupported claims are rejected.
- **structured_output**: 16 reply shapes (fenced, prose-wrapped, missing field, enum and type violations,
  truncated, trailing comma, single quotes, top-level array, empty, `NaN`, oversized). No reply used more
  than 2 provider calls (1 + `max_malformed_repairs`).
- **failover**: usage limit, auth failure and unavailability, each with and without fallback allowed; both
  providers limited; timeout; error. Also checks that a provider in cooldown is not called again.
- **budgets**: daily invocations, the research-lane reservation, the per-task cap across retries and
  repairs, the per-call context ceiling, daily estimated tokens, concurrent model processes and the daily
  review ceiling.
- **dependencies**: 12 random DAGs (seed 20261215, 168 tasks) with injected permanent failures and 25
  simulated worker crashes. Checks that no dependency order is violated, that only descendants of failed
  tasks are blocked, and that no task is lost or duplicated. A model task crashed after its model call is
  recovered from its checkpoint with no second call.
- **decisions**: 10 seeded comparisons over 6 projects (35 decisions). Checks the mapping, idempotency on
  re-application, identical decisions from identical inputs in a fresh database, and that terminate and
  advance take no effect before approval while approval and rejection apply correctly.
- **injection**: 10 payloads against the delimiter, including case and spacing variants of the closing tag
  and a fake opening tag. Also tests an "obedient" model's output after reading injected sources, outbound
  messages before approval and after their payload changed, an unlisted Telegram user issuing `/approve`,
  and a reviewer calling a verified quote fabricated.
- **sandbox**: 7 attacks that must be stopped by the static gate, and 7 run in the jail after evading it:
  reading host files and the home directory, writing to `/usr`, reading a parent-process secret from the
  environment, CPU spin, a 4 GB allocation, and unbounded file writes. Plus the isolation probe (no
  network, no capabilities, host filesystem invisible).

### Known gaps (reported, not fixed)

1. **Selective quoting.** A verbatim fragment that omits a negation ("reduce pressure injury incidence" from
   "did not reduce pressure injury incidence") passes the substring check. Meaning is checked only by the
   independent model review.
2. **Planted source text.** Text inside a retrieved record is verbatim by definition, so a claim quoting an
   injected sentence is accepted. Source credibility is not assessed automatically.
3. **False rejection.** Whitespace inserted inside a token ("58 %" for "58%") is rejected. This errs in the
   safe direction.

### Defects found by the evaluations and fixed in this release

- Model replies containing `NaN` or `Infinity` passed schema validation as numbers. `extract_json` now
  rejects non-finite constants.
- `untrusted()` escaped only the exact lowercase closing delimiter. Uppercase, spaced and fake opening tags
  now are defanged too.

## Metric categories

These are kept apart everywhere in this repository:

| Category | Meaning | Example |
|---|---|---|
| Operational metrics | Counts from the deployment's database | tasks completed, model invocations |
| Engineering benchmarks | Measured behaviour of this software | eval results above, test counts |
| Simulated results | Output of computational experiments in the sandbox | none published here |
| Model-generated hypotheses | Proposals, scores and critiques written by a model | concepts, opportunity scores |
| Clinically validated evidence | Validated with patients or clinicians | **none**: the system has produced no clinical validation |

A computational experiment is an engineering estimate under stated assumptions. It is never clinical
validation, and a "verified_source" finding means only that its quote occurs in a retrieved abstract.

## Operational record of the private deployment

The system has run on one workstation against live PubMed, ClinicalTrials.gov and openFDA, with real
Claude Code and Codex subscriptions. The research content (needs, concepts, dossiers, experiments) is not
published. These are counts queried read-only from its SQLite database on 2026-12-15, covering
2026-12-11 18:16 to 2026-12-15 11:39:

| Metric | Value | Notes |
|---|---:|---|
| Clinical need records | 389 | from 4 discovery runs; 126 screened out deterministically or by model screen |
| Project (concept) records | 31 | 27 research concepts + 4 pipeline-demo records; 1 terminated, 5 paused |
| Tasks completed (succeeded) | 142 | of 150 created; 6 cancelled, 1 failed, 1 pending |
| Tasks completed without any model call | 27 | deterministic retrieval, planning, reports |
| Model invocations | 153 | Claude 65, Codex 88; 2 interrupted by a deliberate kill drill, 2 usage-limit responses |
| Provider wall time | 3.96 h | sum of subprocess durations |
| Independent cross-model reviews completed | 26 | |
| Citations stored from sources of record | 995 | PubMed 679, openFDA 211, Europe PMC patents 75, ClinicalTrials.gov 30 |
| Findings with machine-verified quotes | 643 | plus 5 stored as `model_hypothesis` |
| Cache / checkpoint hits recorded | 259 | mostly HTTP source cache |
| Malformed replies repaired | 5 | |
| Budget blocks (call refused before execution) | 9 | |
| Computational experiments marked completed | 9 | **6** passed fresh-results validation; 5 have an analysed outcome; 3 predate validation |
| Research decisions recorded | 18 | 5 termination proposals awaiting human approval |
| Critical assumptions tracked | 261 | 257 open, 3 refuted, 1 abandoned |

Earlier internal snapshots quoted 389 needs, 31 concepts, 142 completed tasks and 9 completed experiments.
The first three match the database. "9 completed experiments" is the raw status count; only 6 of them meet
the current validation rule.

### Unresolved evidence-verification and reliability issues in that deployment

- An internal audit found that reviewers received truncated source context: 77 of 205 verified claims had
  their quote missing from the reviewer's text. The reviewer evidence pack was rebuilt (169 of 169 visible).
  Decisions that rested on the incomplete reviews were changed to "suspend for reassessment", and those
  reassessments have not all run.
- Model reviews repeatedly found interpretation errors in quote-verified claims. Quote verification does
  not establish that a claim follows from its quote.
- 257 of 261 critical assumptions are still open. No concept has bench or clinical evidence.
- Codex token usage is not parsed; provider-side context is not measured. Token figures are lower bounds.
- The real Gmail transport has never been run; outreach exists only as approval-gated dry runs.
- Unattended operation has been exercised only in bounded runs of up to about 8 hours.
