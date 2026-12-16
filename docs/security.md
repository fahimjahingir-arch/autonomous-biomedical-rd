# Security model

## Assets and threats

The system reads untrusted text (papers, regulatory records, web pages, email replies), runs code written
by models, holds credentials for Telegram and optionally Gmail, and can be asked to take external actions.
The design assumes that any model output may be wrong or adversarially influenced, and that retrieved
content may contain instructions.

| Threat | Control | Where |
|---|---|---|
| A workflow calls a model outside policy | capability token held by the router; adapters refuse calls without it; a static test forbids references outside the gateway | `providers/router.py`, `providers/base.py`, `tests/test_enforcement.py` |
| Runaway cost or quota exhaustion | atomic rolling-24 h budgets, per-task caps, concurrency limits, usage lanes; usage limits put a provider in cooldown instead of retrying in a loop | `gateway.py`, `providers/router.py` |
| Accidental paid-API billing | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and similar are stripped from provider subprocesses | `providers/runner.py` |
| Prompt injection via retrieved content | content wrapped in `<untrusted_source>` delimiters it cannot close; evidence accepted only by deterministic quote and citation checks; models get no tools by default and Codex runs read-only | `workflows/roles.py`, `workflows/research.py` |
| Fabricated evidence | quote must occur verbatim in the cited source the model was given; independent review by the other provider | `workflows/common.py`, `workflows/review.py` |
| Model-written code escaping | AST gate, then an OS jail (namespaces, no network, no capabilities, rlimits; fails closed) | `sandbox.py`, `_jail.py` |
| Unauthorized external action | human approval bound to a payload hash, with expiry, executed at most once; dry-run transport by default | `approvals.py`, `integrations/gmail.py` |
| Remote control abuse | Telegram bot answers only allowlisted numeric user ids; an empty allowlist refuses everyone; update offsets are persisted before handling, so a crash cannot replay `/approve` | `integrations/telegram.py` |
| Secret leakage in logs | redaction of known secret names and token patterns in logs and stored provider output | `logging_setup.py`, `providers/router.py` |
| Path traversal in review requests | review paths must resolve inside the working root | `workflows/review.py` |
| Non-HTTP(S) fetches | source clients require https; the fetcher refuses other schemes | `workflows/sources.py` |
| SQL injection | parameterized queries; the only interpolations are `?` placeholder lists and constant clauses (audited) | all modules |

## Human approvals

Action types in `APPROVAL_REQUIRED` always need a human decision: financial expenditure, external
communication, public disclosure, sharing sensitive information, external commitments, competition
submissions, human or animal research, clinical testing, destructive operations and permission expansion.
Unknown action types are treated as requiring approval. Research decisions that end or advance a project
(`terminate`, `advance`, `reopen`) also wait for an approval.

## Sandbox

See [architecture](architecture.md#sandbox) for the mechanism and [evaluation](evaluation.md) for the
attack cases. Requirements: Linux with unprivileged user namespaces, `unshare` and `setpriv` (util-linux),
and `/usr/bin/python3`. If any of these is missing, the isolation probe fails and no model-written script runs.

## Secrets

Secrets are read from the environment or `<root>/.env` only, never from configuration files. `.env`,
`credentials/`, OAuth tokens, databases, logs, workspaces and generated research output are gitignored.
CI runs gitleaks on every push.

## Reporting a vulnerability

See [SECURITY.md](../SECURITY.md).
