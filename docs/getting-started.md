# Getting started

Tested on Ubuntu 24.04 (WSL2 and GitHub-hosted runners) with Python 3.12 and 3.13.

## 1. Install

```bash
git clone https://github.com/fahimjahingir-arch/autonomous-biomedical-rd
cd autonomous-biomedical-rd
uv sync                        # creates .venv from uv.lock; the runtime has no third-party dependencies
uv run pytest                  # offline tests and evaluations (mock providers, fake HTTP)
uv run cbid demo               # offline demonstration -> ./demo-run/
```

Without uv: `python3.12 -m venv .venv && .venv/bin/pip install .` installs the `cbid` command from the
package; add `pytest` to run the tests.

### Sandbox interpreter (optional, Linux only)

Computational experiments run model-written Python inside an OS jail. The jail launches only `.venv-sci`,
a virtual environment built on the host `/usr/bin/python3`:

```bash
scripts/setup-sandbox-env.sh   # numpy, scipy, matplotlib (sandbox-requirements.txt)
uv run cbid sandbox-check      # runs the isolation probe
```

This needs unprivileged user namespaces. On Ubuntu 24.04 they are restricted by AppArmor by default
(`kernel.apparmor_restrict_unprivileged_userns=1`); without them the sandbox refuses to run scripts
(fails closed) and the jail tests are skipped. Set `CBID_REQUIRE_SANDBOX=1` to make them fail instead.

## 2. Working directory

State, logs, reports and model workspaces live under a working root: `--root DIR`, `$CBID_ROOT`, or the
current directory. Configuration overrides go in `<root>/config/local.toml` (settings) and
`<root>/config/context_policy.local.toml` (limits). Secrets go only in the environment or `<root>/.env`
(see `.env.example`).

```bash
uv run cbid --root ~/rnd-state init     # creates the database, applies migrations, installs recurring tasks
uv run cbid --root ~/rnd-state status
```

## 3. Model providers (only for real runs)

Both CLIs must be installed and logged in with their subscriptions: `claude auth status` and
`codex login status`. `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are removed from provider subprocesses
(`providers.strip_api_keys = true`), so a stray key never switches billing to a paid API.

```bash
uv run cbid doctor --live       # one tiny request per provider, through the gateway
uv run pytest -m live           # live provider tests (uses subscription quota)
uv run cbid plan                # the planner enqueues the next tasks
uv run cbid run --max-tasks 5   # supervised, bounded run
uv run cbid metrics --hours 24
```

## Telegram
Needed only for remote monitoring and approvals from a phone.
1. In Telegram, message **@BotFather** → `/newbot` → copy the token.
2. Put `TELEGRAM_BOT_TOKEN=<token>` in `.env`.
3. Message **@userinfobot** to get your numeric user id; create ``<root>/config/local.toml``:
   ```toml
   [telegram]
   allowed_user_ids = [123456789]
   ```
4. Send any message to your bot, then run `uv run cbid telegram --once` (single poll) or
   `uv run cbid telegram` (long-running). Unlisted users are ignored and audited.

## Gmail
Not enabled. Default transport is dry-run (nothing leaves the machine). To enable real drafts/sending,
the operator must explicitly authorize it and:
1. Google Cloud Console → new project → enable **Gmail API** → OAuth consent screen (External,
   Testing; add your own address as a test user) → Credentials → **OAuth client ID → Desktop app** →
   download JSON to `credentials/client_secret.json` (gitignored).
2. `uv sync --extra gmail`
3. One-time consent (opens a browser), scopes `gmail.compose` + `gmail.readonly` (least privilege
   that allows drafting/sending and reading replies; the system reads only threads it created):
   ```bash
   uv run python - <<'EOF'
   from google_auth_oauthlib.flow import InstalledAppFlow
   from cbid_rnd.integrations.gmail import GMAIL_SCOPES
   flow = InstalledAppFlow.from_client_secrets_file("credentials/client_secret.json", GMAIL_SCOPES)
   creds = flow.run_local_server(port=0)
   open("credentials/gmail_token.json", "w").write(creds.to_json())
   EOF
   ```
Every send still requires an approved `external_communication` approval for the exact message.
The real transport (`GoogleGmailTransport`) has **not been tested** against Gmail yet.
