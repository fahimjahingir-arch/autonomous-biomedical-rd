# Contributing

## Setup

```bash
uv sync
scripts/setup-sandbox-env.sh      # optional (Linux): enables the OS-jail tests
```

## Before opening a pull request

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest                       # offline tests + evals; no network, no model calls
```

`pytest -m live` runs tests against the real `claude`/`codex` CLIs and uses subscription quota; it is never
required for a pull request.

## Rules the code relies on

- Workflows reach models only through `workflows/common.call_model()` → `ModelGateway`. A static test fails on
  any other path.
- Limits belong in `defaults/context_policy.toml` and are validated at startup; do not hard-code them.
- Model output is never stored as verified evidence unless a deterministic check passed.
- Anything with an external or irreversible effect goes through `ApprovalManager`.
- Tests and evals use scripted providers and synthetic data only. Do not add real research data, databases,
  logs or credentials to the repository.
- If an evaluation exposes behaviour that is not fixed in the same change, mark the case `known_limitation`
  with a note and document it in `docs/limitations.md`; do not delete the case.

## Commits

Small, focused commits with messages that say what changed and why. Update `CHANGELOG.md` for user-visible
changes.
