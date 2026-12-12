from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import gitutil

AUTH_TIMEOUT = 10   # seconds for `auth status` probes
PR_TIMEOUT = 60     # seconds for `pr/mr create`

_URL_RE = re.compile(r"https?://\S+")
FORGE_CLIS = ("gh", "glab", "tgl")


@dataclass
class ForgeInfo:
    name: str          # 'gh', 'glab' or 'tgl'
    available: bool    # binary on PATH
    authenticated: bool
    detail: str        # human-readable reason, e.g. 'not on PATH', 'gh auth status failed (no token?)'


@dataclass
class PRResult:
    ok: bool
    url: str
    output: str
    error: str


def _probe(name: str) -> ForgeInfo:
    """Check one CLI: on PATH? authenticated? Never raises."""
    if shutil.which(name) is None:
        return ForgeInfo(name=name, available=False, authenticated=False,
                         detail="not on PATH")
    try:
        proc = subprocess.run(
            [name, "auth", "status"],
            capture_output=True, text=True, timeout=AUTH_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ForgeInfo(name=name, available=True, authenticated=False,
                         detail=f"{name} auth status timed out or failed")
    if proc.returncode == 0:
        return ForgeInfo(name=name, available=True, authenticated=True, detail="ok")
    return ForgeInfo(name=name, available=True, authenticated=False,
                     detail=f"{name} auth status failed (no token?)")


def check_forge(repo: Path | None = None) -> list[ForgeInfo]:
    """Probe all clients, or just the client required by a target repository."""
    if repo is not None:
        try:
            cli, _, error = _remote_target(repo)
        except (gitutil.GitError, OSError, ValueError) as exc:
            error = f"cannot inspect target remote: {exc}"
            cli = None
        if error:
            return [ForgeInfo(name="", available=False, authenticated=False, detail=error)]
        return [_probe(cli)]
    return [_probe(name) for name in FORGE_CLIS]


def _remote_target(repo: Path) -> tuple[str | None, str, str | None]:
    """Select the forge for the same remote used by gitutil.push."""
    remote = gitutil.remote_name(repo)
    if not remote:
        return None, "", "no remote configured; disable PR creation to accept locally"
    url = gitutil.remote_push_url(repo, remote)
    if "://" in url:
        parsed = urlsplit(url)
        host, path = parsed.hostname or "", parsed.path
    else:
        # SCP-style SSH URLs, including user names and paths containing colons.
        match = re.match(r"(?:[^/@:]+@)?([^/:]+):(.+)$", url)
        host = match.group(1) if match else ""
        path = match.group(2) if match else ""
    host = host.lower()
    path = unquote(path).strip("/").removesuffix(".git")
    if host in {"tangled.org", "tangled.sh"} and path:
        return "tgl", path, None
    if host and host in {"github.com", os.environ.get("GH_HOST", "github.com").lower()}:
        return "gh", f"{host}/{path}", None
    if host and host in {"gitlab.com", os.environ.get("GITLAB_HOST", "gitlab.com").lower()}:
        return "glab", f"{host}/{path}", None
    return None, "", (
        f"PR/MR creation is not supported for remote {remote} "
        f"({host or 'local repository'}). Disable PR creation when accepting "
        "to publish only the run branch. For a self-hosted GitHub/GitLab server, "
        "set GH_HOST/GITLAB_HOST."
    )


def _tail(text: str, lines: int = 5) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def create_pr(repo: Path, base: str, head: str, title: str, body: str) -> PRResult:
    """Create a PR/MR using the target repository's forge. Never raises."""
    if not any(shutil.which(name) for name in FORGE_CLIS):
        return PRResult(ok=False, url="", output="", error="no gh/glab/tgl CLI found on PATH")
    try:
        cli, target, error = _remote_target(repo)
    except (gitutil.GitError, OSError, ValueError) as exc:
        return PRResult(ok=False, url="", output="", error=f"cannot inspect target remote: {exc}")
    if error:
        return PRResult(ok=False, url="", output="", error=error)
    if shutil.which(cli) is None:
        install = " Install tangled-cli (tgl) and run tgl auth login." if cli == "tgl" else ""
        return PRResult(ok=False, url="", output="",
                        error=f"{cli} is required for the target remote but is not on PATH.{install}")
    if cli in ("gh", "tgl"):
        cmd = [cli, "pr", "create", "--repo", target,
               "--base", base, "--head", head, "--title", title, "--body", body]
    else:
        cmd = ["glab", "mr", "create", "--repo", target,
               "--base-branch", base, "--source-branch", head,
               "--title", title, "--description", body, "--yes"]
    try:
        proc = subprocess.run(
            cmd, cwd=str(repo), capture_output=True, text=True, timeout=PR_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return PRResult(ok=False, url="", output="",
                        error=f"{cli} timed out after {PR_TIMEOUT}s")
    except OSError as e:
        return PRResult(ok=False, url="", output="",
                        error=f"{cli} failed to start: {e}")

    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        detail = _tail(output) or "no output"
        if cli == "tgl":
            detail += " (check tgl auth status; log in with tgl auth login)"
        return PRResult(ok=False, url="", output=output,
                        error=f"{cli} failed (exit {proc.returncode}): {detail}")
    urls = _URL_RE.findall(proc.stdout or "")
    if not urls:
        detail = _tail(output) or "no output"
        return PRResult(ok=False, url="", output=output,
                        error=f"no PR/MR URL found in {cli} output: {detail}")
    return PRResult(ok=True, url=urls[-1], output=output, error="")
