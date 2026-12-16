"""Sandbox for model-written computational experiments.
The security boundary is OS-enforced (namespaces, pivot_root into a minimal read-only filesystem, no network,
no capabilities, resource limits; see _jail.py). The AST check below is only an early reject (defence in depth).
Only the scientific-computing interpreter is ever launched; model providers are reached only via the gateway."""

from __future__ import annotations

import ast
import re
import subprocess
import time
from pathlib import Path
from typing import Any

ALLOWED_IMPORTS = {
    "math",
    "json",
    "csv",
    "statistics",
    "itertools",
    "functools",
    "dataclasses",
    "random",
    "typing",
    "numpy",
    "scipy",
    "matplotlib",
    "collections",
    "fractions",
    "decimal",
    "cmath",
}
BANNED_NAMES = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "globals",
    "locals",
    "getattr",
    "setattr",
    "delattr",
    "input",
    "breakpoint",
    "vars",
}
SCI_PYTHON = ".venv-sci/bin/python"  # relative to the working root; override with $CBID_SCI_PYTHON


def check_script(src: str) -> list[str]:
    """Static gate for model-written analysis code: allow-listed imports only, no dynamic code, no absolute or
    parent paths. Combined with a no-network namespace, a scratch cwd, an empty environment and a timeout."""
    problems = []
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return [f"syntax error: {e}"]
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for n in names:
                if n.split(".")[0] not in ALLOWED_IMPORTS:
                    problems.append(f"import not allowed: {n}")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            problems.append(f"name not allowed: {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__") and node.attr not in ("__name__",):
            problems.append(f"dunder attribute not allowed: {node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            v = node.value
            if re.match(r"^/[A-Za-z._]", v) or "../" in v or "..\\" in v or v.startswith("~"):
                problems.append(f"path-like string not allowed: {v[:40]}")
    return problems


DEFAULT_LIMITS = {
    "memory_bytes": 2 * 1024**3,
    "cpu_s": 240,
    "file_bytes": 20 * 1024**2,
    "open_files": 128,
    "processes": 64,
    "output_bytes": 50 * 1024**2,
    "output_files": 100,
    "tmp_mb": 64,
}
JAIL = Path(__file__).resolve().parent / "_jail.py"
HOST_PYTHON = "/usr/bin/python3"
_probe_cache: dict[str, Any] = {}


class IsolationUnavailable(RuntimeError):
    """OS-enforced isolation could not be established: the script is NOT run (fail closed)."""


def _venv_python(root: Path) -> tuple[str, str]:
    """The scientific interpreter: $CBID_SCI_PYTHON, else <root>/.venv-sci, else ./.venv-sci (e.g. a test root).
    It must be a venv built on the host /usr/bin/python3, because only /usr and the venv are mounted in the jail."""
    import os

    env = os.environ.get("CBID_SCI_PYTHON")
    py_path = Path(env) if env else root / SCI_PYTHON
    if not env and not py_path.exists():
        py_path = Path.cwd() / SCI_PYTHON
    py = str(py_path.absolute())  # keep the venv symlink: resolving it would drop the venv packages
    return py, str(py_path.absolute().parent.parent)


def _jail_run(root: Path, run_dir: Path, script: str, timeout: int, limits: dict) -> dict[str, Any]:
    """Run `script` inside the namespace jail with run_dir as its only writable directory."""
    import json as _json
    import os
    import shutil
    import signal
    import tempfile

    for tool in ("unshare", "setpriv"):
        if not shutil.which(tool, path="/usr/bin:/bin"):
            raise IsolationUnavailable(f"{tool} not found")
    if not Path(HOST_PYTHON).exists():
        raise IsolationUnavailable(f"{HOST_PYTHON} not found")
    py, venv = _venv_python(root)
    if not Path(py).exists():
        raise IsolationUnavailable(f"scientific interpreter not found: {py}")
    jail_root = tempfile.mkdtemp(prefix="cbid-jail-")
    logs = Path(tempfile.mkdtemp(prefix="cbid-jail-logs-"))
    spec = {
        "jail_root": jail_root,
        "venv": venv,
        "work": str(run_dir.resolve()),
        "python_name": Path(py).name,
        "script": script,
        "tmp_mb": limits["tmp_mb"],
        "limits": {k: int(limits[k]) for k in ("memory_bytes", "cpu_s", "file_bytes", "open_files", "processes")},
        "env": {
            "PATH": "/usr/bin:/bin",
            "HOME": "/work",
            "MPLBACKEND": "Agg",
            "MPLCONFIGDIR": "/tmp/mpl",  # noqa: S108 - the jail's private tmpfs
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
            "XDG_CACHE_HOME": "/tmp/cache",  # noqa: S108
        },
    }
    cmd = [
        "unshare",
        "--user",
        "--map-root-user",
        "--net",
        "--mount",
        "--pid",
        "--ipc",
        "--uts",
        "--fork",
        "--kill-child",
        HOST_PYTHON,
        "-I",
        "-S",
        str(JAIL),
        _json.dumps(spec),
    ]
    t0 = time.time()
    try:
        with open(logs / "out", "wb") as out, open(logs / "err", "wb") as err:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env={"PATH": "/usr/bin:/bin"},
                cwd="/",
                start_new_session=True,
            )
            try:
                code = proc.wait(timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                code, timed_out = proc.wait(), True
        read = lambda f, n: (logs / f).read_bytes()[-n:].decode(errors="replace")
        stdout, stderr = read("out", 20000), read("err", 5000)
    finally:
        shutil.rmtree(logs, ignore_errors=True)
        try:
            os.rmdir(jail_root)  # the tmpfs existed only inside the namespace; the host dir stayed empty
        except OSError:
            pass
    if code == 125 and "JAIL_SETUP_FAILED" in stderr:
        raise IsolationUnavailable(stderr.strip()[-400:])
    status = "timeout" if timed_out else "ok" if code == 0 else "error"
    if (
        code in (128 + signal.SIGXCPU, 128 + signal.SIGXFSZ, 128 + signal.SIGKILL)
        or "MemoryError" in stderr
        or "File too large" in stderr
    ):
        status = "limit_exceeded"
    return {
        "exit_code": -9 if timed_out else code,
        "stdout": stdout,
        "stderr": stderr if not timed_out else f"timeout after {timeout}s\n{stderr}",
        "seconds": round(time.time() - t0, 1),
        "status": status,
    }


PROBE = """import json, os, socket
r = {}
try:
    socket.create_connection(("1.1.1.1", 53), timeout=2); r["network"] = "REACHABLE"
except OSError as e:
    r["network"] = "blocked"
r["visible_root"] = sorted(os.listdir("/"))
r["home_visible"] = os.path.exists("/home") or os.path.exists("/mnt") or os.path.exists("/etc")
r["canary_readable"] = os.path.exists(%r)
try:
    open("/usr/cbid_probe", "w"); r["usr_writable"] = True
except OSError:
    r["usr_writable"] = False
caps = [l for l in open("/proc/self/status") if l.startswith("CapEff")]
r["cap_eff"] = caps[0].split()[1] if caps else "?"
json.dump(r, open("results.json", "w"))
"""


def isolation_check(root: Path, max_age_s: float = 600) -> dict[str, Any]:
    """Run a probe inside the jail and verify the isolation properties. Cached per process for max_age_s.
    ok=False means generated code must not run (fail closed)."""
    import json as _json
    import shutil
    import tempfile

    hit = _probe_cache.get("result")
    if hit and time.time() - hit["at"] < max_age_s:
        return hit
    canary = Path(__file__).resolve()  # a host file (the repository) that must be invisible from inside
    work = Path(tempfile.mkdtemp(prefix="cbid-probe-"))
    res: dict[str, Any] = {"at": time.time(), "ok": False}
    try:
        (work / "probe.py").write_text(PROBE % str(canary))
        run = _jail_run(root, work, "probe.py", 60, DEFAULT_LIMITS)
        got = _json.loads((work / "results.json").read_text()) if (work / "results.json").is_file() else {}
        res["observed"] = got
        problems = []
        if got.get("network") != "blocked":
            problems.append("network reachable")
        if got.get("home_visible") or got.get("canary_readable"):
            problems.append("host filesystem visible")
        if got.get("usr_writable") is not False:
            problems.append("system directories writable")
        if got.get("cap_eff") != "0000000000000000":
            problems.append(f"capabilities not dropped ({got.get('cap_eff')})")
        if run["exit_code"] != 0:
            problems.append(f"probe exit {run['exit_code']}: {run['stderr'][-200:]}")
        res.update(ok=not problems, problems=problems)
    except IsolationUnavailable as e:
        res.update(ok=False, problems=[f"isolation unavailable: {e}"])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _probe_cache["result"] = res
    return res


def run_sandboxed(
    root: Path, workdir: Path, script: str = "model.py", timeout: int = 300, limits: dict | None = None
) -> dict[str, Any]:
    """Execute a model-written analysis script under OS-enforced isolation (the AST check is only an early,
    defence-in-depth reject). Each run gets a FRESH empty directory workdir/runs/<id>/ containing a copy of the
    script; it is the only writable path, so every output file was produced by this run. Fails closed: if the
    isolation probe fails, the script is not executed and status 'isolation_unavailable' is returned.
    Limits: wall time, CPU, address space, file size (also bounds stdout/stderr), open files, processes,
    total output size and file count."""
    lim = DEFAULT_LIMITS | (limits or {})
    src = (workdir / script).read_text()
    if check_script(src):
        raise ValueError("script failed the static check")
    probe = isolation_check(root)
    if not probe["ok"]:
        return {
            "exit_code": None,
            "status": "isolation_unavailable",
            "stdout": "",
            "seconds": 0,
            "stderr": "not executed: OS isolation unavailable: " + "; ".join(probe.get("problems", [])),
            "run_dir": None,
        }
    run_dir = workdir / "runs" / time.strftime("%Y%m%d-%H%M%S") / ""
    run_dir = Path(str(run_dir)[:-1] if str(run_dir).endswith("/") else run_dir)
    i = 0
    while run_dir.exists():
        i += 1
        run_dir = run_dir.with_name(f"{run_dir.name.split('_')[0]}_{i}")
    run_dir.mkdir(parents=True)
    (run_dir / script).write_text(src)
    started = time.time()
    try:
        out = _jail_run(root, run_dir, script, timeout, lim)
    except IsolationUnavailable as e:
        return {
            "exit_code": None,
            "status": "isolation_unavailable",
            "stdout": "",
            "seconds": 0,
            "stderr": f"not executed: {e}",
            "run_dir": str(run_dir),
        }
    files = [f for f in run_dir.rglob("*") if f.is_file() and f.name != script]
    total = sum(f.stat().st_size for f in files)
    if total > lim["output_bytes"] or len(files) > lim["output_files"]:
        out["status"] = "limit_exceeded"
        out["stderr"] += f"\noutput limit exceeded: {len(files)} files, {total} bytes"
    out.update(
        run_dir=str(run_dir),
        started_at=started,
        output_files=sorted(str(f.relative_to(run_dir)) for f in files),
        output_bytes=total,
    )
    return out


def validate_results(run: dict[str, Any], name: str = "results.json") -> tuple[bool, str, Any]:
    """A computational experiment counts as completed only with a valid, freshly generated results file:
    zero exit, produced inside this run's fresh directory after it started, strict JSON (no NaN/Infinity),
    a non-empty object. Returns (valid, reason, data)."""
    import json as _json

    if run.get("status") != "ok" or run.get("exit_code") != 0:
        return False, f"run status {run.get('status')} (exit {run.get('exit_code')})", None
    f = Path(run.get("run_dir") or "/nonexistent") / name
    if not f.is_file():
        return False, f"{name} was not produced by this run", None
    if f.stat().st_mtime < run.get("started_at", 0) - 1:
        return False, f"{name} predates this run", None

    def _bad_const(c):
        raise ValueError(f"non-finite number {c}")

    try:
        data = _json.loads(f.read_text(), parse_constant=_bad_const)
    except (ValueError, UnicodeDecodeError) as e:
        return False, f"{name} is not valid strict JSON: {e}", None
    if not isinstance(data, dict) or not data:
        return False, f"{name} must be a non-empty JSON object", None
    return True, "fresh, valid results from an isolated run", data
