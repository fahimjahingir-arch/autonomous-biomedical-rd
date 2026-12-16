"""Safe subprocess execution: argv lists only (no shell), timeouts, process-group termination."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from ..config import API_KEY_ENV_KEYS, SECRET_ENV_KEYS

_SECRETISH = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|_API_KEY|PRIVATE_KEY)", re.I)


@dataclass
class ProcResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float


def child_env(strip_api_keys: bool = True, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for provider CLIs.

    Always removes integration secrets (Telegram/Gmail) - the model CLIs never need them.
    With strip_api_keys, also removes paid-API keys so the CLIs fall back to subscription login.
    """
    env = dict(os.environ)
    drop = set(SECRET_ENV_KEYS) - set(API_KEY_ENV_KEYS)
    if strip_api_keys:
        drop |= set(API_KEY_ENV_KEYS)
    # Generic credential-looking variables (e.g. GH_TOKEN, AWS_SECRET_ACCESS_KEY) are never needed by the
    # model CLIs, which authenticate from their own login files (Phase D audit A9).
    drop |= {k for k in env if _SECRETISH.search(k) and k not in API_KEY_ENV_KEYS}
    for k in drop:
        env.pop(k, None)
    env.setdefault("NO_COLOR", "1")
    if extra:
        env.update(extra)
    return env


def _kill_group(proc: subprocess.Popen, grace_s: float = 5.0) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass
    # Always SIGKILL the group: descendants may ignore SIGTERM and outlive the leader
    # (Phase D audit A8). The group survives as long as any member does.
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def run_process(
    argv: list[str],
    *,
    timeout_s: float,
    cwd: Path | str | None = None,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    on_start=None,
) -> ProcResult:
    if not argv or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ValueError("argv must be a non-empty list of strings")
    start = time.monotonic()
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,  # own process group so we can kill the whole tree
    )
    if on_start is not None:
        try:
            on_start(proc.pid)  # pid == pgid (new session); persisted for orphan cleanup after a crash
        except Exception:
            pass
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout_s)
        return ProcResult(proc.returncode, out or "", err or "", False, time.monotonic() - start)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            out, err = "", ""
        return ProcResult(proc.returncode, out or "", err or "", True, time.monotonic() - start)
    except BaseException:
        # KeyboardInterrupt / shutdown: never leave orphaned model processes behind.
        _kill_group(proc, grace_s=2.0)
        raise
