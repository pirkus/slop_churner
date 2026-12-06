"""Pytest tests for the core Config `isolation` field and its validation."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner.config import ISOLATION_MODES, Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402


@pytest.fixture
def repo(tmp: Path) -> Path:
    """Config.__post_init__ rejects non-git directories, so hand it a real repo."""
    subprocess.run(["git", "init", "-b", "main", str(tmp)], check=True, capture_output=True)
    return tmp


def test_isolation_modes_are_the_two_supported_sandboxes() -> None:
    """ISOLATION_MODES is the single source of truth shared by CLI and web."""
    assert set(ISOLATION_MODES) == {"none", "firecracker"}


def test_isolation_defaults_to_none(repo: Path) -> None:
    cfg = Config(repo=repo)
    assert cfg.isolation == "none"


def test_isolation_firecracker_round_trips(repo: Path) -> None:
    cfg = Config(repo=repo, isolation="firecracker")
    assert cfg.isolation == "firecracker"
    # Re-feeding the normalized value yields the same config (state/web round-trip).
    again = Config(repo=repo, isolation=cfg.isolation)
    assert again.isolation == "firecracker"


@pytest.mark.parametrize("value, expected", [
    ("Firecracker ", "firecracker"),
    ("  NONE  ", "none"),
    ("FireCracker", "firecracker"),
])
def test_isolation_is_case_and_whitespace_tolerant(repo: Path, value: str,
                                                   expected: str) -> None:
    assert Config(repo=repo, isolation=value).isolation == expected


@pytest.mark.parametrize("value", [None, "", "   "])
def test_empty_isolation_normalizes_to_none(repo: Path, value) -> None:
    assert Config(repo=repo, isolation=value).isolation == "none"


@pytest.mark.parametrize("value", ["docker", "vm", "sandbox"])
def test_unsupported_isolation_rejected(repo: Path, value: str) -> None:
    with pytest.raises(SlopChurnerError) as excinfo:
        Config(repo=repo, isolation=value)
    message = str(excinfo.value)
    assert value in message
    assert "none" in message and "firecracker" in message


def test_isolation_does_not_change_repo_paths(repo: Path) -> None:
    """Adding isolation must not disturb the existing worktree/state layout."""
    plain = Config(repo=repo)
    sandboxed = Config(repo=repo, isolation="firecracker")
    assert sandboxed.slop_churner_dir == plain.slop_churner_dir
    assert sandboxed.worktrees_dir == plain.worktrees_dir
    assert sandboxed.state_path == plain.state_path
    assert sandboxed.tasks_path == plain.tasks_path
    assert sandboxed.base_branch == plain.base_branch == "main"
