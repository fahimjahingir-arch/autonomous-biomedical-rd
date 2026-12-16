"""Command-line management interface: `cbid <command>` (or `python -m cbid_rnd <command>`)."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .app import build_context, build_scheduler, install_default_recurring
from .db import loads
from .models import TaskSpec


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str) if not isinstance(obj, str) else obj)


def cmd_init(ctx, a):
    install_default_recurring(ctx)
    _print(
        {
            "db": str(ctx.settings.db_path),
            "schema_version": ctx.db.schema_version(),
            "mode": ctx.settings.mode,
            "recurring": [r["name"] for r in ctx.db.all("SELECT name FROM recurring_tasks")],
        }
    )


def cmd_status(ctx, a):
    _print(
        {
            "paused": ctx.queue.is_paused(),
            "mode": ctx.settings.mode,
            "tasks": ctx.queue.counts(),
            "pending_approvals": len(ctx.approvals.pending()),
            "providers": {n: ctx.router.status(n)[0] for n in ("claude", "codex")},
            "projects": ctx.db.scalar("SELECT count(*) FROM projects", (), 0),
            "citations": ctx.db.scalar("SELECT count(*) FROM citations", (), 0),
            "findings": ctx.db.scalar("SELECT count(*) FROM findings", (), 0),
            "undelivered_notifications": ctx.db.scalar("SELECT count(*) FROM notifications WHERE delivered=0", (), 0),
        }
    )


def cmd_doctor(ctx, a):
    report = {
        "python": sys.version.split()[0],
        "db_integrity": ctx.db.integrity_check() or "ok",
        "schema_version": ctx.db.schema_version(),
    }
    for name, p in ctx.router.providers.items():
        entry = {"binary": shutil.which(p.binary) or "MISSING", "state": ctx.router.status(name)[0]}
        if a.live:
            r = ctx.gateway.probe(name)  # health checks are model invocations too: through the gateway
            entry["live_check"] = {
                "outcome": r.outcome.value,
                "seconds": round(r.duration_s, 1),
                "detail": r.detail[:200],
            }
            if r.ok:
                ctx.router.mark(name, "available")
        report[name] = entry
    report["secrets_present"] = {k: bool(ctx.settings.secret(k)) for k in ("TELEGRAM_BOT_TOKEN", "NCBI_API_KEY")}
    report["api_keys_in_env_stripped_for_providers"] = ctx.settings.get("providers.strip_api_keys")
    _print(report)


def cmd_task_add(ctx, a):
    spec = TaskSpec(
        kind=a.kind,
        title=a.title,
        payload=json.loads(a.payload),
        role=a.role,
        priority=a.priority,
        provider_pref=a.provider,
        idempotency_key=a.key,
        depends_on=a.depends_on or [],
        requires_approval=a.requires_approval,
        project_id=a.project,
    )
    _print({"task_id": ctx.queue.enqueue(spec, requested_by="human:cli")})


def cmd_task_list(ctx, a):
    for t in ctx.queue.list(a.status, a.limit):
        print(f"{t.id}  {t.status:<17} p{t.priority:<3} {t.kind:<24} att={t.attempts}/{t.max_attempts}  {t.title}")


def cmd_task_show(ctx, a):
    t = ctx.queue.get(a.task_id)
    _print(
        {
            **t.__dict__,
            "executions": [
                dict(r)
                for r in ctx.db.all(
                    "SELECT provider, outcome, duration_s, started_at FROM provider_executions WHERE task_id=?", (t.id,)
                )
            ],
        }
    )


def cmd_task_set(ctx, a):
    ctx.queue.set_status(
        a.task_id,
        {"pause": "paused", "resume": "pending", "cancel": "cancelled", "retry": "pending"}[a.action],
        actor="human:cli",
    )
    print(f"{a.task_id}: {a.action} ok")


def cmd_run(ctx, a):
    sched = build_scheduler(ctx)
    sched.install_signal_handlers()
    from .scheduler import SchedulerLock

    lock = SchedulerLock(ctx.settings.root / "state" / "scheduler.lock")
    if not lock.acquire():
        print("Another scheduler is already running against this database.", file=sys.stderr)
        return 2
    try:
        summary = sched.run(max_tasks=a.max_tasks, duration_s=a.duration, forever=a.forever, holds_lock=True)
    finally:
        lock.release()
    _print(summary.__dict__)
    return 0


def cmd_plan(ctx, a):
    from .workflows.director import plan_next

    _print({"enqueued": plan_next(ctx, a.max_new)})


def cmd_pause(ctx, a):
    ctx.queue.pause_all("human:cli")
    print("paused")


def cmd_resume(ctx, a):
    ctx.queue.resume_all("human:cli")
    print("resumed")


def cmd_approvals(ctx, a):
    if a.action == "list":
        for x in ctx.approvals.pending():
            print(
                f"#{x.id} [{x.action_type}] {x.summary}  (expires {time.strftime('%Y-%m-%d %H:%M', time.localtime(x.expires_at))})"
            )
            if a.verbose:
                _print(x.payload)
    elif a.action == "approve":
        x = ctx.approvals.approve(a.id, "human:cli", a.note)
        print(f"approved #{x.id}")
    elif a.action == "reject":
        x = ctx.approvals.reject(a.id, "human:cli", a.note)
        print(f"rejected #{x.id}")


def cmd_report(ctx, a):
    from .workflows.reporting import write_report

    r = write_report(ctx, a.kind)
    print((ctx.settings.root / r["path"]).read_text())


def cmd_projects(ctx, a):
    from .workflows.assessment import latest_assessment
    from .workflows.evaluation import rank_portfolio

    print("rank [status] legacy-score | opportunity | readiness  title")
    for p in rank_portfolio(ctx.db):
        o, r = latest_assessment(ctx, p["id"], "opportunity"), latest_assessment(ctx, p["id"], "readiness")
        print(
            f"{p['rank']:>2}. [{p['status']}] {p['score'] if p['score'] is not None else '  -  '} | "
            f"opp {o['score'] if o else '-'} | ready {r['score'] if r else '-'}  {p['title']}  ({p['area']})"
        )


def cmd_decisions(ctx, a):
    """Strategic research decisions. --sync applies director-approved proposals. --from-compare converts the latest
    comparative evaluation into decisions (consequential ones become approval requests)."""
    import json as _json

    from .workflows import strategy as S

    if a.from_compare:
        cmp_ = _json.loads(ctx.db.get_state("campaign:compare") or "null")
        if not cmp_:
            print("no comparative evaluation stored")
            return 1
        ids = S.decisions_from_compare(ctx, cmp_, S.compare_source(ctx, cmp_))
        print(f"recorded {len(ids)} decisions")
    if getattr(a, "recheck_context", False):
        cmp_ = _json.loads(ctx.db.get_state("campaign:compare") or "null")
        print("context corrections:", S.recheck_context(ctx, S.compare_source(ctx, cmp_)))
    if a.sync or a.from_compare:
        print("sync:", S.sync_decisions(ctx))
    print("\n".join(S.decisions_md(ctx)))


def cmd_scores(ctx, a):
    """Versioned assessments. --refresh-readiness recomputes readiness-v1 (deterministic, no model calls)."""
    from .workflows.assessment import score_line, update_readiness

    rows = ctx.db.all(
        "SELECT id, title, score FROM projects WHERE COALESCE(funnel_stage,'')!='pipeline_demo' ORDER BY id"
    )
    for r in rows:
        if a.refresh_readiness:
            update_readiness(ctx, r["id"], a.trigger)
        print(f"P{r['id']} {r['title'][:60]}: {score_line(ctx, r['id'], r['score'])}")


def cmd_loop(ctx, a):
    """Research loop state: ranked critical assumptions, value-of-information choices, experiments, measured allocation."""
    import json as _json

    from .workflows import research_loop as L

    pids = (
        [a.project]
        if a.project
        else [
            r["project_id"]
            for r in ctx.db.all(
                "SELECT DISTINCT project_id FROM assumptions WHERE importance IS NOT NULL ORDER BY project_id"
            )
        ]
    )
    for pid in pids:
        print(f"P{pid} expected research value {L.project_value(ctx, pid)}")
        for x in L.ranked_assumptions(ctx, pid, status=None)[:8]:
            print(
                f"  [{x['status']}] imp {x['importance']} unc {x['uncertainty']} {x['architecture'] or 'need'}: {x['statement'][:90]}"
            )
        for c in L.candidate_actions(ctx, pid)[:3]:
            print(f"  next: {c['action']} {c['target']} at {c['fidelity']} VOI {c['voi']}")
        for e in ctx.db.all(
            "SELECT id, fidelity, status, outcome FROM experiments WHERE project_id=? AND preregistration IS NOT NULL",
            (pid,),
        ):
            print(f"  exp {e['id']} [{e['fidelity']}] {e['status']} -> {e['outcome'] or '-'}")
    print("measured allocation (24h):", _json.dumps(L.measured_allocation(ctx, 24)))
    if not pids:
        print("no loop-capable projects yet (dossiers written before the loop have no ranked critical assumptions)")


def cmd_sandbox(ctx, a):
    import json as _json

    from .sandbox import isolation_check

    res = isolation_check(ctx.settings.root, max_age_s=0)
    print(_json.dumps({k: v for k, v in res.items() if k != "at"}, indent=1))
    return 0 if res["ok"] else 1


def cmd_providers(ctx, a):
    if a.reset:
        ctx.router.mark(a.reset, "available", reason="manual reset")
    for n in ("claude", "codex"):
        state, until, reason = ctx.router.status(n)
        print(f"{n}: {state}" + (f" until {time.ctime(until)}" if until else "") + (f" - {reason}" if reason else ""))


def cmd_backup(ctx, a):
    print(ctx.db.backup(ctx.settings.path("system.backups_dir")))


def cmd_integrity(ctx, a):
    problems = ctx.db.integrity_check()
    _print(problems or "ok")
    return 1 if problems else 0


def cmd_recover(ctx, a):
    _print({"recovered_tasks": ctx.queue.recover_stale(), "expired_approvals": ctx.approvals.expire_old()})


def cmd_review(ctx, a):
    spec = TaskSpec(
        "cross_review",
        f"Cross-review: {a.subject}",
        role="scientific_critic",
        priority=85,
        payload={"implementer": a.implementer, "paths": a.paths, "criteria": a.criteria or [], "subject": a.subject},
        timeout_s=a.timeout,
    )
    _print({"task_id": ctx.queue.enqueue(spec, requested_by="human:cli")})


def cmd_competition(ctx, a):
    import hashlib

    payload = {"source_file": a.source_file} if a.source_file else {}
    key = None
    if a.source_file:
        src = Path(a.source_file)
        src = src if src.is_absolute() else ctx.settings.root / src
        if not src.is_file():
            print(f"source file not found: {src}", file=sys.stderr)
            return 2
        # Same content => same task: re-running the command does not queue duplicate ingestions.
        key = "competition:source:" + hashlib.sha256(src.read_bytes()).hexdigest()[:16]
    spec = TaskSpec(
        "competition_requirements",
        "Retrieve and verify CBID competition requirements",
        role="competition_strategy",
        priority=90,
        payload=payload,
        max_attempts=1,
        idempotency_key=key,
    )
    _print({"task_id": ctx.queue.enqueue(spec, requested_by="human:cli")})


def cmd_telegram(ctx, a):
    from .integrations.telegram import HttpTelegramTransport, TelegramBot

    token = ctx.settings.secret("TELEGRAM_BOT_TOKEN")
    if not token:
        print("TELEGRAM_BOT_TOKEN not set. See docs/getting-started.md#telegram", file=sys.stderr)
        return 2
    if not ctx.settings.get("telegram.allowed_user_ids"):
        print("telegram.allowed_user_ids is empty in config/local.toml; refusing to start.", file=sys.stderr)
        return 2
    bot = TelegramBot(ctx, HttpTelegramTransport(token))
    if a.once:
        _print({"updates": bot.poll_once(timeout=1), "notifications": bot.flush_notifications()})
    else:
        bot.run_forever()
    return 0


def cmd_campaign(ctx, a):
    from .workflows import campaign as cp

    if a.action == "run":
        _print(cp.run_campaign(ctx, a.hours, update_every_h=a.update_hours))
    elif a.action == "pilot":  # bounded production pilot; budgets unchanged
        if not a.id:
            print("campaign pilot needs --id NAME", file=sys.stderr)
            return 2
        cp.prepare_bounded_campaign(ctx, a.id, a.kill_gate or [], a.kill_gate_project)
        _print(cp.run_campaign(ctx, a.hours or 1.0, update_every_h=min(a.update_hours, 0.5)))
    elif a.action == "report":
        print(cp.write_morning_report(ctx))
    elif a.action == "capacity":
        print(cp.capacity_md(cp.capacity_report(ctx, window_h=a.hours or 8)))
    elif a.action == "update":
        ctx.db.execute(
            "INSERT INTO notifications(event_type,text,created_at) VALUES(?,?,?)",
            ("campaign_update", cp.progress_text(ctx), time.time()),
        )
        print(cp.progress_text(ctx))
    else:
        _print(
            {
                "campaign": json.loads(ctx.db.get_state("campaign") or "{}"),
                "metrics": cp.campaign_metrics(ctx),
                "portfolio": cp.portfolio(ctx),
            }
        )
    return 0


def cmd_notifications(ctx, a):
    for r in ctx.db.all(
        "SELECT id, event_type, text, delivered FROM notifications ORDER BY id DESC LIMIT ?", (a.limit,)
    ):
        print(f"#{r['id']} {'✓' if r['delivered'] else '•'} [{r['event_type']}] {r['text']}")


def cmd_audit(ctx, a):
    for r in ctx.db.all(
        "SELECT ts, actor, action, target, details FROM audit_log ORDER BY id DESC LIMIT ?", (a.limit,)
    ):
        print(
            f"{time.strftime('%m-%d %H:%M:%S', time.localtime(r['ts']))} {r['actor']:<22} {r['action']:<26} "
            f"{r['target'] or ''} {r['details'] or ''}"
        )


def cmd_metrics(ctx, a):
    from .gateway import budget_utilization, efficiency_metrics

    since = time.time() - a.hours * 3600 if a.hours else None
    _print(
        {
            "window": f"last {a.hours}h" if a.hours else "all time",
            **efficiency_metrics(ctx.db, since),
            "budget_utilization_24h": budget_utilization(ctx.db, ctx.policy),
        }
    )


def cmd_policy(ctx, a):
    _print(
        {
            "status": "valid (validated at startup)",
            "source": "config/context_policy.toml",
            "invocations": ctx.policy.get("invocations"),
            "context": ctx.policy.get("context"),
            "review": ctx.policy.get("review"),
            "deterministic": ctx.policy.get("deterministic.kinds"),
        }
    )


def cmd_cache(ctx, a):
    if a.action == "purge":
        print(f"purged {ctx.cache.purge_expired()} expired entries")
    elif a.action == "clear":
        print(f"cleared {ctx.cache.invalidate(namespace=a.namespace)} entries in {a.namespace}")
    else:
        for r in ctx.db.all("SELECT namespace, count(*) n, sum(hits) h FROM cache_entries GROUP BY namespace"):
            print(f"{r['namespace']:<16} entries={r['n']:<5} hits={r['h'] or 0}")


def cmd_manifest(ctx, a):
    for r in ctx.db.all(
        "SELECT id, purpose, outcome, est_input_tokens, dropped_items, items FROM context_manifests "
        "WHERE task_id=? ORDER BY id",
        (a.task_id,),
    ):
        print(
            f"#{r['id']} {r['purpose']} -> {r['outcome']}  est_input_tokens={r['est_input_tokens']} (estimate) "
            f"dropped={r['dropped_items']}"
        )
        for it in loads(r["items"], []):
            print(
                f"    {'+' if it.get('included', True) else '-'} {it['id']:<28} {it.get('source', ''):<9} "
                f"chars={it.get('chars')} est_tokens={it.get('est_tokens')}"
            )


RESEARCH_KINDS = {
    "literature_search",
    "verify_citations",
    "extract_evidence",
    "opportunity_discovery",
    "score_projects",
    "competition_requirements",
    "funnel_harvest",
    "funnel_screen",
    "concept_develop",
    "funnel_finalize",
    "feasibility_analysis",
    "funnel_advance",
}
OPERATIONS_KINDS = {"director_plan", "daily_report", "weekly_report"}


def _task_category(kind: str, payload: dict) -> str:
    if kind in RESEARCH_KINDS:
        return "research"
    if kind == "cross_review":  # reviews of research outputs vs audits of code
        return "research" if payload.get("reviewed_task") else "infrastructure"
    if kind in OPERATIONS_KINDS:
        return "operations"
    return "infrastructure"


def effort_summary(ctx, since: float = 0.0) -> dict:
    """Wall-clock, model invocations and deliverables, split research / operations / infrastructure.
    Task rows are measured from the queue; manual work_log rows (e.g. development sessions) are added as logged."""
    from .db import loads

    out = {
        c: {"tasks": 0, "wall_clock_s": 0.0, "model_invocations": 0, "model_seconds": 0.0}
        for c in ("research", "operations", "infrastructure")
    }
    for t in ctx.db.all(
        "SELECT id, kind, payload, started_at, finished_at FROM tasks WHERE status='succeeded' AND finished_at>=?",
        (since,),
    ):
        cat = _task_category(t["kind"], loads(t["payload"], {}) or {})
        e = ctx.db.one(
            "SELECT count(*) n, COALESCE(sum(finished_at-started_at),0) s FROM provider_executions WHERE task_id=?",
            (t["id"],),
        )
        o = out[cat]
        o["tasks"] += 1
        o["wall_clock_s"] += max(0.0, (t["finished_at"] or 0) - (t["started_at"] or t["finished_at"] or 0))
        o["model_invocations"] += e["n"]
        o["model_seconds"] += e["s"] or 0
    manual = ctx.db.all(
        "SELECT category, sum(wall_s) s, sum(model_invocations) m, count(*) n FROM work_log "
        "WHERE note LIKE 'manual:%' AND created_at>=? GROUP BY category",
        (since,),
    )
    for r in manual:
        out[r["category"]]["manual_logged_s"] = r["s"]
        out[r["category"]]["manual_logged_invocations"] = r["m"]
        out[r["category"]]["manual_entries"] = r["n"]
    for o in out.values():
        o["wall_clock_s"], o["model_seconds"] = round(o["wall_clock_s"], 1), round(o["model_seconds"], 1)
    q = ctx.db.scalar
    out["research_deliverables"] = {
        "needs_longlisted": q("SELECT count(*) FROM needs WHERE stage!='pool' AND created_at>=?", (since,), 0),
        "needs_screened": q(
            "SELECT count(*) FROM needs WHERE stage IN ('screened','selected','concept') AND updated_at>=?", (since,), 0
        ),
        "concepts": q(
            "SELECT count(*) FROM projects WHERE funnel_stage IS NOT NULL AND funnel_stage!='pipeline_demo' "
            "AND created_at>=?",
            (since,),
            0,
        ),
        "finalists": q(
            "SELECT count(*) FROM projects WHERE funnel_stage IN ('finalist','advance_recommended') AND updated_at>=?",
            (since,),
            0,
        ),
        "feasibility_analyses": q(
            "SELECT count(*) FROM tasks WHERE kind='feasibility_analysis' AND status='succeeded' AND finished_at>=?",
            (since,),
            0,
        ),
        "independent_research_reviews": q(
            "SELECT count(*) FROM tasks WHERE kind='cross_review' AND status='succeeded' AND "
            "payload LIKE '%reviewed_task%' AND finished_at>=?",
            (since,),
            0,
        ),
        "verified_findings": q(
            "SELECT count(*) FROM findings WHERE evidence_level='verified_source' AND created_at>=?", (since,), 0
        ),
        "pipeline_demo_projects_excluded": q("SELECT count(*) FROM projects WHERE funnel_stage='pipeline_demo'", (), 0),
    }
    return out


def cmd_effort(ctx, a):
    since = time.time() - a.hours * 3600 if a.hours else 0.0
    _print({"window": f"last {a.hours}h" if a.hours else "all time", **effort_summary(ctx, since)})


def cmd_worklog(ctx, a):
    if a.wcmd == "add":
        end = time.time()
        ctx.db.execute(
            "INSERT INTO work_log(category,activity,started_at,ended_at,wall_s,model_invocations,deliverables,"
            "note,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                a.category,
                a.activity,
                end - a.minutes * 60,
                end,
                a.minutes * 60,
                a.invocations,
                a.deliverables,
                "manual: " + (a.note or ""),
                end,
            ),
        )
    for r in ctx.db.all("SELECT * FROM work_log ORDER BY id DESC LIMIT ?", (a.limit,)):
        print(
            f"{r['id']:>4} {r['category']:<14} {r['wall_s'] / 60:>7.1f} min  inv={r['model_invocations']:<3} "
            f"deliv={r['deliverables']:<4} {r['activity']}  {r['note'] or ''}"
        )


def cmd_funnel(ctx, a):
    from .workflows.funnel import funnel_status, write_funnel_report

    run = a.run or ctx.db.get_state("funnel_run") or "f1"
    if a.fcmd == "report":
        print(write_funnel_report(ctx, run))
        return
    if a.fcmd == "needs":
        for r in ctx.db.all(
            "SELECT id, stage, det_score, screen_score, setting, source_type, statement FROM needs "
            "WHERE run=? AND stage LIKE ? ORDER BY COALESCE(screen_score,-1) DESC, det_score DESC LIMIT ?",
            (run, a.stage or "%", a.limit),
        ):
            print(
                f"{r['id']:>5} {r['stage']:<9} det={r['det_score']:<6} scr={r['screen_score'] if r['screen_score'] is not None else '-':<6} "
                f"[{(r['setting'] or '')[:22]:<22}] {r['source_type']:<20} {r['statement'][:110]}"
            )
        return
    _print(funnel_status(ctx, run))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cbid", description="Autonomous biomedical R&D orchestration system")
    p.add_argument(
        "--root", type=Path, help="working directory for state, logs and config/ (default: $CBID_ROOT or the cwd)"
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create/migrate DB and install recurring tasks").set_defaults(fn=cmd_init)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    d = sub.add_parser("doctor", help="environment & provider checks")
    d.add_argument("--live", action="store_true", help="send one tiny request to each provider")
    d.set_defaults(fn=cmd_doctor)

    t = sub.add_parser("task").add_subparsers(dest="tcmd", required=True)
    ta = t.add_parser("add")
    ta.add_argument("kind")
    ta.add_argument("title")
    ta.add_argument("--payload", default="{}")
    ta.add_argument("--role")
    ta.add_argument("--priority", type=int, default=50)
    ta.add_argument("--provider", choices=["claude", "codex"])
    ta.add_argument("--key", help="idempotency key")
    ta.add_argument("--depends-on", nargs="*")
    ta.add_argument("--requires-approval")
    ta.add_argument("--project", type=int)
    ta.set_defaults(fn=cmd_task_add)
    tl = t.add_parser("list")
    tl.add_argument("--status")
    tl.add_argument("--limit", type=int, default=50)
    tl.set_defaults(fn=cmd_task_list)
    ts = t.add_parser("show")
    ts.add_argument("task_id")
    ts.set_defaults(fn=cmd_task_show)
    for action in ("pause", "resume", "cancel", "retry"):
        x = t.add_parser(action)
        x.add_argument("task_id")
        x.set_defaults(fn=cmd_task_set, action=action)

    r = sub.add_parser("run", help="run the scheduler")
    r.add_argument("--max-tasks", type=int)
    r.add_argument("--duration", type=float, help="seconds")
    r.add_argument("--forever", action="store_true", help="unattended mode only")
    r.set_defaults(fn=cmd_run)
    pl = sub.add_parser("plan", help="Research Director: enqueue next milestone tasks")
    pl.add_argument("--max-new", type=int, default=3)
    pl.set_defaults(fn=cmd_plan)
    sub.add_parser("pause").set_defaults(fn=cmd_pause)
    sub.add_parser("resume").set_defaults(fn=cmd_resume)

    ap = sub.add_parser("approvals")
    ap.add_argument("action", choices=["list", "approve", "reject"])
    ap.add_argument("id", type=int, nargs="?")
    ap.add_argument("--note")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.set_defaults(fn=cmd_approvals)
    rp = sub.add_parser("report")
    rp.add_argument("kind", choices=["daily", "weekly"])
    rp.set_defaults(fn=cmd_report)
    sub.add_parser("projects").set_defaults(fn=cmd_projects)
    de = sub.add_parser(
        "decisions", help="strategic research decisions (advance/revise/suspend/terminate/reopen/discovery)"
    )
    de.add_argument("--sync", action="store_true", help="apply director-approved proposals")
    de.add_argument(
        "--from-compare", action="store_true", help="record decisions from the latest comparative evaluation"
    )
    de.add_argument(
        "--recheck-context",
        action="store_true",
        help="correct terminations that rested on reviews with incomplete citation context",
    )
    de.set_defaults(fn=cmd_decisions)
    sc = sub.add_parser("scores", help="opportunity and readiness assessments (versioned), with the legacy score")
    sc.add_argument("--refresh-readiness", action="store_true")
    sc.add_argument("--trigger", default="manual_refresh")
    sc.set_defaults(fn=cmd_scores)
    lo = sub.add_parser("loop", help="iterative research loop: assumptions, VOI, experiments, measured allocation")
    lo.add_argument("--project", type=int)
    lo.set_defaults(fn=cmd_loop)
    sub.add_parser(
        "sandbox-check", help="verify OS isolation for computational experiments (fails closed)"
    ).set_defaults(fn=cmd_sandbox)
    pv = sub.add_parser("providers")
    pv.add_argument("--reset", choices=["claude", "codex"], help="mark provider available again")
    pv.set_defaults(fn=cmd_providers)
    sub.add_parser("backup").set_defaults(fn=cmd_backup)
    sub.add_parser("integrity").set_defaults(fn=cmd_integrity)
    sub.add_parser("recover", help="requeue interrupted tasks, expire approvals").set_defaults(fn=cmd_recover)
    rv = sub.add_parser("review", help="enqueue an independent cross-model review of files")
    rv.add_argument("--implementer", required=True, choices=["claude", "codex"])
    rv.add_argument("--subject", required=True)
    rv.add_argument("--criteria", nargs="*")
    rv.add_argument("--timeout", type=int, default=1200)
    rv.add_argument("paths", nargs="+")
    rv.set_defaults(fn=cmd_review)
    cp = sub.add_parser("competition", help="enqueue competition-requirements retrieval")
    cp.add_argument("--source-file")
    cp.set_defaults(fn=cmd_competition)
    tg = sub.add_parser("telegram", help="run the Telegram bot (needs TELEGRAM_BOT_TOKEN)")
    tg.add_argument("--once", action="store_true")
    tg.set_defaults(fn=cmd_telegram)
    nt = sub.add_parser("notifications")
    nt.add_argument("--limit", type=int, default=20)
    nt.set_defaults(fn=cmd_notifications)
    me = sub.add_parser("metrics", help="efficiency metrics (measured vs estimated)")
    me.add_argument("--hours", type=float, help="window; default all time")
    me.set_defaults(fn=cmd_metrics)
    sub.add_parser("policy", help="show the validated context policy").set_defaults(fn=cmd_policy)
    fu = sub.add_parser("funnel", help="staged research funnel: status | needs | report")
    fu.add_argument("fcmd", nargs="?", default="status", choices=["status", "needs", "report"])
    fu.add_argument("--run")
    fu.add_argument("--stage")
    fu.add_argument("--limit", type=int, default=40)
    fu.set_defaults(fn=cmd_funnel)
    ef = sub.add_parser("effort", help="wall-clock, invocations, deliverables: research vs infrastructure")
    ef.add_argument("--hours", type=float)
    ef.set_defaults(fn=cmd_effort)
    wl = sub.add_parser("worklog", help="list or add manual effort entries (e.g. development sessions)")
    wl.add_argument("wcmd", nargs="?", default="list", choices=["list", "add"])
    wl.add_argument("--category", choices=["research", "infrastructure"], default="infrastructure")
    wl.add_argument("--activity", default="development session")
    wl.add_argument("--minutes", type=float, default=0)
    wl.add_argument("--invocations", type=int, default=0)
    wl.add_argument("--deliverables", type=int, default=0)
    wl.add_argument("--note")
    wl.add_argument("--limit", type=int, default=30)
    wl.set_defaults(fn=cmd_worklog)
    cp = sub.add_parser(
        "campaign", help="bounded research campaign: status | run --hours N | pilot --id X | update | report"
    )
    cp.add_argument(
        "action", nargs="?", default="status", choices=["status", "run", "update", "report", "capacity", "pilot"]
    )
    cp.add_argument("--hours", type=float, default=8.0)
    cp.add_argument("--update-hours", type=float, default=2.0)
    cp.add_argument("--id", help="pilot: campaign id (idempotent)")
    cp.add_argument("--kill-gate", action="append", help="pilot: zero-model-call literature query (repeatable)")
    cp.add_argument("--kill-gate-project", type=int, help="pilot: project the kill-gate retrievals belong to")
    cp.set_defaults(fn=cmd_campaign)
    ca = sub.add_parser("cache")
    ca.add_argument("action", choices=["stats", "purge", "clear"])
    ca.add_argument("--namespace", default="model_result")
    ca.set_defaults(fn=cmd_cache)
    mf = sub.add_parser("manifest", help="context manifests for a task")
    mf.add_argument("task_id")
    mf.set_defaults(fn=cmd_manifest)
    au = sub.add_parser("audit")
    au.add_argument("--limit", type=int, default=30)
    au.set_defaults(fn=cmd_audit)
    sub.add_parser(
        "demo", help="offline demonstration with MOCK providers and SYNTHETIC data (default root: ./demo-run)"
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "approvals" and args.action != "list" and args.id is None:
        print("approval id required", file=sys.stderr)
        return 2
    if args.cmd == "demo":  # builds its own context with MOCK providers; never touches real CLIs
        from .demo import run_demo

        run_demo((args.root or Path.cwd() / "demo-run").resolve())
        return 0
    ctx = build_context(root=args.root)
    try:
        return int(args.fn(ctx, args) or 0)
    except (ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        ctx.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
