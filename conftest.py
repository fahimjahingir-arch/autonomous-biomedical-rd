"""Shared pytest configuration for tests/ and evals/."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))  # also works without an editable install

from cbid_rnd.db import Database


@pytest.fixture(autouse=True)
def _close_databases() -> Iterator[None]:
    """Tests build many contexts; close each one's main-thread SQLite connection when the test ends."""
    yield
    Database.close_all_in_thread()
