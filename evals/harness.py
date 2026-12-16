"""Small evaluation harness: deterministic, offline, reproducible (fixed seeds, scripted providers, temp state).

Each eval module exposes `evaluate(workdir: Path) -> EvalResult`. A case records what was expected and what
the system did; `known_limitation` marks a case where the ideal behaviour is NOT achieved today and the gap is
documented (docs/limitations.md) instead of hidden. Regression gate: every case that is not a known limitation
must pass.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cbid_rnd.app import build_context
from cbid_rnd.config import load_settings
from cbid_rnd.models import extract_json, validate_schema
from cbid_rnd.policy import load_policy
from cbid_rnd.providers import Outcome, Provider, ProviderRequest, ProviderResult
from cbid_rnd.scheduler import Context


@dataclass
class Case:
    id: str
    expected: Any
    observed: Any
    known_limitation: bool = False
    note: str = ""

    @property
    def passed(self) -> bool:
        return self.expected == self.observed


@dataclass
class EvalResult:
    name: str
    question: str
    cases: list[Case] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def add(
        self, case_id: str, expected: Any, observed: Any, *, known_limitation: bool = False, note: str = ""
    ) -> None:
        self.cases.append(Case(case_id, expected, observed, known_limitation, note))

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def passed(self) -> int:
        return sum(c.passed for c in self.cases)

    @property
    def regressions(self) -> list[Case]:
        return [c for c in self.cases if not c.passed and not c.known_limitation]

    @property
    def known_gaps(self) -> list[Case]:
        return [c for c in self.cases if not c.passed and c.known_limitation]

    def summary(self) -> dict[str, Any]:
        return {
            "eval": self.name,
            "question": self.question,
            "cases": self.total,
            "passed": self.passed,
            "regressions": [c.id for c in self.regressions],
            "known_gaps": [{"id": c.id, "note": c.note} for c in self.known_gaps],
            "metrics": self.metrics,
        }


Reply = str | dict | Outcome | Callable[[ProviderRequest], Any]


class ScriptedProvider(Provider):
    """In-process provider double. Replies are consumed in order, then `default` repeats. A reply may be text,
    a dict (sent as JSON), an Outcome (simulated failure) or a callable of the request."""

    def __init__(self, name: str, script: list[Reply] | None = None, default: Reply = '{"ok": true}'):
        super().__init__(binary=f"scripted-{name}")
        self.name = name
        self.script = list(script or [])
        self.default = default
        self.calls: list[ProviderRequest] = []

    def build_argv(self, req: ProviderRequest, workdir: Path) -> list[str]:
        return []

    def interpret(self, proc: Any, req: ProviderRequest, workdir: Path) -> ProviderResult:
        raise NotImplementedError

    def run(self, req: ProviderRequest, _token: object = None, on_start: Any = None) -> ProviderResult:
        self.verify_gateway_token(_token)
        self.calls.append(req)
        item = self.script.pop(0) if self.script else self.default
        if callable(item) and not isinstance(item, Outcome):
            item = item(req)
        if isinstance(item, Outcome):
            return ProviderResult(self.name, item, detail=f"scripted {item.value}")
        text = item if isinstance(item, str) else json.dumps(item)
        res = ProviderResult(self.name, Outcome.OK, text=text, duration_s=0.01)
        if req.output_schema is not None:
            try:
                data = extract_json(text)
            except ValueError as e:
                return ProviderResult(self.name, Outcome.MALFORMED, text=text, detail=str(e))
            errs = validate_schema(data, req.output_schema)
            if errs:
                return ProviderResult(self.name, Outcome.MALFORMED, text=text, detail="; ".join(errs))
            res.data = data
        return res


def make_context(
    root: Path,
    claude: ScriptedProvider | None = None,
    codex: ScriptedProvider | None = None,
    *,
    settings: dict | None = None,
    policy: dict | None = None,
    extras: dict | None = None,
) -> tuple[Context, dict[str, ScriptedProvider]]:
    root.mkdir(parents=True, exist_ok=True)
    base = {"scheduler": {"backoff_base_s": 0, "poll_interval_s": 0.01, "concurrency": 1}}
    from cbid_rnd.config import deep_merge

    s = load_settings(root, deep_merge(base, settings or {}))
    providers = {"claude": claude or ScriptedProvider("claude"), "codex": codex or ScriptedProvider("codex")}
    ctx = build_context(s, providers=dict(providers), extras=extras, policy=load_policy(root, policy))
    return ctx, providers
