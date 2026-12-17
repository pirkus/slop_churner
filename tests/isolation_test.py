"""Pytest tests for the `isolation` field, its `--isolation` CLI flag and the
`slop_churner.isolation` execution layer (detection, prerequisites, sandbox
construction, execution).

Everything here is offline/hermetic: `bwrap` is stood in for by a shell script on
PATH (the "sandbox" variant simply runs the command the caller asked for, on the
host, so the end-to-end paths are real), and the sandbox layout is asserted on
the argv `sandbox_argv` generates. No network, no VM, no root.
The genuine-sandbox tests at the end run only when a real `bwrap` is reachable
(on PATH, or exported as SLOP_CHURNER_BWRAP_BIN before pytest starts).
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import agent, cli, engine, isolation, planner, runner  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.config import ISOLATION_MODES, Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.state import State, Status, Task  # noqa: E402
from slop_churner.web import Handler, ServerContext, _build_cfg  # noqa: E402

# Subcommands that get the shared flags block (`common(sp)` in build_parser).
COMMON_SUBCOMMANDS = ["run", "status", "tasks", "retry", "retry-failed", "clean"]

ISOLATION_ENV_VARS = [
    isolation.BWRAP_BIN_ENV,
    isolation.NET_ENV,
    isolation.HOME_ENV,
    isolation.GIT_ENV,
    isolation.TMPFS_ENV,
    isolation.RO_BINDS_ENV,
    isolation.RW_BINDS_ENV,
    isolation.EXTRA_ARGS_ENV,
]

# Captured before the autouse fixture scrubs the environment: the real bubblewrap
# a developer may have on PATH (or exported), for the genuine-sandbox tests below.
_REAL_BWRAP = shutil.which("bwrap") or os.environ.get(isolation.BWRAP_BIN_ENV)


def fake_bwrap(directory: Path, *, name: str = "bwrap", version: str = "9.9.9",
               sandbox: bool = False, exit_code: int | None = None,
               complaint: str = "bwrap: Failed to make mount: Operation not permitted",
               record: Path | None = None) -> Path:
    """A stand-in `bwrap` executable.

    With `sandbox=True` it also behaves like a working sandbox: everything after
    `--` is executed for real (on the host, unjailed), which is what the
    end-to-end tests need from a sandbox they cannot actually boot.
    """
    bindir = directory / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    path = bindir / name
    lines = ["#!/bin/sh"]
    lines.append(f'for a in "$@"; do [ "$a" = "--version" ] && '
                 f'{{ echo "bubblewrap {version}"; exit 0; }}; done')
    if record is not None:
        # $0 is the path bwrap was invoked by, so an invocation can be found in the log.
        lines.append(f'printf \'%s\\n\' "$0" "$@" >> {shlex.quote(str(record))}')
    if exit_code is not None:
        lines.append(f'printf \'%s\\n\' {shlex.quote(complaint)} >&2')
        lines.append(f"exit {exit_code}")
    elif sandbox:
        lines.append('while [ $# -gt 0 ]; do [ "$1" = "--" ] && { shift; break; }; shift; done')
        lines.append('exec "$@"')
    else:
        lines.append("exit 0")
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o755)
    return path


def bw_config(tmp: Path, *, mode: str = "bubblewrap", repo_name: str = "target") -> Config:
    """Config over a throwaway git repo (Config requires one)."""
    repo = tmp / repo_name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    return Config(repo=repo, isolation=mode)


@pytest.fixture(autouse=True)
def _clean_isolation_env(monkeypatch) -> None:
    """Keep detection deterministic whatever the developer has exported."""
    for name in ISOLATION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def empty_path(monkeypatch, tmp: Path) -> Path:
    """A PATH that contains no bubblewrap (and nothing else)."""
    empty = tmp / "empty-path"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    return empty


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
    assert set(ISOLATION_MODES) == {"none", "bubblewrap"}


def test_isolation_defaults_to_none(repo: Path) -> None:
    cfg = Config(repo=repo)
    assert cfg.isolation == "none"


def test_isolation_bubblewrap_round_trips(repo: Path) -> None:
    cfg = Config(repo=repo, isolation="bubblewrap")
    assert cfg.isolation == "bubblewrap"
    # Re-feeding the normalized value yields the same config (state/web round-trip).
    again = Config(repo=repo, isolation=cfg.isolation)
    assert again.isolation == "bubblewrap"


@pytest.mark.parametrize("value, expected", [
    ("Bubblewrap ", "bubblewrap"),
    ("  NONE  ", "none"),
    ("BubbleWrap", "bubblewrap"),
])
def test_isolation_is_case_and_whitespace_tolerant(repo: Path, value: str,
                                                   expected: str) -> None:
    assert Config(repo=repo, isolation=value).isolation == expected


@pytest.mark.parametrize("value", [None, "", "   "])
def test_empty_isolation_normalizes_to_none(repo: Path, value) -> None:
    assert Config(repo=repo, isolation=value).isolation == "none"


@pytest.mark.parametrize("value", ["docker", "vm", "firecracker", "sandbox"])
def test_unsupported_isolation_rejected(repo: Path, value: str) -> None:
    """The mode bubblewrap replaced is not quietly accepted any more."""
    with pytest.raises(SlopChurnerError) as excinfo:
        Config(repo=repo, isolation=value)
    message = str(excinfo.value)
    assert value in message
    assert "none" in message and "bubblewrap" in message


def _subparser(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser:
    """Pull a subcommand parser out of the top-level one to inspect its own help."""
    for action in parser._subparsers._group_actions:
        for sp in action.choices.values():
            if sp.prog.split()[-1] == name:
                return sp
    raise AssertionError(f"no subparser for {name}")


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


def test_cli_isolation_bubblewrap_reaches_config(tmp: Path) -> None:
    args = cli.build_parser().parse_args(["run", "x", "--isolation", "bubblewrap"])
    args.repo = str(_git_repo(tmp))
    assert args.isolation == "bubblewrap"
    assert cli._cfg(args).isolation == "bubblewrap"


def test_cli_isolation_flows_through_retry_and_clean(tmp: Path) -> None:
    """_cfg() is shared, so the flag means the same thing on every subcommand."""
    parser = cli.build_parser()
    repo = str(_git_repo(tmp))
    args = parser.parse_args(["retry", "1", "--repo", repo, "--isolation", "bubblewrap"])
    assert cli._cfg(args).isolation == "bubblewrap"
    args = parser.parse_args(["clean", "--repo", repo])
    assert cli._cfg(args).isolation == "none"


@pytest.mark.parametrize("value", ["docker", "vm", "firecracker", ""])
def test_cli_rejects_unsupported_isolation(capsys, value: str) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run", "x", "--isolation", value])
    assert "invalid choice" in capsys.readouterr().err


def test_cli_isolation_documented_in_subcommand_help() -> None:
    """`--isolation` must name the sandbox it actually uses in every subcommand's help."""
    parser = cli.build_parser()
    for name in COMMON_SUBCOMMANDS:
        text = _subparser(parser, name).format_help()
        assert "--isolation" in text, name
        assert "bubblewrap" in text, name
        assert "firecracker" not in text, name


def test_cli_run_help_shows_isolation_choices(capsys) -> None:
    parser = cli.build_parser()
    text = _subparser(parser, "run").format_help()
    assert "{none,bubblewrap}" in text


def test_isolation_does_not_change_repo_paths(repo: Path) -> None:
    """Adding isolation must not disturb the existing worktree/state layout."""
    plain = Config(repo=repo)
    sandboxed = Config(repo=repo, isolation="bubblewrap")
    assert sandboxed.slop_churner_dir == plain.slop_churner_dir
    assert sandboxed.worktrees_dir == plain.worktrees_dir
    assert sandboxed.state_path == plain.state_path
    assert sandboxed.tasks_path == plain.tasks_path
    assert sandboxed.base_branch == plain.base_branch == "main"


# ---------------------------------------------------------------------------
# slop_churner.isolation — host-side detection
# ---------------------------------------------------------------------------

def use_path(monkeypatch, *directories: Path) -> None:
    """Put `directories` first on PATH (keeping the rest, e.g. git)."""
    monkeypatch.setenv("PATH", os.pathsep.join(
        [str(d) for d in directories] + [os.environ.get("PATH", "")]))


def test_modes_are_re_exported_from_config() -> None:
    assert isolation.MODES == ISOLATION_MODES


def test_detect_reports_unavailable_with_no_bubblewrap_on_path(empty_path: Path) -> None:
    det = isolation.detect()
    assert det["available"] is False
    assert det["binary"] is None
    assert det["version"] is None
    assert isolation.BWRAP_BIN_ENV in det["detail"]


def test_detect_reads_the_version_of_a_fake_bubblewrap(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp, version="9.9.9")
    use_path(monkeypatch, binary.parent)
    det = isolation.detect()
    assert det["available"] is True
    assert det["binary"] == str(binary)
    assert "9.9.9" in (det["version"] or "")
    assert "9.9.9" in det["detail"]


def test_detect_honours_the_binary_override(tmp: Path, monkeypatch) -> None:
    on_path = fake_bwrap(tmp / "on-path", version="7.7.7")
    override = fake_bwrap(tmp / "elsewhere", name="bwrap-custom", version="9.9.9")
    monkeypatch.setenv("PATH", str(on_path.parent))
    monkeypatch.setenv(isolation.BWRAP_BIN_ENV, str(override))
    det = isolation.detect()
    assert det["available"] is True
    assert det["binary"] == str(override)
    assert "9.9.9" in (det["version"] or "")


def test_detect_honours_the_override_with_no_bubblewrap_on_path(
        tmp: Path, monkeypatch, empty_path: Path) -> None:
    override = fake_bwrap(tmp / "elsewhere", name="bwrap-custom", version="9.9.9")
    monkeypatch.setenv(isolation.BWRAP_BIN_ENV, str(override))
    det = isolation.detect()
    assert det["available"] is True
    assert det["binary"] == str(override)


def test_detect_reports_unavailable_when_the_version_probe_fails(tmp: Path,
                                                                monkeypatch) -> None:
    """No version, and nothing proved usable: the mode is reported unusable."""
    bindir = tmp / "bin"
    bindir.mkdir()
    binary = bindir / "bwrap"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    det = isolation.detect()
    assert det["available"] is False
    assert det["sandbox"] is None
    assert "--version" in det["detail"]


def test_detect_reports_an_unusable_sandbox_with_the_host_complaint(
        tmp: Path, monkeypatch) -> None:
    """The usual failure (no user namespaces) is reported with a fix hint."""
    binary = fake_bwrap(tmp, exit_code=1,
                       complaint="bwrap: No permissions to create new namespace, "
                                 "likely because the kernel does not allow nonprivileged user namespaces")
    use_path(monkeypatch, binary.parent)
    det = isolation.detect()
    assert det["available"] is False
    assert det["sandbox"] is False
    assert "user namespaces" in det["detail"]
    assert "9.9.9" in det["detail"]


def test_detect_never_raises_if_the_version_probe_blows_up(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)

    def boom(_binary: str) -> str | None:
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(isolation, "_run_version", boom)
    det = isolation.detect()
    assert det["available"] is False
    assert "exploded" in det["detail"]


def test_detect_reports_the_network_and_home_posture(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    assert isolation.detect()["net"] == "shared"        # default: the agent needs its provider
    monkeypatch.setenv(isolation.NET_ENV, "1")
    assert isolation.detect()["net"] == "isolated"
    assert isolation.detect()["home"] == "host"
    monkeypatch.setenv(isolation.HOME_ENV, "sandbox")
    assert isolation.detect()["home"] == "sandbox"


# ---------------------------------------------------------------------------
# slop_churner.isolation — prerequisites
# ---------------------------------------------------------------------------

def test_prerequisites_report_a_missing_binary(tmp: Path, monkeypatch) -> None:
    cfg = bw_config(tmp)                      # git first: PATH is about to be emptied
    empty = tmp / "no-binaries"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    ok, missing = isolation.prerequisites(cfg)
    assert ok is False
    assert any("bubblewrap" in item for item in missing)
    assert all(isolation.BWRAP_BIN_ENV in item for item in missing)


def test_prerequisites_accept_a_working_bubblewrap(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    assert isolation.prerequisites(bw_config(tmp)) == (True, [])


def test_prerequisites_name_an_unusable_sandbox(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp, exit_code=1)
    use_path(monkeypatch, binary.parent)
    ok, missing = isolation.prerequisites(bw_config(tmp))
    assert ok is False
    assert len(missing) == 1
    assert "cannot start a sandbox" in missing[0]
    assert isolation.BWRAP_BIN_ENV in missing[0]


def test_prerequisites_check_the_configured_binds(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    keep = tmp / "statements"
    keep.mkdir()
    monkeypatch.setenv(isolation.RO_BINDS_ENV, f"{keep}:/data {tmp}/missing-ro")
    monkeypatch.setenv(isolation.RW_BINDS_ENV, str(tmp / "missing-rw"))
    ok, missing = isolation.prerequisites(cfg)
    assert ok is False
    assert len(missing) == 2, missing          # the bind that exists is not complained about
    assert any("missing-ro" in item and isolation.RO_BINDS_ENV in item for item in missing)
    assert any("missing-rw" in item and isolation.RW_BINDS_ENV in item for item in missing)


def test_require_bubblewrap_names_a_missing_binary(tmp: Path, monkeypatch) -> None:
    cfg = bw_config(tmp)                      # git first: PATH is about to be emptied
    empty = tmp / "no-binaries"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.require_bubblewrap(cfg)
    assert "isolation=bubblewrap requires bubblewrap" in str(excinfo.value)
    assert isolation.BWRAP_BIN_ENV in str(excinfo.value)


def test_require_bubblewrap_lists_every_missing_prerequisite(tmp: Path,
                                                            monkeypatch) -> None:
    binary = fake_bwrap(tmp, exit_code=1)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    monkeypatch.setenv(isolation.RO_BINDS_ENV, str(tmp / "not-here"))
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.require_bubblewrap(cfg)
    message = str(excinfo.value)
    assert "isolation=bubblewrap is not usable on this host" in message
    assert "cannot start a sandbox" in message
    assert "not-here" in message
    for env in (isolation.BWRAP_BIN_ENV, isolation.NET_ENV, isolation.TMPFS_ENV):
        assert env in message, env


def test_require_bubblewrap_is_quiet_when_the_setup_is_complete(tmp: Path,
                                                                monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    isolation.require_bubblewrap(bw_config(tmp))  # must not raise


# ---------------------------------------------------------------------------
# slop_churner.isolation — sandbox construction
# ---------------------------------------------------------------------------

def test_sandbox_argv_jails_the_host_and_reopens_the_worktree(tmp: Path,
                                                              monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()

    argv = isolation.sandbox_argv(cfg, ["pytest", "-q"], work)

    assert argv[0] == str(binary)
    assert "--die-with-parent" in argv
    for flag in isolation.BASE_UNSHARE:
        assert flag in argv, flag
    # Everything on the host is there, but read-only; the worktree is the exception.
    assert argv[argv.index("--ro-bind"):argv.index("--ro-bind") + 3] == ["--ro-bind", "/", "/"]
    assert ["--bind", str(work), str(work)] in [argv[i:i + 3] for i in range(len(argv))]
    # …plus a private device tree and procfs, and writable scratch dirs.
    assert ["--dev", "/dev"] == argv[argv.index("--dev"):argv.index("--dev") + 2]
    assert ["--proc", "/proc"] == argv[argv.index("--proc"):argv.index("--proc") + 2]
    assert ["--tmpfs", "/tmp"] in [argv[i:i + 2] for i in range(len(argv))]
    # The command is passed through, untouched, after `--`.
    assert argv[argv.index("--") + 1:] == ["pytest", "-q"]
    # The host's network stays reachable by default: the agent stage calls its provider.
    assert "--unshare-net" not in argv
    # …and the command can tell it is sandboxed.
    assert argv[argv.index("--setenv"):argv.index("--setenv") + 3] == [
        "--setenv", *isolation.MARKER_ENV]


def test_sandbox_argv_unshares_the_network_when_asked(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    monkeypatch.setenv(isolation.NET_ENV, "1")
    argv = isolation.sandbox_argv(bw_config(tmp), ["true"], tmp)
    assert "--unshare-net" in argv


@pytest.mark.parametrize("value", ["1", "yes", "on", "isolate", "TRUE"])
def test_net_env_accepts_the_usual_yes_spellings(value: str, monkeypatch) -> None:
    monkeypatch.setenv(isolation.NET_ENV, value)
    assert isolation.net_isolated() is True


@pytest.mark.parametrize("value", ["0", "no", "off", "share", "", "wat"])
def test_net_env_defaults_to_sharing_the_network(value: str, monkeypatch) -> None:
    """Default is shared: a sandboxed agent still has to reach its provider API."""
    monkeypatch.setenv(isolation.NET_ENV, value)
    assert isolation.net_isolated() is False


def test_sandbox_argv_gives_the_sandbox_a_private_home(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    monkeypatch.setenv(isolation.HOME_ENV, "sandbox")
    cfg = bw_config(tmp)
    argv = isolation.sandbox_argv(cfg, ["true"], tmp)

    private = cfg.worktrees_dir / "sandbox-home"
    assert private.is_dir()
    assert ["--bind", str(private), str(private)] in [argv[i:i + 3] for i in range(len(argv))]
    assert ["--setenv", "HOME", str(private)] in [argv[i:i + 3] for i in range(len(argv))]


def test_sandbox_argv_keeps_the_host_home_writable_by_default(tmp: Path,
                                                              monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    home = tmp / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    argv = isolation.sandbox_argv(bw_config(tmp), ["true"], tmp)

    assert ["--bind", str(home), str(home)] in [argv[i:i + 3] for i in range(len(argv))]
    assert ["--setenv", "HOME"] not in [argv[i:i + 2] for i in range(len(argv))]


def test_sandbox_argv_binds_the_git_dir_of_a_linked_worktree(tmp: Path,
                                                             monkeypatch) -> None:
    """`git` in a linked worktree writes through the repository's .git; without
    that bind every git command inside the sandbox fails."""
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    repo = isolated_repo(tmp)
    wt = tmp / "wt"
    wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", str(wt), "-b", "sbx"],
                   check=True, capture_output=True)

    argv = isolation.sandbox_argv(Config(repo=repo, isolation="bubblewrap"),
                                  ["git", "status"], wt)
    assert ["--bind", str(repo / ".git"), str(repo / ".git")] in [
        argv[i:i + 3] for i in range(len(argv))]


def test_sandbox_argv_can_leave_the_git_dir_read_only(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    monkeypatch.setenv(isolation.GIT_ENV, "0")
    repo = isolated_repo(tmp)
    argv = isolation.sandbox_argv(Config(repo=repo, isolation="bubblewrap"),
                                  ["git", "status"], repo)
    assert ["--bind", str(repo / ".git"), str(repo / ".git")] not in [
        argv[i:i + 3] for i in range(len(argv))]


def test_sandbox_argv_masks_what_the_environment_names(tmp: Path, monkeypatch) -> None:
    """A mask is mounted last, so it wins over the read-write bind of its parent."""
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    secret = tmp / "secrets"
    secret.mkdir()
    monkeypatch.setenv(isolation.TMPFS_ENV, f"{secret} {tmp / 'other'}")
    monkeypatch.setenv(isolation.HOME_ENV, "host")
    monkeypatch.setenv("HOME", str(tmp))

    argv = isolation.sandbox_argv(bw_config(tmp), ["true"], tmp)
    masked = [argv[i + 1] for i, a in enumerate(argv) if a == "--tmpfs"]
    bound = [i for i, a in enumerate(argv) if a == "--bind" and argv[i + 1] == str(tmp)]
    assert str(secret) in masked and str(tmp / "other") in masked
    assert bound, "HOME/the worktree is bound read-write"
    assert argv.index("--tmpfs", bound[-1]) > bound[-1], "masks are mounted after the binds"


def test_sandbox_argv_adds_extra_binds_and_flags(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    data = tmp / "statements"
    data.mkdir()
    out = tmp / "cache"
    out.mkdir()
    monkeypatch.setenv(isolation.RO_BINDS_ENV, f"{data}:/data")
    monkeypatch.setenv(isolation.RW_BINDS_ENV, str(out))
    monkeypatch.setenv(isolation.EXTRA_ARGS_ENV, "--cap-drop ALL")

    argv = isolation.sandbox_argv(bw_config(tmp), ["true"], tmp)
    triplets = [argv[i:i + 3] for i in range(len(argv))]
    assert ["--ro-bind", str(data), "/data"] in triplets
    assert ["--bind", str(out), str(out)] in triplets
    assert ["--cap-drop", "ALL"] in [argv[i:i + 2] for i in range(len(argv))]


def test_sandbox_argv_takes_read_only_binds_from_the_caller(tmp: Path,
                                                            monkeypatch) -> None:
    """The provider catalog lives outside the worktree; the sandbox gets it read-only."""
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    catalog = tmp / "catalog"
    catalog.mkdir()
    argv = isolation.sandbox_argv(bw_config(tmp), ["pi"], tmp, ro_binds=[catalog])
    assert ["--ro-bind", str(catalog), str(catalog)] in [
        argv[i:i + 3] for i in range(len(argv))]


def test_sandbox_argv_runs_a_shell_string_through_bin_sh(tmp: Path, monkeypatch) -> None:
    """Test commands arrive as `VAR=x cmd` strings; the sandbox runs them with sh."""
    binary = fake_bwrap(tmp)
    use_path(monkeypatch, binary.parent)
    argv = isolation.sandbox_argv(bw_config(tmp), "BUDGET_INPUT_DIR=/data cargo test",
                                  tmp, shell=True)
    assert argv[-4:] == ["--", "/bin/sh", "-c", "BUDGET_INPUT_DIR=/data cargo test"]


def test_sandbox_argv_quotes_an_argv_list_for_the_shell_only_when_asked(tmp: Path) -> None:
    assert isolation.command_argv(["echo", "a b"], shell=True) == [
        "/bin/sh", "-c", "echo 'a b'"]
    assert isolation.command_argv(["echo", "a b"], shell=False) == ["echo", "a b"]
    assert isolation.command_argv("echo 'a b'", shell=False) == ["echo", "a b"]


def test_command_argv_refuses_an_empty_command() -> None:
    with pytest.raises(SlopChurnerError):
        isolation.command_argv([], shell=False)


# ---------------------------------------------------------------------------
# slop_churner.isolation — execution (isolation=none)
# ---------------------------------------------------------------------------

def test_run_none_executes_the_command_locally(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(cfg, ["sh", "-c", "echo hello; pwd"], work, timeout=10)
    assert res.ok is True and res.returncode == 0
    assert "hello" in res.output
    assert str(work) in res.output


def test_run_none_streams_stdout_to_on_output(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    seen: list[str] = []
    res = isolation.run(cfg, ["sh", "-c", "echo one; echo two"], tmp,
                        timeout=10, on_output=seen.append)
    assert res.ok is True
    assert seen == ["one\n", "two\n"]


def test_run_none_reports_exit_status_and_stderr(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    res = isolation.run(cfg, ["sh", "-c", "echo out; echo bad >&2; exit 3"], tmp, timeout=10)
    assert res.ok is False and res.returncode == 3
    assert "out" in res.output and "[stderr]" in res.output and "bad" in res.output


def test_run_none_supports_shell_strings(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    res = isolation.run(cfg, "echo a; echo b", tmp, timeout=10, shell=True)
    assert (res.ok, res.returncode) == (True, 0)
    assert res.output.split() == ["a", "b"]


def test_run_none_honours_the_timeout(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    res = isolation.run(cfg, ["sh", "-c", "echo half; sleep 10"], tmp, timeout=1)
    assert res.ok is False and res.returncode == -1
    assert "timed out after 1s" in res.output and "half" in res.output
    assert res.duration >= 1


def test_run_none_reports_a_missing_command(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    res = isolation.run(cfg, ["definitely-not-a-command"], tmp, timeout=10)
    assert res.ok is False and res.returncode == 127
    assert "command not found" in res.output


def test_run_rejects_an_unknown_mode(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    cfg.isolation = "firecracker"
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.run(cfg, ["true"], tmp, timeout=5)
    assert "bubblewrap" in str(excinfo.value)


# ---------------------------------------------------------------------------
# slop_churner.isolation — execution (isolation=bubblewrap)
# ---------------------------------------------------------------------------

def test_run_bubblewrap_refuses_when_prerequisites_are_missing(tmp: Path,
                                                               monkeypatch) -> None:
    binary = fake_bwrap(tmp, exit_code=1)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.run(cfg, ["true"], tmp, timeout=5)
    assert "isolation=bubblewrap is not usable on this host" in str(excinfo.value)


def test_run_bubblewrap_refuses_without_a_binary(tmp: Path, monkeypatch) -> None:
    cfg = bw_config(tmp)                      # git first: PATH is about to be emptied
    empty = tmp / "no-binaries"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.run(cfg, ["true"], tmp, timeout=5)
    assert isolation.BWRAP_BIN_ENV in str(excinfo.value)


def test_run_isolated_refuses_without_prerequisites(tmp: Path, monkeypatch) -> None:
    cfg = bw_config(tmp)
    monkeypatch.setattr(isolation, "bwrap_binary", lambda: None)
    with pytest.raises(SlopChurnerError):
        isolation.run_isolated(cfg, ["true"], tmp, timeout=5)


def test_run_isolated_builds_the_sandbox_invocation(tmp: Path, monkeypatch) -> None:
    """The bwrap argv that actually ran is exactly what `sandbox_argv` produced."""
    recorded = tmp / "argv.txt"
    binary = fake_bwrap(tmp, sandbox=True, record=recorded)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()

    expected = isolation.sandbox_argv(cfg, "printf done", work, shell=True)
    res = isolation.run(cfg, "printf done", work, timeout=20, shell=True)
    assert res.ok is True, res.output

    lines = recorded.read_text().splitlines()
    # The record also holds the throwaway probe sandbox; take the real invocation.
    start = max(i for i, line in enumerate(lines) if line == str(binary))
    assert lines[start:] == expected


def test_run_isolated_runs_the_command_and_its_edits_reach_the_worktree(
        tmp: Path, monkeypatch) -> None:
    """No stubbing: the command really runs, and the worktree is where it writes."""
    binary = fake_bwrap(tmp, sandbox=True)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()
    (work / "keep.txt").write_text("host copy\n")

    seen: list[str] = []
    res = isolation.run(cfg, ["sh", "-c", "echo written > made.txt; echo running"],
                        work, timeout=20, on_output=seen.append)

    assert res.ok is True and res.returncode == 0, res.output
    assert res.output == "running"
    assert seen == ["running\n"]
    assert (work / "keep.txt").read_text() == "host copy\n"
    assert (work / "made.txt").read_text() == "written\n"


def test_run_isolated_propagates_the_command_exit_status(tmp: Path,
                                                         monkeypatch) -> None:
    binary = fake_bwrap(tmp, sandbox=True)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    res = isolation.run(cfg, ["sh", "-c", "echo 1 failed; echo why >&2; exit 2"],
                        tmp, timeout=20)
    assert res.ok is False and res.returncode == 2
    assert "1 failed" in res.output and "[stderr]" in res.output and "why" in res.output


def test_run_isolated_kills_the_sandbox_on_timeout(tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp, sandbox=True)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    t0 = time.time()
    res = isolation.run(cfg, ["sh", "-c", "echo half-way; sleep 30"], tmp, timeout=1)
    assert res.ok is False and res.returncode == -1
    assert "timed out after 1s" in res.output
    assert "half-way" in res.output
    assert time.time() - t0 < 15, "the sandbox was not killed promptly"


def test_run_isolated_reports_a_missing_bubblewrap_mid_run(tmp: Path,
                                                           monkeypatch) -> None:
    """`bwrap` vanishing between validation and execution is a result, not a crash."""
    cfg = bw_config(tmp)
    ghost = tmp / "bwrap-that-is-not-there"
    monkeypatch.setattr(isolation, "bwrap_binary", lambda: str(ghost))
    monkeypatch.setattr(isolation, "_probe", lambda _binary: (True, ""))

    res = isolation.run(cfg, ["true"], tmp, timeout=10)
    assert res.ok is False and res.returncode == 127
    assert "command not found" in res.output


def test_run_isolated_hands_the_caller_environment_to_the_command(tmp: Path,
                                                                  monkeypatch) -> None:
    binary = fake_bwrap(tmp, sandbox=True)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    res = isolation.run(cfg, ["sh", "-c", "echo $SLOP_CHURNER_PROVIDER_KEY"], tmp,
                        timeout=10, env={**os.environ, "SLOP_CHURNER_PROVIDER_KEY": "sekrit"})
    assert res.ok is True
    assert res.output == "sekrit"


def test_run_isolated_validates_the_host_before_invoking(tmp: Path,
                                                         monkeypatch) -> None:
    binary = fake_bwrap(tmp, sandbox=True)
    use_path(monkeypatch, binary.parent)
    cfg = bw_config(tmp)
    calls: list = []
    real = isolation.prerequisites

    def spy(cfg_):
        calls.append(cfg_)
        return real(cfg_)

    monkeypatch.setattr(isolation, "prerequisites", spy)
    isolation.run(cfg, ["true"], tmp, timeout=10)
    isolation.run(cfg, ["true"], tmp, timeout=10)
    assert len(calls) == 2, "every isolated call re-validates the host"


# ---------------------------------------------------------------------------
# Real bubblewrap sandbox (skipped unless a real bwrap is reachable)
# ---------------------------------------------------------------------------

@pytest.fixture
def real_bwrap(monkeypatch) -> str:
    if not _REAL_BWRAP:
        pytest.skip(f"no `bwrap` on PATH (or export {isolation.BWRAP_BIN_ENV}) "
                    "to run the genuine sandbox tests")
    monkeypatch.setenv(isolation.BWRAP_BIN_ENV, str(_REAL_BWRAP))
    return str(_REAL_BWRAP)


def test_a_real_sandbox_runs_a_command_and_keeps_its_writes(tmp: Path,
                                                            real_bwrap: str) -> None:
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()
    (work / "a.txt").write_text("hi\n")

    res = isolation.run(cfg, ["sh", "-c", "echo sandboxed; pwd; echo new > b.txt; "
                                          "printenv SLOP_CHURNER_ISOLATED"], work, timeout=60)
    assert res.ok is True, res.output
    assert "sandboxed" in res.output
    assert str(work) in res.output                      # cwd is the real worktree
    assert res.output.splitlines()[-1] == "1"           # the sandbox marker env
    assert (work / "a.txt").read_text() == "hi\n"
    assert (work / "b.txt").read_text() == "new\n"      # written inside, visible outside


def test_a_real_sandbox_cannot_write_to_the_read_only_host_tree(tmp: Path,
                                                                real_bwrap: str) -> None:
    """The point of the mode: the worktree is the only project path that can change."""
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()
    probe = f"/etc/slop-churner-probe-{tmp.name}"

    res = isolation.run(cfg, ["sh", "-c", f"echo x > {probe}"], work, timeout=60)
    assert res.ok is False
    assert "Read-only file system" in res.output
    assert not Path(probe).exists()


def test_a_real_sandbox_gets_its_own_tmp_so_host_temp_paths_need_a_bind(
        tmp: Path, real_bwrap: str) -> None:
    """`/tmp` is a fresh tmpfs inside the sandbox: a host temp dir is only reachable
    through a bind (`ro_binds`/`rw_binds`, which is how the provider catalog reaches
    the agent)."""
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()
    host_temp = Path(tempfile.gettempdir()) / f"slop-churner-host-{tmp.name}"
    host_temp.write_text("host copy\n")

    res = isolation.run(cfg, ["sh", "-c", f"cat {host_temp}"], work, timeout=60)
    assert res.ok is False and res.returncode != 0
    assert host_temp.read_text() == "host copy\n"      # the host file is untouched

    res = isolation.run(cfg, ["sh", "-c", f"cat {host_temp}"], work, timeout=60,
                        ro_binds=[host_temp])
    assert res.ok is True, res.output
    assert res.output.strip() == "host copy"


def test_rw_binds_let_the_sandbox_write_a_bound_host_dir(tmp: Path,
                                                         real_bwrap: str) -> None:
    """`rw_binds`: the writable twin of `ro_binds`.

    The provider catalog needs it: pi records `trust.json` (and its lock file)
    inside the `--agent-dir` it is handed, so mounting the catalog read-only
    kills pi at startup with EROFS before it prints a single transcript line.
    """
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()
    host_temp = Path(tempfile.gettempdir()) / f"slop-churner-rw-{tmp.name}"
    host_temp.mkdir()
    (host_temp / "models.json").write_text("{}\n")
    probe = host_temp / "trust.json.lock"

    res = isolation.run(cfg, ["sh", "-c", f"mkdir {probe}"], work, timeout=60,
                        ro_binds=[host_temp])
    assert res.ok is False and "Read-only file system" in res.output

    res = isolation.run(cfg, ["sh", "-c", f"mkdir {probe}"] , work, timeout=60,
                        rw_binds=[host_temp])
    assert res.ok is True, res.output
    assert probe.is_dir()


def test_a_real_sandbox_masks_what_the_environment_names(tmp: Path,
                                                         real_bwrap: str,
                                                         monkeypatch) -> None:
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()
    secret = tmp / "secret"
    secret.mkdir()
    (secret / "id_rsa").write_text("private\n")
    monkeypatch.setenv(isolation.TMPFS_ENV, str(secret))

    res = isolation.run(cfg, ["sh", "-c", f"ls {secret}"], work, timeout=60)
    assert res.returncode == 0                       # ls succeeds: the dir is empty
    assert res.output.strip() == "", res.output
    assert (secret / "id_rsa").read_text() == "private\n"   # the host copy is untouched


def test_a_real_sandbox_keeps_git_working_in_a_linked_worktree(tmp: Path,
                                                              real_bwrap: str) -> None:
    """The git bind is the difference between a usable task worktree and a useless one."""
    repo = isolated_repo(tmp)
    cfg = Config(repo=repo, base_branch="main", isolation="bubblewrap")
    wt = cfg.worktrees_dir / "wt"
    wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", str(wt), "-b", "sbx"],
                   check=True, capture_output=True)

    res = isolation.run(cfg, ["git", "commit", "--allow-empty", "-m", "from the sandbox"],
                        wt, timeout=90)
    assert res.ok is True, res.output
    subject = subprocess.run(["git", "-C", str(wt), "log", "-1", "--format=%s"],
                             capture_output=True, text=True).stdout.strip()
    assert subject == "from the sandbox"


def test_a_real_sandbox_without_the_git_bind_breaks_git(tmp: Path, real_bwrap: str,
                                                        monkeypatch) -> None:
    """In a linked worktree the git dir lives outside the worktree, so without the
    bind every git command in the sandbox fails."""
    monkeypatch.setenv(isolation.GIT_ENV, "0")
    repo = isolated_repo(tmp)
    cfg = Config(repo=repo, base_branch="main", isolation="bubblewrap")
    wt = cfg.worktrees_dir / "wt"
    wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", str(wt), "-b", "sbx"],
                   check=True, capture_output=True)

    res = isolation.run(cfg, ["git", "commit", "--allow-empty", "-m", "nope"], wt,
                        timeout=90)
    assert res.ok is False
    assert "git" in res.output.lower()


def test_a_real_sandbox_gets_its_own_pid_tree(tmp: Path, real_bwrap: str) -> None:
    """The sandbox is its own PID namespace: its PID tree starts at 1, not at the
    host's process numbering."""
    cfg = bw_config(tmp)
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(cfg, ["sh", "-c", "echo $$"], work, timeout=60)
    assert res.ok is True, res.output
    pid = int(res.output.strip())
    assert pid < 10, res.output            # bwrap's own init tree, not the host's
    assert pid != os.getpid()


# ---------------------------------------------------------------------------
# runner / agent / engine: the stages go through the isolation layer
# ---------------------------------------------------------------------------

def isolated_repo(parent: Path) -> Path:
    """Throwaway repo with a real commit, for tests that build worktrees on it."""
    repo = _git_repo(parent)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "slop-churner@test"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "slop-churner"],
                   check=True, capture_output=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"],
                   check=True, capture_output=True)
    return repo


def isolated_config(parent: Path, *, mode: str = "bubblewrap") -> Config:
    """Config over `isolated_repo`, i.e. one a real task could run on."""
    return Config(repo=isolated_repo(parent), base_branch="main", isolation=mode)


def default_result(argv, cwd: Path) -> isolation.IsolatedResult:
    return isolation.IsolatedResult(True, "", 0, 0.1)


def _implementer_and_tests():
    """Responder for the whole-loop tests: the sandbox implements, then tests pass.

    Agent commands arrive as an argv list, test commands as a shell string.
    """
    def responder(argv, cwd: Path) -> isolation.IsolatedResult:
        if isinstance(argv, list):
            prompt = argv[argv.index("-p") + 1]
            if "self-review stage" in prompt:
                return isolation.IsolatedResult(True, "APPROVE\n- looks complete", 0, 0.2)
            # Whatever the sandbox wrote is already in the real worktree.
            (cwd / "app.py").write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def subtract(a, b):\n    return a - b\n")
            return isolation.IsolatedResult(True, "implemented subtract", 0, 0.5)
        return isolation.IsolatedResult(True, "2 passed", 0, 0.3)
    return responder


class FakeIsolation:
    """Stand-in for `isolation.run` / `require_bubblewrap`: records, runs nothing."""

    def __init__(self, responder=None) -> None:
        self._responder = responder or default_result
        self.calls: list[dict] = []
        self.checked: list[Config] = []

    def require_bubblewrap(self, cfg: Config) -> None:
        self.checked.append(cfg)

    def run(self, cfg, argv, cwd, *, timeout, shell=False, capture=True,
            env=None, ro_binds=(), rw_binds=(), on_output=None) -> isolation.IsolatedResult:
        res = self._responder(argv, Path(cwd))
        if on_output is not None:  # live progress must still reach the caller
            for line in res.output.splitlines(keepends=True):
                on_output(line)
        self.calls.append({
            "argv": argv, "cwd": Path(cwd), "timeout": timeout, "shell": shell,
            "env": env, "ro_binds": list(ro_binds), "rw_binds": list(rw_binds),
            "prompt": (argv[argv.index("-p") + 1]
                       if isinstance(argv, list) and "-p" in argv else ""),
        })
        return res

    @property
    def agent_calls(self) -> list[dict]:
        return [c for c in self.calls if isinstance(c["argv"], list)]

    @property
    def test_calls(self) -> list[dict]:
        return [c for c in self.calls if isinstance(c["argv"], str)]


def install_fake_isolation(monkeypatch, responder=None) -> FakeIsolation:
    """Route every isolated command through a recorder (no sandbox, no bwrap)."""
    fake = FakeIsolation(responder)
    monkeypatch.setattr(isolation, "run", fake.run)
    monkeypatch.setattr(isolation, "require_bubblewrap", fake.require_bubblewrap)
    return fake


# The real entry points, captured at import time: some other test module stubs
# `runner.run_agent` / `planner.run_agent` process-wide, and those tests need
# the real ones to prove the stages reach the isolation layer.
_REAL_RUN_AGENT = agent.run_agent


@pytest.fixture
def real_agent(monkeypatch):
    """Undo any global agent stub for the duration of a test."""
    monkeypatch.setattr(runner, "run_agent", _REAL_RUN_AGENT)
    monkeypatch.setattr(planner, "run_agent", _REAL_RUN_AGENT)
    return _REAL_RUN_AGENT


def test_run_tests_runs_a_real_command_when_isolation_is_none(tmp: Path) -> None:
    """The default mode keeps testing a plain local shell command in the worktree."""
    cfg = bw_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = runner.run_tests(cfg, work, "printf 'ok\\n' > wrote.txt; echo suite passed")
    assert res.ok is True and res.returncode == 0
    assert "suite passed" in res.output
    assert (work / "wrote.txt").read_text() == "ok\n"


def test_run_tests_reports_a_failing_local_command(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = runner.run_tests(cfg, work, "echo 1 failed; echo why >&2; exit 2")
    assert res.ok is False
    assert res.returncode == 2
    assert "1 failed" in res.output and "[stderr]" in res.output and "why" in res.output


def test_run_tests_keeps_the_timeout_message_when_isolation_is_none(tmp: Path) -> None:
    cfg = bw_config(tmp, mode="none")
    cfg.test_timeout = 1
    work = tmp / "work"
    work.mkdir()
    res = runner.run_tests(cfg, work, "echo half-way; sleep 10")
    assert res.ok is False and res.returncode == -1
    assert "tests timed out after 1s" in res.output
    assert "half-way" in res.output


def test_run_tests_still_skips_a_missing_test_command(tmp: Path, monkeypatch) -> None:
    fake = install_fake_isolation(monkeypatch)
    cfg = bw_config(tmp, mode="none")
    res = runner.run_tests(cfg, tmp, None)
    assert res.ok is True and res.returncode == 0
    assert "no test command" in res.output
    assert fake.calls == []


def test_run_tests_goes_through_isolation_run_in_bubblewrap_mode(tmp: Path,
                                                                monkeypatch) -> None:
    cfg = isolated_config(tmp)
    fake = install_fake_isolation(
        monkeypatch,
        responder=lambda argv, cwd: isolation.IsolatedResult(True, "5 passed", 0, 1.25))
    work = tmp / "work"
    work.mkdir()
    res = runner.run_tests(cfg, work, "pytest -q tests")

    assert (res.ok, res.output, res.returncode) == (True, "5 passed", 0)
    call = fake.test_calls[0]
    assert call["argv"] == "pytest -q tests"      # the configured command, verbatim
    assert call["shell"] is True
    assert call["cwd"] == work                    # the task worktree, not the repo
    assert call["timeout"] == cfg.test_timeout


def test_run_tests_timeout_in_bubblewrap_mode_keeps_the_stage_message(tmp: Path,
                                                                     monkeypatch) -> None:
    cfg = isolated_config(tmp)

    def timed_out(argv, cwd):
        return isolation.IsolatedResult(
            False, "timed out after 900s\n3 passed, 1 still running", -1, 900.0,
            error="timed out after 900s")

    fake = install_fake_isolation(monkeypatch, responder=timed_out)
    res = runner.run_tests(cfg, tmp, "pytest -q")
    assert res.ok is False and res.returncode == -1
    assert "tests timed out after 900s" in res.output
    assert "3 passed, 1 still running" in res.output
    assert len(fake.test_calls) == 1


def test_failing_isolated_result_fails_the_test_stage(tmp: Path, monkeypatch) -> None:
    """A red run inside the sandbox is just a failed stage — no exception escapes."""
    cfg = isolated_config(tmp)
    fake = install_fake_isolation(
        monkeypatch,
        responder=lambda argv, cwd: isolation.IsolatedResult(
            False, "1 failed\nAssertionError: subtract missing", 1, 0.4))
    res = runner.run_tests(cfg, tmp, "pytest -q")
    assert res.ok is False and res.returncode == 1
    assert "subtract missing" in res.output
    assert len(fake.test_calls) == 1


def test_a_sandbox_that_refuses_becomes_a_failed_test_stage(tmp: Path,
                                                           monkeypatch) -> None:
    """Even a mid-run prerequisite failure must not crash the fix loop."""
    cfg = isolated_config(tmp)

    def refuse(cfg_, argv, cwd, *, timeout, shell=False, capture=True,
               env=None, ro_binds=(), rw_binds=(), on_output=None):
        raise SlopChurnerError("isolation=bubblewrap is not usable on this host")

    monkeypatch.setattr(isolation, "run", refuse)
    res = runner.run_tests(cfg, tmp, "pytest -q")
    assert res.ok is False and res.returncode == -1
    assert "could not run in isolation" in res.output


def test_agent_in_bubblewrap_mode_runs_through_isolation(tmp: Path,
                                                        monkeypatch) -> None:
    """The very argv `_build_cmd` produces is what travels through isolation.run."""
    cfg = isolated_config(tmp)
    transcript = "\n".join(json.dumps(ev) for ev in (
        {"type": "message_update",
         "assistantMessageEvent": {"type": "text_start"}},
        {"type": "message_update",
         "assistantMessageEvent": {"type": "text_delta",
                                   "delta": "added subtract()"}},
        {"type": "message_end",
         "message": {"role": "assistant",
                     "content": [{"type": "text", "text": "added subtract()"}],
                     "stopReason": "end_turn"}},
    ))
    fake = install_fake_isolation(
        monkeypatch,
        responder=lambda argv, cwd: isolation.IsolatedResult(True, transcript, 0, 2.5))
    work = tmp / "work"
    work.mkdir()

    seen: list[str] = []
    res = agent.run_agent(cfg, "add subtract", cwd=work, label="task 1",
                          quiet=True, on_output=seen.append)

    assert res.ok is True and res.returncode == 0 and res.duration == 2.5
    assert res.output == "added subtract()"       # rebuilt from the JSONL transcript

    call = fake.agent_calls[0]
    argv = call["argv"]
    assert argv[0] == cfg.agent_cmd
    assert argv[1:3] == ["--mode", "json"]        # pi + on_output => JSON mode
    assert argv[3:5] == ["-p", "add subtract"]
    assert call["cwd"] == work
    assert call["timeout"] == cfg.agent_timeout
    # The sandbox inherits the agent's environment, like the local path does.
    assert call["env"] is not None and call["env"].get("NO_COLOR") == "1"
    # Live progress is forwarded once, formatted: the raw JSONL records are the
    # wire format between pi and here (one per streamed token, each with a usage
    # snapshot), never what the caller watches.
    assert seen == ["\n\u270e response\n", "added subtract()"]


def test_isolated_agent_end_to_end_in_the_fake_sandbox(tmp: Path,
                                                       fake_sandbox_config: Config) -> None:
    """No stubbing: the real isolation layer runs the agent argv, its JSON stream
    comes back as the answer, and its edits land in the worktree."""
    cfg = fake_sandbox_config
    work = tmp / "work"
    work.mkdir()
    (work / "keep.txt").write_text("host copy\n")
    seen: list[str] = []
    res = agent.run_agent(cfg, "implement it", cwd=work, quiet=True,
                          on_output=seen.append)

    assert res.ok is True and res.returncode == 0, res.output
    assert res.output == "done in the sandbox"
    assert any("done in the sandbox" in line for line in seen)  # streamed live
    assert (work / "keep.txt").read_text() == "host copy\n"
    assert (work / "made.txt").read_text().strip() == "written-by-the-agent"


@pytest.fixture
def fake_sandbox_config(tmp: Path, monkeypatch) -> Config:
    """Config whose agent and sandbox are both shell scripts (no VM, no provider)."""
    binary = fake_bwrap(tmp, sandbox=True)
    use_path(monkeypatch, binary.parent)
    bindir = tmp / "agent-bin"
    bindir.mkdir()
    pi = bindir / "pi"           # basename "pi" => JSON mode, like the real agent
    transcript = "\n".join(json.dumps(ev) for ev in (
        {"type": "message_update",
         "assistantMessageEvent": {"type": "text_delta",
                                   "delta": "done in the sandbox"}},
        {"type": "message_end",
         "message": {"role": "assistant",
                     "content": [{"type": "text", "text": "done in the sandbox"}],
                     "stopReason": "end_turn"}},
    ))
    pi.write_text(
        "#!/bin/sh\n"
        "echo written-by-the-agent > made.txt\n"
        f"printf '%s\\n' {shlex.quote(transcript)}\n"
    )
    pi.chmod(0o755)
    cfg = bw_config(tmp)
    cfg.agent_cmd = str(pi)
    return cfg


def test_isolated_agent_reports_a_missing_command(tmp: Path, monkeypatch) -> None:
    cfg = isolated_config(tmp)
    cfg.agent_cmd = "not-installed"          # not `pi`, so the output is kept verbatim
    fake = install_fake_isolation(
        monkeypatch,
        responder=lambda argv, cwd: isolation.IsolatedResult(
            False, "sh: not-installed: not found\n", 127, 0.2))
    res = agent.run_agent(cfg, "hi", cwd=tmp, quiet=True, on_output=lambda line: None)
    assert res.ok is False and res.returncode == 127
    assert "not found" in res.output
    assert len(fake.agent_calls) == 1


def test_isolated_agent_timeout_reads_like_the_local_path(tmp: Path,
                                                         monkeypatch) -> None:
    cfg = isolated_config(tmp)

    def hang(argv, cwd):
        return isolation.IsolatedResult(
            False, "timed out after 1800s", -1, 1800.0, error="timed out after 1800s")

    install_fake_isolation(monkeypatch, responder=hang)
    res = agent.run_agent(cfg, "hi", cwd=tmp, quiet=True, on_output=lambda line: None)
    assert res.ok is False and res.returncode == -1
    assert res.output.startswith("agent timed out after 1800s")


def test_isolated_agent_that_cannot_sandbox_reports_the_refusal(tmp: Path,
                                                               monkeypatch) -> None:
    """A host that lost bubblewrap mid-run fails the agent stage with the reason."""
    binary = fake_bwrap(tmp, exit_code=1)
    use_path(monkeypatch, binary.parent)
    cfg = isolated_config(tmp)
    res = agent.run_agent(cfg, "hi", cwd=tmp, quiet=True, on_output=lambda line: None)
    assert res.ok is False and res.returncode == -1
    assert "bubblewrap" in res.output
    assert "bubblewrap" in (res.error or "")


def test_isolated_agent_keeps_the_provider_agent_dir_on_the_host(tmp: Path,
                                                                monkeypatch) -> None:
    """The catalog is not copied into the worktree; the sandbox reads it in place."""
    cfg = isolated_config(tmp)
    cfg.provider_url = "http://127.0.0.1:9/v1"
    cfg.provider_api_key = "sekrit"
    cfg.model = "model-x"
    monkeypatch.setattr(agent, "provider_models", lambda url, api_key=None: ["model-x"])

    seen: dict = {}

    def responder(argv, cwd):
        catalog_path = Path(argv[argv.index("--agent-dir") + 1])
        seen["argv"] = argv
        seen["cwd"] = cwd
        seen["catalog"] = json.loads((catalog_path / "models.json").read_text()) \
            if (catalog_path / "models.json").is_file() else None
        return isolation.IsolatedResult(True, "done", 0, 0.1)

    fake = install_fake_isolation(monkeypatch, responder=responder)

    work = tmp / "work"
    work.mkdir()
    res = agent.run_agent(cfg, "hi", cwd=work, quiet=True)

    assert res.ok is True and res.output == "done"
    argv = seen["argv"]
    # The catalog keeps its absolute host path: the sandbox mounts the host 1:1.
    # …and it must be writable there: pi records trust.json inside the agent-dir.
    catalog = Path(argv[argv.index("--agent-dir") + 1])
    assert catalog.is_absolute()
    assert catalog in [Path(p) for p in fake.agent_calls[0]["rw_binds"]]
    assert "--provider" in argv and argv[argv.index("--provider") + 1] == "slop-churner"
    body = seen["catalog"]["providers"]["slop-churner"]
    assert body["models"] == [{"id": "model-x"}]
    # The key crosses as an environment variable, so the catalog keeps its reference.
    assert body["apiKey"] == "$SLOP_CHURNER_PROVIDER_KEY"
    assert fake.agent_calls[0]["env"]["SLOP_CHURNER_PROVIDER_KEY"] == "sekrit"
    # …and nothing of it ever lands in the worktree (it must never be committed).
    assert list(work.rglob("*")) == []


def test_agent_in_none_mode_never_touches_isolation_run(tmp: Path, monkeypatch) -> None:
    """The default mode keeps its own local streaming path, untouched."""
    repo = isolated_repo(tmp)
    script = tmp / "fake_agent"
    script.write_text("#!/bin/sh\necho local agent\n")
    script.chmod(0o755)
    cfg = Config(repo=repo, base_branch="main", agent_cmd=str(script), isolation="none")
    fake = install_fake_isolation(monkeypatch)

    seen: list[str] = []
    res = agent.run_agent(cfg, "hi", cwd=tmp, quiet=True, on_output=seen.append)
    assert res.ok is True and res.output == "local agent"
    assert seen == ["local agent\n"]
    assert fake.calls == []


def test_run_task_routes_every_stage_through_isolation(tmp: Path, monkeypatch,
                                                       real_agent) -> None:
    """A whole task (implement -> test -> review -> PR) on a bubblewrap host."""
    cfg = isolated_config(tmp)
    repo = cfg.repo
    fake = install_fake_isolation(monkeypatch, responder=_implementer_and_tests())
    state = State(prompt="add a subtract function", base_branch="main",
                  test_cmd="pytest -q",
                  tasks=[Task(id=1, title="Add a subtract function",
                              description="Add subtract(a, b) to app.py.")])
    task = state.tasks[0]

    runner.run_task(cfg, state, task)

    assert task.status is Status.DONE, task.last_error
    assert task.iterations == 1
    assert len(fake.agent_calls) == 2           # implement + self-review
    assert len(fake.test_calls) == 1
    assert all(c["argv"][0] == cfg.agent_cmd for c in fake.agent_calls)
    assert fake.test_calls[0]["argv"] == "pytest -q"
    # The sandboxed implementer's edits reached the worktree and the merge.
    assert "def subtract" in (repo / "app.py").read_text()
    assert list(cfg.log_dir.glob("task*-*/01-test.log")), "the test stage is logged"


def test_failing_isolated_test_feeds_the_fix_loop(tmp: Path, monkeypatch,
                                                  real_agent) -> None:
    """rc=1 inside the sandbox behaves exactly like a red local test: one fix round."""
    cfg = isolated_config(tmp)
    tests = {"n": 0}
    fix_prompts: list[str] = []

    def responder(argv, cwd):
        if isinstance(argv, list):
            prompt = argv[argv.index("-p") + 1]
            if "fix stage" in prompt:
                fix_prompts.append(prompt)
            if "self-review stage" in prompt:
                return isolation.IsolatedResult(True, "APPROVE", 0, 0.1)
            (cwd / "app.py").write_text(
                "def add(a, b):\n    return a + b\n\ndef subtract(a, b):\n    return a - b\n")
            return isolation.IsolatedResult(True, "implemented subtract", 0, 0.4)
        tests["n"] += 1
        if tests["n"] == 1:
            return isolation.IsolatedResult(
                False, "1 failed\nAssertionError: subtract missing", 1, 0.3)
        return isolation.IsolatedResult(True, "2 passed", 0, 0.3)

    fake = install_fake_isolation(monkeypatch, responder=responder)
    state = State(prompt="add a subtract function", base_branch="main",
                  test_cmd="pytest -q",
                  tasks=[Task(id=1, title="Add a subtract function",
                              description="Add subtract(a, b) to app.py.")])
    task = state.tasks[0]

    runner.run_task(cfg, state, task)   # must not raise

    assert task.status is Status.DONE, task.last_error
    assert task.iterations == 2, task.iterations
    assert len(fake.test_calls) == 2
    assert len(fix_prompts) == 1 and "PROBLEM: test" in fix_prompts[0]
    assert "subtract missing" in fix_prompts[0]   # the sandboxed failure reached the fixer


def test_exhausted_fix_loop_fails_the_task_after_isolated_tests(tmp: Path,
                                                                monkeypatch,
                                                                real_agent) -> None:
    cfg = isolated_config(tmp)
    cfg.max_iterations = 2
    install_fake_isolation(
        monkeypatch,
        responder=lambda argv, cwd: isolation.IsolatedResult(
            False, "1 failed\nAssertionError: subtract missing", 1, 0.3)
        if isinstance(argv, str) else isolation.IsolatedResult(True, "implemented", 0, 0.1))
    state = State(prompt="p", base_branch="main", test_cmd="pytest -q",
                  tasks=[Task(id=1, title="Add a subtract function", description="d")])
    task = state.tasks[0]

    runner.run_task(cfg, state, task)

    assert task.status is Status.FAILED
    assert task.iterations == 2
    assert "stage=test" in (task.last_error or "")


def test_engine_validates_bubblewrap_once_before_any_stage(tmp: Path,
                                                          monkeypatch,
                                                          real_agent) -> None:
    """A whole engine run on a bubblewrap host: validated up front, then every
    agent/test command handed to the isolation layer."""
    cfg = isolated_config(tmp)
    fake = install_fake_isolation(monkeypatch, responder=_implementer_and_tests())
    plan = planner.Plan(
        test_cmd="pytest -q",
        tasks=[planner.Task(id=1, title="Add a subtract function",
                            description="Add subtract(a, b) to app.py.")])

    report = engine.run(cfg, "add subtract", plan=plan)

    assert report.all_done, report.failed[0].last_error if report.failed else report
    assert len(fake.checked) == 1, "require_bubblewrap runs exactly once, up front"
    assert fake.checked[0] is cfg
    assert len(fake.agent_calls) == 2            # implement + self-review
    assert len(fake.test_calls) == 1
    staged = subprocess.run(["git", "show", "slop-churner/run:app.py"],
                            cwd=str(cfg.repo), capture_output=True, text=True).stdout
    assert "def subtract" in staged


def test_engine_skips_validation_on_a_dry_run(tmp: Path, monkeypatch,
                                              real_agent) -> None:
    cfg = isolated_config(tmp)
    fake = install_fake_isolation(monkeypatch, responder=_implementer_and_tests())
    plan = planner.Plan(test_cmd="pytest -q",
                        tasks=[planner.Task(id=1, title="t", description="d")])

    engine.run(cfg, "add subtract", dry_run=True, plan=plan)
    assert fake.checked == [], "a dry run executes nothing, so nothing to validate"
    assert fake.calls == []


def test_engine_does_not_validate_bubblewrap_in_none_mode(tmp: Path, monkeypatch) -> None:
    cfg = isolated_config(tmp, mode="none")
    fake = install_fake_isolation(monkeypatch, responder=_implementer_and_tests())

    def stub_agent(cfg_, prompt, **kw):
        # The gate parses the reviewer's verdict (slop_churner/review.py), so the
        # stub has to answer the self-review stage with an actual verdict line;
        # what this test cares about is the isolation validation, not the review.
        if "self-review stage" in prompt:
            return AgentResult(True, "APPROVE\n- looks complete", 0, 0.1)
        return AgentResult(True, "implemented", 0, 0.1)

    monkeypatch.setattr(runner, "run_agent", stub_agent)
    plan = planner.Plan(test_cmd="pytest -q",
                        tasks=[planner.Task(id=1, title="t", description="d")])

    report = engine.run(cfg, "add subtract", plan=plan)
    assert report.all_done
    assert fake.checked == [], "only --isolation bubblewrap triggers validation"
    assert fake.test_calls, "the test stage still goes through isolation.run"


def test_engine_refuses_bubblewrap_isolation_without_the_prerequisites(
        tmp: Path, monkeypatch) -> None:
    """No bubblewrap on PATH: one clear message, and no agent calls at all."""
    cfg = isolated_config(tmp)  # real validation here: nothing is patched away
    empty = tmp / "no-binaries"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))   # after the repo/commit above needed git

    calls = {"agent": 0}

    def no_agent(*a, **k):
        calls["agent"] += 1
        raise AssertionError("no agent may run when the host lacks bubblewrap")

    monkeypatch.setattr(runner, "run_agent", no_agent)
    monkeypatch.setattr(planner, "run_agent", no_agent)

    with pytest.raises(SlopChurnerError) as excinfo:
        engine.run(cfg, "add subtract")

    message = str(excinfo.value)
    assert "isolation=bubblewrap" in message
    assert isolation.BWRAP_BIN_ENV in message   # names what is missing
    assert calls["agent"] == 0
    assert not cfg.state_path.exists(), "planning must never have started"
    assert not cfg.tasks_path.exists()
    assert not cfg.worktrees_dir.exists(), "no task worktrees were created"


# ---------------------------------------------------------------------------
# Exposing the mode over the web API (/api/runs, GET /api/isolation)
# ---------------------------------------------------------------------------

WEB_PLAN_JSON = json.dumps({
    "test_cmd": "pytest -q",
    "tasks": [{"title": "Add a subtract function",
               "description": "Add subtract(a, b) to app.py."}],
})


def stub_web_agent(monkeypatch) -> None:
    """No real agent/provider for the web tests: one stub model, one fixed plan."""
    monkeypatch.setattr(agent, "list_models",
                        lambda command="pi": ["stub-model"])
    monkeypatch.setattr(planner, "run_agent",
                        lambda *a, **k: AgentResult(True, WEB_PLAN_JSON, 0, 0.1))


def open_server(tmp: Path) -> tuple[ServerContext, ThreadingHTTPServer, str]:
    """Boot the real Handler in-process on a random port (models_test style)."""
    ctx = ServerContext(tmp / "slop-churner.db")
    Handler.ctx = ctx
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return ctx, httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def close_server(ctx: ServerContext, httpd: ThreadingHTTPServer) -> None:
    """Let any worker finish its last store access, then shut the server down."""
    deadline = time.time() + 20
    while ctx.workers and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)
    httpd.shutdown()
    httpd.server_close()
    ctx.store.close()


def web_call(method: str, url: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.status, json.loads(res.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def wait_for_status(ctx: ServerContext, run_id: int, statuses: set[str],
                    timeout: float = 30) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        row = ctx.store.get_run(run_id)
        if row and row["status"] in statuses:
            return row["status"]
        time.sleep(0.05)
    raise TimeoutError(f"run {run_id} never reached {statuses}")


def test_web_build_cfg_carries_isolation(repo: Path) -> None:
    """_build_cfg is the single place every web worker builds its Config from."""
    assert _build_cfg({"repo": str(repo)}).isolation == "none"
    for absent in (None, "", "  "):
        assert _build_cfg({"repo": str(repo), "isolation": absent}).isolation == "none"
    assert _build_cfg({"repo": str(repo), "isolation": "bubblewrap"}).isolation == "bubblewrap"
    # Unknown modes are rejected by Config itself, same wording as the API.
    with pytest.raises(SlopChurnerError) as excinfo:
        _build_cfg({"repo": str(repo), "isolation": "docker"})
    assert "none" in str(excinfo.value) and "bubblewrap" in str(excinfo.value)


def test_web_run_accepts_bubblewrap_isolation(tmp: Path, repo: Path,
                                             monkeypatch) -> None:
    stub_web_agent(monkeypatch)
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("POST", f"{base}/api/runs", {
            "prompt": "add a subtract function", "repo": str(repo),
            "isolation": "bubblewrap"})
        assert code == 201, body
        run_id = body["run_id"]
        assert wait_for_status(ctx, run_id, {"awaiting_approval", "error"}) == "awaiting_approval"

        code, run = web_call("GET", f"{base}/api/runs/{run_id}")
        assert code == 200, run
        assert run["params"]["isolation"] == "bubblewrap", run
        # ...in the stored params too: they are what approval/retry rebuild from.
        stored = ctx.store.get_run(run_id)["params"]
        assert stored["isolation"] == "bubblewrap", stored
        assert _build_cfg({**stored, "repo": str(repo)}).isolation == "bubblewrap"
    finally:
        close_server(ctx, httpd)


@pytest.mark.parametrize("value", [None, "", "   ", "none", "NONE "])
def test_web_run_defaults_to_no_isolation(tmp: Path, repo: Path, monkeypatch,
                                          value) -> None:
    """Absent/null/blank means 'none', and it is stored normalized."""
    stub_web_agent(monkeypatch)
    ctx, httpd, base = open_server(tmp)
    try:
        body = {"prompt": "add a subtract function", "repo": str(repo)}
        if value is not None:
            body["isolation"] = value
        code, created = web_call("POST", f"{base}/api/runs", body)
        assert code == 201, created
        run_id = created["run_id"]
        assert wait_for_status(ctx, run_id, {"awaiting_approval", "error"}) == "awaiting_approval"
        assert web_call("GET", f"{base}/api/runs/{run_id}")[1]["params"]["isolation"] == "none"
    finally:
        close_server(ctx, httpd)


@pytest.mark.parametrize("value", ["docker", "vm", "sandbox", "none-ish", 42])
def test_web_run_rejects_an_unknown_isolation_without_a_run_row(
        tmp: Path, repo: Path, monkeypatch, value) -> None:
    """A doomed run row is never created: the mode is checked before create_run."""
    stub_web_agent(monkeypatch)
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("POST", f"{base}/api/runs", {
            "prompt": "add a subtract function", "repo": str(repo),
            "isolation": value})
        assert code == 400, (value, body)
        assert body == {"error": "isolation must be one of: none, bubblewrap"}, body
        assert web_call("GET", f"{base}/api/runs")[1] == {"runs": []}
        assert ctx.store.list_runs(include_archived=True) == []
    finally:
        close_server(ctx, httpd)


def test_web_isolation_endpoint_reports_the_modes_and_the_host(
        tmp: Path, monkeypatch, empty_path: Path) -> None:
    """GET /api/isolation: the two modes plus this server's bubblewrap state."""
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("GET", f"{base}/api/isolation")
        assert code == 200, body
        assert set(body) == {"modes", "bubblewrap"}, body
        assert set(body["modes"]) == set(isolation.MODES) == {"none", "bubblewrap"}
        assert body["modes"] == list(ISOLATION_MODES)
        assert body["bubblewrap"]["available"] is False  # PATH has no bwrap
        assert isolation.BWRAP_BIN_ENV in body["bubblewrap"]["detail"]
    finally:
        close_server(ctx, httpd)


def test_web_isolation_endpoint_reports_an_available_bubblewrap(
        tmp: Path, monkeypatch) -> None:
    binary = fake_bwrap(tmp, version="9.9.9")
    use_path(monkeypatch, binary.parent)
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("GET", f"{base}/api/isolation")
        assert code == 200, body
        bw = body["bubblewrap"]
        assert bw["available"] is True
        assert bw["binary"] == str(binary)
        assert "9.9.9" in (bw["version"] or "")
        assert bw["net"] == "shared"
    finally:
        close_server(ctx, httpd)


def test_web_isolation_endpoint_never_500s_on_a_broken_host_probe(
        tmp: Path, monkeypatch) -> None:
    def boom() -> dict:
        raise OSError("host probe exploded")

    monkeypatch.setattr(isolation, "detect", boom)
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("GET", f"{base}/api/isolation")
        assert code == 200, body
        assert set(body["modes"]) == {"none", "bubblewrap"}
        assert body["bubblewrap"]["available"] is False
        assert "exploded" in body["bubblewrap"]["detail"]
    finally:
        close_server(ctx, httpd)


def test_web_run_keeps_isolation_through_plan_review_and_execution(
        tmp: Path, monkeypatch, real_agent) -> None:
    """The mode survives review: stored params -> Config -> isolation layer."""
    repo = isolated_repo(tmp)
    fake = install_fake_isolation(monkeypatch, responder=_implementer_and_tests())
    stub_web_agent(monkeypatch)
    ctx, httpd, base = open_server(tmp)
    try:
        code, created = web_call("POST", f"{base}/api/runs", {
            "prompt": "add a subtract function", "repo": str(repo),
            "base": "main", "isolation": "bubblewrap"})
        assert code == 201, created
        run_id = created["run_id"]
        assert wait_for_status(ctx, run_id, {"awaiting_approval", "error"}) == "awaiting_approval"

        # Edit the plan: the run keeps its params, only tasks/test cmd change.
        code, updated = web_call("PUT", f"{base}/api/runs/{run_id}/plan", {
            "tasks": [{"task_id": 1, "title": "Add a subtract function",
                       "description": "Add subtract(a, b) to app.py."},
                      {"task_id": 2, "title": "Add a multiply function",
                       "description": "Add multiply(a, b) to app.py."}],
            "test_cmd": "pytest -q"})
        assert code == 200, updated
        assert web_call("GET", f"{base}/api/runs/{run_id}")[1]["params"]["isolation"] == "bubblewrap"

        code, approved = web_call("POST", f"{base}/api/runs/{run_id}/approve")
        assert code == 200, approved
        status = wait_for_status(ctx, run_id,
                                 {"awaiting_acceptance", "error", "failed"})
        assert status == "awaiting_acceptance", ctx.store.get_run(run_id)["error"]

        assert [t["status"] for t in ctx.store.get_tasks(run_id)] == ["done", "done"]
        # The approved run validated the host once, then sandboxed every stage.
        assert [c.isolation for c in fake.checked] == ["bubblewrap"], fake.checked
        assert len(fake.agent_calls) == 4, fake.agent_calls   # 2 x (implement + review)
        assert len(fake.test_calls) == 2, fake.test_calls
        assert all(c["argv"] == "pytest -q" for c in fake.test_calls)
        # Staged on the run branch; the base branch stayed clean.
        assert "def subtract" in subprocess.run(
            ["git", "-C", str(repo), "show", f"slop-churner/run-{run_id}:app.py"],
            capture_output=True, text=True).stdout
        assert "def subtract" not in (repo / "app.py").read_text()
        assert web_call("GET", f"{base}/api/runs/{run_id}")[1]["params"]["isolation"] == "bubblewrap"
    finally:
        close_server(ctx, httpd)


if __name__ == "__main__":
    # pytest-native: these tests take pytest's fixtures (`tmp_path`, `monkeypatch`, this
    # module's own `_cfg`/`fake_bwrap` helpers), so importing this file defines them and
    # runs none of them — the old `python3 tests/isolation_test.py` invocation used to exit 0
    # having checked nothing. Hand the file to pytest, so the same invocation does what it looks
    # like it is doing.
    raise SystemExit(pytest.main([__file__, "-q"]))
