# Deployment: start, stop, monitor, run unattended

## Supervised mode (current default)
Runs must be bounded; the operator starts each run.
```bash
.venv/bin/cbid plan                     # Research Director enqueues next milestone tasks (bounded, idempotent)
.venv/bin/cbid run --max-tasks 10       # or --duration 3600
.venv/bin/cbid status | metrics | projects | approvals list | report daily
```
Stop: Ctrl-C (SIGINT) or `kill <pid>` (SIGTERM) → in-flight tasks finish, nothing new starts.

## Unattended mode
Set in `config/local.toml`: `[system] mode = "unattended"`, then:
```bash
nohup .venv/bin/cbid run --forever >> logs/scheduler.out 2>&1 &
.venv/bin/cbid telegram >> logs/telegram.out 2>&1 &     # optional remote control
```
Budgets in `config/context_policy.toml` still apply; recurring tasks (daily/weekly report, planning
every 6h) are created automatically.

Unattended operation has not been exercised for long periods; see [limitations](limitations.md).

### WSL limitation and no-cost persistence options
WSL stops when Windows sleeps, shuts down, or the WSL VM idles out. Nothing runs while the host is off;
on restart the scheduler simply recovers leased tasks. Free options:
1. **Keep WSL alive while Windows is on**: in `%UserProfile%\.wslconfig` set
   `[wsl2]` / `vmIdleTimeout=-1`; disable sleep while plugged in (Windows power settings).
2. **Start on Windows logon**: Windows Task Scheduler → "At log on" → action
   `wsl.exe -d Ubuntu -- bash -lc "cd ~/autonomous-biomedical-rd && .venv/bin/cbid run --forever"`.
3. **systemd inside WSL** (`/etc/wsl.conf`: `[boot] systemd=true`) with a user service running
   `cbid run --forever` and `Restart=on-failure`.
4. **Always-on free hardware**: any spare machine/Raspberry Pi with the same setup (both CLIs must be
   logged in there; subscription terms apply to where the CLIs run).
Paid cloud hosting is intentionally not set up (spending requires an explicit approval).

## Monitoring
`logs/system.jsonl` (structured, secrets redacted), `cbid audit`, `cbid notifications`,
`cbid metrics --hours 24`, Telegram `/status /errors /providers /budget /metrics`.
