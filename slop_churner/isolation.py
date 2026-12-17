"""Isolation layer: how slop-churner executes agent and test commands.

Two modes exist (``Config.isolation``, ``--isolation``, ``ISOLATION_MODES``):

``none``
    Plain local execution — the command is run with ``subprocess`` in the task
    worktree, exactly as before this module existed. Callers (``runner``,
    ``agent``) get the same ``ok``/``output``/``returncode``/``duration`` shape
    they always got, so switching modes off changes nothing.

``bubblewrap``
    The command is run inside a `bubblewrap <https://github.com/containers/bubblewrap>`_
    sandbox (``bwrap``) on the host kernel. Mechanism (``run_isolated``), chosen
    because it needs no kernel image, no rootfs image, no loop device, no root
    privileges and no daemon on the host:

    1. The whole host filesystem is bound read-only (``--ro-bind / /``), so the
       sandbox still sees the toolchains a run already depends on (the Nix store,
       ``/run/current-system``, ``/etc/ssl``) without being able to change them.
    2. The task worktree (``cwd``) is rebound read-write — it is the project path
       the agent is allowed to edit — together with the repository's controlling
       git dir, without which ``git`` inside a linked worktree cannot write
       anything at all.
    3. The sandbox gets a private ``/dev`` (no host block devices, no
       ``/dev/kvm``), a private ``/proc``, and fresh tmpfs on ``/tmp`` and
       ``/var/tmp`` (the host's are read-only by construction, and nearly every
       build tool needs a scratch dir).
    4. Namespaces: user, PID, IPC, UTS and cgroup are always unshared, so the
       sandbox has its own PID tree and hostname. The network namespace is
       *shared* by default, because the agent stage has to reach its provider
       API; ``$SLOP_CHURNER_BWRAP_NET`` cuts it off entirely.
    5. ``bwrap --die-with-parent … --chdir <cwd> -- <argv>`` is spawned in its own
       process session with stdout/stderr piped and stdin tied to ``/dev/null``.
       The command's stdout streams to ``on_output`` line by line exactly like
       ``none`` mode, stderr stays separate in ``output``, and a timeout kills the
       whole session (the sandbox and everything it spawned).

    Because the sandbox mounts the real worktree instead of a copy of it, files
    the agent creates land in the real worktree directly: no packing, no marker
    protocol, no second copy to reconcile.

What ``bubblewrap`` is, and what it is not
    A mount/namespace jail: it decides *what a command may see and change on this
    machine*, so a runaway agent cannot edit anything outside the worktree — and,
    with the network unshared, cannot talk at all. It is not a VM. The sandbox
    shares the host kernel, so a kernel vulnerability is an escape; ``bwrap``'s
    seccomp filter only covers a fixed list of dangerous syscalls; and there is no
    memory or CPU ceiling the way a microVM's ``mem_size_mib`` was (use cgroups —
    ``systemd-run --scope -p MemoryMax=…`` — for that). Anything the host user can
    read is readable inside the sandbox unless you mask it with
    ``$SLOP_CHURNER_BWRAP_TMPFS``.

Configuration (every variable is optional, read at call time)
    ==========================================================  ==============================================================
    ``SLOP_CHURNER_BWRAP_BIN``                                path to ``bwrap`` (default: ``bwrap`` on PATH)
    ``SLOP_CHURNER_BWRAP_NET``                                ``1``/``0`` — isolate (``--unshare-net``) or share the network (default: shared, so the agent can reach its provider)
    ``SLOP_CHURNER_BWRAP_HOME``                               ``host`` (default) keeps ``$HOME`` writable; ``sandbox`` gives the sandbox a private HOME under ``<worktrees_dir>/sandbox-home``
    ``SLOP_CHURNER_BWRAP_GIT``                                ``1``/``0`` — also bind the repo's git dir read-write so ``git`` works in a linked worktree (default: on)
    ``SLOP_CHURNER_BWRAP_TMPFS``                              whitespace-separated dirs to mask with an empty tmpfs, e.g. ``/home/me/.ssh /home/me/.pi``
    ``SLOP_CHURNER_BWRAP_RO_BINDS``                           whitespace-separated extra read-only binds (``src[:dest]`` each)
    ``SLOP_CHURNER_BWRAP_RW_BINDS``                           whitespace-separated extra read-write binds (same form)
    ``SLOP_CHURNER_BWRAP_ARGS``                               extra raw ``bwrap`` flags, shell-split (e.g. ``--cap-drop ALL``)
    ==========================================================  ==============================================================

Prerequisites for ``bubblewrap`` mode (checked by ``prerequisites`` /
``require_bubblewrap``, reported by ``detect``):

* a ``bwrap`` binary on PATH (override with ``$SLOP_CHURNER_BWRAP_BIN``);
* unprivileged user namespaces, verified the only way that matters — by starting
  a throwaway sandbox. Nothing else about the host is trusted: no images, no KVM,
  no daemon, no root;
* every path named by ``$SLOP_CHURNER_BWRAP_RO_BINDS`` /
  ``$SLOP_CHURNER_BWRAP_RW_BINDS`` must exist.

Nothing here is ever called without an explicit ``--isolation bubblewrap``;
``detect()`` is the only thing that inspects the host, and it never raises.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .config import ISOLATION_MODES, Config
from .errors import SlopChurnerError

# Re-exported so callers can validate against the same tuple the CLI/web use.
MODES: tuple[str, ...] = ISOLATION_MODES

BWRAP_BIN_ENV = "SLOP_CHURNER_BWRAP_BIN"
NET_ENV = "SLOP_CHURNER_BWRAP_NET"
HOME_ENV = "SLOP_CHURNER_BWRAP_HOME"
GIT_ENV = "SLOP_CHURNER_BWRAP_GIT"
TMPFS_ENV = "SLOP_CHURNER_BWRAP_TMPFS"
RO_BINDS_ENV = "SLOP_CHURNER_BWRAP_RO_BINDS"
RW_BINDS_ENV = "SLOP_CHURNER_BWRAP_RW_BINDS"
EXTRA_ARGS_ENV = "SLOP_CHURNER_BWRAP_ARGS"

BWRAP_MODE = "bubblewrap"

# Every sandbox needs a scratch dir: the host's are read-only by construction.
DEFAULT_TMPFS: tuple[str, ...] = ("/tmp", "/var/tmp")
# The namespaces bubblewrap always gets its own copy of. Net is the configurable
# one (NET_ENV) because the agent stage has to reach its provider API.
BASE_UNSHARE: tuple[str, ...] = ("--unshare-user", "--unshare-ipc", "--unshare-pid",
                                 "--unshare-uts", "--unshare-cgroup")

VERSION_TIMEOUT = 10   # seconds for `bwrap --version`
PROBE_TIMEOUT = 30     # seconds for the throwaway sandbox that proves this host works
# `sh` is the one path both a glibc and a NixOS host guarantees (/bin/true is not a
# thing everywhere), and it is also what the sandboxed test commands run under.
TRUE_ARGV: tuple[str, ...] = ("/bin/sh", "-c", "exit 0")

# What the sandbox sets so a command can tell it is inside one.
MARKER_ENV: tuple[str, str] = ("SLOP_CHURNER_ISOLATED", "1")


@dataclass
class IsolatedResult:
    """Same shape as ``agent.AgentResult`` consumers expect."""
    ok: bool
    output: str
    returncode: int
    duration: float
    error: str | None = None


# ---------------------------------------------------------------------------
# Host-side discovery
# ---------------------------------------------------------------------------

def bwrap_binary() -> str | None:
    """Resolved bubblewrap executable, or None. Honours $SLOP_CHURNER_BWRAP_BIN."""
    return shutil.which(os.environ.get(BWRAP_BIN_ENV) or "bwrap")


def _run_version(binary: str) -> str | None:
    """`bwrap --version` output trimmed to a version string; None on failure."""
    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT,
        )
    except Exception:
        return None
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    m = re.search(r"[Bb]ubblewrap\s+v?([0-9]+(?:\.[0-9]+)*)", text)
    if not m:
        m = re.search(r"v?(\d+\.\d+(?:\.\d+)?)", text)
    return m.group(1) if m else None


_TRUE_FLAGS = {"1", "yes", "true", "on", "isolate", "unshare"}
_FALSE_FLAGS = {"0", "no", "false", "off", "share"}


def _env_flag(env: str, default: bool) -> bool:
    value = (os.environ.get(env) or "").strip().lower()
    if value in _TRUE_FLAGS:
        return True
    if value in _FALSE_FLAGS:
        return False
    return default


def net_isolated() -> bool:
    """Whether the sandbox gets its own (empty) network namespace."""
    return _env_flag(NET_ENV, False)


def git_bind_enabled() -> bool:
    """Whether the repo's git dir is bound read-write (so `git` works in a worktree)."""
    return _env_flag(GIT_ENV, True)


def home_mode() -> str:
    """`host` (default): $HOME stays writable as it is. `sandbox`: a private HOME."""
    value = (os.environ.get(HOME_ENV) or "").strip().lower()
    return "sandbox" if value.startswith("sand") else "host"


def _env_pairs(env: str) -> list[tuple[Path, Path]]:
    """Whitespace-separated `src[:dest]` entries from an environment variable."""
    pairs: list[tuple[Path, Path]] = []
    for item in shlex.split(os.environ.get(env) or ""):
        src, _, dest = item.partition(":")
        if not src.strip():
            continue
        src_path = Path(src.strip()).expanduser()
        dest_path = Path(dest.strip()).expanduser() if dest.strip() else src_path
        pairs.append((src_path, dest_path))
    return pairs


def default_tmpfs() -> list[Path]:
    """Scratch dirs every sandbox gets as an empty tmpfs (the host's are read-only)."""
    return [Path(p) for p in DEFAULT_TMPFS]


def masked_dirs() -> list[Path]:
    """Dirs from $SLOP_CHURNER_BWRAP_TMPFS, masked with an empty tmpfs.

    These are mounted last so a mask cannot be shadowed by a bind mounted over
    its parent (e.g. masking `~/.ssh` while `$HOME` itself is bound).
    """
    return [Path(item).expanduser() for item in shlex.split(os.environ.get(TMPFS_ENV) or "")]


def extra_args() -> list[str]:
    """Raw extra `bwrap` flags from $SLOP_CHURNER_BWRAP_ARGS (shell-split)."""
    return shlex.split(os.environ.get(EXTRA_ARGS_ENV) or "")


def sandbox_home(cfg: Config) -> Path:
    """The private HOME used by ``$SLOP_CHURNER_BWRAP_HOME=sandbox``."""
    return cfg.worktrees_dir / "sandbox-home"


def git_common_dir(cwd: Path) -> Path | None:
    """The git dir a linked worktree writes through (its repository's `.git`).

    A worktree's own gitdir lives under the repository's `.git`, so binding the
    common dir read-write is what lets `git status`/`commit` work inside the
    sandbox. None when `cwd` is not inside a work tree (or git is unavailable).
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        return None
    raw = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else (Path(cwd) / path).resolve()


def _probe_sandbox(binary: str) -> tuple[bool, str]:
    """Start one throwaway sandbox: the only honest test of this host's bwrap.

    Returns ``(usable, detail)`` and never raises; ``detail`` is bwrap's own
    complaint, with a fix hint for the usual user-namespaces refusal.
    """
    argv = [binary, "--die-with-parent", *BASE_UNSHARE,
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--", *TRUE_ARGV]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except Exception as exc:
        return False, f"could not run {binary}: {exc}"
    if proc.returncode == 0:
        return True, ""
    complaint = (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"exit {proc.returncode}"
    lowered = complaint.lower()
    if "userns" in lowered or "user namespace" in lowered or "operation not permitted" in lowered:
        complaint += (" (bubblewrap needs unprivileged user namespaces: enable them "
                      "(kernel.unprivileged_userns_clone=1, no AppArmor userns "
                      "restriction) or run slop-churner as root)")
    elif "no such file" in lowered or "command not found" in lowered:
        complaint += " (the sandbox could not start its command)"
    return False, complaint


_PROBE_CACHE: dict[tuple[str, tuple[str, ...]], tuple[bool, str]] = {}


def _probe(binary: str) -> tuple[bool, str]:
    """Cached ``_probe_sandbox``: one throwaway sandbox per host, not per command."""
    key = (binary, os.environ.get(TMPFS_ENV, ""), tuple(extra_args()), str(net_isolated()))
    hit = _PROBE_CACHE.get(key)
    if hit is None:
        hit = _probe_sandbox(binary)
        _PROBE_CACHE[key] = hit
    return hit


def detect() -> dict:
    """Inspect the host for a usable bubblewrap. Never raises."""
    info: dict = {
        "available": False,
        "binary": None,
        "version": None,
        "sandbox": None,
        "net": "isolated" if net_isolated() else "shared",
        "home": home_mode(),
        "detail": "",
    }
    try:
        binary = bwrap_binary()
        if not binary:
            info["detail"] = (
                "no bubblewrap (`bwrap`) found on PATH; install bubblewrap "
                f"or set {BWRAP_BIN_ENV} to its path"
            )
            return info
        info["binary"] = binary
        version = _run_version(binary)
        if version is None:
            info["detail"] = (
                f"found {binary} but `{binary} --version` failed or was unreadable; "
                f"version unknown"
            )
            return info
        info["version"] = version
        usable, complaint = _probe(binary)
        info["sandbox"] = usable
        if not usable:
            info["detail"] = (f"bubblewrap v{version} at {binary} cannot start a "
                              f"sandbox: {complaint}")
            return info
        info["available"] = True
        info["detail"] = (
            f"bubblewrap v{version} at {binary}; host read-only, worktree "
            f"read-write, network {info['net']}, HOME {info['home']}"
        )
    except Exception as exc:  # detection must never break a run
        info["available"] = False
        info["detail"] = f"bubblewrap detection failed: {exc}"
    return info


def prerequisites(cfg: Config) -> tuple[bool, list[str]]:
    """Every bubblewrap prerequisite that is missing, with a fix hint for each."""
    missing: list[str] = []
    binary = bwrap_binary()
    if not binary:
        missing.append(
            "missing bubblewrap: install bubblewrap (`bwrap`) or set "
            f"{BWRAP_BIN_ENV} to its path"
        )
    else:
        usable, complaint = _probe(binary)
        if not usable:
            missing.append(
                f"bubblewrap cannot start a sandbox on this host: {complaint} "
                f"(or point {BWRAP_BIN_ENV} at a working bwrap)"
            )
    for env, pairs in ((RO_BINDS_ENV, _env_pairs(RO_BINDS_ENV)),
                       (RW_BINDS_ENV, _env_pairs(RW_BINDS_ENV))):
        for src, _dest in pairs:
            if not src.exists():
                missing.append(f"configured bind does not exist: {src} (from {env})")
    return (not missing, missing)


def require_bubblewrap(cfg: Config) -> None:
    """Raise SlopChurnerError unless `--isolation bubblewrap` can actually work."""
    det = detect()
    if det["binary"] is None:
        raise SlopChurnerError(f"isolation=bubblewrap requires bubblewrap: {det['detail']}")
    ok, missing = prerequisites(cfg)
    if not ok:
        raise SlopChurnerError(
            "isolation=bubblewrap is not usable on this host:\n  - "
            + "\n  - ".join(missing)
            + f"\n(overrides: {BWRAP_BIN_ENV}, {NET_ENV}, {HOME_ENV}, {GIT_ENV}, "
              f"{TMPFS_ENV}, {RO_BINDS_ENV}, {RW_BINDS_ENV}, {EXTRA_ARGS_ENV})"
        )


# ---------------------------------------------------------------------------
# Sandbox construction
# ---------------------------------------------------------------------------

def _binds(pairs: Sequence[tuple[Path, Path]], *, read_write: bool) -> list[str]:
    """`--bind`/`--ro-bind` flags for a list of (source, destination) pairs."""
    flag = "--bind" if read_write else "--ro-bind"
    argv: list[str] = []
    for src, dest in pairs:
        argv += [flag, str(src), str(dest)]
    return argv


def _tmpfs_dirs(paths: Sequence[Path]) -> list[str]:
    argv: list[str] = []
    for path in paths:
        argv += ["--tmpfs", str(path)]
    return argv


def command_argv(argv, *, shell: bool) -> list[str]:
    """The command as the sandbox runs it: verbatim, or through /bin/sh.

    A shell string arrives for test commands (`shell=True` upstream), which may
    carry `VAR=value cmd` prefixes; in the sandbox that is `/bin/sh -c <string>`.
    """
    if isinstance(argv, str):
        command = argv
    else:
        parts = [str(a) for a in argv]
        if not parts:
            raise SlopChurnerError("isolation: nothing to run (empty command)")
        command = " ".join(shlex.quote(p) for p in parts)
    if shell:
        return ["/bin/sh", "-c", command]
    if isinstance(argv, str):
        return shlex.split(argv)
    return [str(a) for a in argv]


def sandbox_argv(cfg: Config, argv, cwd: Path, *, shell: bool = False,
                 ro_binds: Sequence[Path] = (),
                 rw_binds: Sequence[Path] = ()) -> list[str]:
    """The `bwrap` invocation that runs `argv` jailed to `cwd`.

    Order matters to bubblewrap: the host goes read-only first, then each
    exception to that rule is mounted on top of it — private /dev and /proc,
    tmpfs scratch dirs, the worktree, the git dir, whatever the environment asks
    for. `--` separates bwrap's flags from the command, which is passed through
    untouched.

    `ro_binds` are host paths a caller needs readable at their own absolute path
    (the sandbox mounts the host 1:1, so a path stays the same path inside it —
    except under ``/tmp``, which is a fresh tmpfs). `rw_binds` are the same but
    writable: host paths the command must be able to *write* at their own
    absolute path (pi records `trust.json` inside its `--agent-dir`).
    """
    binary = bwrap_binary() or "bwrap"
    cwd = Path(cwd).expanduser()

    sandbox: list[str] = [binary, "--die-with-parent", *BASE_UNSHARE]
    if net_isolated():
        sandbox.append("--unshare-net")

    # The host as the sandbox sees it: all of it, read-only.
    sandbox += ["--ro-bind", "/", "/"]
    # …with a private device tree (no host block devices, no /dev/kvm) and procfs…
    sandbox += ["--dev", "/dev", "--proc", "/proc"]
    # …writable scratch dirs (the host's are read-only by now)…
    sandbox += _tmpfs_dirs(default_tmpfs())
    # …and the one project path the agent is allowed to edit.
    sandbox += _binds([(cwd, cwd)], read_write=True)

    home = Path(os.environ.get("HOME") or "").expanduser() if os.environ.get("HOME") else None
    if home_mode() == "host":
        # $HOME was read-only with the rest of the host; keep the agent's own
        # state (its session logs, tool caches) writable where it already lives.
        if home is not None:
            sandbox += _binds([(home, home)], read_write=True)
    else:
        private = sandbox_home(cfg)
        private.mkdir(parents=True, exist_ok=True)
        sandbox += _binds([(private, private)], read_write=True)
        sandbox += ["--setenv", "HOME", str(private)]

    if git_bind_enabled():
        git_dir = git_common_dir(cwd)
        if git_dir is not None:
            sandbox += _binds([(git_dir, git_dir)], read_write=True)

    sandbox += _binds(_env_pairs(RO_BINDS_ENV), read_write=False)
    sandbox += _binds([(Path(p), Path(p)) for p in ro_binds], read_write=False)
    sandbox += _binds([(Path(p), Path(p)) for p in rw_binds], read_write=True)
    sandbox += _binds(_env_pairs(RW_BINDS_ENV), read_write=True)
    # Masks come last: whatever the environment names is invisible even if a bind
    # mounted its parent read-write.
    sandbox += _tmpfs_dirs(masked_dirs())

    sandbox += ["--chdir", str(cwd), "--setenv", *MARKER_ENV]
    sandbox += extra_args()
    sandbox += ["--", *command_argv(argv, shell=shell)]
    return sandbox


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _kill(proc, *, group: bool = False) -> None:
    """Kill the child, never raising. ``group=True`` also kills what it spawned
    (the sandbox starts a new session so everything inside it dies together)."""
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    if group:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def _run_process(command, cwd: Path, *, timeout: int | None, shell: bool = False,
                 capture: bool = True, new_session: bool = False,
                 on_output: Callable[[str], None] | None = None,
                 env: dict[str, str] | None = None,
                 label: str | None = None) -> IsolatedResult:
    """Run `command`, stream its stdout, keep stderr apart, honour the timeout.

    Shared by both modes: only the way the command is built (and, for the
    sandbox, the private process session that a timeout has to kill whole)
    differs.
    """
    cwd = Path(cwd)
    cwd.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    if label is None:
        label = command if isinstance(command, str) else " ".join(str(a) for a in command)
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(cwd),
            shell=shell,
            env=env,
            stdin=subprocess.DEVNULL if new_session else None,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=new_session,
        )
    except FileNotFoundError:
        return IsolatedResult(
            ok=False,
            output=f"command not found: {label}",
            returncode=127,
            duration=time.time() - t0,
            error="command not found",
        )
    except (OSError, ValueError) as exc:
        return IsolatedResult(
            ok=False, output=f"could not run {label}: {exc}",
            returncode=-1, duration=time.time() - t0, error=str(exc),
        )

    timed_out = threading.Event()

    def _watchdog() -> None:
        if timeout is None:
            return
        if timed_out.wait(timeout):
            return
        timed_out.set()
        _kill(proc, group=new_session)

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        for line in proc.stderr:
            stderr_chunks.append(line)

    wd = threading.Thread(target=_watchdog, daemon=True)
    wd.start()
    err = threading.Thread(target=_drain_stderr, daemon=True)
    err.start()

    stdout_chunks: list[str] = []
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                stdout_chunks.append(line)
                if on_output is not None:
                    try:
                        on_output(line)
                    except Exception:
                        pass
        err.join()
        proc.wait()
    finally:
        err.join()
        if proc.poll() is None:
            _kill(proc, group=new_session)
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
        wd.join(timeout=0)

    duration = time.time() - t0
    out = "".join(stdout_chunks)
    stderr = "".join(stderr_chunks)
    if stderr:
        out += "\n[stderr]\n" + stderr

    if timed_out.is_set():
        return IsolatedResult(
            ok=False,
            output=f"timed out after {timeout}s\n{out.strip()}".strip(),
            returncode=-1,
            duration=duration,
            error=f"timed out after {timeout}s",
        )
    return IsolatedResult(
        ok=proc.returncode == 0,
        output=out.strip(),
        returncode=proc.returncode,
        duration=duration,
    )


def _run_local(cfg: Config, argv, cwd: Path, *, timeout: int | None,
               shell: bool = False, capture: bool = True,
               on_output: Callable[[str], None] | None = None) -> IsolatedResult:
    """`isolation=none`: the command runs locally, as it always has."""
    return _run_process(argv, cwd, timeout=timeout, shell=shell, capture=capture,
                        on_output=on_output)


def run_isolated(cfg: Config, argv, cwd: Path, *, timeout: int, shell: bool = False,
                 env: dict[str, str] | None = None,
                 ro_binds: Sequence[Path] = (),
                 rw_binds: Sequence[Path] = (),
                 on_output: Callable[[str], None] | None = None) -> IsolatedResult:
    """Run `argv` in a bubblewrap sandbox whose writable project path is `cwd`.

    See the module docstring for the jail's shape and the knobs that tune it.
    `ro_binds` are host paths the command must be able to read; `env` replaces
    the environment the sandbox inherits (bubblewrap hands its own environment
    to the command it runs). A timeout kills the sandbox session (``ok=False``,
    ``returncode=-1``, the timeout in ``output``); the command's own exit status
    is reported as-is.
    """
    require_bubblewrap(cfg)
    command = sandbox_argv(cfg, argv, cwd, shell=shell, ro_binds=ro_binds,
                           rw_binds=rw_binds)
    return _run_process(command, cwd, timeout=timeout, new_session=True, env=env,
                        on_output=on_output,
                        label=f"bubblewrap sandbox: {' '.join(str(a) for a in command_argv(argv, shell=shell))}")


def run(cfg: Config, argv, cwd: Path, *, timeout: int, shell: bool = False,
        capture: bool = True,
        env: dict[str, str] | None = None,
        ro_binds: Sequence[Path] = (),
        rw_binds: Sequence[Path] = (),
        on_output: Callable[[str], None] | None = None) -> IsolatedResult:
    """Dispatch on ``cfg.isolation``: plain subprocess, or a bubblewrap sandbox."""
    mode = (cfg.isolation or "none").strip().lower()
    if mode not in MODES:
        raise SlopChurnerError(
            f"isolation must be one of: {', '.join(MODES)} (got {cfg.isolation})"
        )
    if mode == BWRAP_MODE:
        return run_isolated(cfg, argv, cwd, timeout=timeout, shell=shell, env=env,
                            ro_binds=ro_binds, rw_binds=rw_binds, on_output=on_output)
    return _run_local(cfg, argv, cwd, timeout=timeout, shell=shell,
                      capture=capture, on_output=on_output)
