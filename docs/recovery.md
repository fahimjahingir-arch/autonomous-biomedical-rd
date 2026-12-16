# Recovery

All state is in `state/cbid.sqlite3` (WAL mode). Tasks are leased; nothing is lost if a process dies.

| Situation | What happens automatically | What to run |
|---|---|---|
| Terminal closed / process killed / reboot | Running tasks keep an expiring lease; next `cbid run` returns them to the queue (interruption counted, max 3). Model results already obtained are in checkpoints and are **not** re-requested. | `cbid recover` (optional) then `cbid run --max-tasks N` |
| Provider usage limit | Provider marked `rate_limited` for `usage_limit_cooldown_s`; eligible tasks fall back to the other provider; if both are limited tasks are deferred (no attempt consumed). | wait, or `cbid providers` to inspect |
| Authentication expired | Provider marked `auth_failed` + notification. | re-login (`claude` → `/login`, or `codex login`), then `cbid providers --reset claude` |
| Budget exhausted | Gateway blocks further invocations; tasks deferred; run stops. | wait for the 24h window or adjust `config/context_policy.local.toml` |
| Task failed permanently | Recorded in `failures` and audit log. | inspect `cbid task show <id>`; `cbid task retry <id>` |
| Two schedulers started | Second refuses (file lock `state/scheduler.lock`). | — |
| Pause everything | `cbid pause` (in-flight tasks finish; nothing new starts); `cbid resume`. | |

## Backups and integrity
```bash
.venv/bin/cbid backup      # online, consistent copy → backups/cbid-YYYYmmdd-HHMMSS-mmm.sqlite3
.venv/bin/cbid integrity   # SQLite integrity + foreign keys + application invariants; exit 1 on problems
```
Restore: stop the scheduler, `cp backups/<file> state/cbid.sqlite3`, delete `state/cbid.sqlite3-wal`
and `-shm` if present, run `cbid integrity`.

## Duplicate-action safety
Idempotency keys on tasks, approvals and communications; approvals execute at most once and are
bound to a hash of the exact payload; a failed external action is **not** re-armed automatically.
Telegram's update offset is stored before a command is handled, so a crash never replays `/approve`.
