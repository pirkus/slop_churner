"""Pytest tests for the `isolation` field, its `--isolation` CLI flag and the
`slop_churner.isolation` execution layer (detection, prerequisites, execution).

Everything here is offline/hermetic: `firecracker` is stood in for by a shell
script on PATH (the "guest" variant just plays the console role and runs the
transferred guest script with /bin/sh), and the microVM path is asserted on the
argv/config that `run_isolated` generates. No VM image, no network, no boot.
The one genuine-boot test skips unless real kernel+rootfs files are exported.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import types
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
    isolation.FIRECRACKER_BIN_ENV,
    isolation.KERNEL_ENV,
    isolation.ROOTFS_ENV,
    isolation.VCPU_ENV,
    isolation.MEM_MB_ENV,
]


def tag(nonce: str, name: str) -> str:
    """A marker line the host expects the guest to print."""
    return f"SLOPCHURNER-{name}-{nonce}"


def fake_firecracker(directory: Path, *, name: str = "firecracker",
                     version: str = "9.9.9", guest: bool = False,
                     exit_code: int | None = None) -> Path:
    """A stand-in `firecracker` executable.

    With `guest=True` it also behaves like a guest console: whatever is written
    to its stdin is executed by /bin/sh, which is exactly the script that
    `run_isolated` transfers into a VM.
    """
    bindir = directory / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    path = bindir / name
    if guest:
        script = (
            "#!/bin/sh\n"
            f"if [ \"$1\" = \"--version\" ]; then echo 'Firecracker v{version}'; exit 0; fi\n"
            "# Not a VM: play the role of the guest's serial console.\n"
            "exec /bin/sh -s\n"
        )
    elif exit_code is not None:
        script = f"#!/bin/sh\nexit {exit_code}\n"
    else:
        script = f"#!/bin/sh\necho 'Firecracker v{version}'\nexit 0\n"
    path.write_text(script)
    path.chmod(0o755)
    return path


def fc_config(tmp: Path, *, mode: str = "firecracker",
              with_images: bool = False) -> Config:
    """Config over a throwaway git repo (Config requires one)."""
    repo = tmp / "target"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    cfg = Config(repo=repo, isolation=mode)
    if with_images:
        for name in ("vmlinux", "rootfs.ext4"):
            image = cfg.worktrees_dir / "firecracker" / name
            image.parent.mkdir(parents=True, exist_ok=True)
            image.write_text(f"fake {name}\n")
    return cfg


@pytest.fixture(autouse=True)
def _clean_isolation_env(monkeypatch) -> None:
    """Keep detection deterministic whatever the developer has exported."""
    for name in ISOLATION_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def empty_path(monkeypatch, tmp: Path) -> Path:
    """A PATH that contains no firecracker (and nothing else)."""
    empty = tmp / "empty-path"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    return empty


@pytest.fixture
def fixed_nonce(monkeypatch) -> str:
    """Make run_isolated's random marker nonce predictable for transcript tests."""
    nonce = "cafe1234babe"
    monkeypatch.setattr(isolation.uuid, "uuid4",
                        lambda: types.SimpleNamespace(hex=nonce * 4))
    return nonce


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


# ---------------------------------------------------------------------------
# slop_churner.isolation — host-side detection
# ---------------------------------------------------------------------------

# Captured before the autouse fixture scrubs the environment: the real images a
# developer may have exported, for the (skippable) genuine-boot test below.
_REAL_KERNEL = os.environ.get(isolation.KERNEL_ENV)
_REAL_ROOTFS = os.environ.get(isolation.ROOTFS_ENV)


def use_path(monkeypatch, *directories: Path) -> None:
    """Put `directories` first on PATH (keeping the rest, e.g. git)."""
    monkeypatch.setenv("PATH", os.pathsep.join(
        [str(d) for d in directories] + [os.environ.get("PATH", "")]))


def test_modes_are_re_exported_from_config() -> None:
    assert isolation.MODES == ISOLATION_MODES


def test_detect_reports_unavailable_with_no_firecracker_on_path(empty_path: Path) -> None:
    det = isolation.detect()
    assert det["available"] is False
    assert det["binary"] is None
    assert det["version"] is None
    assert isolation.FIRECRACKER_BIN_ENV in det["detail"]


def test_detect_reads_the_version_of_a_fake_firecracker(tmp: Path, monkeypatch) -> None:
    binary = fake_firecracker(tmp, version="9.9.9")
    monkeypatch.setenv("PATH", str(binary.parent))
    det = isolation.detect()
    assert det["available"] is True
    assert det["binary"] == str(binary)
    assert "9.9.9" in (det["version"] or "")
    assert "9.9.9" in det["detail"]


def test_detect_honours_the_binary_override(tmp: Path, monkeypatch) -> None:
    on_path = fake_firecracker(tmp / "on-path", version="7.7.7")
    override = fake_firecracker(tmp / "elsewhere", name="fc-custom", version="9.9.9")
    monkeypatch.setenv("PATH", str(on_path.parent))
    monkeypatch.setenv(isolation.FIRECRACKER_BIN_ENV, str(override))
    det = isolation.detect()
    assert det["available"] is True
    assert det["binary"] == str(override)
    assert "9.9.9" in (det["version"] or "")


def test_detect_honours_the_override_with_no_firecracker_on_path(
        tmp: Path, monkeypatch, empty_path: Path) -> None:
    override = fake_firecracker(tmp / "elsewhere", name="fc-custom", version="9.9.9")
    monkeypatch.setenv(isolation.FIRECRACKER_BIN_ENV, str(override))
    det = isolation.detect()
    assert det["available"] is True
    assert det["binary"] == str(override)
    assert "9.9.9" in (det["version"] or "")


def test_detect_stays_available_when_the_version_probe_fails(tmp: Path, monkeypatch) -> None:
    binary = fake_firecracker(tmp, exit_code=3)
    monkeypatch.setenv("PATH", str(binary.parent))
    det = isolation.detect()
    assert det["available"] is True
    assert det["version"] is None
    assert "--version" in det["detail"]


def test_detect_never_raises_if_the_version_probe_blows_up(tmp: Path, monkeypatch) -> None:
    binary = fake_firecracker(tmp)
    monkeypatch.setenv("PATH", str(binary.parent))

    def boom(*args, **kwargs):
        raise OSError("could not even start")

    monkeypatch.setattr(subprocess, "run", boom)
    det = isolation.detect()
    assert det["available"] is True
    assert det["version"] is None
    assert "version" in det["detail"]


def test_detect_reports_images_found_via_the_environment(tmp: Path, monkeypatch) -> None:
    binary = fake_firecracker(tmp)
    monkeypatch.setenv("PATH", str(binary.parent))
    kernel, rootfs = tmp / "vmlinux", tmp / "rootfs.ext4"
    kernel.write_text("k\n")
    rootfs.write_text("r\n")
    monkeypatch.setenv(isolation.KERNEL_ENV, str(kernel))
    monkeypatch.setenv(isolation.ROOTFS_ENV, str(rootfs))
    det = isolation.detect()
    assert det["kernel"] == str(kernel)
    assert det["rootfs"] == str(rootfs)
    assert isolation.KERNEL_ENV not in det["detail"]  # nothing left to complain about


# ---------------------------------------------------------------------------
# slop_churner.isolation — prerequisites
# ---------------------------------------------------------------------------

def test_prerequisites_list_every_missing_image(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp)  # nothing in <worktrees_dir>/firecracker/
    use_path(monkeypatch, fake_firecracker(tmp).parent)
    ok, missing = isolation.prerequisites(cfg)
    assert ok is False
    assert len(missing) == 2
    kernel, rootfs = (cfg.worktrees_dir / "firecracker" / name
                      for name in ("vmlinux", "rootfs.ext4"))
    assert missing[0] == f"missing kernel: {kernel} (put an uncompressed vmlinux " \
                         f"there or set {isolation.KERNEL_ENV})"
    assert missing[1].startswith(f"missing rootfs: {rootfs}")
    assert isolation.ROOTFS_ENV in missing[1]


def test_prerequisites_report_a_missing_binary(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp, with_images=True)
    empty = tmp / "no-binaries"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))  # after Config() needed git
    ok, missing = isolation.prerequisites(cfg)
    assert ok is False
    assert any("firecracker binary" in item for item in missing)
    assert all(isolation.FIRECRACKER_BIN_ENV in item for item in missing)


def test_prerequisites_accept_images_in_the_default_location(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp, with_images=True)
    use_path(monkeypatch, fake_firecracker(tmp).parent)
    assert isolation.prerequisites(cfg) == (True, [])


def test_prerequisites_accept_images_named_by_the_environment(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp)
    kernel, rootfs = tmp / "vmlinux", tmp / "rootfs.ext4"
    kernel.write_text("k\n")
    rootfs.write_text("r\n")
    monkeypatch.setenv(isolation.KERNEL_ENV, str(kernel))
    monkeypatch.setenv(isolation.ROOTFS_ENV, str(rootfs))
    use_path(monkeypatch, fake_firecracker(tmp).parent)
    assert isolation.prerequisites(cfg) == (True, [])
    assert isolation.kernel_path(cfg) == kernel
    assert isolation.rootfs_path(cfg) == rootfs


def test_require_firecracker_names_the_missing_kernel_and_rootfs(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp)
    use_path(monkeypatch, fake_firecracker(tmp).parent)
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.require_firecracker(cfg)
    message = str(excinfo.value)
    assert "missing kernel: " in message and "missing rootfs: " in message
    assert str(cfg.worktrees_dir / "firecracker" / "vmlinux") in message
    assert isolation.KERNEL_ENV in message
    assert isolation.ROOTFS_ENV in message


def test_require_firecracker_names_the_missing_binary(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp, with_images=True)
    empty = tmp / "no-binaries"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.require_firecracker(cfg)
    message = str(excinfo.value)
    assert "firecracker" in message
    assert isolation.FIRECRACKER_BIN_ENV in message


def test_require_firecracker_is_quiet_when_the_setup_is_complete(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp, with_images=True)
    use_path(monkeypatch, fake_firecracker(tmp).parent)
    isolation.require_firecracker(cfg)  # must not raise


# ---------------------------------------------------------------------------
# slop_churner.isolation — isolation="none" (plain local execution)
# ---------------------------------------------------------------------------

def test_run_none_executes_the_command_locally(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(cfg, ["echo", "hi"], work, timeout=30)
    assert res.ok is True
    assert res.returncode == 0
    assert "hi" in res.output
    assert isinstance(res.duration, float) and res.duration >= 0.0


def test_run_none_streams_stdout_to_on_output(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    seen: list[str] = []
    res = isolation.run(cfg, ["sh", "-c", "printf 'a\\nb\\n'"], work, timeout=30,
                        on_output=seen.append)
    assert res.ok is True
    assert [line.strip() for line in seen] == ["a", "b"]


def test_run_none_reports_exit_status_and_stderr(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(cfg, ["sh", "-c", "echo out; echo err >&2; exit 4"], work,
                        timeout=30)
    assert res.ok is False
    assert res.returncode == 4
    assert "out" in res.output
    assert "[stderr]" in res.output and "err" in res.output


def test_run_none_supports_shell_strings(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(cfg, "echo from-$((1+1)) > out.txt", work, timeout=30, shell=True)
    assert res.ok is True and res.returncode == 0
    assert (work / "out.txt").read_text().strip() == "from-2"


def test_run_none_honours_the_timeout(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(cfg, ["sh", "-c", "echo before; sleep 20"], work, timeout=1)
    assert res.ok is False
    assert res.returncode == -1
    assert "timed out after 1s" in res.output
    assert "before" in res.output
    assert res.duration < 15


def test_run_none_reports_a_missing_command(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(cfg, ["definitely-not-a-command"], work, timeout=10)
    assert res.ok is False
    assert res.returncode == 127
    assert "definitely-not-a-command" in res.output


def test_run_rejects_an_unknown_mode(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    cfg.isolation = "docker"  # Config validated it once; run() guards anyway
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.run(cfg, ["true"], tmp, timeout=5)
    assert "docker" in str(excinfo.value)


# ---------------------------------------------------------------------------
# slop_churner.isolation — isolation="firecracker"
# ---------------------------------------------------------------------------

def test_run_firecracker_refuses_when_prerequisites_are_missing(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp)  # firecracker mode, no kernel/rootfs
    use_path(monkeypatch, fake_firecracker(tmp).parent)
    work = tmp / "work"
    work.mkdir()
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.run(cfg, ["echo", "hi"], work, timeout=30)
    message = str(excinfo.value)
    assert "missing kernel: " in message and "missing rootfs: " in message
    assert isolation.KERNEL_ENV in message and isolation.ROOTFS_ENV in message


def test_run_firecracker_refuses_without_a_binary(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp, with_images=True)
    empty = tmp / "no-binaries"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(SlopChurnerError) as excinfo:
        isolation.run(cfg, ["echo", "hi"], tmp, timeout=30)
    assert isolation.FIRECRACKER_BIN_ENV in str(excinfo.value)


def test_run_isolated_refuses_without_prerequisites(tmp: Path, monkeypatch) -> None:
    cfg = fc_config(tmp)
    use_path(monkeypatch, fake_firecracker(tmp).parent)
    with pytest.raises(SlopChurnerError):
        isolation.run_isolated(cfg, ["true"], tmp, timeout=5)


class FakeProc:
    """Stand-in for subprocess.Popen: records the invocation, replays a transcript."""

    def __init__(self, argv, *, transcript, holder) -> None:
        argv = [str(a) for a in argv]
        self.stdin_writes: list[str] = []
        self.killed = False
        self.returncode: int | None = None
        self.stdin = self._FakeStdin(self)
        self.stdout = iter(transcript)
        self.stderr = iter(["firecracker: log chatter on stderr\n"])
        holder["argv"] = argv
        holder["procs"].append(self)
        if "--api-sock" in argv:
            holder["api_sock"] = argv[argv.index("--api-sock") + 1]
        if "--config-file" in argv:
            # Read it now: the per-run temp dir is gone once run_isolated returns.
            path = Path(argv[argv.index("--config-file") + 1])
            holder["config_path"] = str(path)
            holder["config"] = json.loads(path.read_text())

    class _FakeStdin:
        def __init__(self, proc) -> None:
            self.proc = proc

        def write(self, data: str) -> None:
            self.proc.stdin_writes.append(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            self.proc.stdin_writes.append("<closed>")

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return 0 if self.returncode is None else self.returncode


def install_fake_popen(monkeypatch, transcript: list[str], holder: dict) -> None:
    """Intercept only the firecracker launch; everything else (the `--version`
    probe inside detect(), git, …) still runs for real."""
    real_popen = subprocess.Popen

    def fake_popen(argv, **kwargs):
        if "--config-file" not in [str(a) for a in argv]:
            return real_popen(argv, **kwargs)
        holder["kwargs"] = kwargs
        return FakeProc(argv, transcript=transcript, holder=holder)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)


def test_run_isolated_builds_a_firecracker_invocation(tmp: Path, monkeypatch,
                                                       fixed_nonce: str) -> None:
    """Offline check of what is handed to firecracker: no boot, no VM required."""
    cfg = fc_config(tmp, with_images=True)
    binary = fake_firecracker(tmp)
    use_path(monkeypatch, binary.parent)
    monkeypatch.setenv(isolation.VCPU_ENV, "2")
    monkeypatch.setenv(isolation.MEM_MB_ENV, "2048")
    work = tmp / "work"
    work.mkdir()
    (work / "keep.txt").write_text("payload\n")

    holder: dict = {"procs": []}
    transcript = [
        "[ 0.000000] Booting kernel…\n",       # boot noise: dropped
        "\n",
        tag(fixed_nonce, "OUT") + "\n",
        "hi\n",                                  # the guest command's stdout
        f"{tag(fixed_nonce, 'RC')}-0\n",
        tag(fixed_nonce, "RET") + "\n",
        "\n",
        tag(fixed_nonce, "DONE") + "\n",
    ]
    install_fake_popen(monkeypatch, transcript, holder)

    seen: list[str] = []
    res = isolation.run(cfg, ["echo", "hi"], work, timeout=30, on_output=seen.append)

    # The firecracker command itself.
    argv = holder["argv"]
    assert argv[0] == str(binary)
    assert "--api-sock" in argv and argv[argv.index("--api-sock") + 1] == holder["api_sock"]
    assert holder["api_sock"].endswith("api.sock")
    assert "--config-file" in argv
    assert holder["config_path"].endswith("firecracker.json")

    # …and the microVM it describes.
    conf = holder["config"]
    kernel, rootfs = (cfg.worktrees_dir / "firecracker" / name
                      for name in ("vmlinux", "rootfs.ext4"))
    assert conf["boot-source"]["kernel_image_path"] == str(kernel)
    assert "console=ttyS0" in conf["boot-source"]["boot_args"]
    drive = conf["drives"][0]
    assert drive["path_on_host"] == str(rootfs)
    assert drive["is_root_device"] is True and drive["is_read_only"] is False
    assert conf["machine-config"]["vcpu_count"] == 2
    assert conf["machine-config"]["mem_size_mib"] == 2048
    assert "network-interfaces" not in conf      # the guest gets no NIC at all
    assert conf["serial"]["serial_console"] is True
    assert conf["serial"]["serial_timestamp"] is False

    # The console is how the command, the cwd and the payload travel.
    kwargs = holder["kwargs"]
    assert kwargs["stdin"] is subprocess.PIPE
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.PIPE
    script = "".join(holder["procs"][0].stdin_writes)
    assert script.startswith("stty -echo")       # typed input must not come back
    assert isolation.GUEST_WORK in script        # cwd, made available to the guest
    assert "echo hi < /dev/null" in script       # the guest command
    assert f"cat > {isolation.GUEST_ROOT}/payload.b64 <<'{tag(fixed_nonce, 'PAYLOAD')}'" in script
    assert "base64 -d" in script and "tar -xz" in script
    assert 'echo; echo SLOP"CHURNER"-OUT-' in script   # the marker trick, as typed
    assert ('echo; echo SLOP"CHURNER"-RC-' + fixed_nonce + '-$rc') in script
    assert ('echo; echo SLOP"CHURNER"-DONE-' + fixed_nonce) in script
    # The tags themselves are only ever *produced* by the guest, never typed.
    for name in ("OUT", "RC", "RET", "DONE"):
        assert tag(fixed_nonce, name) not in script
    assert "tar -czf -" in script                    # the work dir comes back out
    assert len(script) > 200                         # the base64 payload is in there

    assert res.ok is True
    assert res.returncode == 0
    assert res.output == "hi"
    assert seen == ["hi\n"]                          # noise/tar never streamed
    assert holder["procs"][0].killed is True
    assert not Path(kwargs["cwd"]).exists()          # socket/tars/config cleaned up


@pytest.fixture
def guest_playback(tmp: Path, monkeypatch) -> Config:
    """`firecracker` that really runs the transferred guest script with /bin/sh.

    The VM is not real, so the guest's fixed paths have to move under `tmp` —
    unprivileged tests cannot write to /slop-churner.
    """
    cfg = fc_config(tmp, with_images=True)
    binary = fake_firecracker(tmp, guest=True)
    use_path(monkeypatch, binary.parent)
    monkeypatch.setattr(isolation, "GUEST_ROOT", str(tmp / "guest"))
    monkeypatch.setattr(isolation, "GUEST_WORK", str(tmp / "guest" / "work"))
    return cfg


def test_run_firecracker_runs_the_command_in_the_guest_and_copies_the_work_dir_back(
        tmp: Path, guest_playback: Config) -> None:
    work = tmp / "work"
    work.mkdir()
    (work / "keep.txt").write_text("host copy\n")
    seen: list[str] = []
    res = isolation.run(guest_playback,
                        ["sh", "-c", "echo from-the-guest; echo made-in-the-guest > made.txt"],
                        work, timeout=60, on_output=seen.append)
    assert res.ok is True
    assert res.returncode == 0
    assert "from-the-guest" in res.output
    assert "from-the-guest" in "".join(seen)
    # The work dir went into the guest and the edited copy came back.
    assert (work / "keep.txt").read_text() == "host copy\n"
    assert (work / "made.txt").read_text().strip() == "made-in-the-guest"


def test_run_firecracker_propagates_the_guest_exit_status(tmp: Path,
                                                           guest_playback: Config) -> None:
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(guest_playback, ["sh", "-c", "exit 3"], work, timeout=60)
    assert res.ok is False
    assert res.returncode == 3


def test_run_firecracker_kills_the_vm_on_timeout(tmp: Path, guest_playback: Config) -> None:
    work = tmp / "work"
    work.mkdir()
    res = isolation.run(guest_playback, ["sh", "-c", "echo slow; sleep 20"], work, timeout=2)
    assert res.ok is False
    assert res.returncode == -1
    assert "timed out after 2s" in res.output
    assert "slow" in res.output
    assert res.duration < 15


def test_the_guest_script_protocol_round_trips_through_a_plain_shell(tmp: Path,
                                                                     monkeypatch) -> None:
    """Runs the transferred script with /bin/sh: the console protocol, offline."""
    if not (shutil.which("tar") and shutil.which("base64")):
        pytest.skip("needs tar and base64")
    monkeypatch.setattr(isolation, "GUEST_ROOT", str(tmp / "guest"))
    monkeypatch.setattr(isolation, "GUEST_WORK", str(tmp / "guest" / "work"))
    src = tmp / "src"
    src.mkdir()
    (src / "orig.txt").write_text("orig\n")

    nonce = "feedface1234"
    script = isolation.guest_script(
        ["sh", "-c", "printf 'no-trailing-newline'; echo made > made.txt; exit 7"],
        isolation.pack_workdir(src), nonce)
    proc = subprocess.run(["/bin/sh", "-s"], input=script, capture_output=True, text=True)

    stream = isolation._GuestStream(nonce)
    for line in proc.stdout.splitlines():
        stream.feed(line)

    assert stream.done.is_set()
    # The command's status, not the marker echo's own (always 0) status.
    assert stream.returncode == 7
    assert "no-trailing-newline" in "".join(stream.output)
    assert tag(nonce, "OUT") not in "".join(stream.output)

    dest = tmp / "dest"
    dest.mkdir()
    assert isolation.unpack_workdir("".join(stream.return_b64), dest) is True
    assert (dest / "orig.txt").read_text() == "orig\n"
    assert (dest / "made.txt").read_text().strip() == "made"


# ---------------------------------------------------------------------------
# Work dir transfer
# ---------------------------------------------------------------------------

def test_pack_workdir_round_trips_the_work_dir(tmp: Path) -> None:
    src = tmp / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("a\n")
    (src / "sub" / "b.txt").write_text("b\n")

    payload = isolation.pack_workdir(src)
    assert re.fullmatch(r"[A-Za-z0-9+/=\n]+", payload.strip())  # console-safe

    dest = tmp / "dest"
    dest.mkdir()
    assert isolation.unpack_workdir(payload, dest) is True
    assert (dest / "a.txt").read_text() == "a\n"
    assert (dest / "sub" / "b.txt").read_text() == "b\n"


def test_unpack_workdir_refuses_paths_that_escape_the_work_dir(tmp: Path) -> None:
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w:gz") as tf:
        for name in ("work/../../escape.txt", "/absolute.txt"):
            data = b"nope\n"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    dest = tmp / "dest" / "inner"
    dest.mkdir(parents=True)
    assert isolation.unpack_workdir(base64.b64encode(blob.getvalue()).decode(), dest) is True
    assert list(dest.rglob("*")) == []
    assert not (tmp / "escape.txt").exists()
    assert not (tmp / "dest" / "escape.txt").exists()
    assert not (dest / "absolute.txt").exists()


# ---------------------------------------------------------------------------
# Applying the layer: the agent and test stages of a task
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


def isolated_config(parent: Path, *, mode: str = "firecracker") -> Config:
    """Config over `isolated_repo`, i.e. one a real task could run on."""
    return Config(repo=isolated_repo(parent), base_branch="main", isolation=mode)


def default_result(argv, cwd: Path) -> isolation.IsolatedResult:
    return isolation.IsolatedResult(True, "", 0, 0.1)


def _implementer_and_tests():
    """Responder for the whole-loop tests: the 'guest' implements, then tests pass.

    Agent commands arrive as an argv list, test commands as a shell string.
    """
    def responder(argv, cwd: Path) -> isolation.IsolatedResult:
        if isinstance(argv, list):
            prompt = argv[argv.index("-p") + 1]
            if "self-review stage" in prompt:
                return isolation.IsolatedResult(True, "APPROVE\n- looks complete", 0, 0.2)
            # Whatever the guest wrote comes back in the work-dir tar.
            (cwd / "app.py").write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def subtract(a, b):\n    return a - b\n")
            return isolation.IsolatedResult(True, "implemented subtract", 0, 0.5)
        return isolation.IsolatedResult(True, "2 passed", 0, 0.3)
    return responder


class FakeIsolation:
    """Stand-in for `isolation.run` / `require_firecracker`: records, runs nothing.

    Agent commands arrive as an argv list, test commands as a shell string
    (`shell=True`), which is what the recorded calls are keyed on.
    """

    def __init__(self, responder=None) -> None:
        self._responder = responder or default_result
        self.calls: list[dict] = []
        self.checked: list[Config] = []

    def require_firecracker(self, cfg: Config) -> None:
        self.checked.append(cfg)

    def run(self, cfg, argv, cwd, *, timeout, shell=False, capture=True,
            on_output=None) -> isolation.IsolatedResult:
        res = self._responder(argv, Path(cwd))
        if on_output is not None:  # live progress must still reach the caller
            for line in res.output.splitlines(keepends=True):
                on_output(line)
        self.calls.append({
            "argv": argv, "cwd": Path(cwd), "timeout": timeout, "shell": shell,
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
    """Route every isolated command through a recorder (no VM, no firecracker)."""
    fake = FakeIsolation(responder)
    monkeypatch.setattr(isolation, "run", fake.run)
    monkeypatch.setattr(isolation, "require_firecracker", fake.require_firecracker)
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
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = runner.run_tests(cfg, work, "printf 'ok\\n' > wrote.txt; echo suite passed")
    assert res.ok is True and res.returncode == 0
    assert "suite passed" in res.output
    assert (work / "wrote.txt").read_text() == "ok\n"


def test_run_tests_reports_a_failing_local_command(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    work = tmp / "work"
    work.mkdir()
    res = runner.run_tests(cfg, work, "echo 1 failed; echo why >&2; exit 2")
    assert res.ok is False
    assert res.returncode == 2
    assert "1 failed" in res.output and "[stderr]" in res.output and "why" in res.output


def test_run_tests_keeps_the_timeout_message_when_isolation_is_none(tmp: Path) -> None:
    cfg = fc_config(tmp, mode="none")
    cfg.test_timeout = 1
    work = tmp / "work"
    work.mkdir()
    res = runner.run_tests(cfg, work, "echo half-way; sleep 10")
    assert res.ok is False and res.returncode == -1
    assert "tests timed out after 1s" in res.output
    assert "half-way" in res.output


def test_run_tests_still_skips_a_missing_test_command(tmp: Path, monkeypatch) -> None:
    fake = install_fake_isolation(monkeypatch)
    cfg = fc_config(tmp, mode="none")
    res = runner.run_tests(cfg, tmp, None)
    assert res.ok is True and res.returncode == 0
    assert "no test command" in res.output
    assert fake.calls == []


def test_run_tests_goes_through_isolation_run_in_firecracker_mode(tmp: Path,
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


def test_run_tests_timeout_in_firecracker_mode_keeps_the_stage_message(tmp: Path,
                                                                       monkeypatch) -> None:
    cfg = isolated_config(tmp)

    def timed_out(argv, cwd):
        return isolation.IsolatedResult(
            False, "firecracker run timed out after 900s\n3 passed, 1 still running",
            -1, 900.0, error="firecracker run timed out after 900s")

    fake = install_fake_isolation(monkeypatch, responder=timed_out)
    res = runner.run_tests(cfg, tmp, "pytest -q")
    assert res.ok is False and res.returncode == -1
    assert "tests timed out after 900s" in res.output
    assert "3 passed, 1 still running" in res.output
    assert len(fake.test_calls) == 1


def test_failing_isolated_result_fails_the_test_stage(tmp: Path, monkeypatch) -> None:
    """A red run inside the VM is just a failed stage — no exception escapes."""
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

    def refuse(cfg_, argv, cwd, *, timeout, shell=False, capture=True, on_output=None):
        raise SlopChurnerError("isolation=firecracker is not usable on this host")

    monkeypatch.setattr(isolation, "run", refuse)
    res = runner.run_tests(cfg, tmp, "pytest -q")
    assert res.ok is False and res.returncode == -1
    assert "could not run in isolation" in res.output


def test_agent_in_firecracker_mode_runs_through_isolation(tmp: Path,
                                                          monkeypatch) -> None:
    """The very argv `_build_cmd` produces is what travels through isolation.run."""
    cfg = isolated_config(tmp)
    transcript = json.dumps({
        "type": "message_end",
        "message": {"role": "assistant",
                    "content": [{"type": "text", "text": "added subtract()"}],
                    "stopReason": "end_turn"},
    })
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
    # Live progress is forwarded once, not replayed after the run.
    assert seen == [transcript]


def test_isolated_agent_end_to_end_in_the_fake_guest(tmp: Path,
                                                    guest_playback: Config) -> None:
    """No stubbing: the real console protocol carries the agent argv, its JSON
    stream comes back as the answer, and its edits land in the work dir."""
    bindir = tmp / "agent-bin"
    bindir.mkdir()
    pi = bindir / "pi"           # basename "pi" => JSON mode, like the real agent
    transcript = json.dumps({
        "type": "message_end",
        "message": {"role": "assistant",
                    "content": [{"type": "text", "text": "done inside the VM"}],
                    "stopReason": "end_turn"},
    })
    pi.write_text(
        "#!/bin/sh\n"
        "echo written-by-the-agent > made.txt\n"
        f"printf '%s\\n' {shlex.quote(transcript)}\n"
    )
    pi.chmod(0o755)
    cfg = guest_playback
    cfg.agent_cmd = str(pi)

    work = tmp / "work"
    work.mkdir()
    (work / "keep.txt").write_text("host copy\n")
    seen: list[str] = []
    res = agent.run_agent(cfg, "implement it", cwd=work, quiet=True,
                          on_output=seen.append)

    assert res.ok is True and res.returncode == 0, res.output
    assert res.output == "done inside the VM"
    assert any("done inside the VM" in line for line in seen)  # streamed live
    assert (work / "keep.txt").read_text() == "host copy\n"
    assert (work / "made.txt").read_text().strip() == "written-by-the-agent"


def test_isolated_agent_reports_guest_failures(tmp: Path, monkeypatch) -> None:
    cfg = isolated_config(tmp)
    cfg.agent_cmd = "not-installed-in-the-guest"
    fake = install_fake_isolation(
        monkeypatch,
        responder=lambda argv, cwd: isolation.IsolatedResult(
            False, "sh: not-installed-in-the-guest: not found\n", 127, 0.2))
    res = agent.run_agent(cfg, "hi", cwd=tmp, quiet=True, on_output=lambda line: None)
    assert res.ok is False and res.returncode == 127
    assert "not found" in res.output
    assert len(fake.agent_calls) == 1


def test_isolated_agent_timeout_reads_like_the_local_path(tmp: Path,
                                                          monkeypatch) -> None:
    cfg = isolated_config(tmp)

    def hang(argv, cwd):
        return isolation.IsolatedResult(
            False, "firecracker run timed out after 1800s", -1, 1800.0,
            error="firecracker run timed out after 1800s")

    install_fake_isolation(monkeypatch, responder=hang)
    res = agent.run_agent(cfg, "hi", cwd=tmp, quiet=True, on_output=lambda line: None)
    assert res.ok is False and res.returncode == -1
    assert res.output.startswith("agent timed out after 1800s")


def test_isolated_agent_keeps_the_provider_agent_dir(tmp: Path, monkeypatch) -> None:
    """The `--agent-dir` temp catalog has to travel with the packed work dir."""
    cfg = isolated_config(tmp)
    cfg.provider_url = "http://127.0.0.1:9/v1"
    cfg.provider_api_key = "sekrit"
    cfg.model = "model-x"
    monkeypatch.setattr(agent, "provider_models", lambda url, api_key=None: ["model-x"])

    seen: dict = {}

    def responder(argv, cwd):
        staged = cwd / agent.GUEST_AGENT_DIR
        seen["argv"] = argv
        seen["catalog"] = json.loads((staged / "models.json").read_text()) \
            if (staged / "models.json").is_file() else None
        return isolation.IsolatedResult(True, "done", 0, 0.1)

    install_fake_isolation(monkeypatch, responder=responder)
    work = tmp / "work"
    work.mkdir()
    res = agent.run_agent(cfg, "hi", cwd=work, quiet=True)

    assert res.ok is True and res.output == "done"
    argv = seen["argv"]
    # Relative to the guest's cwd (the packed work dir), so the VM can read it.
    assert argv[argv.index("--agent-dir") + 1] == agent.GUEST_AGENT_DIR
    assert "--provider" in argv and argv[argv.index("--provider") + 1] == "slop-churner"
    catalog = seen["catalog"]["providers"]["slop-churner"]
    assert catalog["models"] == [{"id": "model-x"}]
    # No host environment crosses into the guest, so the key is embedded.
    assert catalog["apiKey"] == "sekrit"
    # …and the copy is gone from the worktree again (it must never be committed).
    assert not (work / agent.GUEST_AGENT_DIR).exists()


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
    """A whole task (implement -> test -> review -> PR) on a firecracker host."""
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
    # The isolated implementer's edits reached the worktree and the merge.
    assert "def subtract" in (repo / "app.py").read_text()
    assert list(cfg.log_dir.glob("task*-*/01-test.log")), "the test stage is logged"


def test_failing_isolated_test_feeds_the_fix_loop(tmp: Path, monkeypatch,
                                                  real_agent) -> None:
    """rc=1 inside the VM behaves exactly like a red local test: one fix round."""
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
    assert "subtract missing" in fix_prompts[0]   # the isolated failure reached the fixer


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


def test_engine_validates_firecracker_once_before_any_stage(tmp: Path,
                                                            monkeypatch,
                                                            real_agent) -> None:
    """A whole engine run on a firecracker host: validated up front, then every
    agent/test command handed to the isolation layer."""
    cfg = isolated_config(tmp)
    fake = install_fake_isolation(monkeypatch, responder=_implementer_and_tests())
    plan = planner.Plan(
        test_cmd="pytest -q",
        tasks=[planner.Task(id=1, title="Add a subtract function",
                            description="Add subtract(a, b) to app.py.")])

    report = engine.run(cfg, "add subtract", plan=plan)

    assert report.all_done, report.failed[0].last_error if report.failed else report
    assert len(fake.checked) == 1, "require_firecracker runs exactly once, up front"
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


def test_engine_does_not_validate_firecracker_in_none_mode(tmp: Path, monkeypatch) -> None:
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
    assert fake.checked == [], "only --isolation firecracker triggers validation"
    assert fake.test_calls, "the test stage still goes through isolation.run"


def test_engine_refuses_firecracker_isolation_without_the_prerequisites(
        tmp: Path, monkeypatch) -> None:
    """No firecracker on PATH: one clear message, and no agent calls at all."""
    cfg = isolated_config(tmp)  # real validation here: nothing is patched away
    empty = tmp / "no-binaries"
    empty.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))   # after the repo/commit above needed git

    calls = {"agent": 0}

    def no_agent(*a, **k):
        calls["agent"] += 1
        raise AssertionError("no agent may run when the host lacks firecracker")

    monkeypatch.setattr(runner, "run_agent", no_agent)
    monkeypatch.setattr(planner, "run_agent", no_agent)

    with pytest.raises(SlopChurnerError) as excinfo:
        engine.run(cfg, "add subtract")

    message = str(excinfo.value)
    assert "isolation=firecracker" in message
    assert isolation.FIRECRACKER_BIN_ENV in message   # names what is missing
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
    assert _build_cfg({"repo": str(repo), "isolation": "firecracker"}).isolation == "firecracker"
    # Unknown modes are rejected by Config itself, same wording as the API.
    with pytest.raises(SlopChurnerError) as excinfo:
        _build_cfg({"repo": str(repo), "isolation": "docker"})
    assert "none" in str(excinfo.value) and "firecracker" in str(excinfo.value)


def test_web_run_accepts_firecracker_isolation(tmp: Path, repo: Path,
                                              monkeypatch) -> None:
    stub_web_agent(monkeypatch)
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("POST", f"{base}/api/runs", {
            "prompt": "add a subtract function", "repo": str(repo),
            "isolation": "firecracker"})
        assert code == 201, body
        run_id = body["run_id"]
        assert wait_for_status(ctx, run_id, {"awaiting_approval", "error"}) == "awaiting_approval"

        code, run = web_call("GET", f"{base}/api/runs/{run_id}")
        assert code == 200, run
        assert run["params"]["isolation"] == "firecracker", run
        # ...in the stored params too: they are what approval/retry rebuild from.
        stored = ctx.store.get_run(run_id)["params"]
        assert stored["isolation"] == "firecracker", stored
        assert _build_cfg({**stored, "repo": str(repo)}).isolation == "firecracker"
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
        assert body == {"error": "isolation must be one of: none, firecracker"}, body
        assert web_call("GET", f"{base}/api/runs")[1] == {"runs": []}
        assert ctx.store.list_runs(include_archived=True) == []
    finally:
        close_server(ctx, httpd)


def test_web_isolation_endpoint_reports_the_modes_and_the_host(
        tmp: Path, monkeypatch, empty_path: Path) -> None:
    """GET /api/isolation: the two modes plus this server's firecracker state."""
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("GET", f"{base}/api/isolation")
        assert code == 200, body
        assert set(body) == {"modes", "firecracker"}, body
        assert set(body["modes"]) == set(isolation.MODES) == {"none", "firecracker"}
        assert body["modes"] == list(ISOLATION_MODES)
        assert body["firecracker"]["available"] is False  # PATH has no firecracker
        assert isolation.FIRECRACKER_BIN_ENV in body["firecracker"]["detail"]
    finally:
        close_server(ctx, httpd)


def test_web_isolation_endpoint_reports_an_available_firecracker(
        tmp: Path, monkeypatch) -> None:
    binary = fake_firecracker(tmp, version="9.9.9")
    use_path(monkeypatch, binary.parent)
    ctx, httpd, base = open_server(tmp)
    try:
        code, body = web_call("GET", f"{base}/api/isolation")
        assert code == 200, body
        fc = body["firecracker"]
        assert fc["available"] is True
        assert fc["binary"] == str(binary)
        assert "9.9.9" in (fc["version"] or "")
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
        assert set(body["modes"]) == {"none", "firecracker"}
        assert body["firecracker"]["available"] is False
        assert "exploded" in body["firecracker"]["detail"]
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
            "base": "main", "isolation": "firecracker"})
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
        assert web_call("GET", f"{base}/api/runs/{run_id}")[1]["params"]["isolation"] == "firecracker"

        code, approved = web_call("POST", f"{base}/api/runs/{run_id}/approve")
        assert code == 200, approved
        status = wait_for_status(ctx, run_id,
                                 {"awaiting_acceptance", "error", "failed"})
        assert status == "awaiting_acceptance", ctx.store.get_run(run_id)["error"]

        assert [t["status"] for t in ctx.store.get_tasks(run_id)] == ["done", "done"]
        # The approved run validated the host once, then sandboxed every stage.
        assert [c.isolation for c in fake.checked] == ["firecracker"], fake.checked
        assert len(fake.agent_calls) == 4, fake.agent_calls   # 2 x (implement + review)
        assert len(fake.test_calls) == 2, fake.test_calls
        assert all(c["argv"] == "pytest -q" for c in fake.test_calls)
        # Staged on the run branch; the base branch stayed clean.
        assert "def subtract" in subprocess.run(
            ["git", "-C", str(repo), "show", f"slop-churner/run-{run_id}:app.py"],
            capture_output=True, text=True).stdout
        assert "def subtract" not in (repo / "app.py").read_text()
        assert web_call("GET", f"{base}/api/runs/{run_id}")[1]["params"]["isolation"] == "firecracker"
    finally:
        close_server(ctx, httpd)


# ---------------------------------------------------------------------------
# Real microVM boot (skipped unless a kernel + rootfs image is provided)
# ---------------------------------------------------------------------------

def test_a_real_microvm_boot_only_runs_when_an_image_is_exported(tmp: Path,
                                                                 monkeypatch) -> None:
    kernel, rootfs = _REAL_KERNEL, _REAL_ROOTFS
    if not (kernel and rootfs and Path(kernel).is_file() and Path(rootfs).is_file()):
        pytest.skip(
            f"export {isolation.KERNEL_ENV} and {isolation.ROOTFS_ENV} to real "
            f"files to run the genuine microVM test"
        )
    if not Path("/dev/kvm").exists():
        pytest.skip("no /dev/kvm on this host")

    cfg = fc_config(tmp)
    monkeypatch.setenv(isolation.KERNEL_ENV, str(kernel))
    monkeypatch.setenv(isolation.ROOTFS_ENV, str(rootfs))
    work = tmp / "work"
    work.mkdir()
    (work / "a.txt").write_text("hi\n")

    res = isolation.run(cfg, ["sh", "-c", "echo real-boot; pwd"], work, timeout=180)
    assert res.ok is True, res.output
    assert "real-boot" in res.output
    assert isolation.GUEST_WORK in res.output
