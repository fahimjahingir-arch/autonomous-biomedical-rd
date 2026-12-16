"""Strategic Research Director layer (audit 2026-12-12): turns comparative evaluations into persistent, evidence-backed
research decisions, detects an exhausted portfolio, opens a new discovery direction informed by past failures, and
blocks re-investigation of terminated concepts without new evidence. Deterministic; no model calls.

Human authority: advance, terminate and reopen are CONSEQUENTIAL. They are recorded as 'proposed', a director approval
is requested (`cbid approvals approve <id>`), and they take effect only after approval (sync_decisions). Revise and
suspend are reversible and apply immediately. A project awaiting a termination decision is suspended (status
'paused'), never left looking like an active candidate.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from ..db import dumps, loads, now

CONSEQUENTIAL = {"advance", "terminate", "reopen"}
STATUS_FOR = {
    "advance": "active",
    "revise": "candidate",
    "suspend": "paused",
    "terminate": "terminated",
    "reopen": "candidate",
}
BLOCKING = {"terminate", "suspend"}
APPROVAL_TYPE = "research_decision"
MAX_DISCOVERY_RUNS = 2  # per campaign; beyond this the director decides


# --- persistence --------------------------------------------------------------------------------
def active_decision(ctx, pid: int) -> dict | None:
    """The decision currently governing a project: the latest applied one, or a pending proposal on top of it."""
    r = ctx.db.one(
        "SELECT * FROM research_decisions WHERE project_id=? AND status IN ('applied','proposed') "
        "ORDER BY id DESC LIMIT 1",
        (pid,),
    )
    if r and r["status"] == "proposed" and r["decision"] == "reopen":  # not in force until approved
        r = (
            ctx.db.one(
                "SELECT * FROM research_decisions WHERE project_id=? AND status='applied' ORDER BY id DESC LIMIT 1",
                (pid,),
            )
            or r
        )
    return dict(r) if r else None


def record_decision(
    ctx,
    pid: int | None,
    decision: str,
    rationale: str,
    evidence: dict,
    *,
    source: str,
    conditions: str | None = None,
    decided_by: str = "research_director",
) -> int:
    """Persist a decision with its evidence. Idempotent per (project, decision, source)."""
    dup = ctx.db.one(
        "SELECT id FROM research_decisions WHERE COALESCE(project_id,-1)=COALESCE(?,-1) AND decision=? AND source=?",
        (pid, decision, source),
    )
    cur = active_decision(ctx, pid) if pid is not None and not dup else None
    if (
        cur
        and cur["decision"] == decision
        and str(cur["source"]).startswith("campaign:compare")
        and source.startswith("campaign:compare")
    ):
        dup = cur  # the same comparison outcome already governs this project: never record (or request approval) twice
    if dup:
        return dup["id"]
    consequential = decision in CONSEQUENTIAL
    with ctx.db.tx():
        prev = (
            ctx.db.all(
                "SELECT id FROM research_decisions WHERE COALESCE(project_id,-1)=COALESCE(?,-1) AND status IN "
                "('applied','proposed')",
                (pid,),
            )
            if pid is not None
            else []
        )
        did = int(
            ctx.db.execute(
                "INSERT INTO research_decisions(project_id,decision,status,rationale,evidence,conditions,source,consequential,"
                "decided_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    pid,
                    decision,
                    "proposed" if consequential else "applied",
                    rationale[:4000],
                    dumps(evidence),
                    conditions,
                    source,
                    int(consequential),
                    decided_by,
                    now(),
                ),
            ).lastrowid
        )
        if not consequential:  # a consequential proposal supersedes nothing until the director approves it
            _supersede(ctx, [r["id"] for r in prev], did)
        ctx.db.audit(
            decided_by,
            f"decision.{decision}",
            f"project:{pid}",
            decision_id=did,
            source=source,
            status="proposed" if consequential else "applied",
        )
    if consequential:
        title = ctx.db.scalar("SELECT title FROM projects WHERE id=?", (pid,)) or ""
        aid = ctx.approvals.request(
            APPROVAL_TYPE,
            f"{decision.upper()} project {pid} ({title[:60]}): {rationale[:200]}",
            {"decision_id": did, "project_id": pid, "decision": decision},
            requested_by="research_director",
            idempotency_key=f"decision:{did}",
            ttl_s=14 * 86400,
        )
        with ctx.db.tx():
            ctx.db.execute("UPDATE research_decisions SET approval_id=? WHERE id=?", (aid, did))
            if pid is not None and decision == "terminate":  # interim: suspended while the director decides
                _set_status(ctx, pid, "paused")
    elif pid is not None:
        with ctx.db.tx():
            _set_status(ctx, pid, STATUS_FOR[decision])
            ctx.db.execute("UPDATE research_decisions SET applied_at=? WHERE id=?", (now(), did))
    return did


def _supersede(ctx, ids: list[int], by: int) -> None:
    for i in ids:
        r = ctx.db.one("SELECT status, approval_id, project_id, decision FROM research_decisions WHERE id=?", (i,))
        ctx.db.execute("UPDATE research_decisions SET status='superseded', superseded_by=? WHERE id=?", (by, i))
        if (
            r and r["status"] == "proposed" and r["approval_id"]
        ):  # a moot proposal must not stay in the director's queue
            if ctx.db.execute(
                "UPDATE approvals SET status='expired' WHERE id=? AND status='pending'", (r["approval_id"],)
            ).rowcount:
                ctx.db.audit(
                    "research_director",
                    "approval.withdrawn",
                    f"approval:{r['approval_id']}",
                    decision_id=i,
                    superseded_by=by,
                )
                ctx.db.execute(
                    "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                    (
                        "approval_withdrawn",
                        f"Approval #{r['approval_id']} withdrawn: the proposed {r['decision']} of "
                        f"P{r['project_id']} was superseded by decision #{by}. No action needed.",
                        f"approval-withdrawn:{r['approval_id']}",
                        now(),
                    ),
                )


def _set_status(ctx, pid: int, status: str) -> None:
    ctx.db.execute("UPDATE projects SET status=?, updated_at=? WHERE id=?", (status, now(), pid))


def sync_decisions(ctx) -> dict[str, int]:
    """Apply proposals the director approved; mark rejected/expired ones. A rejected termination returns the project to
    'candidate' (suspended for reassessment is the director's call, not the system's)."""
    out = Counter()
    for d in ctx.db.all(
        "SELECT d.*, a.status AS astatus FROM research_decisions d JOIN approvals a ON a.id=d.approval_id "
        "WHERE d.status='proposed'"
    ):
        if d["astatus"] in ("approved", "executed"):
            with ctx.db.tx():
                ctx.db.execute(
                    "UPDATE research_decisions SET status='applied', applied_at=? WHERE id=?", (now(), d["id"])
                )
                _supersede(
                    ctx,
                    [
                        r["id"]
                        for r in ctx.db.all(
                            "SELECT id FROM research_decisions WHERE COALESCE(project_id,-1)=COALESCE(?,-1) AND id<? AND status IN "
                            "('applied','proposed')",
                            (d["project_id"], d["id"]),
                        )
                    ],
                    d["id"],
                )
                if d["project_id"] is not None:
                    _set_status(ctx, d["project_id"], STATUS_FOR[d["decision"]])
                ctx.db.audit(
                    "director", f"decision.{d['decision']}.approved", f"project:{d['project_id']}", decision_id=d["id"]
                )
            out["applied"] += 1
        elif d["astatus"] in ("rejected", "expired", "cancelled"):
            with ctx.db.tx():
                ctx.db.execute("UPDATE research_decisions SET status='rejected' WHERE id=?", (d["id"],))
                if d["project_id"] is not None and d["decision"] == "terminate":
                    _set_status(ctx, d["project_id"], "candidate")
            out["rejected"] += 1
    return dict(out)


# --- review-context check (do not terminate on reviews that could not see the evidence) -----------------
def review_context_gap(ctx, pid: int) -> dict:
    """How many of the reviewed dossier's machine-verified quotes were missing from the text its reviewer received.
    Reviews built with the evidence pack (marker) have no gap by construction."""
    r = ctx.db.one(
        "SELECT id, payload FROM tasks WHERE kind='cross_review' AND project_id=? AND status='succeeded' "
        "ORDER BY finished_at DESC LIMIT 1",
        (pid,),
    )
    if not r:
        return {"review_task": None, "missing": 0, "checked": 0}
    text = (loads(r["payload"], {}) or {}).get("text", "")
    if "EVIDENCE PACK v2" in text:
        return {"review_task": r["id"], "missing": 0, "checked": 0, "evidence_pack": True}
    norm = lambda x: re.sub(r"\s+", " ", x or "").strip().lower()
    marker = "source texts (only the citations the dossier relies on):"
    t = norm(text)
    # no source section at all (cut off by the old length cap): the reviewer saw NO source text -> every quote is missing
    absent = marker not in t
    body, src = (t, "") if absent else t.split(marker, 1)
    checked = missing = 0
    for f in ctx.db.all(
        "SELECT quantitative FROM findings WHERE project_id=? AND evidence_level='verified_source'", (pid,)
    ):
        q = norm((loads(f["quantitative"], {}) or {}).get("quote", ""))
        if q and q in body:  # the claim is part of the reviewed dossier
            checked += 1
            missing += q not in src
    return {"review_task": r["id"], "missing": missing, "checked": checked, "source_section_absent": absent}


def recheck_context(ctx, source: str) -> list[int]:
    """Correct terminations from `source` that rested on a review whose citation context was incomplete (directive:
    never terminate on such reviews; reassess). Each becomes a suspend-for-reassessment decision, which supersedes the
    proposal and withdraws its approval request (the director is told why)."""
    out = []
    for r in ctx.db.all(
        "SELECT id, project_id FROM research_decisions WHERE source=? AND decision='terminate' AND status IN "
        "('proposed','applied')",
        (source,),
    ):
        gap = review_context_gap(ctx, r["project_id"])
        if gap["missing"]:
            out.append(
                record_decision(
                    ctx,
                    r["project_id"],
                    "suspend",
                    f"Correction of decision #{r['id']}: the review behind it could not see {gap['missing']} of {gap['checked']} "
                    f"machine-verified quotes"
                    + (" (no source text reached the reviewer at all)" if gap.get("source_section_absent") else "")
                    + ". Suspended for reassessment with the complete evidence pack instead of terminated.",
                    {"corrects_decision": r["id"], "context_gap": gap, "verified_citation_ids": []},
                    source=f"{source}:context_correction",
                    conditions="re-review with complete evidence pack; then decide",
                )
            )
    return out


# --- comparative evaluation -> decisions ------------------------------------------------------------------
def compare_source(ctx, cmp_: dict | None) -> str:
    """The key of the comparison that produced `cmp_` (stored since D34; older states: the latest succeeded compare task)."""
    return (
        (cmp_ or {}).get("key")
        or ctx.db.scalar(
            "SELECT idempotency_key FROM tasks WHERE kind='campaign_compare' AND status='succeeded' ORDER BY finished_at DESC LIMIT 1"
        )
        or "campaign:compare:v1"
    )


def decisions_from_compare(ctx, cmp_: dict, source: str) -> list[int]:
    """Convert a comparative evaluation into one structured decision per candidate.
    eliminated + review context incomplete -> suspend, reassess with the evidence pack (never terminate on that review);
    eliminated otherwise -> terminate (proposed; director approval); competitive now -> advance (proposed);
    otherwise -> revise with the comparison's key uncertainty and next experiment as conditions."""
    from .assessment import latest_assessment

    ids: list[int] = []
    elim = {e.get("project_id"): e.get("reason", "") for e in cmp_.get("eliminated", [])}
    rank = {r["project_id"]: r for r in cmp_.get("ranking", [])}
    for pid in list(dict.fromkeys(list(rank) + list(elim))):
        prior = ctx.db.one(
            "SELECT id FROM research_decisions WHERE project_id=? AND source=? ORDER BY id LIMIT 1", (pid, source)
        )
        if (
            prior
        ):  # a comparison is applied to a project once; later evidence acts through reassessment, not re-application
            ids.append(prior["id"])
            continue
        row = ctx.db.one("SELECT id, title, dossier FROM projects WHERE id=?", (pid,))
        if row is None:
            continue
        d = loads(row["dossier"], {}) or {}
        deep = d.get("deep") or {}
        v = max(deep, key=int) if deep else None
        oa = (deep[v]["data"].get("overall_assessment") or {}) if v else {}
        gap = review_context_gap(ctx, pid)
        ri = rank.get(pid, {})
        cits = sorted(
            {
                int(x)
                for r in ctx.db.all(
                    "SELECT citation_ids FROM findings WHERE project_id=? AND evidence_level='verified_source'", (pid,)
                )
                for x in (loads(r["citation_ids"], []) or [])
            }
        )
        opp, rd = latest_assessment(ctx, pid, "opportunity"), latest_assessment(ctx, pid, "readiness")
        evidence = {
            "compare": source,
            "compare_by": cmp_.get("by"),
            "rank": ri.get("rank"),
            "competitive_now": ri.get("competitive_now"),
            "eliminated_reason": elim.get(pid),
            "dossier_version": v,
            "dossier_verdict": oa.get("verdict"),
            "biggest_weakness": (oa.get("biggest_weakness") or "")[:400],
            "review_context": gap,
            "verified_citation_ids": cits,
            "opportunity": opp and opp["score"],
            "readiness": rd and rd["score"],
        }
        conditions = (ri.get("next_experiment") or oa.get("what_would_change_mind") or "")[:1000] or None
        if pid in elim:
            if gap["missing"] > 0:
                ids.append(
                    record_decision(
                        ctx,
                        pid,
                        "suspend",
                        f"Eliminated by the comparative evaluation ({elim[pid][:300]}), but its independent review "
                        f"could not see {gap['missing']} of {gap['checked']} machine-verified quotes (incomplete citation context). "
                        "Suspended for reassessment with the evidence pack; not terminated on that review.",
                        evidence,
                        source=source,
                        conditions="re-review with complete evidence pack; then decide. " + (conditions or ""),
                    )
                )
            else:
                ids.append(
                    record_decision(
                        ctx,
                        pid,
                        "terminate",
                        f"Eliminated by the comparative evaluation: {elim[pid][:400]}",
                        evidence,
                        source=source,
                        conditions=conditions,
                    )
                )
        elif ri.get("competitive_now"):
            ids.append(
                record_decision(
                    ctx,
                    pid,
                    "advance",
                    f"Ranked {ri.get('rank')} and judged competitive now: {(ri.get('rationale') or '')[:300]}",
                    evidence,
                    source=source,
                    conditions=conditions,
                )
            )
        else:
            ids.append(
                record_decision(
                    ctx,
                    pid,
                    "revise",
                    f"Kept (rank {ri.get('rank')}) but not competitive now. Key "
                    f"uncertainty: {(ri.get('key_uncertainty') or '')[:300]}",
                    evidence,
                    source=source,
                    conditions=conditions,
                )
            )
    return ids


# --- exhaustion and the next research direction -------------------------------------------------------------
FAILURE_PATTERNS = {
    "prior_art_or_already_solved": r"prior art|already (?:solved|exist)|existing product|commercial(?:ly)? available|close to existing|novelty",
    "weak_or_unquantified_need": r"unquantif|no supporting source|weak need|need is weak|no denominator|not quantified|unsupported need",
    "not_testable_in_time": r"cannot be shown|untestable|in time|seven[- ]week|7[- ]week|deadline|timeline",
    "no_reference_standard_or_metrology": r"reference standard|metrolog|uncertainty .* larger|cannot resolve|measurement",
    "no_clinical_sponsor": r"sponsor|clinician|mentor",
    "straw_man_or_weak_validation": r"straw[- ]man|comparator|sample size",
}


def failure_lessons(ctx, cmp_: dict | None) -> dict[str, Any]:
    """Recurring reasons for failure across terminated/suspended/eliminated projects, counted deterministically."""
    per_project: dict[
        Any, list[str]
    ] = {}  # one vote per project and pattern (compare + decision describe the same failure)
    for e in (cmp_ or {}).get("eliminated", []):
        per_project.setdefault(e.get("project_id"), []).append(e.get("reason", ""))
    for r in ctx.db.all(
        "SELECT project_id, rationale FROM research_decisions WHERE decision IN ('terminate','suspend') "
        "AND status IN ('applied','proposed')"
    ):
        per_project.setdefault(r["project_id"], []).append(r["rationale"])
    counts = Counter()
    for texts in per_project.values():
        joined = " ".join(t or "" for t in texts)
        for k, pat in FAILURE_PATTERNS.items():
            if re.search(pat, joined, re.I):
                counts[k] += 1
    texts = list(per_project)
    return {
        "recurring_failures": dict(counts.most_common()),
        "what_was_missing": (cmp_ or {}).get("what_is_missing", [])[:8],
        "n_failures": len(texts),
    }


def blocked_projects(ctx) -> set[int]:
    """Projects that must not be re-investigated: an active terminate/suspend decision (applied or proposed)."""
    out = set()
    for r in ctx.db.all(
        "SELECT project_id, decision, status FROM research_decisions WHERE status IN ('applied','proposed') "
        "AND project_id IS NOT NULL ORDER BY id"
    ):
        if r["decision"] in BLOCKING:  # a proposed termination already blocks (suspended while the director decides)
            out.add(r["project_id"])
        elif r["status"] == "applied":  # only an APPLIED revise/advance/reopen lifts a block
            out.discard(r["project_id"])
    return out


def excluded_need_texts(ctx) -> list[str]:
    """Need statements and titles of blocked projects: new discovery must not re-propose them."""
    blocked = blocked_projects(ctx)
    if not blocked:
        return []
    rows = ctx.db.all(
        f"SELECT p.title, n.statement, n.screen FROM projects p LEFT JOIN needs n ON n.id=p.need_id WHERE p.id IN "
        f"({','.join('?' * len(blocked))})",
        tuple(blocked),
    )
    out = []
    for r in rows:
        out.append(r["title"] or "")
        if r["statement"]:
            out.append(r["statement"])
        sc = loads(r["screen"], {}) or {}
        if sc.get("need_statement"):
            out.append(sc["need_statement"])
    return [t for t in out if t]


def portfolio_exhausted(ctx, pids: list[int], cmp_: dict | None) -> bool:
    """Exhausted = the comparison ran, nothing is competitive now, and no project has an advance decision."""
    if not cmp_:
        return False
    if any(r.get("competitive_now") for r in cmp_.get("ranking", [])):
        return False
    return not any((active_decision(ctx, p) or {}).get("decision") == "advance" for p in pids)


def open_discovery_direction(ctx, st: dict, cmp_: dict | None, source: str) -> dict | None:
    """Record a new_discovery decision and switch the campaign to a new funnel run whose harvest and screen carry the
    lessons, the exclusions and a domain rotation (domains that produced failures go last). Returns the new state,
    or None if a direction from this source already exists (idempotent)."""
    if ctx.db.one("SELECT 1 FROM research_decisions WHERE decision='new_discovery' AND source=?", (source,)):
        return None
    opened = len(st.get("history", []))
    if opened >= int(st.get("max_discovery_runs", MAX_DISCOVERY_RUNS)):  # bounded: escalate instead of looping
        key = f"campaign:discovery_cap:{st.get('id', 'campaign')}"
        if not ctx.db.one("SELECT 1 FROM notifications WHERE dedupe_key=?", (key,)):
            ctx.db.execute(
                "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                (
                    "director_decision",
                    f"Portfolio exhausted again after {opened} discovery runs this campaign; "
                    "the cap was reached. Director decision needed (new domains, clinical access or stop).",
                    key,
                    now(),
                ),
            )
            ctx.db.audit("research_director", "discovery.cap_reached", None, runs=opened)
        return None
    lessons = failure_lessons(ctx, cmp_)
    failed_settings = Counter(
        r["setting"]
        for r in ctx.db.all(
            "SELECT n.setting FROM needs n JOIN projects p ON p.need_id=n.id WHERE p.status IN ('paused','terminated') "
            "AND n.setting IS NOT NULL"
        )
    )
    prev_runs = [r["run"] for r in ctx.db.all("SELECT DISTINCT run FROM needs")]
    nums = [int(m.group(1)) for r in prev_runs + [st.get("run") or ""] for m in [re.match(r"f(\d+)$", r or "")] if m]
    run = f"f{max(nums, default=0) + 1}"
    keep = [p for p in st.get("carryover", []) if p not in blocked_projects(ctx)]
    keep += [
        r["project_id"]
        for r in ctx.db.all(
            "SELECT project_id FROM research_decisions WHERE status IN ('applied','proposed') "
            "AND decision IN ('revise','advance','reopen') AND project_id IS NOT NULL"
        )
        if r["project_id"] not in keep and r["project_id"] not in blocked_projects(ctx)
    ]
    direction = {
        "run": run,
        "lessons": lessons,
        "deprioritized_settings": [s for s, _ in failed_settings.most_common()],
        "excluded_concepts": excluded_need_texts(ctx)[:60],
        "carryover": keep,
    }
    did = record_decision(
        ctx,
        None,
        "new_discovery",
        f"Portfolio exhausted after {source}: no candidate is competitive and none was advanced. Opening "
        f"discovery run {run} informed by {lessons['n_failures']} failures "
        f"(recurring: {lessons['recurring_failures']}).",
        direction,
        source=source,
    )
    st = dict(st)
    st.update(
        {
            "run": run,
            "carryover": keep,
            "discovery_decision": did,
            "harvest": dict(
                st.get("harvest") or {"settings": "broad"},
                deprioritize=direction["deprioritized_settings"],
                exclude_texts=direction["excluded_concepts"],
            ),
            "screen": dict(st.get("screen") or {}, lessons=lessons, exclude_texts=direction["excluded_concepts"]),
        }
    )
    st.setdefault("history", []).append({"run": run, "opened_by_decision": did, "at": now()})
    ctx.db.set_state("campaign", dumps(st))
    return st


# --- reopening a terminated concept requires new evidence ----------------------------------------------------
def request_reopen(ctx, pid: int, new_citation_ids: list[int], rationale: str) -> int:
    """Propose reopening a terminated/suspended project. Refused unless at least one cited source is (a) retrieved from a
    source of record and (b) not part of the evidence the blocking decision already considered."""
    cur = active_decision(ctx, pid)
    if not cur or cur["decision"] not in BLOCKING:
        raise ValueError(f"project {pid} is not terminated or suspended")
    seen = set((loads(cur["evidence"], {}) or {}).get("verified_citation_ids", []))
    fresh = [
        c
        for c in new_citation_ids
        if c not in seen and ctx.db.scalar("SELECT verified FROM citations WHERE id=?", (c,)) == 1
    ]
    if not fresh:
        raise ValueError(
            "reopen refused: no new, source-of-record evidence beyond what the blocking decision considered"
        )
    return record_decision(
        ctx,
        pid,
        "reopen",
        rationale,
        {"new_citation_ids": fresh, "reopens_decision": cur["id"], "verified_citation_ids": sorted(seen | set(fresh))},
        source=f"reopen:{pid}:{','.join(map(str, fresh))}",
        conditions=cur.get("conditions"),
    )


def decisions_md(ctx) -> list[str]:
    rows = ctx.db.all(
        "SELECT d.*, p.title FROM research_decisions d LEFT JOIN projects p ON p.id=d.project_id "
        "WHERE d.status IN ('applied','proposed') ORDER BY d.id"
    )
    return [
        f"- #{r['id']} {('P' + str(r['project_id']) + ' ' + (r['title'] or '')[:50]) if r['project_id'] else 'portfolio'}: "
        f"**{r['decision']}** [{r['status']}{', approval #' + str(r['approval_id']) if r['approval_id'] else ''}] "
        f"{r['rationale'][:300]}" + (f" — conditions: {r['conditions'][:200]}" if r["conditions"] else "")
        for r in rows
    ] or ["- none recorded"]
