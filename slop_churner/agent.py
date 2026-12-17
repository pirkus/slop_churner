from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import threading
import time
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable
from pathlib import Path

from . import isolation
from .config import Config
from .errors import SlopChurnerError


def normalize_provider_url(value: str) -> str:
    """Accept a server root or OpenAI-compatible API base URL."""
    if not isinstance(value, str):
        raise SlopChurnerError("provider URL must be a string")
    value = value.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(value)
        valid = (parsed.scheme in ("http", "https") and parsed.hostname
                 and not parsed.username and not parsed.password
                 and not parsed.query and not parsed.fragment)
        parsed.port  # reject malformed ports before making a request
    except ValueError:
        valid = False
    if not valid:
        raise SlopChurnerError("provider URL must be an http:// or https:// API base URL")
    return value + "/v1" if not parsed.path else value


def provider_models(provider_url: str, api_key: str | None = None) -> list[str]:
    url = normalize_provider_url(provider_url)
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    try:
        request = urllib.request.Request(url + "/models", headers=headers)
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SlopChurnerError("Provider authentication failed; enter its API key") from exc
        raise SlopChurnerError(f"Provider returned HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise SlopChurnerError("Could not load models from the provider URL") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise SlopChurnerError("Provider returned an invalid model list")
    return list(dict.fromkeys(m["id"] for m in data
                             if isinstance(m, dict) and isinstance(m.get("id"), str)
                             and m["id"].strip()))


def _models_from_catalog() -> list[str]:
    """Read model IDs from pi's models catalog file, if present and valid.

    Layout: ``{"providers": {"<name>": {"models": [{"id": "..."}, ...]}}}``
    under ``$PI_CODING_AGENT_DIR/models.json`` (default ``~/.pi/agent``).
    """
    base = os.environ.get("PI_CODING_AGENT_DIR")
    catalog = Path(base) / "models.json" if base else Path.home() / ".pi" / "agent" / "models.json"
    try:
        data = json.loads(catalog.read_text())
        providers = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(providers, dict):
            return []
        ids: list[str] = []
        for prov in providers.values():
            models = prov.get("models") if isinstance(prov, dict) else None
            for m in models or []:
                mid = m.get("id") if isinstance(m, dict) else None
                if isinstance(mid, str) and mid and mid not in ids:
                    ids.append(mid)
        return ids
    except Exception:
        return []


def _models_from_cli(agent_cmd: str, timeout: int = 10) -> list[str]:
    """Fallback: run ``<agent_cmd> models`` and scrape back-tick-quoted IDs."""
    try:
        proc = subprocess.run(
            [agent_cmd, "models"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env(),
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    ids: list[str] = []
    for mid in re.findall(r"`([^`\s]+)`", proc.stdout):
        if mid not in ids:
            ids.append(mid)
    return ids


def list_models(agent_cmd: str = "pi") -> list[str]:
    """Enumerate the model IDs available to the configured agent command.

    For the default ``pi`` agent two strategies are tried, in order:

    1. Read the models catalog file directly (``$PI_CODING_AGENT_DIR/models.json``,
       defaulting to ``~/.pi/agent/models.json``). This is the more robust
       option: it needs no subprocess, cannot block on a TTY prompt, and
       reflects exactly what pi itself would offer.
    2. Fall back to running ``<agent_cmd> models`` and scraping the
       back-tick-quoted IDs from its output (some pi builds treat a bare
       ``models`` argument as a prompt rather than a command).

    Any other agent command, or any failure (missing binary, non-zero exit,
    parse error), yields an empty list so callers can degrade gracefully.
    This function never raises.
    """
    if os.path.basename(agent_cmd) != "pi":
        return []
    return _models_from_catalog() or _models_from_cli(agent_cmd)


# ``isolation.run`` jails a command to ``cwd``, the task worktree: everything else
# on the host is either read-only or absent. A per-invocation ``--agent-dir`` (the
# provider temp catalog ``run_agent`` builds) lives outside the worktree, so an
# isolated run is handed its *host* path as an extra read-only bind (see
# ``isolation.run``'s ``ro_binds``) instead of being copied into the work dir.
# Nothing ever has to cross into the sandbox that way: the sandbox mounts the real
# worktree, not a copy of it, and it inherits the caller's environment (which is
# where ``$SLOP_CHURNER_PROVIDER_KEY`` lives), so no secret is ever written into a
# tree that git is watching.


def _is_timed_out(res: isolation.IsolatedResult) -> bool:
    """Whether an ``IsolatedResult`` is the isolation layer's timeout verdict."""
    return res.returncode == -1 and "timed out after" in (res.error or "")


def _silent(line: str) -> None:
    """Stand-in ``on_output`` for re-reading output that was already streamed."""


@dataclass
class AgentResult:
    ok: bool
    output: str
    returncode: int
    duration: float
    # Diagnostics when the run did not complete cleanly (stream error,
    # abort, stderr). ``output`` stays clean so callers can still parse it.
    error: str | None = None


@contextlib.contextmanager
def heartbeat(label: str, interval: float = 15.0, enabled: bool = True):
    """Print a one-line elapsed-time ticker while a long step is running."""
    if not enabled:
        yield
        return
    stop = threading.Event()
    t0 = time.time()

    def tick() -> None:
        while not stop.wait(interval):
            print(f"    … {label} ({time.time() - t0:.0f}s)", flush=True)

    th = threading.Thread(target=tick, daemon=True)
    th.start()
    try:
        yield
    finally:
        stop.set()
        th.join(timeout=0)


def _build_cmd(cfg: Config, prompt: str, tools: str | None = None, json_mode: bool = False) -> list[str]:
    cmd = [cfg.agent_cmd]
    if json_mode:
        cmd += ["--mode", "json"]
    cmd += ["-p", prompt]
    if cfg.model:
        cmd += ["--model", cfg.model]
    if tools:
        cmd += ["--tools", tools]
    return cmd


def _env() -> dict[str, str]:
    # Non-interactive: make sure pi never waits on a TTY prompt.
    env = dict(os.environ)
    env.setdefault("NO_COLOR", "1")
    return env


def _assistant_text(content) -> str | None:
    """Extract an assistant message's text from its content (str or block list)."""
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        joined = "".join(parts)
        return joined if joined else None
    return None


def _consume_json_stream(proc, on_output: Callable[[str], None]):
    """Read a ``pi --mode json`` JSONL stream from a live process.

    Thin wrapper over ``_consume_json_lines`` (see there for the rules).
    """
    return _consume_json_lines(proc.stdout, on_output)


def _event_display(ev: dict) -> list[str]:
    """The live-progress lines one ``pi --mode json`` record contributes.

    A raw record says nothing to a human: ``message_update`` arrives once per
    streamed token — each carrying its own (usually zeroed) ``usage`` snapshot —
    so only what is inside it is shown: the thinking/response markers, the
    deltas, stream errors, tool starts. ``message_end`` and ``agent_settled``
    carry state the reconstruction needs but add nothing to the view.
    """
    out: list[str] = []
    etype = ev.get("type")
    if etype == "message_update":
        a = ev.get("assistantMessageEvent") or {}
        at = a.get("type")
        if at == "thinking_start":
            out.append("\n\u273b thinking\u2026\n")
        elif at == "thinking_delta":
            d = a.get("delta", "")
            if d:
                out.append(d)
        elif at == "text_start":
            out.append("\n\u270e response\n")
        elif at == "text_delta":
            d = a.get("delta", "")
            if d:
                out.append(d)
        elif at == "error":
            out.append(f"\n\u2717 {a.get('error') or 'agent stream error'}\n")
    elif etype == "tool_execution_start":
        name = ev.get("toolName", "tool")
        args = ev.get("args") or {}
        hint = args.get("command") or args.get("path") or args.get("file_path") or ""
        out.append(f"\n$ {name}" + (f" {hint}" if hint else "") + "\n")
    return out


def _consume_json_lines(lines, on_output: Callable[[str], None]):
    """Reconstruct a ``pi --mode json`` JSONL transcript.

    Emits live progress to ``on_output`` as events arrive and returns
    ``(final_text, aborted, saw_error, final_stop_reason)`` following the
    reconstruction rules in ``docs/json.md``:

    * ``message_update`` records are delta-only; the authoritative text is
      assembled from ``text_delta`` deltas (emitted live here) and the final
      answer is taken from the last assistant ``message_end``.
    * ``agent_settled.aborted`` flags a run that was aborted.
    * a provider ``error`` event flags a failed stream.
    * a run can exit 0 even when it failed, so success is judged from these
      events (and the ``stopReason``), not just the return code.
    """
    final_text: str | None = None
    aborted = False
    saw_error = False
    final_stop: str | None = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        for piece in _event_display(ev):
            on_output(piece)
        if etype == "message_update":
            if (ev.get("assistantMessageEvent") or {}).get("type") == "error":
                saw_error = True
        elif etype == "message_end":
            m = ev.get("message") or {}
            if m.get("role") == "assistant":
                txt = _assistant_text(m.get("content"))
                if txt is not None:
                    final_text = txt
                sr = m.get("stopReason")
                if sr:
                    final_stop = sr
        elif etype == "agent_settled":
            aborted = bool(ev.get("aborted", False))
    return final_text, aborted, saw_error, final_stop


def _json_result(returncode: int, duration: float, final_text: str | None,
                 aborted: bool, saw_error: bool, final_stop: str | None,
                 stderr: str = "") -> AgentResult:
    """Judge a ``pi --mode json`` run from its reconstructed events."""
    out = (final_text or "").strip()
    ok = (
        returncode == 0
        and not aborted
        and not saw_error
        and final_stop not in ("error", "aborted", "length")
    )
    if ok:
        return AgentResult(ok=True, output=out, returncode=returncode, duration=duration)
    reason = []
    if aborted:
        reason.append("aborted")
    if saw_error:
        reason.append("stream error")
    if final_stop in ("error", "aborted", "length"):
        reason.append(f"stopReason={final_stop}")
    if returncode != 0:
        reason.append(f"rc={returncode}")
    diag = "; ".join(reason) if reason else "failed"
    if stderr.strip():
        diag += f"\n[stderr]\n{stderr.strip()}"
    return AgentResult(
        ok=False, output=out, error=diag,
        returncode=returncode, duration=duration,
    )


def _isolated_live_sink(json_mode: bool,
                        on_output: Callable[[str], None] | None,
                        ) -> Callable[[str], None] | None:
    """Format the raw stdout lines an isolated agent prints, as they arrive.

    ``isolation.run`` streams every line the sandboxed command writes — for a
    ``pi --mode json`` run that is the raw JSONL transcript, one record per
    streamed token. The local path parses with ``_consume_json_stream`` before
    anything reaches ``on_output``; the isolated path must apply the same
    ``_event_display`` rules to the pushed lines, or the console/UI drowns in
    ``{"type":"message_update",...}`` records instead of progress.
    """
    if on_output is None or not json_mode:
        return on_output

    def feed(line: str) -> None:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return
        if isinstance(ev, dict):
            for piece in _event_display(ev):
                on_output(piece)

    return feed


def _run_agent_isolated(cfg: Config, cmd: list[str], cwd: Path, *, timeout: int,
                        json_mode: bool, label: str, quiet: bool,
                        on_output: Callable[[str], None] | None,
                        agent_dir: str | None) -> AgentResult:
    """Run one agent invocation through the isolation layer (see isolation.py).

    Same contract as the local path: the argv ``_build_cmd`` produced is run with
    ``cwd`` as its working directory, ``on_output`` receives live progress in the
    same formatted shape the local path shows (``_isolated_live_sink`` applies the
    ``_event_display`` rules to the raw JSONL as it streams), and a ``pi --mode
    json`` transcript is rebuilt into the final
    answer plus the failure diagnostics. The timeout and exit status come from the
    ``IsolatedResult`` instead of a locally watched process.

    The provider catalog stays where ``run_agent`` created it — the sandbox is
    given *writable* access to it (``rw_binds``), because pi records its
    ``trust.json`` (and the lock file for it) inside the ``--agent-dir`` itself:
    mounted read-only, pi dies at startup with ``EROFS`` before printing a single
    transcript line. The provider key crosses as an environment variable,
    exactly as it does on the local path.
    """
    env = _env()
    rw_binds: list[Path] = []
    if agent_dir:
        cmd = cmd + ["--agent-dir", agent_dir, "--provider", "slop-churner"]
        env["SLOP_CHURNER_PROVIDER_KEY"] = cfg.provider_api_key or "local"
        rw_binds.append(Path(agent_dir))
    try:
        with heartbeat(label, enabled=not quiet):
            res = isolation.run(cfg, cmd, cwd, timeout=timeout, env=env,
                                rw_binds=rw_binds,
                                on_output=_isolated_live_sink(json_mode, on_output))
    except SlopChurnerError as exc:
        return AgentResult(
            ok=False, output=f"{exc}".strip(), returncode=-1, duration=0.0,
            error=str(exc),
        )

    out = res.output or ""
    if _is_timed_out(res):
        partial = out
        if json_mode:
            final_text, _aborted, _saw_error, _stop = _consume_json_lines(
                out.splitlines(keepends=True), _silent)
            partial = final_text or out
        return AgentResult(
            ok=False,
            output=f"agent timed out after {timeout}s\n{partial.strip()}".strip(),
            error=res.error or out.strip() or None,
            returncode=-1,
            duration=res.duration,
        )

    if json_mode:
        # isolation.run folds the command's stderr into `output` under the same
        # `[stderr]` marker the local path uses. A pi transcript is JSON lines,
        # so split the stderr aside before parsing: when pi dies before printing
        # any transcript (a refused write, a bad flag), that text is the whole
        # diagnosis, and `_json_result` is the one place that keeps it visible.
        stderr_text = ""
        marker = "\n[stderr]\n"
        if marker in out:
            out, _, stderr_text = out.partition(marker)
        # isolation.run already streamed every line; parse the transcript again
        # with a silent sink so the answer/diagnostics match the local path.
        final_text, aborted, saw_error, final_stop = _consume_json_lines(
            out.splitlines(keepends=True), _silent)
        result = _json_result(res.returncode, res.duration, final_text, aborted,
                              saw_error, final_stop, stderr_text)
        if not result.ok and res.error:
            result.error = f"{result.error}; {res.error}" if result.error else res.error
        return result

    # Non-pi agents: the isolated result already carries stdout, with stderr
    # appended under the same `[stderr]` marker the local path uses.
    return AgentResult(
        ok=res.ok, output=out.strip(), returncode=res.returncode,
        duration=res.duration, error=res.error if not res.ok else None,
    )


def _run_agent(
    cfg: Config,
    prompt: str,
    *,
    cwd: Path,
    tools: str | None = None,
    timeout: int | None = None,
    label: str = "agent",
    quiet: bool = False,
    on_output: Callable[[str], None] | None = None,
    agent_dir: str | None = None,
) -> AgentResult:
    """Run a single fresh-context agent invocation and return its result.

    When a live ``on_output`` callback is supplied and the agent is ``pi``,
    the run uses ``pi --mode json`` so progress (thinking, tool calls, and
    the streamed answer) is delivered as it happens, instead of only at the
    end. See ``docs/cli-integration.md`` (JSON mode) and ``docs/json.md``
    (event stream + reconstruction rules) in the pi package.

    Without a callback (e.g. the CLI) or for non-pi agents, the plain
    print-mode stdout is streamed line-by-line to ``on_output``.

    ``cfg.isolation == "none"`` (the default) runs the command locally with
    ``subprocess.Popen``, exactly as before the isolation layer existed. Any
    other mode hands the *same* argv to ``isolation.run`` — see
    ``_run_agent_isolated`` and ``slop_churner/isolation.py`` — and rebuilds the
    identical ``AgentResult`` from the isolated output.
    """
    json_mode = on_output is not None and os.path.basename(cfg.agent_cmd) == "pi"
    cmd = _build_cmd(cfg, prompt, tools, json_mode=json_mode)
    cwd.mkdir(parents=True, exist_ok=True)
    effective_timeout = timeout if timeout is not None else cfg.agent_timeout

    if (cfg.isolation or "none").strip().lower() != "none":
        return _run_agent_isolated(
            cfg, cmd, cwd, timeout=effective_timeout, json_mode=json_mode,
            label=label, quiet=quiet, on_output=on_output, agent_dir=agent_dir,
        )

    env = _env()
    if agent_dir:
        cmd += ["--agent-dir", agent_dir, "--provider", "slop-churner"]
        env["SLOP_CHURNER_PROVIDER_KEY"] = cfg.provider_api_key or "local"
    t0 = time.time()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        return AgentResult(
            ok=False,
            output=f"agent command not found: {cfg.agent_cmd}",
            returncode=127,
            duration=time.time() - t0,
        )

    timed_out = threading.Event()

    def _watchdog() -> None:
        if effective_timeout is None or timed_out.wait(effective_timeout):
            return
        timed_out.set()
        proc.kill()

    stderr_chunks: list[str] = []

    def _drain_stderr() -> None:
        for line in proc.stderr:
            stderr_chunks.append(line)

    wd = threading.Thread(target=_watchdog, daemon=True)
    wd.start()
    err = threading.Thread(target=_drain_stderr, daemon=True)
    err.start()
    stdout_lines: list[str] = []
    final_text: str | None = None
    aborted = False
    saw_error = False
    final_stop: str | None = None
    try:
        with heartbeat(label, enabled=not quiet):
            if json_mode:
                final_text, aborted, saw_error, final_stop = _consume_json_stream(
                    proc, on_output
                )
            else:
                for line in proc.stdout:
                    stdout_lines.append(line)
                    if on_output is not None:
                        on_output(line)
            err.join()
            proc.wait()
    finally:
        err.join()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        wd.join(timeout=0)

    duration = time.time() - t0
    stderr = "".join(stderr_chunks)

    if timed_out.is_set():
        partial = (final_text or "") if json_mode else "".join(stdout_lines)
        return AgentResult(
            ok=False,
            output=f"agent timed out after {effective_timeout}s\n{(partial or '').strip()}".strip(),
            error=stderr.strip() or None,
            returncode=-1,
            duration=duration,
        )

    if json_mode:
        return _json_result(
            proc.returncode, duration, final_text, aborted, saw_error, final_stop,
            stderr,
        )

    out = "".join(stdout_lines)
    if stderr:
        out += "\n[stderr]\n" + stderr
    return AgentResult(
        ok=proc.returncode == 0,
        output=out.strip(),
        returncode=proc.returncode,
        duration=duration,
    )


def run_agent(cfg: Config, prompt: str, **kwargs) -> AgentResult:
    if not cfg.provider_url:
        return _run_agent(cfg, prompt, **kwargs)
    if os.path.basename(cfg.agent_cmd) != "pi":
        raise SlopChurnerError("A provider URL is currently supported by the pi agent only")
    models = provider_models(cfg.provider_url, cfg.provider_api_key)
    if not models:
        raise SlopChurnerError("No models are available from the provider")
    if cfg.model not in models:
        raise SlopChurnerError("The selected model is no longer available from the provider")
    # Each invocation gets its own catalog, so concurrent providers cannot
    # overwrite each other or change the user's global Pi configuration.
    with tempfile.TemporaryDirectory(prefix="slop-churner-provider-") as directory:
        catalog = {"providers": {"slop-churner": {
            "baseUrl": normalize_provider_url(cfg.provider_url),
            "api": "openai-completions", "apiKey": "$SLOP_CHURNER_PROVIDER_KEY",
            "models": [{"id": model} for model in models],
        }}}
        Path(directory, "models.json").write_text(json.dumps(catalog))
        return _run_agent(cfg, prompt, agent_dir=directory, **kwargs)
