"""Task-kind -> handler registry. Roles are configurable workflows, not long-running processes."""

from __future__ import annotations

from typing import Any

from ..db import dumps, now
from ..scheduler import Context, Handler, PermanentTaskError
from ..task_queue import Task
from .campaign import campaign_compare, deep_dossier, engineering_compute
from .common import call_model
from .competition import competition_requirements
from .director import director_plan
from .evaluation import discover_opportunities, score_projects
from .funnel import (
    concept_develop,
    feasibility_analysis,
    funnel_advance,
    funnel_finalize,
    funnel_harvest,
    funnel_screen,
)
from .reporting import daily_report, weekly_report
from .research import extract_evidence, literature_search, verify_citations
from .research_loop import experiment_analysis, experiment_design, experiment_run
from .review import cross_review


def llm_task(ctx: Context, task: Task) -> dict[str, Any]:
    """Generic role task. payload: {prompt, schema?, project_id?}. Output is stored as a model_hypothesis
    finding when `record` is true - never as verified evidence."""
    prompt = task.payload.get("prompt")
    if not prompt:
        raise PermanentTaskError("payload.prompt required")
    out = call_model(ctx, task, prompt, schema=task.payload.get("schema"), checkpoint="llm")
    if task.payload.get("record"):
        ctx.db.execute(
            "INSERT INTO findings(project_id,task_id,statement,evidence_level,provider,created_at) VALUES(?,?,?,?,?,?)",
            (
                task.project_id,
                task.id,
                (out.result.text or dumps(out.result.data))[:4000],
                "model_hypothesis",
                out.provider,
                now(),
            ),
        )
    return {"provider": out.provider, "text": out.result.text[:20000], "data": out.result.data}


def echo_task(ctx: Context, task: Task) -> dict[str, Any]:
    """Local no-model task used for smoke tests and recovery drills."""
    if task.payload.get("fail_times", 0) > task.attempts:
        raise RuntimeError(f"induced failure {task.attempts + 1}")
    if task.payload.get("permanent_fail"):
        raise PermanentTaskError("induced permanent failure")
    return {"echo": task.payload.get("message", "")}


HANDLERS: dict[str, Handler] = {
    "llm": llm_task,
    "echo": echo_task,
    "literature_search": literature_search,
    "verify_citations": verify_citations,
    "extract_evidence": extract_evidence,
    "opportunity_discovery": discover_opportunities,
    "score_projects": score_projects,
    "cross_review": cross_review,
    "competition_requirements": competition_requirements,
    "director_plan": director_plan,
    "daily_report": daily_report,
    "weekly_report": weekly_report,
    "funnel_harvest": funnel_harvest,
    "funnel_screen": funnel_screen,
    "concept_develop": concept_develop,
    "funnel_finalize": funnel_finalize,
    "feasibility_analysis": feasibility_analysis,
    "funnel_advance": funnel_advance,
    "deep_dossier": deep_dossier,
    "campaign_compare": campaign_compare,
    "engineering_compute": engineering_compute,
    "experiment_design": experiment_design,
    "experiment_run": experiment_run,
    "experiment_analysis": experiment_analysis,
}
