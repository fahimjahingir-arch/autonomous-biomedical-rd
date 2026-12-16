"""OpenAI Codex CLI adapter (`codex exec`), ChatGPT-subscription auth.

Verified flags (codex-cli 0.177.1 `exec --help`): --skip-git-repo-check, --ephemeral,
-s/--sandbox {read-only,workspace-write}, -C/--cd, -o/--output-last-message, --color never,
-m/--model, prompt from stdin with `-`. danger-full-access and
--dangerously-bypass-approvals-and-sandbox are never used.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from .base import Outcome, Provider, ProviderRequest, ProviderResult, classify_failure
from .runner import ProcResult


class CodexProvider(Provider):
    name = "codex"

    def __init__(self, *args, sandbox: str = "read-only", **kwargs):
        super().__init__(*args, **kwargs)
        if sandbox not in ("read-only", "workspace-write"):
            raise ValueError("codex sandbox must be read-only or workspace-write")
        self.sandbox = sandbox
        self._tls = threading.local()  # per-thread output file: one instance may serve several workers

    @property
    def _last_out(self) -> Path | None:
        return getattr(self._tls, "out", None)

    @_last_out.setter
    def _last_out(self, value: Path | None) -> None:
        self._tls.out = value

    def build_argv(self, req: ProviderRequest, workdir: Path) -> list[str]:
        fd, out_path = tempfile.mkstemp(prefix="codex-last-", suffix=".txt")
        os.close(fd)
        self._last_out = Path(out_path)  # per-call; Provider instances are used one call at a time per thread
        sandbox = "workspace-write" if (req.writable and self.sandbox == "workspace-write") else "read-only"
        argv = [
            self.binary,
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--color",
            "never",
            "-s",
            sandbox,
            "-C",
            str(workdir),
            "-o",
            out_path,
        ]
        model = req.model or self.model
        if model:
            argv += ["-m", model]
        argv.append("-")  # prompt on stdin (no argv length limits, not visible in `ps`)
        return argv

    def run(self, req: ProviderRequest, _token: object = None, on_start=None) -> ProviderResult:
        self._last_out = None
        try:
            return super().run(req, _token, on_start)
        finally:
            if self._last_out is not None:
                self._last_out.unlink(missing_ok=True)

    def interpret(self, proc: ProcResult, req: ProviderRequest, workdir: Path) -> ProviderResult:
        last = ""
        if self._last_out is not None and self._last_out.exists():
            last = self._last_out.read_text(errors="replace").strip()
        if proc.returncode != 0 or not last:
            # Codex echoes the prompt on stderr; remove it so prompt words can't trigger misclassification.
            prompt = self.stdin_for(req)
            blob = f"{proc.stdout}\n{proc.stderr}".replace(prompt, "")[-6000:]
            kind = classify_failure(blob)
            if kind == Outcome.ERROR and proc.returncode == 0 and not last:
                kind = Outcome.MALFORMED
            # Codex prints the full transcript; report the tail only (no prompt echo).
            return ProviderResult(
                self.name,
                kind,
                text=last[:2000],
                detail=f"codex rc={proc.returncode} {kind.value}: {blob.strip()[-300:]}",
            )
        meta: dict[str, Any] = {"sandbox": "read-only" if not req.writable else self.sandbox}
        # best effort: the codex exec transcript ends with "tokens used <n>"; shell steps start with "exec"
        transcript = f"{proc.stdout}\n{proc.stderr}".replace(self.stdin_for(req), "")
        m = re.findall(r"tokens used[:\s]*([\d,]+)", transcript, flags=re.I)
        if m:
            meta["tokens"] = {"total_tokens": int(m[-1].replace(",", ""))}
        meta["tool_steps"] = len(re.findall(r"(?m)^exec\b", transcript))
        return ProviderResult(self.name, Outcome.OK, text=last, meta=meta)
