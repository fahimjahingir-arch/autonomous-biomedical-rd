"""Opt-in live checks against the real CLIs and PubMed: `.venv/bin/pytest -m live`.
Each provider test costs one tiny subscription request. Excluded from the default run."""

from __future__ import annotations

import pytest

from cbid_rnd.app import build_context
from cbid_rnd.config import load_settings
from cbid_rnd.gateway import InvokeSpec

pytestmark = pytest.mark.live


@pytest.fixture
def live_ctx(root):
    return build_context(load_settings(root))


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_provider_roundtrip_through_gateway(live_ctx, provider):
    out = live_ctx.gateway.invoke(
        InvokeSpec(
            purpose="live_test",
            instructions="Return the sum of 2 and 3 as JSON.",
            system="",
            schema={"type": "object", "required": ["sum"], "properties": {"sum": {"type": "integer"}}},
            preferred=provider,
            allow_fallback=False,
            cache_namespace="none",
            timeout_s=180,
        )
    )
    assert out.provider == provider and out.result.data == {"sum": 5}
    assert live_ctx.db.scalar("SELECT count(*) FROM context_manifests WHERE outcome='invoked'") == 1


def test_pubmed_retrieval(live_ctx):
    from cbid_rnd.workflows.common import sources

    count, pmids = sources(live_ctx)["pubmed"].search("sepsis[Title] AND 2020[dp]", 3)
    assert count > 100 and len(pmids) == 3
