from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))  # also works without an editable install

from cbid_rnd.app import build_context  # noqa: E402
from cbid_rnd.config import load_settings  # noqa: E402
from cbid_rnd.models import extract_json, validate_schema  # noqa: E402
from cbid_rnd.providers import Outcome, Provider, ProviderRequest, ProviderResult  # noqa: E402

FAKES = Path(__file__).parent / "fakes"


def jail_required_or_skip(reason: str) -> pytest.MarkDecorator:
    """Skip OS-jail tests on hosts without unprivileged user namespaces, unless CBID_REQUIRE_SANDBOX=1 (set in
    CI): then a broken or unavailable jail FAILS the test instead of silently skipping it."""
    import os

    from cbid_rnd import sandbox

    required = os.environ.get("CBID_REQUIRE_SANDBOX") == "1"
    return pytest.mark.skipif(not required and not sandbox.isolation_check(ROOT)["ok"], reason=reason)


class ScriptedProvider(Provider):
    """In-process provider returning scripted outcomes (for router/workflow tests)."""

    def __init__(self, name: str, script: list | None = None, default: str | dict = '{"ok": true}'):
        super().__init__(binary=name)
        self.name = name
        self.script = list(script or [])
        self.default = default
        self.calls: list[ProviderRequest] = []

    def build_argv(self, req, workdir):  # unused
        return []

    def interpret(self, proc, req, workdir):  # unused
        raise NotImplementedError

    def run(self, req: ProviderRequest, _token: object = None, on_start=None) -> ProviderResult:
        from cbid_rnd.providers.router import _GATEWAY_TOKEN, GatewayBypassError

        if _token is not _GATEWAY_TOKEN:
            raise GatewayBypassError("test double enforces the same token rule")
        self.calls.append(req)
        item = self.script.pop(0) if self.script else self.default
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


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()  # packaged defaults apply; tests add local overrides here
    return tmp_path


def make_ctx(
    root: Path,
    providers: dict | None = None,
    extra: dict | None = None,
    extras: dict | None = None,
    policy: dict | None = None,
):
    base = {"scheduler": {"backoff_base_s": 0, "poll_interval_s": 0.05, "concurrency": 2}}
    if extra:
        from cbid_rnd.config import deep_merge

        base = deep_merge(base, extra)
    settings = load_settings(root, base)
    if providers is None:  # never fall through to the real CLIs from a test
        providers = {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")}
    from cbid_rnd.policy import load_policy

    return build_context(settings, providers=providers, extras=extras, policy=load_policy(root, policy))


@pytest.fixture
def ctx(root):
    providers = {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")}
    c = make_ctx(root, providers)
    yield c
    c.db.close()
