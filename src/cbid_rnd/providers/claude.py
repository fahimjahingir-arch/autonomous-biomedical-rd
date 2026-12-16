"""Claude Code CLI adapter (`claude -p`), subscription auth.

Verified flags (claude 2.1.346 --help): -p/--print, --output-format json, --json-schema,
--tools, --allowed-tools, --no-session-persistence, --model. The JSON result object carries
`is_error`, `result`, `structured_output`, `api_error_status`, `terminal_reason`.
We never pass --dangerously-skip-permissions.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import Outcome, Provider, ProviderRequest, ProviderResult, classify_failure
from .runner import ProcResult


class ClaudeProvider(Provider):
    name = "claude"

    def build_argv(self, req: ProviderRequest, workdir: Path) -> list[str]:
        argv = [self.binary, "-p", "--output-format", "json", "--no-session-persistence"]
        tools = ",".join(req.tools)
        argv += ["--tools", tools]
        if req.tools:
            argv += ["--allowed-tools", tools]
        model = req.model or self.model
        if model:
            argv += ["--model", model]
        if req.output_schema is not None:
            argv += ["--json-schema", json.dumps(req.output_schema)]
        return argv

    def stdin_for(self, req: ProviderRequest) -> str:
        if req.output_schema is not None:
            # Schema is enforced natively via --json-schema; keep prompt free of the schema dump.
            return "\n\n".join(p.strip() for p in (req.system, req.prompt) if p)
        return self.compose_prompt(req)

    def interpret(self, proc: ProcResult, req: ProviderRequest, workdir: Path) -> ProviderResult:
        raw = proc.stdout.strip()
        try:
            obj = json.loads(raw.splitlines()[-1]) if raw else None
        except (json.JSONDecodeError, IndexError):
            obj = None
        if not isinstance(obj, dict):
            blob = proc.stdout + "\n" + proc.stderr
            kind = classify_failure(blob)  # usage/auth signals win even with exit code 0 (audit A6)
            if kind == Outcome.ERROR and proc.returncode == 0 and raw:
                kind = Outcome.MALFORMED
            return ProviderResult(
                self.name,
                kind,
                text=raw[:2000],
                detail=f"non-JSON CLI output (rc={proc.returncode}): {proc.stderr[-300:]}",
            )
        meta: dict[str, Any] = {
            k: obj.get(k)
            for k in ("session_id", "num_turns", "terminal_reason", "subtype", "api_error_status", "duration_api_ms")
            if k in obj
        }
        usage = obj.get("usage") or {}
        # Claude reports uncached input separately from prompt-cache reads/writes; total input is their sum.
        parts = [usage.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
        tokens: dict[str, Any] = {"output_tokens": usage.get("output_tokens")}
        meta["tokens"] = tokens
        if isinstance(usage.get("cache_read_input_tokens"), (int, float)):
            tokens["cached_input_tokens"] = usage["cache_read_input_tokens"]
        if any(isinstance(x, (int, float)) for x in parts):
            tokens["input_tokens"] = sum(x for x in parts if isinstance(x, (int, float)))
        meta["models"] = sorted((obj.get("modelUsage") or {}).keys())
        text = obj.get("result") or ""
        if obj.get("is_error") or proc.returncode:
            blob = f"{text}\n{obj.get('api_error_status')}\n{proc.stderr}"
            status = obj.get("api_error_status")
            kind = (
                Outcome.AUTH
                if status in (401, 403)
                else Outcome.USAGE_LIMIT
                if status in (429, 529)
                else classify_failure(blob)
            )
            return ProviderResult(self.name, kind, text=text[:2000], meta=meta, detail=f"claude error: {text[:300]}")
        return ProviderResult(self.name, Outcome.OK, text=text, data=obj.get("structured_output"), meta=meta)
