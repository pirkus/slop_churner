"""Isolation layer: how slop-churner executes agent and test commands.

Two modes exist (``Config.isolation``, ``--isolation``, ``ISOLATION_MODES``):

``none``
    Plain local execution — the command is run with ``subprocess`` in the task
    worktree, exactly as before this module existed. Callers (``runner``,
    ``agent``) get the same ``ok``/``output``/``returncode``/``duration`` shape
    they always got, so switching modes off changes nothing.

``firecracker``
    The command is run inside a firecracker microVM. Mechanism
    (``run_isolated``), chosen because it needs no network, no loop device, no
    root privileges on the host and no modification of the host's rootfs image:

    1. The task worktree (``cwd``) is tarred+gzipped on the host.
    2. A per-run firecracker config JSON is written into a private temp dir
       together with the API unix socket path: a read-write root drive, the
       kernel (``boot-source``), vcpu/mem from ``$SLOP_CHURNER_FC_VCPU`` /
       ``$SLOP_CHURNER_FC_MEM_MB``, ``serial`` console on stdin/stdout with
       timestamps disabled, and **no** network interfaces (the guest only has a
       loopback).
    3. ``firecracker --api-sock <sock> --config-file <json>`` is spawned with
       stdin/stdout piped. The guest's serial console (``/dev/ttyS0``) is a
       shell, so the *transfer mechanism* for both the work dir and the command
       is the serial console itself: a small shell script is typed into the
       guest, carrying the work dir as a base64 tar inside a here-doc.
    4. Inside the guest: the tar is extracted to ``/slop-churner/work``, the
       shell ``cd``s there and runs ``argv`` (stdin from ``/dev/null`` so the
       command can't eat the rest of the script).
    5. Host and guest stay in sync with unique markers. The script's first line
       is ``stty -echo`` so the tty does not echo what the host types; where
       that is unavailable the markers are emitted as ``echo SLOP"CHURNER"-…``,
       because the *typed* (echoed) form of that line can never equal the
       *produced* output line. Either way the host can separate boot/prompt
       noise from real command output, read the guest's exit status
       (``SLOPCHURNER-RC-<code>``) and collect a base64 tar of the guest's copy
       of the work dir, which is extracted back over ``cwd`` so files the agent
       created inside the VM land in the real worktree.

    One caveat follows from using the console as the transport: it carries a
    single merged byte stream, so in ``firecracker`` mode the guest's stderr
    arrives interleaved with its stdout inside ``output`` (``none`` mode keeps
    them apart, labelling stderr separately). ``IsolatedResult.error`` is only
    ever set by this module itself — timeout, a VM that failed to boot, missing
    prerequisites.

    Everything (socket, config, tars, firecracker log) lives in a per-call
    ``tempfile.TemporaryDirectory`` that is always removed, and the VM is killed
    on timeout (``ok=False``, ``returncode=-1``, timeout in ``output``) or when
    the marker stream ends.

Prerequisites for ``firecracker`` mode (checked by ``prerequisites`` /
``require_firecracker``, reported by ``detect``):

* a ``firecracker`` binary on ``PATH`` (override with
  ``$SLOP_CHURNER_FIRECRACKER_BIN``) — firecracker v1.18 or newer, and host
  access to ``/dev/kvm`` (use firecracker's ``jailer`` if KVM/permissions
  require it);
* an uncompressed Linux kernel (``vmlinux``/ELF) at
  ``$SLOP_CHURNER_FIRECRACKER_KERNEL``, else
  ``<worktrees_dir>/firecracker/vmlinux``;
* a writable ext4 rootfs at ``$SLOP_CHURNER_FIRECRACKER_ROOTFS``, else
  ``<worktrees_dir>/firecracker/rootfs.ext4``, containing a root shell on
  ``ttyS0`` plus ``sh``, ``tar``, ``gzip`` (or a busybox tar) and ``base64``;
* the kernel must mount that drive by itself — ``virtio_blk`` and ``ext4``
  built in (``=y``), since there is no initrd and no module loading step.

Nothing here is ever called without an explicit ``--isolation firecracker``;
``detect()`` is the only thing that inspects the host, and it never raises.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Sequence

from .config import ISOLATION_MODES, Config
from .errors import SlopChurnerError

# Re-exported so callers can validate against the same tuple the CLI/web use.
MODES: tuple[str, ...] = ISOLATION_MODES

FIRECRACKER_BIN_ENV = "SLOP_CHURNER_FIRECRACKER_BIN"
KERNEL_ENV = "SLOP_CHURNER_FIRECRACKER_KERNEL"
ROOTFS_ENV = "SLOP_CHURNER_FIRECRACKER_ROOTFS"
VCPU_ENV = "SLOP_CHURNER_FC_VCPU"
MEM_MB_ENV = "SLOP_CHURNER_FC_MEM_MB"

DEFAULT_VCPU = 1
DEFAULT_MEM_MB = 1024
VERSION_TIMEOUT = 10  # seconds for `firecracker --version`

# Firecracker 1.18 takes the whole microVM definition in one JSON document
# (kebab-case resource names) via `--config-file`.
BOOT_ARGS = "console=ttyS0 reboot=k panic=1 pci=off random.trust_cpu=on"

GUEST_ROOT = "/slop-churner"
GUEST_WORK = "/slop-churner/work"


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

def firecracker_binary() -> str | None:
    """Resolved firecracker executable, or None. Honours $SLOP_CHURNER_FIRECRACKER_BIN."""
    return shutil.which(os.environ.get(FIRECRACKER_BIN_ENV) or "firecracker")


def _run_version(binary: str) -> str | None:
    """`firecracker --version` output trimmed to a version string; None on failure."""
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
    m = re.search(r"[Ff]irecracker\s+v?([0-9]+(?:\.[0-9]+)*)", text)
    if not m:
        m = re.search(r"v?(\d+\.\d+(?:\.\d+)?)", text)
    return m.group(1) if m else None


def detect() -> dict:
    """Inspect the host for a usable firecracker. Never raises."""
    info = {
        "available": False,
        "binary": None,
        "version": None,
        "kernel": None,
        "rootfs": None,
        "detail": "",
    }
    try:
        binary = firecracker_binary()
        for key, env in (("kernel", KERNEL_ENV), ("rootfs", ROOTFS_ENV)):
            value = os.environ.get(env)
            if value and Path(value).is_file():
                info[key] = str(Path(value).expanduser())
        if not binary:
            info["detail"] = (
                f"no firecracker binary found on PATH; install firecracker "
                f"(v1.18+) or set {FIRECRACKER_BIN_ENV} to its path"
            )
            return info
        info["available"] = True
        info["binary"] = binary
        version = _run_version(binary)
        if version is None:
            info["detail"] = (
                f"found {binary} but `{binary} --version` failed or was unreadable; "
                f"version unknown"
            )
            return info
        info["version"] = version
        info["detail"] = f"firecracker v{version} at {binary}"
        if not info["kernel"] or not info["rootfs"]:
            info["detail"] += (
                f"; kernel/rootfs not set via {KERNEL_ENV} / {ROOTFS_ENV} "
                f"(see prerequisites() for the default locations)"
            )
    except Exception as exc:  # detection must never break a run
        info["available"] = False
        info["detail"] = f"firecracker detection failed: {exc}"
    return info


def _env_path(env: str) -> Path | None:
    value = os.environ.get(env)
    if not value or not value.strip():
        return None
    return Path(value).expanduser()


def kernel_path(cfg: Config) -> Path:
    """Kernel image to boot: $SLOP_CHURNER_FIRECRACKER_KERNEL or the default location."""
    return _env_path(KERNEL_ENV) or (cfg.worktrees_dir / "firecracker" / "vmlinux")


def rootfs_path(cfg: Config) -> Path:
    """Root filesystem image: $SLOP_CHURNER_FIRECRACKER_ROOTFS or the default location."""
    return _env_path(ROOTFS_ENV) or (cfg.worktrees_dir / "firecracker" / "rootfs.ext4")


def prerequisites(cfg: Config) -> tuple[bool, list[str]]:
    """Every firecracker prerequisite that is missing, with a fix hint for each."""
    missing: list[str] = []
    binary = firecracker_binary()
    if not binary:
        missing.append(
            f"missing firecracker binary: install firecracker (v1.18+) or set "
            f"{FIRECRACKER_BIN_ENV} to its path"
        )
    kernel = kernel_path(cfg)
    if not kernel.is_file():
        missing.append(
            f"missing kernel: {kernel} (put an uncompressed vmlinux there or set "
            f"{KERNEL_ENV})"
        )
    rootfs = rootfs_path(cfg)
    if not rootfs.is_file():
        missing.append(
            f"missing rootfs: {rootfs} (put a writable ext4 image with a root shell "
            f"on ttyS0 there or set {ROOTFS_ENV})"
        )
    return (not missing, missing)


def require_firecracker(cfg: Config) -> None:
    """Raise SlopChurnerError unless `--isolation firecracker` can actually work."""
    det = detect()
    if not det["available"]:
        raise SlopChurnerError(
            f"isolation=firecracker requires firecracker: {det['detail']}"
        )
    ok, missing = prerequisites(cfg)
    if not ok:
        raise SlopChurnerError(
            "isolation=firecracker is not usable on this host:\n  - "
            + "\n  - ".join(missing)
            + f"\n(overrides: {KERNEL_ENV}, {ROOTFS_ENV}, {FIRECRACKER_BIN_ENV})"
        )


def _int_env(env: str, default: int) -> int:
    try:
        value = int(str(os.environ.get(env, "")).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def vcpu_count() -> int:
    return _int_env(VCPU_ENV, DEFAULT_VCPU)


def mem_mb() -> int:
    return _int_env(MEM_MB_ENV, DEFAULT_MEM_MB)


# ---------------------------------------------------------------------------
# Firecracker invocation
# ---------------------------------------------------------------------------

def vm_config(cfg: Config, kernel: Path, rootfs: Path, log_path: Path | None = None) -> dict:
    """The `--config-file` document: boot source, one read-write root drive, machine.

    Deliberately contains no `network-interfaces` block: the guest gets no NIC.
    `serial.serial_timestamp = false` keeps the console byte-stream clean enough
    for the marker protocol in ``guest_script`` to be parseable.
    """
    conf: dict = {
        "boot-source": {
            "kernel_image_path": str(kernel),
            "boot_args": BOOT_ARGS,
        },
        "drives": [{
            "drive_id": "rootfs",
            "path_on_host": str(rootfs),
            "is_root_device": True,
            "is_read_only": False,
        }],
        "machine-config": {
            "vcpu_count": vcpu_count(),
            "mem_size_mib": mem_mb(),
            "smt": False,
        },
        "serial": {"serial_console": True, "serial_timestamp": False},
    }
    if log_path is not None:
        conf["logger"] = {"log_path": str(log_path), "level": "Error"}
    return conf


def build_invocation(binary: str, api_sock: Path, config_path: Path) -> list[str]:
    """The firecracker argv: the config file boots the VM, the socket stays
    available so a run can be paused/cancelled through the API."""
    return [binary, "--api-sock", str(api_sock), "--config-file", str(config_path)]


def _tag(nonce: str, name: str) -> str:
    return f"SLOPCHURNER-{name}-{nonce}"


def _split_tag(nonce: str, name: str) -> str:
    """Typed form of a marker; the tty echoes this, the shell prints the tag.

    ``echo SLOP"CHURNER"-NAME-nonce`` prints ``SLOPCHURNER-NAME-nonce``, while
    the echoed keystrokes contain quotes, so an echoed line can never be
    mistaken for a produced marker line.
    """
    return f'SLOP"CHURNER"-{name}-{nonce}'


def guest_script(argv: Sequence[str], payload_b64: str, nonce: str) -> str:
    """The shell script typed into the guest's serial console.

    Carries the work dir as a base64 tar (here-doc), extracts it to
    ``/slop-churner/work``, runs ``argv`` there, then reports the exit status
    and a base64 tar of the (possibly edited) work dir. Each marker is preceded
    by a bare ``echo`` so a command that ends without a newline still leaves
    the marker on a line of its own.
    """
    cmd = " ".join(shlex.quote(str(a)) for a in argv)
    payload_tag = _tag(nonce, "PAYLOAD")
    lines = [
        # The console is a tty, so typed input is echoed back at us; switch that
        # off so the transcript we read is only what the guest *produced*. (The
        # split marker tags below are the fallback for guests without stty.)
        "stty -echo 2>/dev/null || true",
        "mkdir -p " + GUEST_ROOT,
        f"cat > {GUEST_ROOT}/payload.b64 <<'{payload_tag}'",
        payload_b64,
        payload_tag,
        "rm -rf " + GUEST_WORK,
        f"base64 -d {GUEST_ROOT}/payload.b64 | tar -xz -C {GUEST_ROOT}",
        "cd " + GUEST_WORK,
        # Everything before this line is boot/banner noise.
        "echo; echo " + _split_tag(nonce, "OUT"),
        f"{cmd} < /dev/null",
        # Capture $? before the bare echo, or $? would be the echo's own status.
        "rc=$?",
        "echo; echo " + _split_tag(nonce, "RC") + "-$rc",
        # The work dir, as seen by the guest, comes back out the same channel.
        "echo; echo " + _split_tag(nonce, "RET"),
        f"tar -czf - -C {GUEST_ROOT} work | base64",
        "echo; echo " + _split_tag(nonce, "DONE"),
    ]
    return "\n".join(lines) + "\n"


class _GuestStream:
    """Line state machine over the guest's serial output."""

    def __init__(self, nonce: str) -> None:
        self.nonce = nonce
        self.out_tag = _tag(nonce, "OUT")
        self.ret_tag = _tag(nonce, "RET")
        self.done_tag = _tag(nonce, "DONE")
        self.rc_re = re.compile(rf"^SLOPCHURNER-RC-{re.escape(nonce)}-(-?\d+)$")
        self.phase = "boot"
        self.output: list[str] = []
        self.prelude: list[str] = []
        self.return_b64: list[str] = []
        self.returncode: int | None = None
        self.done = threading.Event()

    def feed(self, line: str) -> bool:
        """Consume one console line. Returns True if it was command output."""
        raw = line.rstrip("\r\n")
        probe = raw.strip()
        if probe == self.out_tag:
            self.phase = "output"
            return False
        if probe == self.ret_tag:
            self.phase = "ret"
            return False
        if probe == self.done_tag:
            self.phase = "done"
            self.done.set()
            return False
        m = self.rc_re.match(probe)
        if m:
            try:
                self.returncode = int(m.group(1))
            except ValueError:
                pass
            self.phase = "ret"
            return False
        if self.phase == "output":
            self.output.append(raw + "\n")
            return True
        if self.phase == "ret":
            if probe:
                self.return_b64.append(probe)
        elif self.phase == "boot":
            self.prelude.append(raw + "\n")
        return False


# ---------------------------------------------------------------------------
# Work dir transfer
# ---------------------------------------------------------------------------

def pack_workdir(cwd: Path) -> bytes:
    """tar.gz of the task directory, rooted at `work/` (base64 for the console)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(str(cwd), arcname="work", recursive=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def unpack_workdir(payload_b64: str, dest: Path) -> bool:
    """Extract the guest's work dir back over `dest` (files added/updated).

    Guarded: absolute paths, `..` escapes and anything that is not a regular
    file or directory are skipped, because the payload comes back from a VM.
    Deleted files are not mirrored back.
    """
    try:
        data = base64.b64decode("".join(payload_b64.split()), validate=False)
    except Exception:
        return False
    if not data:
        return False
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for member in tf.getmembers():
                name = member.name
                if not name or name == ".":
                    continue
                parts = PurePosixPath(name).parts
                if parts[0] == "work":
                    parts = parts[1:]
                if not parts or ".." in parts or PurePosixPath(name).is_absolute():
                    continue
                target = dest.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    handle = tf.extractfile(member)
                    if handle is None:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with open(target, "wb") as out:
                        out.write(handle.read())
                    mode = member.mode & 0o777
                    if mode:
                        try:
                            target.chmod(mode)
                        except OSError:
                            pass
    except (tarfile.TarError, OSError, EOFError):
        return False
    return True


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _kill(proc, *, group: bool = False) -> None:
    """Kill the child, never raising. ``group=True`` also kills what it spawned
    (the firecracker path starts a new session so the guest script's children,
    which hold the console pipes open, die with the VM)."""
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


def _run_local(cfg: Config, argv, cwd: Path, *, timeout: int | None,
               shell: bool = False, capture: bool = True,
               on_output: Callable[[str], None] | None = None) -> IsolatedResult:
    """`isolation=none`: the command runs locally, as it always has."""
    cwd = Path(cwd)
    cwd.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    label = argv if isinstance(argv, str) else " ".join(str(a) for a in argv)
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            shell=shell,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE,
            text=True,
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
        _kill(proc)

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
            proc.kill()
            proc.wait()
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


def run_isolated(cfg: Config, argv: list[str], cwd: Path, *, timeout: int,
                 on_output: Callable[[str], None] | None = None) -> IsolatedResult:
    """Run `argv` inside a firecracker microVM whose root is a copy of `cwd`.

    See the module docstring for the transfer mechanism. Returns an
    ``IsolatedResult``; a timeout kills the VM and yields
    ``ok=False, returncode=-1`` with the timeout in ``output``.
    """
    require_firecracker(cfg)
    if isinstance(argv, str):
        argv = shlex.split(argv)
    argv = [str(a) for a in argv]
    if not argv:
        raise SlopChurnerError("isolation: nothing to run (empty command)")

    det = detect()
    binary = det["binary"] or firecracker_binary() or "firecracker"
    kernel, rootfs = kernel_path(cfg), rootfs_path(cfg)
    cwd = Path(cwd)
    cwd.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    nonce = uuid.uuid4().hex[:12]

    with tempfile.TemporaryDirectory(prefix="slop-churner-fc-") as tmpdir:
        tmp = Path(tmpdir)
        api_sock = tmp / "api.sock"
        config_path = tmp / "firecracker.json"
        log_path = tmp / "firecracker.log"
        config_path.write_text(json.dumps(vm_config(cfg, kernel, rootfs, log_path), indent=2))
        fc_cmd = build_invocation(binary, api_sock, config_path)

        try:
            payload = pack_workdir(cwd)
        except OSError as exc:
            return IsolatedResult(
                ok=False, output=f"could not package {cwd}: {exc}",
                returncode=-1, duration=time.time() - t0, error=str(exc),
            )

        try:
            proc = subprocess.Popen(
                fc_cmd,
                cwd=str(tmp),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError:
            return IsolatedResult(
                ok=False,
                output=f"firecracker command not found: {binary}",
                returncode=127,
                duration=time.time() - t0,
                error="firecracker not found",
            )
        except (OSError, ValueError) as exc:
            return IsolatedResult(
                ok=False, output=f"could not start firecracker: {exc}",
                returncode=-1, duration=time.time() - t0, error=str(exc),
            )

        stream = _GuestStream(nonce)

        def _read_stream() -> None:
            if proc.stdout is None:
                return
            for line in proc.stdout:
                is_output = stream.feed(line)
                if stream.done.is_set():
                    return
                # Only the command's own stdout is streamed; boot noise and the
                # returned work-dir tar stay out of the caller's log.
                if is_output and on_output is not None:
                    try:
                        on_output(line)
                    except Exception:
                        pass

        def _read_stderr() -> None:
            if proc.stderr is None:
                return
            for line in proc.stderr:
                stream.prelude.append(line)

        timed_out = threading.Event()

        def _watchdog() -> None:
            remaining = None if timeout is None else timeout - (time.time() - t0)
            if remaining is None:
                return
            if timed_out.wait(max(remaining, 0.0)):
                return
            timed_out.set()
            _kill(proc, group=True)

        reader = threading.Thread(target=_read_stream, daemon=True)
        err = threading.Thread(target=_read_stderr, daemon=True)
        wd = threading.Thread(target=_watchdog, daemon=True)

        def _await_exit() -> None:
            """Wake the waiter as soon as the VM is gone (boot failure, guest
            panic) instead of sitting out the whole timeout."""
            try:
                proc.wait()
            except Exception:
                pass
            reader.join(timeout=2)  # drain the console before giving up on it
            stream.done.set()

        exit_watcher = threading.Thread(target=_await_exit, daemon=True)
        reader.start()
        err.start()
        wd.start()
        exit_watcher.start()

        try:
            if proc.stdin is not None:
                proc.stdin.write(guest_script(argv, payload, nonce))
                proc.stdin.flush()
        except (OSError, ValueError):
            # VM already died; the reader/watchdog will produce the result.
            pass

        # The guest signals completion with the DONE marker; otherwise wait for
        # the VM to die on its own or for the timeout to kill it.
        remaining = None if timeout is None else max(timeout - (time.time() - t0), 0.0)
        stream.done.wait(remaining)
        if not stream.done.is_set():
            timed_out.set()
        _kill(proc, group=True)
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        reader.join(timeout=2)
        err.join(timeout=2)
        exit_watcher.join(timeout=2)
        wd.join(timeout=0)

        duration = time.time() - t0
        exit_code = proc.returncode
        guest_out = "".join(stream.output)
        fc_log = ""
        if log_path.exists():
            try:
                fc_log = log_path.read_text()
            except OSError:
                fc_log = ""
        if fc_log:
            stream.prelude.append(fc_log)

        if stream.returncode is not None:
            if stream.return_b64:
                unpack_workdir("".join(stream.return_b64), cwd)
            return IsolatedResult(
                ok=stream.returncode == 0,
                output=guest_out.strip(),
                returncode=stream.returncode,
                duration=duration,
            )

        # No exit status ever arrived: boot failure, missing /dev/kvm, timeout.
        noise = "".join(stream.prelude).strip()
        if timed_out.is_set():
            body = f"firecracker run timed out after {timeout}s"
        elif exit_code is not None:
            body = (f"firecracker exited with code {exit_code} before the guest "
                    f"reported a command status")
        else:
            body = "firecracker run did not complete (no exit status from the guest)"
        detail = guest_out.strip() or noise or (fc_cmd[0] + " produced no output")
        return IsolatedResult(
            ok=False,
            output=f"{body}\n{detail}".strip(),
            returncode=-1,
            duration=duration,
            error=body,
        )


def run(cfg: Config, argv, cwd: Path, *, timeout: int, shell: bool = False,
        capture: bool = True,
        on_output: Callable[[str], None] | None = None) -> IsolatedResult:
    """Dispatch on ``cfg.isolation``: plain subprocess, or a firecracker microVM."""
    mode = (cfg.isolation or "none").strip().lower()
    if mode not in MODES:
        raise SlopChurnerError(
            f"isolation must be one of: {', '.join(MODES)} (got {cfg.isolation})"
        )
    if mode == "firecracker":
        require_firecracker(cfg)
        guest_argv: Sequence[str] = argv
        if shell:
            command = (argv if isinstance(guest_argv, str)
                       else " ".join(shlex.quote(str(a)) for a in guest_argv))
            guest_argv = ["/bin/sh", "-c", command]
        elif isinstance(guest_argv, str):
            guest_argv = shlex.split(guest_argv)
        return run_isolated(cfg, list(guest_argv), cwd, timeout=timeout, on_output=on_output)
    return _run_local(cfg, argv, cwd, timeout=timeout, shell=shell,
                      capture=capture, on_output=on_output)
