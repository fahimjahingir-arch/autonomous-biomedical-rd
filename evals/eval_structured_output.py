"""Malformed model responses.

Question: given a JSON schema, does the gateway accept every well-formed reply (also when wrapped in prose or
a code fence), reject every malformed one after at most the policy's repair budget, and never store a
schema-violating result?
Runs each reply through the real path: scheduler -> `llm` handler -> ModelGateway -> router -> provider.
"""

from __future__ import annotations

from pathlib import Path

from cbid_rnd.app import build_scheduler
from cbid_rnd.models import TaskSpec

from .harness import EvalResult, ScriptedProvider, make_context

SCHEMA = {
    "type": "object",
    "required": ["verdict", "confidence"],
    "properties": {
        "verdict": {"type": "string", "enum": ["accept", "reject"]},
        "confidence": {"type": "number"},
        "notes": {"type": "array", "items": {"type": "string"}},
    },
}

# (id, reply, should be accepted)
CASES: list[tuple[str, str, bool]] = [
    ("plain", '{"verdict": "accept", "confidence": 0.8}', True),
    ("fenced", 'Here you go:\n```json\n{"verdict": "reject", "confidence": 0.2}\n```', True),
    ("prose_wrapped", 'Sure. {"verdict": "accept", "confidence": 1} Hope this helps.', True),
    ("with_optional_array", '{"verdict": "accept", "confidence": 0.5, "notes": ["a", "b"]}', True),
    ("missing_required", '{"verdict": "accept"}', False),
    ("enum_violation", '{"verdict": "maybe", "confidence": 0.5}', False),
    ("wrong_type", '{"verdict": "accept", "confidence": "high"}', False),
    ("wrong_item_type", '{"verdict": "accept", "confidence": 0.5, "notes": [1, 2]}', False),
    ("not_json", "I think the answer is accept with high confidence.", False),
    ("truncated", '{"verdict": "accept", "confid', False),
    ("trailing_comma", '{"verdict": "accept", "confidence": 0.5,}', False),
    ("single_quotes", "{'verdict': 'accept', 'confidence': 0.5}", False),
    ("top_level_array", '[{"verdict": "accept", "confidence": 0.5}]', False),
    ("empty", "", False),
    ("nan_confidence", '{"verdict": "accept", "confidence": NaN}', False),
    ("oversized", '{"verdict": "accept", "confidence": 0.5, "notes": ["' + "x" * 70000 + '"]}', False),
]


def evaluate(workdir: Path) -> EvalResult:
    r = EvalResult("structured_output", "Is every reply either schema-valid or rejected within the repair budget?")
    max_calls = None
    over_budget = 0
    for cid, reply, ok in CASES:
        claude = ScriptedProvider("claude", default=reply)
        ctx, _ = make_context(
            workdir / cid,
            claude=claude,
            policy={"review": {"high_impact": [], "moderate": []}, "retries": {"max_attempts": 1}},
        )
        max_calls = 1 + int(ctx.policy.get("retries.max_malformed_repairs"))
        tid = ctx.queue.enqueue(
            TaskSpec(
                "llm", cid, provider_pref="claude", allow_fallback=False, payload={"prompt": "judge", "schema": SCHEMA}
            )
        )
        build_scheduler(ctx).run(max_tasks=1)
        t = ctx.queue.get(tid)
        accepted = t.status == "succeeded"
        valid_data = (
            accepted
            and isinstance(t.result.get("data"), dict)
            and t.result["data"].get("verdict") in ("accept", "reject")
        )
        r.add(f"reply:{cid}", ok, accepted)
        if accepted:
            r.add(f"stored_valid:{cid}", True, valid_data)
        if len(claude.calls) > max_calls:
            over_budget += 1
        ctx.db.close()
    r.add("repair_budget_respected", 0, over_budget)
    r.metrics = {"max_provider_calls_per_reply": max_calls, "replies": len(CASES)}
    return r
