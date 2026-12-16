# Changelog

## 0.1.0 (2026-12-15): first public edition

Published from a private research repository, with fresh history. Research outputs, runtime state and the
private planning documents are not included.

### Added
- `cbid demo`: offline demonstration with mock providers and synthetic data, exercising the scheduler,
  gateway, router, quote verification, review routing, crash recovery and approvals.
- `evals/`: eight reproducible offline evaluations (citations, structured output, failover, budgets,
  dependencies and recovery, decision consistency, prompt injection, sandbox) and an opt-in live eval.
- `--root` option; packaged default configuration and policy, so a built wheel works without a checkout.
- `Database.insert()` (typed row ids), `Provider.verify_gateway_token()`.
- uv project and lockfile, ruff, mypy, GitHub Actions (lint, types, tests on 3.12/3.13, evals, demo, package
  install, gitleaks, CodeQL), Dependabot.

### Fixed
- Model JSON containing `NaN`/`Infinity` passed schema validation.
- Case and spacing variants of the untrusted-content delimiter were not escaped.
- HTTP fetcher accepted non-HTTP(S) URL schemes.
- `outreach.auto_send_policy` values other than `none` were silently accepted; they now fail at startup.
- MAUDE root-cause summary could raise `TypeError` on records without a root cause.
- The sandbox jail failed closed on hosts whose `/dev` mount carries locked flags (some CI runners).
- HTTP cache TTL was chosen by substring match on the URL instead of the parsed host name.
- SQLite connections and a `/proc` file handle were left open (ResourceWarnings on Python 3.13).
- Jail tests skipped silently when the jail was broken; `CBID_REQUIRE_SANDBOX=1` makes them fail (set in CI).

### Removed
- A hard-coded, concept-specific pilot campaign; `prepare_bounded_campaign()` takes its parameters as
  arguments.
