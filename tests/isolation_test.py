"""Pytest tests for the `isolation` field and its `--isolation` CLI flag."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import cli  # noqa: E402
from slop_churner.config import ISOLATION_MODES, Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402

# Subcommands that get the shared flags block (`common(sp)` in build_parser).
COMMON_SUBCOMMANDS = ["run", "status", "tasks", "retry", "retry-failed", "clean"]


@pytest.fixture
def repo(tmp: Path) -> Path:
    """Config.__post_init__ rejects non-git directories, so hand it a real repo."""
    subprocess.run(["git", "init", "-b", "main", str(tmp)], check=True, capture_output=True)
    return tmp


def _git_repo(parent: Path) -> Path:
    """A throwaway git repo for the CLI tests (Config requires one)."""
    d = parent / "target"
    d.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(d)], check=True, capture_output=True)
    return d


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


def _subparser(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser:
    """Pull a subcommand parser out of the top-level one to inspect its own help."""
    for action in parser._subparsers._group_actions:
        for sp in action.choices.values():
            if sp.prog == f"slop-churner {name}":
                return sp
    raise AssertionError(f"no subcommand parser named {name}")


def test_isolation_defaults_to_none_on_every_common_subcommand() -> None:
    parser = cli.build_parser()
    for name in COMMON_SUBCOMMANDS:
        argv = [name, "1"] if name == "retry" else ([name, "x"] if name == "run" else [name])
        args = parser.parse_args(argv)
        assert args.isolation == "none", name


def test_cli_isolation_default_reaches_config(tmp: Path) -> None:
    args = cli.build_parser().parse_args(["run", "x"])
    args.repo = str(_git_repo(tmp))
    assert args.isolation == "none"
    assert cli._cfg(args).isolation == "none"


def test_cli_isolation_firecracker_reaches_config(tmp: Path) -> None:
    args = cli.build_parser().parse_args(["run", "x", "--isolation", "firecracker"])
    args.repo = str(_git_repo(tmp))
    assert args.isolation == "firecracker"
    cfg = cli._cfg(args)
    assert cfg.isolation == "firecracker"


def test_cli_isolation_flows_through_retry_and_clean(tmp: Path) -> None:
    """_cfg() is shared, so the flag means the same thing on every subcommand."""
    parser = cli.build_parser()
    repo = str(_git_repo(tmp))
    args = parser.parse_args(["retry", "1", "--repo", repo, "--isolation", "firecracker"])
    assert cli._cfg(args).isolation == "firecracker"
    args = parser.parse_args(["clean", "--repo", repo])
    assert cli._cfg(args).isolation == "none"


@pytest.mark.parametrize("value", ["docker", "vm", "sandbox", ""])
def test_cli_rejects_unsupported_isolation(capsys, value: str) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run", "x", "--isolation", value])
    assert "invalid choice" in capsys.readouterr().err


def test_cli_isolation_documented_in_subcommand_help() -> None:
    parser = cli.build_parser()
    for name in COMMON_SUBCOMMANDS:
        help_text = _subparser(parser, name).format_help()
        assert "--isolation" in help_text, name
        m = re.search(r"--isolation \{([^}]*)\}", help_text)
        assert m is not None, name
        # Exactly the two modes ISOLATION_MODES declares, nothing else.
        assert set(m.group(1).split(",")) == {"none", "firecracker"}


def test_cli_run_help_shows_isolation_choices(capsys) -> None:
    """`slop-churner run --help` documents the flag with its two choices."""
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run", "--help"])
    out = capsys.readouterr().out
    assert "--isolation" in out
    m = re.search(r"--isolation \{([^}]*)\}", out)
    assert m is not None and set(m.group(1).split(",")) == set(ISOLATION_MODES)


def test_isolation_does_not_change_repo_paths(repo: Path) -> None:
    """Adding isolation must not disturb the existing worktree/state layout."""
    plain = Config(repo=repo)
    sandboxed = Config(repo=repo, isolation="firecracker")
    assert sandboxed.slop_churner_dir == plain.slop_churner_dir
    assert sandboxed.worktrees_dir == plain.worktrees_dir
    assert sandboxed.state_path == plain.state_path
    assert sandboxed.tasks_path == plain.tasks_path
    assert sandboxed.base_branch == plain.base_branch == "main"
