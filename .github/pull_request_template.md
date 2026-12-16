## What and why

## How it was verified
- [ ] `uv run ruff check . && uv run ruff format --check . && uv run mypy`
- [ ] `uv run pytest` (state whether the jail tests ran or were skipped)
- [ ] Docs updated if behaviour, limits or metrics changed

## Safety
- [ ] No new path from workflows to providers outside `ModelGateway`
- [ ] No weakened budget, approval, sandbox or evidence check (or it is called out above)
- [ ] No secrets, research data, databases or logs added
