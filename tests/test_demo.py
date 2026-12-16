"""The offline demo is also a regression test: it drives the real scheduler, gateway, queue and approvals."""

from __future__ import annotations

from cbid_rnd.demo import run_demo


def test_offline_demo_invariants(tmp_path):
    lines: list[str] = []
    m = run_demo(tmp_path / "demo", out=lines.append)
    assert m["tasks"] == {"succeeded": 7}
    # malformed output was repaired once; a usage limit caused fallback; the review was routed automatically
    assert m["gateway_events"]["malformed_repair"] == 1
    assert m["provider_executions"]["claude:usage_limit"] == 1
    assert m["gateway_events"]["review_enqueued"] == 1
    # the injected, fabricated finding was rejected by the quote check (3 accepted from extraction + 1 discovery)
    assert m["findings_verified"] == 4
    assert any("rejected 1 (quote not found in cited abstract)" in x for x in lines)
    # proposer and scorer/reviewer differ
    assert m["mock_calls"]["codex"].count("opportunity_discovery") == 1
    assert "score_projects" in m["mock_calls"]["claude"] and "cross_review" in m["mock_calls"]["claude"]
    # outbound message executed exactly once, only after approval
    assert m["approvals"] == {"executed": 1}
    assert any("transport sends recorded: 1" in x for x in lines)
    assert (tmp_path / "demo" / "reports" / "demo-report.md").is_file()
