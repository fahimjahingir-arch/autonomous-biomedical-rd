"""Iterative, experiment-driven research loop (director brief, 2026-12-12 evening).

Per project, instead of the fixed v1 -> review -> v2 -> compare -> compute sequence:

    critical assumptions (ranked) -> value-of-information choice -> PREREGISTERED experiment (hypothesis, comparator,
    parameter sources, success/failure criteria, measurement uncertainty, decision implications) -> isolated execution
    -> deterministic criteria check + INDEPENDENT model analysis -> outcome (supported / contradicted / inconclusive)
    -> decision (follow-up at higher fidelity, redesign to a challenger architecture, termination proposal, escalation)
    -> persistent updates (assumptions, requirements, design decisions, artifacts, scores) -> next action.

Bounded: per-project and per-assumption experiment caps, one open loop task per project, every model call through
the gateway budgets, bench/clinical work escalated to the director (equipment, clinical access, spending).
Simulated results are engineering estimates, never clinical validation.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from ..db import dumps, loads, now
from ..gateway import ContextItem
from ..models import TaskSpec
from ..scheduler import Context, PermanentTaskError, RetryableTaskError
from ..task_queue import Task
from .common import call_model

FIDELITY = ["analytical", "computational", "sensitivity", "bench", "clinical"]
EXECUTABLE = {"analytical", "computational", "sensitivity"}  # run in the OS sandbox; bench/clinical need humans
COST_DAYS = {"analytical": 0.5, "computational": 1, "sensitivity": 1.5, "bench": 5, "clinical": 20}
MAX_EXPERIMENTS_PER_PROJECT = 6
MAX_PER_ASSUMPTION = 3
LOOP_KINDS = ("experiment_design", "experiment_run", "experiment_analysis", "deep_dossier", "cross_review")
OPS = {
    ">=": lambda a, b: a >= b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
}

CRITICAL_ASSUMPTIONS_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "required": ["statement", "importance", "uncertainty", "decision_if_false"],
        "properties": {
            "statement": {"type": "string"},
            "importance": {"type": "integer", "minimum": 1, "maximum": 5},
            "uncertainty": {"type": "string", "enum": ["low", "medium", "high"]},
            "criterion": {"type": "string"},
            "architecture": {"type": "string"},
            "discriminates": {"type": "boolean"},
            "how_to_test": {"type": "string"},
            "decision_if_false": {"type": "string"},
        },
    },
}
CRITICAL_ASSUMPTIONS_INSTRUCTIONS = (
    "critical_assumptions (MANDATORY): the assumptions this concept depends on, ranked by importance (5 = the concept "
    "fails if false). Include need-level assumptions (is the problem real, frequent, consequential, inadequately solved?) "
    "and mechanism-level ones for the selected architecture. For each: uncertainty, the opportunity criterion it bears on, "
    "the architecture it belongs to, whether its answer discriminates between competing architectures, the cheapest "
    "decisive test, and what you would decide if it were false. Prefer few, decision-relevant assumptions."
)

CRITERION = {
    "type": "object",
    "required": ["metric", "op", "threshold"],
    "properties": {
        "metric": {"type": "string"},
        "op": {"type": "string", "enum": list(OPS)},
        "threshold": {"type": "number"},
    },
}
PREREG_SCHEMA = {
    "type": "object",
    "required": [
        "hypothesis",
        "comparator",
        "parameters",
        "success_criteria",
        "failure_criteria",
        "measurement_uncertainty",
        "decision_implications",
        "method",
    ],
    "properties": {
        "hypothesis": {"type": "string"},
        "comparator": {"type": "string"},
        "parameters": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "value", "source"],
                "properties": {"name": {"type": "string"}, "value": {"type": "string"}, "source": {"type": "string"}},
            },
        },
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "success_criteria": {"type": "array", "minItems": 1, "items": CRITERION},
        "failure_criteria": {"type": "array", "minItems": 1, "items": CRITERION},
        "measurement_uncertainty": {"type": "string"},
        "decision_implications": {
            "type": "object",
            "required": ["if_supported", "if_contradicted", "if_inconclusive"],
            "properties": {
                "if_supported": {"type": "string"},
                "if_contradicted": {"type": "string"},
                "if_inconclusive": {"type": "string"},
            },
        },
        "method": {"type": "string"},
        "script": {"type": "string"},
        "bench_protocol": {"type": "string"},
        "bill_of_materials": {"type": "array", "items": {"type": "string"}},
    },
}
ANALYSIS_SCHEMA = {
    "type": "object",
    "required": ["outcome", "interpretation", "threats_to_validity", "architecture_implication"],
    "properties": {
        "outcome": {"type": "string", "enum": ["supported", "contradicted", "inconclusive"]},
        "interpretation": {"type": "string"},
        "threats_to_validity": {"type": "array", "items": {"type": "string"}},
        "requirement_updates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["requirement", "target", "basis"],
                "properties": {
                    "requirement": {"type": "string"},
                    "target": {"type": "string"},
                    "basis": {"type": "string"},
                },
            },
        },
        "architecture_implication": {"type": "string", "enum": ["keep", "revise", "switch", "abandon"]},
        "follow_up_question": {"type": "string"},
    },
}


# --- persistent assumptions ---------------------------------------------------------------------------------
def store_assumptions(ctx, pid: int, items: list[dict], source: str) -> list[int]:
    """Upsert a dossier's ranked critical assumptions (by statement); assumptions already resolved keep their status."""
    ids = []
    for a in items or []:
        row = ctx.db.one("SELECT id FROM assumptions WHERE project_id=? AND statement=?", (pid, a["statement"][:1000]))
        vals = (
            int(a.get("importance", 3)),
            a.get("uncertainty"),
            a.get("criterion"),
            a.get("architecture"),
            int(bool(a.get("discriminates"))),
            a.get("decision_if_false"),
            a.get("how_to_test"),
            source,
            now(),
        )
        if row:
            ctx.db.execute(
                "UPDATE assumptions SET importance=?, uncertainty=?, criterion=?, architecture=?, discriminates=?, "
                "decision_if_false=?, validation_plan=?, source=?, updated_at=? WHERE id=?",
                vals + (row["id"],),
            )
            ids.append(row["id"])
        else:
            ids.append(
                int(
                    ctx.db.execute(
                        "INSERT INTO assumptions(project_id,statement,status,importance,uncertainty,criterion,architecture,discriminates,"
                        "decision_if_false,validation_plan,source,created_at,updated_at) VALUES(?,?,'open',?,?,?,?,?,?,?,?,?,?)",
                        (pid, a["statement"][:1000]) + vals[:-1] + (now(), now()),
                    ).lastrowid
                )
            )
    return ids


def ranked_assumptions(ctx, pid: int, status: str | None = "open") -> list[dict]:
    rows = ctx.db.all(
        "SELECT * FROM assumptions WHERE project_id=?" + (" AND status=?" if status else ""),
        (pid, status) if status else (pid,),
    )
    unc = {"high": 3, "medium": 2, "low": 1}
    return sorted(
        [dict(r) for r in rows], key=lambda r: (-(r["importance"] or 0), -unc.get(r["uncertainty"] or "", 0), r["id"])
    )


# --- value of information --------------------------------------------------------------------------------------
def deadline_days(ctx) -> float:
    st = loads(ctx.db.get_state("campaign") or "{}", {}) or {}
    return float(
        st.get("deadline_days", max(0.0, (time.mktime((2027, 2, 1, 0, 0, 0, 0, 0, -1)) - time.time()) / 86400))
    )


def _attempts(ctx, aid: int) -> list[dict]:
    return [
        dict(r)
        for r in ctx.db.all(
            "SELECT id, fidelity, outcome, status FROM experiments WHERE assumption_id=? ORDER BY id", (aid,)
        )
    ]


def next_fidelity(ctx, aid: int) -> str:
    """Start computational; a supported result moves one rung up (more informative); inconclusive repeats the rung."""
    done = [e for e in _attempts(ctx, aid) if e["outcome"]]
    if not done:
        return "computational"
    last = done[-1]
    i = FIDELITY.index(last["fidelity"]) if last["fidelity"] in FIDELITY else 1
    return FIDELITY[min(i + 1, len(FIDELITY) - 1)] if last["outcome"] == "supported" else FIDELITY[i]


def voi(ctx, a: dict, fidelity: str, n_arch: int, days_left: float) -> dict:
    """Transparent value of information for testing assumption `a` at `fidelity`:
    importance x P(result changes a decision) x discrimination x deadline relevance / cost."""
    importance = (a["importance"] or 3) / 5
    p_change = {"high": 0.6, "medium": 0.35, "low": 0.1}.get(a["uncertainty"] or "medium", 0.35) * (
        1.0 if (a["importance"] or 0) >= 4 else 0.6
    )
    discrimination = 1.0 if (a.get("discriminates") and n_arch > 1) else 0.6
    cost = COST_DAYS[fidelity]
    relevance = 1.0 if days_left - cost > 7 else 0.3
    value = round(100 * importance * p_change * discrimination * relevance / (1 + cost / 2), 2)
    return {
        "voi": value,
        "importance": importance,
        "p_change_decision": round(p_change, 3),
        "discrimination": discrimination,
        "cost_days": cost,
        "deadline_relevance": relevance,
        "fidelity": fidelity,
        "needs_human": fidelity not in EXECUTABLE,
    }


def latest_data(ctx, pid: int) -> tuple[int, dict]:
    d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)) or "{}", {}) or {}
    deep = d.get("deep") or {}
    if not deep:
        return 0, {}
    v = max(deep, key=int)
    return int(v), deep[v]["data"]


def candidate_actions(ctx, pid: int) -> list[dict]:
    v, data = latest_data(ctx, pid)
    n_arch = len([a for a in data.get("solution_architectures", []) if a.get("status") != "rejected"])
    days = deadline_days(ctx)
    out = []
    for a in ranked_assumptions(ctx, pid):
        if len(_attempts(ctx, a["id"])) >= MAX_PER_ASSUMPTION:
            continue
        fid = next_fidelity(ctx, a["id"])
        comp = voi(ctx, a, fid, n_arch, days)
        out.append(
            {
                "action": "escalate" if comp["needs_human"] else "design_experiment",
                "target": f"assumption:{a['id']}",
                "assumption": a,
                **comp,
            }
        )
    return sorted(out, key=lambda x: (-x["voi"], x["cost_days"]))


# --- need-first gates -------------------------------------------------------------------------------------------
def screen_gate(rating: dict | None) -> tuple[bool, list[str]]:
    """Before any concept (solution) is developed: the screened need must be significant, poorly handled today and
    specific. Ratings are model screening judgements; the gate only stops investment, it never creates evidence."""
    r = rating or {}
    reasons = [
        f"{k} {r.get(k)} < 3"
        for k in ("clinical_significance", "solution_limitations", "specificity")
        if (r.get(k) or 0) < 3
    ]
    return not reasons, reasons or ["significant, inadequately solved, specific"]


def need_established(data: dict) -> tuple[str, list[str]]:
    """After the first dossier: is the problem established before experiments are invested?
    Returns ('pass' | 'not_established' | 'already_solved', reasons)."""
    nv = data.get("need_validation") or {}
    verified = {k for k, cl in nv.items() for c in cl or [] if c.get("status") == "verified"}
    missing = []
    if not verified & {"who", "where_when"}:
        missing.append("no verified population/workflow")
    if not verified & {"frequency", "consequences"}:
        missing.append("no verified frequency or consequence")
    if not (verified | {k for k, cl in nv.items() if cl}) & {
        "standard_of_care",
        "existing_solutions",
        "why_insufficient",
    }:
        missing.append("current practice not described")
    alts = data.get("closest_alternatives") or []
    if (
        alts
        and all(a.get("adequately_solves") for a in alts if "adequately_solves" in a)
        and any("adequately_solves" in a for a in alts)
    ):
        return "already_solved", ["an existing alternative adequately solves the need"]
    return ("pass", ["need established"]) if len(missing) <= 1 else ("not_established", missing)


def record_gate(
    ctx, gate: str, passed: bool, reasons: list[str], need_id: int | None = None, pid: int | None = None
) -> None:
    ctx.db.execute(
        "INSERT INTO need_gates(need_id,project_id,gate,passed,reasons,created_at) VALUES(?,?,?,?,?,?)",
        (need_id, pid, gate, int(passed), dumps(reasons), now()),
    )


# --- artifacts ---------------------------------------------------------------------------------------------------
def save_artifact(
    ctx,
    pid: int,
    kind: str,
    content: str,
    summary: str,
    origin: str,
    experiment_id: int | None = None,
    ext: str = "json",
) -> int | None:
    """Versioned artifact; a new version only when the content changed (sha256)."""
    sha = hashlib.sha256(content.encode()).hexdigest()
    last = ctx.db.one(
        "SELECT version, sha256 FROM artifacts WHERE project_id=? AND kind=? ORDER BY version DESC LIMIT 1", (pid, kind)
    )
    if last and last["sha256"] == sha:
        return None
    ver = (last["version"] + 1) if last else 1
    d = ctx.settings.root / "prototypes" / "campaign" / f"project_{pid}" / "artifacts"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{kind}_v{ver}.{ext}"
    path.write_text(content)
    return int(
        ctx.db.execute(
            "INSERT INTO artifacts(project_id,kind,version,path,sha256,summary,experiment_id,origin,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                pid,
                kind,
                ver,
                str(path.relative_to(ctx.settings.root)),
                sha,
                summary[:500],
                experiment_id,
                origin,
                now(),
            ),
        ).lastrowid
    )


def artifacts_from_dossier(ctx, pid: int, version: int, data: dict) -> None:
    origin = f"dossier_v{version}"
    if data.get("engineering_requirements"):
        save_artifact(
            ctx,
            pid,
            "requirements",
            json.dumps(data["engineering_requirements"], indent=1),
            f"{len(data['engineering_requirements'])} quantitative requirements",
            origin,
        )
    if data.get("materials_and_components"):
        save_artifact(
            ctx, pid, "bom", json.dumps(data["materials_and_components"], indent=1), "materials and components", origin
        )
    if data.get("failure_modes"):
        save_artifact(
            ctx,
            pid,
            "fmea",
            json.dumps(data["failure_modes"], indent=1),
            f"{len(data['failure_modes'])} failure modes",
            origin,
        )
    if data.get("solution_architectures"):
        save_artifact(
            ctx,
            pid,
            "architecture",
            json.dumps(data["solution_architectures"], indent=1),
            "selected: "
            + ", ".join(a["name"] for a in data["solution_architectures"] if a.get("status") == "selected"),
            origin,
        )


# --- handlers ----------------------------------------------------------------------------------------------------
def _exp_dir(ctx, pid: int, eid: int) -> Path:
    p = ctx.settings.root / "prototypes" / "campaign" / f"project_{pid}" / f"exp_{eid}"
    p.mkdir(parents=True, exist_ok=True)
    return p


def experiment_design(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {project_id, assumption_id, fidelity, parent_id?}. One model call writes a PREREGISTRATION (and, for
    executable fidelity levels, the analysis script). It is validated and frozen (sha256) before any execution."""
    from ..sandbox import check_script

    p = task.payload
    pid, aid, fid = int(p["project_id"]), int(p["assumption_id"]), p.get("fidelity", "computational")
    a = ctx.db.one("SELECT * FROM assumptions WHERE id=?", (aid,))
    if a is None:
        raise PermanentTaskError(f"assumption {aid} not found")
    v, data = latest_data(ctx, pid)
    parent = (
        ctx.db.one("SELECT preregistration, outcome, analysis, results FROM experiments WHERE id=?", (p["parent_id"],))
        if p.get("parent_id")
        else None
    )
    sel = [x for x in data.get("solution_architectures", []) if x.get("status") == "selected"]
    ctx_txt = dumps(
        {
            "assumption": dict(a),
            "selected_architecture": sel[:1],
            "engineering_requirements": data.get("engineering_requirements"),
            "computational_model_spec": data.get("computational_model_spec"),
            "closest_alternatives": [(x.get("name"), x.get("kind")) for x in data.get("closest_alternatives", [])][:6],
        }
    )[:12000]
    items = [
        ContextItem(
            "loop", "PROJECT CONTEXT (model-generated dossier excerpts):\n" + ctx_txt, source="summary", essential=True
        )
    ]
    if parent:
        items.append(
            ContextItem(
                "parent",
                "PREVIOUS EXPERIMENT ON THIS ASSUMPTION (design it to be MORE informative: tighter "
                "criteria, worst-case parameters, or the next fidelity level):\n" + dumps(dict(parent))[:6000],
                source="summary",
                essential=True,
            )
        )
    executable = fid in EXECUTABLE
    prompt = (
        f"Design ONE {fid} experiment that tests this assumption as cheaply and decisively as possible: "
        f'"{a["statement"]}". Everything you need is in this prompt; do not run commands. PREREGISTER before execution: '
        "hypothesis; the relevant existing comparator (current practice or the closest device, never a straw man); every "
        "parameter with its source or 'ASSUMED'; machine-checkable success_criteria and failure_criteria as "
        "{metric, op, threshold} where metric is a key path in results.json (e.g. outputs.margin_N); measurement "
        "uncertainty; decision implications for supported / contradicted / inconclusive. "
        + (
            "Also write `script`: one self-contained deterministic Python 3 script (imports only math, statistics, json, "
            "itertools, functools, random, numpy, scipy; no file paths except plain names; no network/os/sys/subprocess/eval) "
            "that writes results.json containing every metric named in the criteria, and prints a short summary. "
            if executable
            else "This needs a physical bench (or clinical) setting: write `bench_protocol` (setup, steps, measurements, "
            "sample size with justification) and `bill_of_materials`; it will be escalated to the director, not run. "
        )
        + "A simulation or bench test is an engineering estimate, not clinical validation."
    )
    out = call_model(
        ctx,
        task,
        prompt,
        items=items,
        schema=PREREG_SCHEMA,
        role="computational_experimentation",
        checkpoint=f"design:{aid}:{fid}",
    )
    pre = out.result.data
    problems = []
    if executable and not pre.get("script"):
        problems.append("no script for an executable fidelity level")
    if executable and pre.get("script"):
        problems += check_script(pre["script"])
    if not pre.get("comparator", "").strip():
        problems.append("no comparator")
    if problems:
        raise RetryableTaskError("invalid preregistration: " + "; ".join(problems)[:300])
    script = pre.pop("script", None)
    if not executable:
        script = None  # bench/clinical work is never replaced by a simulation script
    pre.update(
        {
            "fidelity": fid,
            "assumption": a["statement"],
            "preregistered_at": now(),
            "designed_by": out.provider,
            "script_sha256": hashlib.sha256(script.encode()).hexdigest() if script else None,
        }
    )
    with ctx.db.tx():
        eid = int(
            ctx.db.execute(
                "INSERT INTO experiments(project_id,name,hypothesis,method,params,status,created_at,updated_at,preregistration,fidelity,"
                "assumption_id,parent_id,architecture) VALUES(?,?,?,?,?,'planned',?,?,?,?,?,?,?)",
                (
                    pid,
                    f"{'Computational' if executable else 'Bench'} ({fid}): {a['statement'][:150]}",
                    pre["hypothesis"][:1000],
                    pre["method"][:1000],
                    dumps(pre["parameters"]),
                    now(),
                    now(),
                    dumps(pre),
                    fid,
                    aid,
                    p.get("parent_id"),
                    a["architecture"],
                ),
            ).lastrowid
        )
    d = _exp_dir(ctx, pid, eid)
    (d / "preregistration.json").write_text(json.dumps(pre, indent=1))
    if script:
        (d / "model.py").write_text(script)
        ctx.db.execute(
            "UPDATE experiments SET code_path=? WHERE id=?", (str((d / "model.py").relative_to(ctx.settings.root)), eid)
        )
        save_artifact(
            ctx, pid, "model", script, f"experiment {eid}: {pre['hypothesis'][:200]}", f"experiment:{eid}", eid, "py"
        )
    else:
        save_artifact(
            ctx,
            pid,
            "bench_protocol",
            pre.get("bench_protocol") or pre["method"],
            f"experiment {eid}",
            f"experiment:{eid}",
            eid,
            "md",
        )
        if pre.get("bill_of_materials"):
            save_artifact(
                ctx,
                pid,
                "bom",
                json.dumps(pre["bill_of_materials"], indent=1),
                f"experiment {eid} BOM",
                f"experiment:{eid}",
                eid,
            )
    return {
        "project_id": pid,
        "experiment_id": eid,
        "fidelity": fid,
        "designed_by": out.provider,
        "deliverable": {"status": "validated", "note": "preregistration complete and frozen before execution"},
    }


def get_path(obj: Any, path: str) -> Any:
    for part in re.split(r"[./]", path):
        if isinstance(obj, dict) and part in obj:
            obj = obj[part]
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


def evaluate_criteria(pre: dict, results: dict | None) -> dict:
    """Deterministic outcome from the PREREGISTERED criteria: contradicted if any failure criterion holds; supported if
    every success criterion holds; otherwise (or if a metric is missing) inconclusive."""
    if results is None:
        return {"outcome": "inconclusive", "evaluable": False, "detail": "no valid results"}

    def check(c):
        val = get_path(results, c["metric"])
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        return OPS[c["op"]](float(val), float(c["threshold"]))

    fail = [check(c) for c in pre.get("failure_criteria", [])]
    succ = [check(c) for c in pre.get("success_criteria", [])]
    evaluable = None not in fail + succ
    if any(f is True for f in fail):
        outcome = "contradicted"
    elif succ and all(s is True for s in succ):
        outcome = "supported"
    else:
        outcome = "inconclusive"
    return {"outcome": outcome, "evaluable": evaluable, "failure_checks": fail, "success_checks": succ}


def experiment_run(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {experiment_id}. Deterministic: executes the frozen script in the OS sandbox (fresh run directory) and
    checks the preregistered criteria. Bench/clinical experiments are escalated, never simulated."""
    from ..sandbox import run_sandboxed, validate_results

    eid = int(task.payload["experiment_id"])
    e = ctx.db.one("SELECT * FROM experiments WHERE id=?", (eid,))
    pre = loads(e["preregistration"], {}) or {}
    pid = e["project_id"]
    if e["fidelity"] not in EXECUTABLE:
        escalate(
            ctx,
            pid,
            f"Experiment {eid} ({e['fidelity']}) needs physical equipment or clinical access: "
            f"{pre.get('hypothesis', '')[:200]}. Protocol and BOM are versioned artifacts.",
            eid,
        )
        return {
            "experiment_id": eid,
            "escalated": True,
            "deliverable": {"status": "blocked", "note": "needs human resources"},
        }
    d = _exp_dir(ctx, pid, eid)
    script = (d / "model.py").read_text()
    if hashlib.sha256(script.encode()).hexdigest() != pre.get("script_sha256"):
        raise PermanentTaskError("script differs from the preregistered version")
    run = run_sandboxed(ctx.settings.root, d)
    valid, why, results = validate_results(run)
    check = evaluate_criteria(pre, results if valid else None)
    status = "completed" if valid else "failed"
    ctx.db.execute(
        "UPDATE experiments SET status=?, validated=?, validation=?, results=?, updated_at=? WHERE id=?",
        (
            status,
            int(valid),
            why[:500],
            dumps(
                {
                    "results_json": results if valid else None,
                    "criteria_check": check,
                    "stdout_tail": run.get("stdout", "")[-2000:],
                    "run_dir": run.get("run_dir"),
                    "status": run.get("status"),
                }
            ),
            now(),
            eid,
        ),
    )
    return {
        "experiment_id": eid,
        "valid": valid,
        "criteria_check": check,
        "deliverable": {
            "status": "validated"
            if valid
            else ("blocked" if run.get("status") == "isolation_unavailable" else "invalid"),
            "note": why,
        },
    }


def experiment_analysis(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {experiment_id, designer}. Independent analysis by the OTHER model, then the deterministic decision.
    When the preregistered criteria are machine-evaluable, they decide the outcome; the model's reading is recorded
    (and a disagreement is flagged), it cannot overrule the preregistration."""
    eid = int(task.payload["experiment_id"])
    e = ctx.db.one("SELECT * FROM experiments WHERE id=?", (eid,))
    pre, res = loads(e["preregistration"], {}) or {}, loads(e["results"], {}) or {}
    material = dumps(
        {
            "preregistration": pre,
            "status": e["status"],
            "validation": e["validation"],
            "results_json": res.get("results_json"),
            "criteria_check": res.get("criteria_check"),
            "stdout_tail": (res.get("stdout_tail") or "")[-1500:],
        }
    )[:20000]
    prompt = (
        "Independently analyse this preregistered experiment. Another model designed it; do not assume it is right. "
        "Classify the outcome against the PREREGISTERED criteria only (supported / contradicted / inconclusive), list "
        "threats to validity (parameter sources, model simplifications, comparator), any engineering requirement that "
        "should change, and the implication for the architecture. A simulation is not clinical validation."
    )
    out = call_model(
        ctx,
        task,
        prompt,
        items=[ContextItem("experiment", material, source="summary", essential=True)],
        schema=ANALYSIS_SCHEMA,
        role="scientific_critic",
        exclude=task.payload.get("designer"),
        allow_fallback=True,
        checkpoint=f"analysis:{eid}",
    )
    an = out.result.data
    check = res.get("criteria_check") or evaluate_criteria(pre, res.get("results_json"))
    final = (
        check["outcome"]
        if check.get("evaluable")
        else (an["outcome"] if e["status"] == "completed" else "inconclusive")
    )
    analysis = {
        "deterministic": check,
        "independent": an,
        "analyst": out.provider,
        "final_outcome": final,
        "disagreement": check.get("evaluable") and an["outcome"] != check["outcome"],
    }
    ctx.db.execute(
        "UPDATE experiments SET outcome=?, analysis=?, updated_at=? WHERE id=?", (final, dumps(analysis), now(), eid)
    )
    decision = apply_outcome(ctx, eid)
    return {
        "experiment_id": eid,
        "outcome": final,
        "analyst": out.provider,
        "decision": decision,
        "deliverable": {
            "status": "validated",
            "note": f"outcome {final} ({'preregistered criteria' if check.get('evaluable') else 'analyst'})",
        },
    }


# --- decisions after an outcome ------------------------------------------------------------------------------------
def design_decision(
    ctx, pid: int, kind: str, decision: str, rationale: str, eid: int | None, alternatives: Any = None
) -> int:
    return int(
        ctx.db.execute(
            "INSERT INTO design_decisions(project_id,decision,rationale,alternatives,decided_by,created_at,kind,"
            "experiment_id) VALUES(?,?,?,?,?,?,?,?)",
            (
                pid,
                decision[:1000],
                rationale[:2000],
                dumps(alternatives) if alternatives else None,
                "research_loop",
                now(),
                kind,
                eid,
            ),
        ).lastrowid
    )


def escalate(ctx, pid: int, text: str, eid: int | None = None) -> None:
    key = f"loop:escalate:{pid}:{eid}"
    ctx.db.execute(
        "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
        ("director_decision", f"P{pid}: {text}"[:1500], key, now()),
    )
    if not ctx.db.one(
        "SELECT 1 FROM design_decisions WHERE project_id=? AND kind='escalation' AND experiment_id IS ?", (pid, eid)
    ):
        design_decision(ctx, pid, "escalation", "escalated to the director", text, eid)


def apply_outcome(ctx, eid: int) -> dict:
    """Turn an outcome into persistent state and the next research step:
    supported -> assumption validated, follow-up at the next fidelity (more informative) or the next assumption;
    contradicted & critical -> switch to an untested challenger architecture (dossier revision) or propose termination;
    contradicted & non-critical -> requirement revision; inconclusive -> bounded follow-up, then escalation."""
    from . import assessment as A
    from . import strategy as S

    e = dict(ctx.db.one("SELECT * FROM experiments WHERE id=?", (eid,)))
    pid, aid, outcome = e["project_id"], e["assumption_id"], e["outcome"]
    a = dict(ctx.db.one("SELECT * FROM assumptions WHERE id=?", (aid,)))
    an = loads(e["analysis"], {}) or {}
    ind = an.get("independent") or {}
    status = {"supported": "validated", "contradicted": "refuted"}.get(outcome, "open")
    ev = (loads(a["evidence"], []) if a["evidence"] and a["evidence"].startswith("[") else []) + [
        {"experiment": eid, "outcome": outcome, "fidelity": e["fidelity"], "at": now()}
    ]
    ctx.db.execute(
        "UPDATE assumptions SET status=?, evidence=?, updated_at=? WHERE id=?", (status, dumps(ev), now(), aid)
    )
    if ind.get("requirement_updates"):
        _, data = latest_data(ctx, pid)
        reqs = {r["requirement"]: r for r in data.get("engineering_requirements", [])}
        for r in ind["requirement_updates"]:
            reqs[r["requirement"]] = r | {"basis": f"{r['basis']} (experiment {eid}, {outcome})"}
        save_artifact(
            ctx,
            pid,
            "requirements",
            json.dumps(list(reqs.values()), indent=1),
            f"updated after experiment {eid} ({outcome})",
            f"experiment:{eid}",
            eid,
        )
        design_decision(
            ctx,
            pid,
            "requirement_update",
            f"{len(ind['requirement_updates'])} requirement(s) updated",
            f"experiment {eid} {outcome}",
            eid,
            ind["requirement_updates"],
        )
    result: dict[str, Any] = {"outcome": outcome, "assumption_status": status}
    pre = loads(e["preregistration"], {}) or {}
    if outcome == "supported":
        fid_next = next_fidelity(ctx, aid)
        if (
            FIDELITY.index(fid_next) > FIDELITY.index(e["fidelity"] or "computational")
            and len(_attempts(ctx, aid)) < MAX_PER_ASSUMPTION
        ):
            design_decision(
                ctx,
                pid,
                "follow_up",
                f"follow-up on assumption {aid} at {fid_next}",
                f"supported at {e['fidelity']}; {pre.get('decision_implications', {}).get('if_supported', '')} "
                f"A {fid_next} test is more informative (closer to real conditions).",
                eid,
            )
            result["next"] = enqueue_design(ctx, pid, aid, fid_next, parent_id=eid)
        else:
            result["next"] = "next assumption by value of information"
    elif outcome == "contradicted":
        if (a["importance"] or 0) >= 4:
            _, data = latest_data(ctx, pid)
            tried = {
                r["architecture"]
                for r in ctx.db.all(
                    "SELECT architecture FROM experiments WHERE project_id=? AND outcome='contradicted'", (pid,)
                )
            }
            challengers = [
                x
                for x in data.get("solution_architectures", [])
                if x.get("status") == "challenger" and x["name"] not in tried
            ]
            if a["architecture"] and challengers:
                new = challengers[0]["name"]
                design_decision(
                    ctx,
                    pid,
                    "architecture_switch",
                    f"switch from {a['architecture']} to {new}",
                    f"critical assumption contradicted by experiment {eid}: {a['statement'][:300]}. "
                    f"{pre.get('decision_implications', {}).get('if_contradicted', '')}",
                    eid,
                    [x["name"] for x in challengers],
                )
                ctx.db.execute(
                    "UPDATE assumptions SET status='abandoned', updated_at=? WHERE project_id=? AND architecture=? AND status='open'",
                    (now(), pid, a["architecture"]),
                )
                result["next"] = enqueue_revision(
                    ctx,
                    pid,
                    f"Experiment {eid} CONTRADICTED the critical assumption '{a['statement']}' "
                    f"of architecture {a['architecture']}. Mark it rejected, select the challenger "
                    f"'{new}' (or justify another), and give its critical assumptions.",
                    eid,
                )
                result["redesign"] = new
            else:
                did = S.record_decision(
                    ctx,
                    pid,
                    "terminate",
                    f"Critical assumption contradicted by preregistered experiment {eid} "
                    f"with no untested alternative architecture: {a['statement'][:300]}",
                    {"experiment": eid, "outcome": outcome, "assumption": aid, "verified_citation_ids": []},
                    source=f"experiment:{eid}",
                    conditions="reopen only with evidence that invalidates the experiment's parameters",
                )
                design_decision(
                    ctx, pid, "termination", "termination proposed (director approval)", f"experiment {eid}", eid
                )
                result["decision_id"] = did
        else:
            design_decision(
                ctx,
                pid,
                "requirement_update",
                f"revise design around refuted assumption {aid}",
                f"non-critical assumption contradicted (experiment {eid})",
                eid,
            )
            result["next"] = enqueue_revision(
                ctx,
                pid,
                f"Experiment {eid} contradicted the non-critical assumption "
                f"'{a['statement']}'. Revise the requirements and design accordingly.",
                eid,
            )
    else:  # inconclusive
        if len(_attempts(ctx, aid)) < MAX_PER_ASSUMPTION:
            design_decision(
                ctx,
                pid,
                "follow_up",
                f"repeat assumption {aid} at {e['fidelity']} with reduced uncertainty",
                f"inconclusive (experiment {eid}): {pre.get('decision_implications', {}).get('if_inconclusive', '')}",
                eid,
            )
            result["next"] = enqueue_design(ctx, pid, aid, e["fidelity"] or "computational", parent_id=eid)
        else:
            escalate(
                ctx,
                pid,
                f"assumption '{a['statement'][:150]}' still inconclusive after {MAX_PER_ASSUMPTION} experiments",
                eid,
            )
    A.update_readiness(ctx, pid, f"experiment:{eid}")
    adjust_opportunity(ctx, pid, f"experiment:{eid}")
    return result


def enqueue_design(ctx, pid: int, aid: int, fid: str, parent_id: int | None = None) -> str | None:
    n = len(_attempts(ctx, aid))
    if n >= MAX_PER_ASSUMPTION or loop_budget_left(ctx, pid) <= 0:
        escalate(
            ctx,
            pid,
            f"experiment cap reached (assumption {aid} or project); director decides on further investment",
            parent_id,
        )
        return None
    if fid not in EXECUTABLE:
        pass  # still designed (protocol + BOM), then escalated at run time
    return ctx.queue.enqueue(
        TaskSpec(
            "experiment_design",
            f"Design {fid} experiment: P{pid} assumption {aid}",
            role="computational_experimentation",
            priority=52,
            payload={"project_id": pid, "assumption_id": aid, "fidelity": fid, "parent_id": parent_id},
            idempotency_key=f"loop:{pid}:design:{aid}:{n + 1}",
            project_id=pid,
            max_attempts=2,
        ),
        requested_by="research_loop",
    )


def enqueue_revision(ctx, pid: int, feedback: str, eid: int) -> str:
    v, _ = latest_data(ctx, pid)
    return ctx.queue.enqueue(
        TaskSpec(
            "deep_dossier",
            f"Redesign after experiment {eid}: project {pid}",
            role="biomedical_engineering",
            priority=53,
            payload={"project_id": pid, "version": v + 1, "experiment_feedback": feedback},
            idempotency_key=f"campaign:deep:{pid}:v{v + 1}",
            project_id=pid,
            max_attempts=2,
        ),
        requested_by="research_loop",
    )


def loop_budget_left(ctx, pid: int) -> int:
    st = loads(ctx.db.get_state("campaign") or "{}", {}) or {}
    cap = int(st.get("max_experiments_per_project", MAX_EXPERIMENTS_PER_PROJECT))
    return cap - ctx.db.scalar(
        "SELECT count(*) FROM experiments WHERE project_id=? AND preregistration IS NOT NULL", (pid,), 0
    )


def adjust_opportunity(ctx, pid: int, trigger: str) -> dict | None:
    """Experiments are evidence too: a contradicted assumption caps its opportunity criterion at 2 (now known, not
    uncertain); a validated, supported one lets an uncertain criterion count as inference (cap 4)."""
    from . import assessment as A

    base = A.latest_assessment(ctx, pid, "opportunity")
    if not base:
        return None
    det = json.loads(json.dumps(base["detail"]))
    for a in ctx.db.all(
        "SELECT criterion, status FROM assumptions WHERE project_id=? AND status IN ('validated','refuted') "
        "AND criterion IS NOT NULL",
        (pid,),
    ):
        c = det.get("criteria", {}).get(a["criterion"])
        if not c:
            continue
        if a["status"] == "refuted":
            c.update(score=min(c["score"], 2), uncertain=False, uncertainty="low", experiment_basis="contradicted")
        elif c.get("uncertain"):
            c.update(
                score=max(c["score"], min(4, c.get("claimed_score", c["score"]))),
                uncertain=False,
                uncertainty="medium",
                experiment_basis="supported",
            )
    total = sum(
        w * (det["criteria"][k]["score"] - 1) / 4
        for k, w in A.OPPORTUNITY_WEIGHTS.items()
        if k in det.get("criteria", {})
    )
    det.update(
        score=round(total, 2),
        method="opportunity-v2+experiments",
        uncertain_criteria=sum(1 for c in det["criteria"].values() if c.get("uncertain")),
    )
    if det["score"] != base["score"] or det["uncertain_criteria"] != base["detail"].get("uncertain_criteria"):
        A.record_assessment(ctx, pid, "opportunity", det, trigger)
    return det


# --- planner -------------------------------------------------------------------------------------------------------
def loop_capable(ctx, pid: int) -> bool:
    return (
        ctx.db.scalar("SELECT count(*) FROM assumptions WHERE project_id=? AND importance IS NOT NULL", (pid,), 0) > 0
    )


def plan_project(ctx, add, pid: int) -> str | None:
    """One bounded step for one project. Returns what was planned (or why nothing)."""
    from . import strategy as S

    if pid in S.blocked_projects(ctx):
        return "blocked"
    if ctx.db.one(
        f"SELECT 1 FROM tasks WHERE project_id=? AND kind IN ({','.join('?' * len(LOOP_KINDS))}) AND status IN "
        "('pending','running','awaiting_approval')",
        (pid, *LOOP_KINDS),
    ):
        return "busy"
    v, data = latest_data(ctx, pid)
    if not ctx.db.one(
        "SELECT 1 FROM need_gates WHERE project_id=? AND gate='need_established' AND reasons LIKE ?", (pid, f'%"v{v}"%')
    ):
        verdict, reasons = need_established(data)
        record_gate(ctx, "need_established", verdict == "pass", reasons + [f"v{v}"], pid=pid)
        if verdict != "pass":
            S.record_decision(
                ctx,
                pid,
                "terminate" if verdict == "already_solved" else "suspend",
                f"Need-first gate after dossier v{v}: {'; '.join(reasons)}",
                {"gate": verdict, "dossier_version": v, "verified_citation_ids": []},
                source=f"need_gate:{pid}:v{v}",
                conditions="reopen with verified frequency/consequence evidence",
            )
            return f"gate:{verdict}"
    for e in ctx.db.all(
        "SELECT id, fidelity FROM experiments WHERE project_id=? AND status='planned' AND preregistration IS NOT NULL",
        (pid,),
    ):
        if e["fidelity"] in EXECUTABLE:
            add(
                TaskSpec(
                    "experiment_run",
                    f"Run experiment {e['id']}: P{pid}",
                    priority=53,
                    payload={"experiment_id": e["id"]},
                    idempotency_key=f"loop:run:{e['id']}",
                    project_id=pid,
                    max_attempts=1,
                )
            )
            return f"run:{e['id']}"
        if not ctx.db.one("SELECT 1 FROM design_decisions WHERE kind='escalation' AND experiment_id=?", (e["id"],)):
            escalate(ctx, pid, f"bench/clinical experiment {e['id']} awaits equipment or clinical access", e["id"])
    for e in ctx.db.all(
        "SELECT id FROM experiments WHERE project_id=? AND status IN ('completed','failed') AND outcome IS NULL "
        "AND preregistration IS NOT NULL",
        (pid,),
    ):
        designer = (
            loads(ctx.db.scalar("SELECT preregistration FROM experiments WHERE id=?", (e["id"],)), {}) or {}
        ).get("designed_by")
        add(
            TaskSpec(
                "experiment_analysis",
                f"Independent analysis of experiment {e['id']}: P{pid}",
                role="scientific_critic",
                priority=53,
                payload={"experiment_id": e["id"], "designer": designer},
                idempotency_key=f"loop:analysis:{e['id']}",
                project_id=pid,
                max_attempts=2,
            )
        )
        return f"analyze:{e['id']}"
    if loop_budget_left(ctx, pid) <= 0:
        escalate(ctx, pid, "per-project experiment cap reached; director decides on further investment")
        return "capped"
    acts = candidate_actions(ctx, pid)
    for i, act in enumerate(acts[:5]):
        ctx.db.execute(
            "INSERT INTO research_actions(project_id,action,target,voi,components,status,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                pid,
                act["action"],
                act["target"],
                act["voi"],
                dumps(
                    {
                        k: act[k]
                        for k in (
                            "importance",
                            "p_change_decision",
                            "discrimination",
                            "cost_days",
                            "deadline_relevance",
                            "fidelity",
                        )
                    }
                ),
                "chosen" if i == 0 else "considered",
                now(),
            ),
        )
    if not acts:
        return "no open assumptions"
    top = acts[0]
    aid = top["assumption"]["id"]
    if top["action"] == "escalate":
        escalate(
            ctx,
            pid,
            f"highest-value next step is a {top['fidelity']} test of '{top['assumption']['statement'][:150]}' "
            "(needs equipment/clinical access)",
        )
    tid = enqueue_design(ctx, pid, aid, top["fidelity"], parent_id=None)
    return f"design:{aid}:{top['fidelity']}" if tid else "capped"


def project_value(ctx, pid: int) -> float:
    """Expected research value used for allocation: best available VOI scaled by the research opportunity."""
    from .assessment import latest_assessment

    acts = candidate_actions(ctx, pid)
    o = latest_assessment(ctx, pid, "opportunity")
    return round((acts[0]["voi"] if acts else 0) * (0.5 + (o["score"] / 100 if o else 0.25)), 2)


def allocation(ctx, pids: list[int], slots: int = 3) -> list[int]:
    """Concentrate on the most valuable projects while keeping diversity: every live project gets a turn when its
    measured share of recent invocations falls below 1/(2n); the rest of the slots go by expected research value."""
    if not pids:
        return []
    spent = measured_allocation(ctx, hours=24)["by_project"]
    total = sum(spent.values()) or 1
    floor = 1 / (2 * len(pids))
    starved = [p for p in pids if spent.get(p, 0) / total < floor]
    ranked = sorted(pids, key=lambda p: -project_value(ctx, p))
    order = list(dict.fromkeys(ranked[:1] + starved + ranked))
    return order[: max(slots, 1)]


def measured_allocation(ctx, hours: float = 24) -> dict:
    """Measured (not nominal) allocation: provider invocations and seconds per project and per task kind."""
    t = now() - hours * 3600
    rows = ctx.db.all(
        "SELECT t.project_id pid, t.kind, count(*) n, COALESCE(sum(e.duration_s),0) s FROM provider_executions e "
        "JOIN tasks t ON t.id=e.task_id WHERE e.started_at>=? GROUP BY t.project_id, t.kind",
        (t,),
    )
    by_p: dict[Any, int] = {}
    by_k: dict[str, int] = {}
    secs: dict[Any, float] = {}
    for r in rows:
        by_p[r["pid"]] = by_p.get(r["pid"], 0) + r["n"]
        by_k[r["kind"]] = by_k.get(r["kind"], 0) + r["n"]
        secs[r["pid"]] = secs.get(r["pid"], 0) + r["s"]
    return {
        "hours": hours,
        "by_project": by_p,
        "by_kind": by_k,
        "seconds_by_project": {k: round(v) for k, v in secs.items()},
    }


# --- strategic progress report --------------------------------------------------------------------------------------
def progress_md(ctx, since: float) -> list[str]:
    """Meaningful progress (uncertainties resolved, hypotheses tested, designs changed, readiness moved) separated
    from activity (tasks and calls)."""
    from .assessment import latest_assessment

    q = lambda sql, a=(): ctx.db.all(sql, a)
    out = ["## Strategic progress (what changed, not how much ran)"]
    res = q(
        "SELECT project_id, statement, status FROM assumptions WHERE status IN ('validated','refuted') AND updated_at>=?",
        (since,),
    )
    out.append(
        f"- Critical uncertainties resolved: {len(res)}"
        + "".join(f"\n  - P{r['project_id']} {r['status']}: {r['statement'][:150]}" for r in res[:10])
    )
    ex = q(
        "SELECT id, project_id, fidelity, outcome, hypothesis FROM experiments WHERE outcome IS NOT NULL AND updated_at>=?",
        (since,),
    )
    out.append(
        f"- Hypotheses tested: {len(ex)} (supported {sum(e['outcome'] == 'supported' for e in ex)}, contradicted "
        f"{sum(e['outcome'] == 'contradicted' for e in ex)}, inconclusive {sum(e['outcome'] == 'inconclusive' for e in ex)}). "
        "Computational results are engineering estimates, not clinical validation."
        + "".join(
            f"\n  - exp {e['id']} P{e['project_id']} [{e['fidelity']}] {e['outcome']}: {e['hypothesis'][:140]}"
            for e in ex[:10]
        )
    )
    dd = q("SELECT project_id, kind, decision FROM design_decisions WHERE kind IS NOT NULL AND created_at>=?", (since,))
    out.append(
        f"- Design decisions: {len(dd)}"
        + "".join(f"\n  - P{d['project_id']} {d['kind']}: {d['decision'][:140]}" for d in dd[:12])
    )
    rd = q("SELECT project_id, decision, status FROM research_decisions WHERE created_at>=?", (since,))
    out.append(
        "- Projects advanced / revised / suspended / terminated / reopened: "
        + ", ".join(f"P{r['project_id'] or '-'} {r['decision']} ({r['status']})" for r in rd)
        if rd
        else "- No portfolio decisions"
    )
    arch = 0
    for r in q("SELECT dossier FROM projects WHERE updated_at>=?", (since,)):
        for e in ((loads(r["dossier"], {}) or {}).get("deep") or {}).values():
            if (e.get("at") or 0) >= since:
                arch += len(
                    [
                        a
                        for a in e["data"].get("solution_architectures", [])
                        if a.get("origin") not in (None, "incremental_modification")
                    ]
                )
    out.append(f"- Non-incremental architectures proposed: {arch}")
    moves = []
    for r in q("SELECT DISTINCT project_id FROM score_assessments WHERE kind='readiness' AND created_at>=?", (since,)):
        first = ctx.db.one(
            "SELECT score FROM score_assessments WHERE project_id=? AND kind='readiness' AND created_at<? ORDER BY id DESC LIMIT 1",
            (r["project_id"], since),
        )
        last = latest_assessment(ctx, r["project_id"], "readiness")
        if last and (first is None or first["score"] != last["score"]):
            moves.append(f"P{r['project_id']} {first['score'] if first else '-'} -> {last['score']}")
    out.append("- Competition readiness changes: " + (", ".join(moves) or "none"))
    nxt = q(
        "SELECT project_id, action, target, voi, components FROM research_actions WHERE status IN ('chosen','escalated') "
        "AND created_at>=? ORDER BY voi DESC LIMIT 5",
        (since,),
    )
    out.append(
        "- Highest-value next actions: "
        + ("; ".join(f"P{n['project_id']} {n['action']} {n['target']} (VOI {n['voi']})" for n in nxt) or "none")
    )
    acts = ctx.db.scalar("SELECT count(*) FROM tasks WHERE finished_at>=? AND status='succeeded'", (since,), 0)
    out.append(f"- Activity (for contrast): {acts} tasks succeeded. Progress = the items above, not this count.")
    alloc = measured_allocation(ctx, hours=max(1, (now() - since) / 3600))
    out.append(
        f"- Measured allocation (provider invocations by project): {alloc['by_project']}; by kind: {alloc['by_kind']}"
    )
    return out
