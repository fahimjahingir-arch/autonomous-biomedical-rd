"""Provider-independent task schema, statuses, and a small JSON-schema validator."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

TASK_STATUSES = (
    "pending",
    "running",
    "succeeded",
    "failed",
    "paused",
    "awaiting_approval",
    "cancelled",
    "blocked",
)
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")

ROLES = (
    "research_director",
    "clinical_needs",
    "literature",
    "patent_competitive",
    "biomedical_engineering",
    "computational_experimentation",
    "clinical_validation",
    "commercialization",
    "scientific_critic",
    "competition_strategy",
)
PROVIDERS = ("claude", "codex")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


class ValidationError(ValueError):
    pass


@dataclass
class TaskSpec:
    """What a caller submits. Validated before it touches the database."""

    kind: str
    title: str
    payload: dict[str, Any] = field(default_factory=dict)
    role: str | None = None
    priority: int = 50  # 0..100, higher runs first
    provider_pref: str | None = None
    allow_fallback: bool = True
    idempotency_key: str | None = None
    max_attempts: int | None = None
    timeout_s: int | None = None
    not_before: float = 0.0
    depends_on: list[str] = field(default_factory=list)
    parent_id: str | None = None
    project_id: int | None = None
    requires_approval: str | None = None  # approval action_type, if the task needs a human decision first

    def validate(self) -> TaskSpec:
        if not _KIND_RE.match(self.kind or ""):
            raise ValidationError(f"invalid task kind {self.kind!r}")
        if not self.title or len(self.title) > 300:
            raise ValidationError("title required (<=300 chars)")
        if self.role is not None and self.role not in ROLES:
            raise ValidationError(f"unknown role {self.role!r}")
        if self.provider_pref is not None and self.provider_pref not in PROVIDERS:
            raise ValidationError(f"unknown provider {self.provider_pref!r}")
        if not 0 <= int(self.priority) <= 100:
            raise ValidationError("priority must be 0..100")
        if self.max_attempts is not None and not 1 <= self.max_attempts <= 10:
            raise ValidationError("max_attempts must be 1..10")
        if self.timeout_s is not None and not 5 <= self.timeout_s <= 7200:
            raise ValidationError("timeout_s must be 5..7200")
        if not isinstance(self.payload, dict):
            raise ValidationError("payload must be an object")
        if self.idempotency_key is not None and len(self.idempotency_key) > 200:
            raise ValidationError("idempotency_key too long")
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Minimal JSON-schema subset validator (type, properties, required, enum, items,
# minItems, minimum, maximum, additionalProperties=false). Stdlib only.
# ---------------------------------------------------------------------------
_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _type_ok(value: Any, t: str) -> bool:
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[t])


def validate_schema(value: Any, schema: dict, path: str = "$") -> list[str]:
    errs: list[str] = []
    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_type_ok(value, x) for x in types):
            return [f"{path}: expected {t}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} not in {schema['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{path}: {value} > maximum {schema['maximum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                errs.append(f"{path}: missing required field {req!r}")
        for k, v in value.items():
            if k in props:
                errs.extend(validate_schema(v, props[k], f"{path}.{k}"))
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: unexpected field {k!r}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "items" in schema:
            for i, item in enumerate(value):
                errs.extend(validate_schema(item, schema["items"], f"{path}[{i}]"))
    return errs


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> Any:
    """Parse a model reply as JSON: whole text, fenced block, or first balanced object/array."""
    import json

    text = (text or "").strip()
    candidates = [text]
    candidates += [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            candidates.append(text[start : end + 1])

    def _reject_constant(name: str) -> Any:  # NaN/Infinity are not JSON; never let them reach a score
        raise ValueError(f"non-finite number {name}")

    for c in candidates:
        try:
            return json.loads(c, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError):
            continue
    raise ValueError("no parseable JSON in model output")
