"""Daily and weekly reports built from the database (facts, not task-count inflation)."""

from __future__ import annotations

import time
from typing import Any

from ..db import Database, loads, now
from ..scheduler import Context
from ..task_queue import Task
from .evaluation import rank_portfolio


def _fmt_ts(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def _section(title: str, lines: list[str], empty: str = "None.") -> list[str]:
    return [f"## {title}", *(lines or [empty]), ""]


def build_daily(db: Database, since: float) -> str:
    out = [f"# Daily report - {time.strftime('%Y-%m-%d')}", f"Window: {_fmt_ts(since)} -> {_fmt_ts(now())}", ""]
    done = db.all(
        "SELECT kind, title, result FROM tasks WHERE status='succeeded' AND finished_at>=? ORDER BY finished_at",
        (since,),
    )
    out += _section("Work completed", [f"- {r['title']} ({r['kind']})" for r in done])
    findings = db.all(
        "SELECT f.statement, f.evidence_level, f.citation_ids FROM findings f WHERE f.created_at>=? "
        "AND f.evidence_level IN ('verified_source','clinician_feedback','computational_result')",
        (since,),
    )
    out += _section(
        "New verified findings",
        [f"- {r['statement']} [{r['evidence_level']}; citations {loads(r['citation_ids'])}]" for r in findings[:15]]
        + ([f"- ... and {len(findings) - 15} more"] if len(findings) > 15 else []),
    )
    exps = db.all("SELECT name, status, results FROM experiments WHERE updated_at>=?", (since,))
    out += _section(
        "Experiments executed / quantitative results",
        [f"- {r['name']}: {r['status']} {r['results'] or ''}" for r in exps],
    )
    protos = db.all("SELECT version, description FROM prototype_versions WHERE created_at>=?", (since,))
    out += _section("Prototype changes", [f"- {r['version']}: {r['description']}" for r in protos])
    ranking = rank_portfolio(db)
    out += _section(
        "Project ranking",
        [
            f"{p['rank']}. {p['title']} - score {p['score'] if p['score'] is not None else 'unscored'}"
            + (f" (Δ {p['delta']:+})" if p.get("delta") else "")
            for p in ranking[:10]
        ],
    )
    fails = db.all(
        "SELECT component, error_type, message, count(*) n FROM failures WHERE created_at>=? "
        "GROUP BY component, error_type ORDER BY n DESC LIMIT 8",
        (since,),
    )
    out += _section(
        "Important failures", [f"- {r['component']} / {r['error_type']} x{r['n']}: {r['message'][:160]}" for r in fails]
    )
    assumptions = db.all(
        "SELECT a.statement, p.title FROM assumptions a LEFT JOIN projects p ON p.id=a.project_id "
        "WHERE a.status='open' ORDER BY a.id DESC LIMIT 8"
    )
    out += _section(
        "Outstanding assumptions (sample)",
        [f"- [{r['title'] or 'general'}] {r['statement'][:200]}" for r in assumptions],
    )
    approvals = db.all("SELECT id, action_type, summary FROM approvals WHERE status='pending'")
    out += _section("Pending approvals", [f"- #{r['id']} [{r['action_type']}] {r['summary']}" for r in approvals])
    nxt = db.all(
        "SELECT title FROM tasks WHERE status IN ('pending','awaiting_approval') ORDER BY priority DESC LIMIT 6"
    )
    out += _section("Planned next steps", [f"- {r['title']}" for r in nxt])
    return "\n".join(out)


def build_weekly(db: Database, since: float) -> str:
    out = [f"# Weekly report - week ending {time.strftime('%Y-%m-%d')}", ""]
    total = db.scalar("SELECT count(*) FROM findings WHERE created_at>=?", (since,), 0)
    by_level = db.all(
        "SELECT evidence_level, count(*) n FROM findings WHERE created_at>=? GROUP BY evidence_level", (since,)
    )
    cits = db.scalar("SELECT count(*) FROM citations WHERE retrieved_at>=?", (since,), 0)
    crossref_ok = db.scalar(
        "SELECT count(*) FROM citations WHERE verification_note LIKE 'Crossref title similarity%' AND verified=1", (), 0
    )
    rejected = db.scalar(
        "SELECT count(*) FROM failures WHERE error_type='unsupported_claims' AND created_at>=?", (since,), 0
    )
    out += _section(
        "Evidence quality",
        [
            f"- Findings: {total} ({', '.join(f'{r["evidence_level"]}={r["n"]}' for r in by_level) or 'none'})",
            f"- Citations retrieved: {cits}; DOI-verified against Crossref (all time): {crossref_ok}",
            f"- Extraction batches with rejected (unquoted) claims: {rejected}",
        ],
    )
    ranking = rank_portfolio(db)
    recs = []
    for p in ranking[:8]:
        bd = loads(db.scalar("SELECT score_breakdown FROM projects WHERE id=?", (p["id"],)), {}) or {}
        recs.append(
            f"- {p['title']}: score {p['score']}, recommendation={bd.get('recommendation', 'n/a')}, "
            f"weaknesses: {'; '.join(bd.get('weaknesses', [])[:2]) or 'n/a'}"
        )
    out += _section("Portfolio & recommendations (continue / pivot / terminate)", recs)
    eng = db.scalar("SELECT count(*) FROM prototype_versions", (), 0)
    exp = db.scalar("SELECT count(*) FROM experiments WHERE status='completed'", (), 0)
    out += _section(
        "Engineering maturity", [f"- Prototype versions: {eng}; completed computational experiments: {exp}"]
    )
    contacts = db.scalar("SELECT count(*) FROM contacts", (), 0)
    replies = db.scalar("SELECT count(*) FROM communications WHERE direction='inbound'", (), 0)
    out += _section(
        "Clinical validation progress",
        [
            f"- Contacts identified: {contacts}; clinician replies received: {replies}",
            "- No clinical performance claims are made from simulations.",
        ],
    )
    req = db.get_state("competition_requirements_summary")
    out += _section(
        "Competition readiness",
        [f"- Requirements: {'verified' if req and req.startswith('VERIFIED') else 'NOT yet verified'}"],
    )
    inv = db.usage_since("invocation", since)
    secs = db.usage_since("seconds", since)
    by_provider = db.all(
        "SELECT provider, outcome, count(*) n FROM provider_executions WHERE started_at>=? GROUP BY provider, outcome",
        (since,),
    )
    out += _section(
        "Resource utilization",
        [
            f"- Provider invocations: {inv:.0f}; model wall time: {secs / 60:.1f} min",
            *[f"- {r['provider']} {r['outcome']}: {r['n']}" for r in by_provider],
        ],
    )
    risks = db.all(
        "SELECT component, error_type, count(*) n FROM failures WHERE created_at>=? GROUP BY 1,2 ORDER BY n DESC LIMIT 5",
        (since,),
    )
    out += _section("Major risks", [f"- {r['component']}/{r['error_type']}: {r['n']} occurrences" for r in risks])
    return "\n".join(out)


def write_report(ctx: Context, kind: str) -> dict[str, Any]:
    window = 86400 if kind == "daily" else 7 * 86400
    text = build_daily(ctx.db, now() - window) if kind == "daily" else build_weekly(ctx.db, now() - window)
    d = ctx.settings.reports_dir / kind
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{time.strftime('%Y-%m-%d')}.md"
    path.write_text(text + "\n")
    ctx.db.execute(
        "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
        (
            f"{kind}_summary",
            f"{kind.title()} report ready: {path.relative_to(ctx.settings.root)}",
            f"report:{kind}:{path.stem}",
            now(),
        ),
    )
    return {"path": str(path.relative_to(ctx.settings.root)), "chars": len(text)}


def daily_report(ctx: Context, task: Task) -> dict[str, Any]:
    return write_report(ctx, "daily")


def weekly_report(ctx: Context, task: Task) -> dict[str, Any]:
    return write_report(ctx, "weekly")
