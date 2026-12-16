"""Research Director planner: picks the next milestone-advancing tasks within authorized scope.

Deterministic rules (auditable, cheap) rather than open-ended model delegation. Each call enqueues
at most `max_new` tasks with idempotency keys, so repeated planning never duplicates work, and the
pipeline stops generating discovery work once the portfolio target is met.
"""

from __future__ import annotations

from typing import Any

from ..models import TaskSpec
from ..scheduler import Context
from ..task_queue import Task

# Legacy single-area discovery (superseded by the staged funnel, workflows/funnel.py; kept for reference).
DISCOVERY_AREAS: list[tuple[str, str]] = [
    (
        "critical care",
        '("unmet need" OR limitation OR "missed diagnosis") AND (sepsis OR "intensive care") AND (device OR monitoring)',
    ),
    (
        "rehabilitation",
        '("unmet need" OR barrier OR adherence) AND (stroke rehabilitation) AND (device OR wearable OR "home-based")',
    ),
    (
        "gastroenterology",
        '(limitation OR "missed" OR "unmet need") AND (colonoscopy OR "bowel preparation") AND (device OR technology)',
    ),
    (
        "surgery",
        '("surgical site infection" OR "retained surgical" OR "anastomotic leak") AND (detection OR monitoring) AND device',
    ),
    (
        "diagnostics",
        '("point-of-care" AND (low-resource OR "low- and middle-income")) AND diagnostic AND (limitation OR barrier)',
    ),
    ("neurology", '(epilepsy OR seizure) AND (detection OR wearable) AND (limitation OR "false alarm")'),
    ("cardiovascular", '("heart failure" AND (readmission OR decompensation)) AND (remote monitoring) AND limitation'),
    (
        "infectious disease",
        '("central line" OR catheter) AND (infection) AND (prevention device OR detection) AND limitation',
    ),
]
PORTFOLIO_TARGET = 6


def _has(ctx: Context, key: str) -> bool:
    # Any existing task counts, including failed ones: a permanently failed milestone (e.g. a blocked
    # website) is surfaced as a blocker and retried by the director (`cbid task retry`), not re-planned
    # every round. Cancelled tasks may be planned again.
    return ctx.db.one("SELECT 1 FROM tasks WHERE idempotency_key=? AND status!='cancelled'", (key,)) is not None


def plan_next(ctx: Context, max_new: int = 3, parent_id: str | None = None) -> list[str]:
    q = ctx.queue
    created: list[str] = []

    def add(spec: TaskSpec) -> None:
        if len(created) < max_new and spec.idempotency_key and not _has(ctx, spec.idempotency_key):
            spec.parent_id = parent_id
            before = ctx.db.scalar("SELECT count(*) FROM tasks", (), 0)
            tid = q.enqueue(spec, requested_by="research_director")
            if ctx.db.scalar("SELECT count(*) FROM tasks", (), 0) > before:  # report only genuinely new tasks
                created.append(tid)

    # Milestone 1: verified competition requirements.
    if not (ctx.db.get_state("competition_requirements_summary") or "").startswith("VERIFIED"):
        add(
            TaskSpec(
                "competition_requirements",
                "Retrieve and verify CBID competition requirements",
                role="competition_strategy",
                priority=90,
                idempotency_key="milestone:competition_requirements:v1",
                max_attempts=1,
            )
        )
    # Milestone 2: the staged research funnel (needs -> screened -> concepts -> finalists -> advance).
    camp = ctx.db.get_state("campaign")
    if camp:
        import json as _json

        from .campaign import plan_campaign

        st = _json.loads(camp)
        if st.get("run"):
            plan_funnel(
                ctx,
                add,
                run=st["run"],
                stop_after_scoring=True,
                harvest_payload=st.get("harvest", {}),
                screen_payload=st.get("screen", {}),
            )
        plan_campaign(ctx, add, lambda kinds: _active(ctx, kinds))
    else:
        plan_funnel(ctx, add)
    return created


def _active(ctx: Context, kinds: tuple[str, ...]) -> bool:
    return (
        ctx.db.one(
            f"SELECT 1 FROM tasks WHERE kind IN ({','.join('?' * len(kinds))}) AND status IN "
            "('pending','running','awaiting_approval','paused')",
            kinds,
        )
        is not None
    )


SCORE_BATCH = 4  # policy invocations.max_per_task: one scoring call per project


def plan_funnel(
    ctx: Context,
    add,
    run: str | None = None,
    stop_after_scoring: bool = False,
    harvest_payload: dict | None = None,
    screen_payload: dict | None = None,
) -> None:
    """Advance the funnel one stage at a time. Each stage starts only when the previous one is finished.
    In a campaign the funnel stops after independent scoring; deep dossiers take over (workflows/campaign.py)."""
    run = run or ctx.db.get_state("funnel_run") or "f1"
    key = f"funnel:{run}"
    if not _has(ctx, f"{key}:harvest"):
        add(
            TaskSpec(
                "funnel_harvest",
                f"Funnel {run}: harvest ~100 clinical needs (deterministic)",
                role="clinical_needs",
                priority=60,
                payload={"run": run, **(harvest_payload or {})},
                idempotency_key=f"{key}:harvest",
                max_attempts=2,
            )
        )
        return
    # concept tasks for selected needs (re-plannable after a re-selection: cancelled tasks are restored)
    pending_concepts = False
    import json as _json

    from ..db import now as _now
    from .research_loop import record_gate, screen_gate

    for need in ctx.db.all(
        "SELECT id, screen FROM needs WHERE run=? AND stage='selected' AND project_id IS NULL", (run,)
    ):
        k = f"{key}:concept:{need['id']}"
        if not _has(ctx, k):  # need-first: no solution is developed for a need that fails the screen gate
            ok, reasons = screen_gate(_json.loads(need["screen"] or "{}"))
            if not ctx.db.one("SELECT 1 FROM need_gates WHERE need_id=? AND gate='screen_gate'", (need["id"],)):
                record_gate(ctx, "screen_gate", ok, reasons, need_id=need["id"])
            if not ok:
                ctx.db.execute("UPDATE needs SET stage='gate_rejected', updated_at=? WHERE id=?", (_now(), need["id"]))
                continue
        row = ctx.db.one("SELECT id, status FROM tasks WHERE idempotency_key=?", (k,))
        if row is None:
            add(
                TaskSpec(
                    "concept_develop",
                    f"Develop concept for need {need['id']}",
                    role="clinical_needs",
                    priority=55,
                    payload={"run": run, "need_id": need["id"]},
                    idempotency_key=k,
                )
            )
            pending_concepts = True
        elif row["status"] == "cancelled":
            ctx.queue.set_status(row["id"], "pending", actor="research_director")
            pending_concepts = True
    if pending_concepts:
        return  # idempotent; runs before the activity gate so a batch is planned in one round
    gate = (
        "funnel_harvest",
        "funnel_screen",
        "concept_develop",
        "score_projects",
        "funnel_finalize",
        "feasibility_analysis",
        "funnel_advance",
    ) + (() if stop_after_scoring else ("cross_review",))
    if _active(ctx, gate):
        return
    n_longlist = ctx.db.scalar("SELECT count(*) FROM needs WHERE run=? AND stage!='pool'", (run,), 0)
    if n_longlist and not _has(ctx, f"{key}:screen"):
        add(
            TaskSpec(
                "funnel_screen",
                f"Funnel {run}: screen longlist to ~30, select ~10",
                role="clinical_needs",
                priority=58,
                payload={"run": run, **(screen_payload or {})},
                idempotency_key=f"{key}:screen",
            )
        )
        return
    concepts = [
        r["id"]
        for r in ctx.db.all(
            "SELECT p.id FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? "
            "AND p.funnel_stage='concept' AND p.score IS NULL ORDER BY p.id",
            (run,),
        )
    ]
    if concepts:
        for i in range(0, len(concepts), SCORE_BATCH):
            ids = concepts[i : i + SCORE_BATCH]
            add(
                TaskSpec(
                    "score_projects",
                    f"Funnel {run}: independent scoring of concepts {ids}",
                    role="scientific_critic",
                    priority=54,
                    payload={"project_ids": ids},
                    idempotency_key=f"{key}:score:{','.join(map(str, ids))}",
                )
            )
        return
    if stop_after_scoring:
        return
    n_scored = ctx.db.scalar(
        "SELECT count(*) FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? AND "
        "p.funnel_stage='concept' AND p.score IS NOT NULL",
        (run,),
        0,
    )
    if n_scored and not _has(ctx, f"{key}:finalize"):
        add(
            TaskSpec(
                "funnel_finalize",
                f"Funnel {run}: choose 3-5 finalists",
                role="research_director",
                priority=53,
                payload={"run": run},
                idempotency_key=f"{key}:finalize",
            )
        )
        return
    n_final = ctx.db.scalar(
        "SELECT count(*) FROM projects p JOIN needs n ON n.id=p.need_id WHERE n.run=? AND p.funnel_stage='finalist'",
        (run,),
        0,
    )
    if n_final and _has(ctx, f"{key}:finalize") and not _has(ctx, f"{key}:advance"):
        add(
            TaskSpec(
                "funnel_advance",
                f"Funnel {run}: recommend 1-2 projects for prototyping",
                role="research_director",
                priority=52,
                payload={"run": run},
                idempotency_key=f"{key}:advance",
            )
        )


def director_plan(ctx: Context, task: Task) -> dict[str, Any]:
    created = plan_next(ctx, int(task.payload.get("max_new", 3)), parent_id=task.id)
    return {"enqueued": created}
