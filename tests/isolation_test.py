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
import shutil
import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import cli, isolation  # noqa: E402
from slop_churner.config import ISOLATION_MODES, Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402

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
