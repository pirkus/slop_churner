"""Shared pytest fixtures for slop_churner tests."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest


@pytest.fixture()
def tmp() -> Path:
    """Provide a temporary directory (equivalent to tmp_path but named 'tmp')."""
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


@pytest.fixture(autouse=True)
def _restore_path():
    """Ensure PATH is restored after each test."""
    old_path = os.environ.get("PATH", "")
    yield
    os.environ["PATH"] = old_path
