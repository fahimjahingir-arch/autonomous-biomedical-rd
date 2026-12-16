"""Common provider interface and error classification."""

from __future__ import annotations

import hashlib
import re
import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from ..models import extract_json, validate_schema
from .runner import ProcResult, child_env, run_process


class Outcome(str, Enum):
    OK = "ok"
    TIMEOUT = "timeout"
    USAGE_LIMIT = "usage_limit"
    AUTH = "auth"
    MALFORMED = "malformed"
    UNAVAILABLE = "unavailable"  # binary missing / disabled / network outage
    ERROR = "error"


# Patterns are matched case-insensitively against stdout+stderr+result text on failure.
USAGE_LIMIT_PATTERNS = [
    r"usage limit",
    r"rate.?limit",
    r"\b429\b",
    r"too many requests",
    r"quota",
    r"limit reached",
    r"hit your (usage )?limit",
    r"try again (in|at|later)",
    r"overloaded",
    r"\b529\b",
]
AUTH_PATTERNS = [
    r"not logged in",
    r"please (run )?/?login",
    r"\b401\b",
    r"unauthori[sz]ed",
    r"invalid api key",
    r"authentication[_ ](failed|error)",
    r"oauth token (has )?expired",
    r"refresh token",
    r"log ?in again",
    r"credentials? (expired|invalid|missing)",
    r"codex login",
]


def classify_failure(text: str) -> Outcome:
    low = (text or "").lower()
    if any(re.search(p, low) for p in AUTH_PATTERNS):
        return Outcome.AUTH
    if any(re.search(p, low) for p in USAGE_LIMIT_PATTERNS):
        return Outcome.USAGE_LIMIT
    return Outcome.ERROR


@dataclass
class ProviderRequest:
    prompt: str
    purpose: str = "general"
    system: str | None = None  # role instructions appended to the provider's system prompt
    output_schema: dict | None = None  # if set, output must be JSON matching this schema
    timeout_s: float = 600
    cwd: Path | None = None  # isolated workspace for the run
    tools: list[str] = field(default_factory=list)  # Claude built-in tools to allow; [] = none
    writable: bool = False  # Codex: workspace-write sandbox instead of read-only
    model: str | None = None

    @property
    def prompt_sha256(self) -> str:
        return hashlib.sha256(self.prompt.encode()).hexdigest()


@dataclass
class ProviderResult:
    provider: str
    outcome: Outcome
    text: str = ""
    data: Any = None  # parsed JSON when output_schema given
    exit_code: int | None = None
    duration_s: float = 0.0
    detail: str = ""  # short diagnostic (never secrets)
    meta: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome == Outcome.OK


class Provider(ABC):
    name: str = "base"

    def __init__(self, binary: str, *, model: str = "", strip_api_keys: bool = True, default_timeout_s: float = 600):
        self.binary = binary
        self.model = model or ""
        self.strip_api_keys = strip_api_keys
        self.default_timeout_s = default_timeout_s

    # -- to implement -------------------------------------------------------
    @abstractmethod
    def build_argv(self, req: ProviderRequest, workdir: Path) -> list[str]: ...

    @abstractmethod
    def interpret(self, proc: ProcResult, req: ProviderRequest, workdir: Path) -> ProviderResult: ...

    def stdin_for(self, req: ProviderRequest) -> str:
        return self.compose_prompt(req)

    # -- shared behaviour ---------------------------------------------------
    def compose_prompt(self, req: ProviderRequest) -> str:
        parts = []
        if req.system:
            parts.append(req.system.strip())
        parts.append(req.prompt.strip())
        if req.output_schema is not None:
            import json

            parts.append(
                "Respond with ONLY a single JSON value (no prose, no code fences) that validates against "
                "this JSON Schema:\n" + json.dumps(req.output_schema)
            )
        return "\n\n".join(parts)

    def is_installed(self) -> bool:
        return shutil.which(self.binary) is not None

    @staticmethod
    def verify_gateway_token(token: object) -> None:
        """Every adapter (real or test double) calls this first: providers run only via the router/gateway."""
        from .router import _GATEWAY_TOKEN, GatewayBypassError

        if token is not _GATEWAY_TOKEN:  # Phase D audit A1: no direct provider execution
            raise GatewayBypassError("providers may only be run by the router on behalf of ModelGateway")

    def run(self, req: ProviderRequest, _token: object = None, on_start=None) -> ProviderResult:
        self.verify_gateway_token(_token)
        if not self.is_installed():
            return ProviderResult(self.name, Outcome.UNAVAILABLE, detail=f"binary {self.binary!r} not found")
        workdir = Path(req.cwd) if req.cwd else Path.cwd()
        workdir.mkdir(parents=True, exist_ok=True)
        argv = self.build_argv(req, workdir)
        proc = run_process(
            argv,
            timeout_s=req.timeout_s or self.default_timeout_s,
            cwd=workdir,
            stdin_text=self.stdin_for(req),
            env=child_env(self.strip_api_keys),
            on_start=on_start,
        )
        if proc.timed_out:
            return ProviderResult(
                self.name,
                Outcome.TIMEOUT,
                exit_code=proc.returncode,
                duration_s=proc.duration_s,
                detail=f"timed out after {req.timeout_s}s",
            )
        result = self.interpret(proc, req, workdir)
        result.duration_s = proc.duration_s
        result.exit_code = proc.returncode
        if result.ok and req.output_schema is not None:
            result = self._validate_structured(result, req.output_schema)
        return result

    def _validate_structured(self, result: ProviderResult, schema: dict) -> ProviderResult:
        data = result.data
        if data is None:
            try:
                data = extract_json(result.text)
            except ValueError as e:
                result.outcome, result.detail = Outcome.MALFORMED, str(e)
                return result
        errs = validate_schema(data, schema)
        if errs:
            result.outcome, result.detail = Outcome.MALFORMED, "; ".join(errs[:5])
            return result
        result.data = data
        return result
