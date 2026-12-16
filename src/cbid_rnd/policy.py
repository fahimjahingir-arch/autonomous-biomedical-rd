"""Strict loader/validator for the context policy (packaged defaults/context_policy.toml, optionally replaced by
<root>/config/context_policy.toml and overlaid by <root>/config/context_policy.local.toml). Invalid policy => startup fails."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import deep_merge

# key -> (type, min, max) ; lists use (list, None, None)
_SCHEMA: dict[str, dict[str, tuple]] = {
    "invocations": {"max_per_day": (int, 0, 10000), "max_per_task": (int, 1, 50), "max_concurrent": (int, 1, 16)},
    "context": {
        "chars_per_token": (float, 1.0, 10.0),
        "max_input_tokens_est": (int, 500, 1_000_000),
        "max_input_tokens_est_per_day": (int, 0, 100_000_000),
        "on_excess": (str, None, None),
        "unmeasured_provider_overhead_note": (str, None, None),
    },
    "output": {"max_output_chars": (int, 100, 10_000_000)},
    "retries": {"max_attempts": (int, 1, 10), "max_malformed_repairs": (int, 0, 5)},
    "delegation": {"max_depth": (int, 0, 10), "max_children_per_task": (int, 1, 100)},
    "duration": {"max_task_seconds": (int, 10, 7200), "default_task_seconds": (int, 5, 7200)},
    "review": {
        "max_reviews_per_day": (int, 0, 1000),
        "routine": (list, None, None),
        "moderate": (list, None, None),
        "high_impact": (list, None, None),
    },
    "cache": {
        k: (int, 0, 31_536_000)
        for k in (
            "source_retrieval_ttl_s",
            "citation_metadata_ttl_s",
            "model_result_ttl_s",
            "code_analysis_ttl_s",
            "competition_page_ttl_s",
        )
    },
    "research": {"max_repeat_query_per_week": (int, 1, 1000)},
    "deterministic": {"kinds": (list, None, None)},
    "permissions": {"allowed_tools": (list, None, None), "allow_writable_workspace": (bool, None, None)},
    # Usage lanes: interactive development / infrastructure audits may not eat the capacity reserved for
    # autonomous research and its independent reviews.
    "lanes": {"reserve_for_research": (int, 0, 10000), "audit_kinds": (list, None, None)},
}


class PolicyError(ValueError):
    pass


def validate_policy(data: dict) -> list[str]:
    errs: list[str] = []
    if data.get("version") != 1:
        errs.append("version must be 1")
    for section in set(data) - set(_SCHEMA) - {"version"}:
        errs.append(f"unknown section [{section}]")
    for section, keys in _SCHEMA.items():
        sec = data.get(section)
        if not isinstance(sec, dict):
            errs.append(f"missing section [{section}]")
            continue
        for k in set(sec) - set(keys):
            errs.append(f"unknown key {section}.{k}")
        for k, (typ, lo, hi) in keys.items():
            if k not in sec:
                errs.append(f"missing key {section}.{k}")
                continue
            v = sec[k]
            ok_type = isinstance(v, typ) and not (typ is int and isinstance(v, bool))
            if typ is float and isinstance(v, int) and not isinstance(v, bool):
                ok_type = True
            if not ok_type:
                errs.append(f"{section}.{k} must be {typ.__name__}, got {type(v).__name__}")
                continue
            if lo is not None and not lo <= v <= hi:
                errs.append(f"{section}.{k}={v} outside [{lo}, {hi}]")
            if typ is list and not all(isinstance(x, str) for x in v):
                errs.append(f"{section}.{k} must be a list of strings")
    if not errs:
        if data["context"]["on_excess"] not in ("restructure", "reject"):
            errs.append("context.on_excess must be restructure|reject")
        if data["duration"]["default_task_seconds"] > data["duration"]["max_task_seconds"]:
            errs.append("duration.default_task_seconds exceeds max_task_seconds")
        r = data["review"]
        overlap = (set(r["routine"]) & set(r["high_impact"])) | (set(r["moderate"]) & set(r["high_impact"]))
        if overlap:
            errs.append(f"task kinds in more than one review tier: {sorted(overlap)}")
        bad_det = set(data["deterministic"]["kinds"]) & set(r["high_impact"] + r["moderate"])
        if bad_det:
            errs.append(f"deterministic kinds cannot be model-reviewed tiers: {sorted(bad_det)}")
    return errs


@dataclass(frozen=True)
class ContextPolicy:
    data: dict[str, Any]

    def get(self, dotted: str) -> Any:
        cur: Any = self.data
        for p in dotted.split("."):
            cur = cur[p]
        return cur

    def impact(self, kind: str) -> str:
        r = self.data["review"]
        if kind in r["high_impact"]:
            return "high_impact"
        if kind in r["moderate"]:
            return "moderate"
        return "routine"

    def is_deterministic(self, kind: str) -> bool:
        return kind in self.data["deterministic"]["kinds"]


def load_policy(root: Path, override: dict | None = None) -> ContextPolicy:
    data = tomllib.loads((Path(__file__).resolve().parent / "defaults" / "context_policy.toml").read_text())
    base = root / "config" / "context_policy.toml"
    if base.is_file():  # a checkout-level policy replaces the packaged default wholesale
        data = tomllib.loads(base.read_text())
    local = root / "config" / "context_policy.local.toml"
    if local.is_file():
        data = deep_merge(data, tomllib.loads(local.read_text()))
    if override:
        data = deep_merge(data, override)
    errs = validate_policy(data)
    if errs:
        raise PolicyError("Invalid context policy: " + "; ".join(errs))
    return ContextPolicy(data)
