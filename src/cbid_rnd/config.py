"""Configuration management.

Non-secret settings come from the packaged defaults (cbid_rnd/defaults/default.toml), overlaid by
<root>/config/default.toml if present, then <root>/config/local.toml (gitignored), then the file named in
$CBID_CONFIG. The working root is the explicit argument, else $CBID_ROOT, else the current directory.
Secrets are read only from the process environment or <root>/.env and are never written to config or logs.
"""

from __future__ import annotations

import copy
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent
DEFAULTS_DIR = PACKAGE_ROOT / "defaults"

# Environment variables that must never reach provider subprocesses when
# subscription-first mode is on, and that the logger always redacts.
SECRET_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "GMAIL_CLIENT_SECRET",
    "GMAIL_REFRESH_TOKEN",
    "NCBI_API_KEY",
)
API_KEY_ENV_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env parser. Returns values; does NOT mutate os.environ."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


@dataclass
class Settings:
    root: Path
    data: dict[str, Any]
    _dotenv: dict[str, str] = field(default_factory=dict, repr=False)

    # --- generic access -------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def path(self, dotted: str) -> Path:
        p = Path(self.get(dotted))
        return p if p.is_absolute() else self.root / p

    # --- common shortcuts -----------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.path("system.db_path")

    @property
    def log_dir(self) -> Path:
        return self.path("system.log_dir")

    @property
    def reports_dir(self) -> Path:
        return self.path("system.reports_dir")

    @property
    def mode(self) -> str:
        return self.get("system.mode", "supervised")

    def secret(self, name: str) -> str | None:
        """Secrets: environment first, then .env. Never stored elsewhere."""
        return os.environ.get(name) or self._dotenv.get(name) or None

    def ensure_dirs(self) -> None:
        for key in ("system.log_dir", "system.reports_dir", "system.workspaces_dir", "system.backups_dir"):
            self.path(key).mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


def validate(data: dict) -> list[str]:
    errors: list[str] = []
    mode = data.get("system", {}).get("mode")
    if mode not in ("supervised", "unattended"):
        errors.append(f"system.mode must be supervised|unattended, got {mode!r}")
    weights = data.get("scoring", {}).get("weights", {})
    if weights and abs(sum(weights.values()) - 1.0) > 1e-6:
        errors.append(f"scoring.weights must sum to 1.0 (got {sum(weights.values()):.4f})")
    sched = data.get("scheduler", {})
    for key in ("concurrency", "max_attempts", "max_delegation_depth"):
        if int(sched.get(key, 1)) < 1:
            errors.append(f"scheduler.{key} must be >= 1")
    sandbox = data.get("providers", {}).get("codex", {}).get("sandbox", "read-only")
    if sandbox == "danger-full-access":
        errors.append("providers.codex.sandbox=danger-full-access is forbidden by the operating protocol")
    if data.get("outreach", {}).get("auto_send_policy", "none") != "none":
        errors.append("outreach.auto_send_policy must be 'none': outbound messages always need an approval")
    return errors


def load_settings(root: Path | None = None, extra: dict | None = None) -> Settings:
    root = Path(root or os.environ.get("CBID_ROOT") or Path.cwd()).resolve()
    data = tomllib.loads((DEFAULTS_DIR / "default.toml").read_text())
    for candidate in (root / "config" / "default.toml", root / "config" / "local.toml", os.environ.get("CBID_CONFIG")):
        if candidate and Path(candidate).is_file():
            data = deep_merge(data, tomllib.loads(Path(candidate).read_text()))
    if extra:
        data = deep_merge(data, extra)
    errors = validate(data)
    if errors:
        raise ValueError("Invalid configuration: " + "; ".join(errors))
    return Settings(root=root, data=data, _dotenv=load_dotenv(root / ".env"))
