"""Adapters run as real subprocesses against fake CLIs; router logic against scripted providers."""

from __future__ import annotations

import json
import os
import time

import pytest

from cbid_rnd.db import now
from cbid_rnd.providers import (
    AllProvidersUnavailable,
    BudgetExceeded,
    ClaudeProvider,
    CodexProvider,
    Outcome,
    ProviderRequest,
    backoff_delay,
    classify_failure,
)
from cbid_rnd.providers.router import _GATEWAY_TOKEN
from conftest import FAKES, ScriptedProvider, make_ctx


def rexec(c, req, **kw):
    """Router unit tests act as the gateway (they hold the capability token deliberately)."""
    return c.router.execute(req, _gateway_token=_GATEWAY_TOKEN, **kw)


SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


@pytest.fixture
def rec(tmp_path, monkeypatch):
    path = tmp_path / "rec.jsonl"
    monkeypatch.setenv("FAKE_RECORD", str(path))
    return path


def claude():
    return ClaudeProvider(str(FAKES / "fake_claude"))


def codex():
    return CodexProvider(str(FAKES / "fake_codex"))


def req(tmp_path, **kw):
    return ProviderRequest(prompt="secret prompt text about quota and 401", cwd=tmp_path / "ws", timeout_s=20, **kw)


# --- adapters ---------------------------------------------------------------------------------
@pytest.mark.parametrize("factory", [claude, codex])
def test_success_structured(factory, tmp_path, monkeypatch, rec):
    monkeypatch.setenv("FAKE_MODE", "ok")
    r = factory().run(req(tmp_path, output_schema=SCHEMA), _GATEWAY_TOKEN)
    assert r.ok and r.data == {"ok": True}
    call = json.loads(rec.read_text().splitlines()[-1])
    assert "secret prompt" not in " ".join(call["argv"])  # prompt via stdin, not argv/ps
    assert call["prompt_len"] > 0
    assert call["cwd"].endswith("/ws")
    assert not any("dangerously" in a or a == "danger-full-access" for a in call["argv"])


def test_claude_tools_disabled_by_default(tmp_path, monkeypatch, rec):
    monkeypatch.setenv("FAKE_MODE", "ok")
    claude().run(req(tmp_path), _GATEWAY_TOKEN)
    argv = json.loads(rec.read_text())["argv"]
    assert argv[argv.index("--tools") + 1] == ""
    assert "--no-session-persistence" in argv


def test_codex_readonly_sandbox(tmp_path, monkeypatch, rec):
    monkeypatch.setenv("FAKE_MODE", "ok")
    codex().run(req(tmp_path, writable=True), _GATEWAY_TOKEN)  # provider configured read-only -> stays read-only
    argv = json.loads(rec.read_text())["argv"]
    assert argv[argv.index("-s") + 1] == "read-only"


@pytest.mark.parametrize("factory", [claude, codex])
def test_api_keys_and_secrets_stripped(factory, tmp_path, monkeypatch, rec):
    monkeypatch.setenv("FAKE_MODE", "ok")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-pass")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-pass")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    factory().run(req(tmp_path), _GATEWAY_TOKEN)
    call = json.loads(rec.read_text())
    assert not call["has_anthropic_key"] and not call["has_openai_key"] and not call["has_telegram"]


@pytest.mark.parametrize("factory", [claude, codex])
@pytest.mark.parametrize("mode, expected", [("usage_limit", Outcome.USAGE_LIMIT), ("auth", Outcome.AUTH)])
def test_failure_classification(factory, mode, expected, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", mode)
    assert factory().run(req(tmp_path), _GATEWAY_TOKEN).outcome == expected


def test_codex_prompt_echo_does_not_misclassify(tmp_path, monkeypatch):
    # Prompt mentions "quota" and "401"; a generic crash must stay ERROR, not USAGE_LIMIT/AUTH.
    monkeypatch.setenv("FAKE_MODE", "crash")
    assert codex().run(req(tmp_path), _GATEWAY_TOKEN).outcome == Outcome.ERROR


def test_malformed_outputs(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "malformed")
    assert claude().run(req(tmp_path), _GATEWAY_TOKEN).outcome == Outcome.MALFORMED
    monkeypatch.setenv("FAKE_MODE", "empty")
    assert codex().run(req(tmp_path), _GATEWAY_TOKEN).outcome == Outcome.MALFORMED
    monkeypatch.setenv("FAKE_MODE", "ok")
    monkeypatch.setenv("FAKE_REPLY", '{"ok": "yes"}')  # violates schema
    r = codex().run(req(tmp_path, output_schema=SCHEMA), _GATEWAY_TOKEN)
    assert r.outcome == Outcome.MALFORMED and "expected boolean" in r.detail


def test_timeout_kills_process_group(tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    monkeypatch.setenv("FAKE_MODE", "timeout")
    monkeypatch.setenv("FAKE_PIDFILE", str(pidfile))
    t0 = time.monotonic()
    r = claude().run(ProviderRequest(prompt="x", cwd=tmp_path, timeout_s=2), _GATEWAY_TOKEN)
    assert r.outcome == Outcome.TIMEOUT and time.monotonic() - t0 < 15
    child = int(pidfile.read_text())
    time.sleep(0.3)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)  # grandchild is gone too


def test_missing_binary_unavailable(tmp_path):
    assert ClaudeProvider("/nonexistent/claude").run(req(tmp_path), _GATEWAY_TOKEN).outcome == Outcome.UNAVAILABLE


def test_classify_failure_patterns():
    assert classify_failure("Error: 429 Too Many Requests") == Outcome.USAGE_LIMIT
    assert classify_failure("OAuth token has expired") == Outcome.AUTH
    assert classify_failure("segfault") == Outcome.ERROR


def test_backoff():
    assert backoff_delay(1, 30, 3600, jitter=0) == 30
    assert backoff_delay(4, 30, 3600, jitter=0) == 240
    assert backoff_delay(20, 30, 3600, jitter=0) == 3600


# --- router ---------------------------------------------------------------------------------------
def test_router_prefers_role_provider(root):
    c = make_ctx(root, {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")})
    out = rexec(c, ProviderRequest(prompt="p"), role="scientific_critic")  # roles.scientific_critic = codex
    assert out.provider == "codex"


def test_router_fallback_on_usage_limit(root):
    cl = ScriptedProvider("claude", [Outcome.USAGE_LIMIT])
    cx = ScriptedProvider("codex")
    c = make_ctx(root, {"claude": cl, "codex": cx})
    out = rexec(c, ProviderRequest(prompt="p"))
    assert out.provider == "codex" and out.attempts_by_provider == [("claude", "usage_limit"), ("codex", "ok")]
    state, until, _ = c.router.status("claude")
    assert state == "rate_limited" and until > now() + 1000
    # next call skips claude entirely (no hammering a limited provider)
    rexec(c, ProviderRequest(prompt="p2"))
    assert len(cl.calls) == 1 and len(cx.calls) == 2
    assert c.db.scalar("SELECT count(*) FROM provider_executions") == 3
    assert c.db.scalar("SELECT count(*) FROM notifications WHERE event_type='provider_rate_limited'") == 1


def test_router_no_fallback_when_disallowed(root):
    c = make_ctx(root, {"claude": ScriptedProvider("claude", [Outcome.AUTH]), "codex": ScriptedProvider("codex")})
    with pytest.raises(AllProvidersUnavailable):
        rexec(c, ProviderRequest(prompt="p"), allow_fallback=False)
    assert c.router.status("claude")[0] == "auth_failed"


def test_router_both_unavailable_gives_retry_time(root):
    c = make_ctx(
        root,
        {
            "claude": ScriptedProvider("claude", [Outcome.USAGE_LIMIT]),
            "codex": ScriptedProvider("codex", [Outcome.AUTH]),
        },
    )
    with pytest.raises(AllProvidersUnavailable) as ei:
        rexec(c, ProviderRequest(prompt="p"))
    assert ei.value.retry_at > now() + 1000


def test_router_timeout_not_fallen_back(root):
    # timeouts/errors are returned for queue-level retry with backoff
    c = make_ctx(root, {"claude": ScriptedProvider("claude", [Outcome.TIMEOUT]), "codex": ScriptedProvider("codex")})
    out = rexec(c, ProviderRequest(prompt="p"))
    assert out.result.outcome == Outcome.TIMEOUT and out.provider == "claude"
    assert c.db.scalar("SELECT count(*) FROM failures WHERE error_type='timeout'") == 1


def test_cooldown_expiry_and_manual_reset(root):
    c = make_ctx(root, {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")})
    c.router.mark("claude", "rate_limited", cooldown_s=0.01, reason="x")
    time.sleep(0.05)
    assert c.router.is_available("claude")
    c.router.mark("codex", "auth_failed", cooldown_s=9999)
    assert not c.router.is_available("codex")
    c.router.mark("codex", "available")
    assert c.router.is_available("codex")


def test_router_budget_hook_blocks_fallback(root):
    calls = []

    def check():
        calls.append(1)
        if len(calls) > 1:
            raise BudgetExceeded("exhausted")

    c = make_ctx(
        root, {"claude": ScriptedProvider("claude", [Outcome.USAGE_LIMIT]), "codex": ScriptedProvider("codex")}
    )
    with pytest.raises(BudgetExceeded):
        rexec(c, ProviderRequest(prompt="p"), budget_check=check)  # fallback to codex is blocked by budget
    assert c.router.providers["codex"].calls == []


def test_adapter_exception_recorded_not_raised(root):
    class Boom(ScriptedProvider):
        def run(self, req, _token=None, on_start=None):
            raise OSError("disk full")

    c = make_ctx(root, {"claude": Boom("claude"), "codex": ScriptedProvider("codex")})
    out = rexec(c, ProviderRequest(prompt="p"), allow_fallback=False)
    assert out.result.outcome == Outcome.ERROR and "disk full" in out.result.detail


def test_claude_reported_input_includes_cache_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "ok")
    r = claude().run(req(tmp_path), _GATEWAY_TOKEN)
    assert r.meta["tokens"] == {
        "input_tokens": 125,
        "output_tokens": 3,
        "cached_input_tokens": 100,
    }  # cache reads also reported separately
