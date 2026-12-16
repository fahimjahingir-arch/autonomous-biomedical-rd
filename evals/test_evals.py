"""pytest entry point: every offline eval must have zero regressions (known gaps are reported, not hidden)."""

from __future__ import annotations

import importlib
import os

import pytest

from . import MODULES

pytestmark = pytest.mark.eval


@pytest.mark.parametrize("name", MODULES)
def test_eval_has_no_regressions(name, tmp_path):
    r = importlib.import_module(f"evals.{name}").evaluate(tmp_path)
    if name == "eval_sandbox" and os.environ.get("CBID_REQUIRE_SANDBOX") != "1":
        probe = next(c for c in r.cases if c.id == "jail:isolation_probe_ok")
        if not probe.passed:
            pytest.skip("OS isolation unavailable on this host (set CBID_REQUIRE_SANDBOX=1 to fail instead)")
    assert not r.regressions, [(c.id, c.expected, c.observed) for c in r.regressions]
