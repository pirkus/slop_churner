from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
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
from .workflow import THINKING_LEVELS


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


#: The thinking levels a model gets when nothing in the catalog says otherwise:
#: ``workflow.THINKING_LEVELS`` without the two levels pi only offers on request
#: (``xhigh``/``max``, which a model has to map to a provider value to offer).
#: Both the fallback of ``model_thinking_levels`` and the levels a reasoning model
#: is assumed to support until its ``thinkingLevelMap`` says otherwise.
DEFAULT_THINKING_LEVELS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high")

#: The levels ``pi`` adds to those only when a model maps them (see
#: ``model_thinking_levels`` and pi's ``docs/models.md``, "Map thinking levels").
OPT_IN_THINKING_LEVELS: tuple[str, ...] = ("xhigh", "max")


def _catalog_path() -> Path:
    """Where pi keeps its model catalog: ``$PI_CODING_AGENT_DIR/models.json``."""
    base = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(base) / "models.json" if base else Path.home() / ".pi" / "agent" / "models.json"


def _catalog_models() -> list[dict]:
    """Read the model records from pi's models catalog file, if present and valid.

    Layout: ``{"providers": {"<name>": {"models": [{...}, ...]}}}`` under
    ``$PI_CODING_AGENT_DIR/models.json`` (default ``~/.pi/agent``). The records
    are returned whole — both the id-only callers (``_models_from_catalog``,
    behind ``list_models``) and the thinking-level reader
    (``model_thinking_levels``) come through this one read — in provider and file
    order, de-duplicated by ``id`` so a model listed twice keeps its first record
    and appears once. Records with no usable ``id`` are dropped, since nothing
    can name them. A missing, unreadable or malformed catalog yields ``[]``: this
    never raises.
    """
    try:
        data = json.loads(_catalog_path().read_text())
        providers = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(providers, dict):
            return []
        records: list[dict] = []
        seen: set[str] = set()
        for prov in providers.values():
            models = prov.get("models") if isinstance(prov, dict) else None
            for m in models or []:
                mid = m.get("id") if isinstance(m, dict) else None
                if isinstance(mid, str) and mid and mid not in seen:
                    seen.add(mid)
                    records.append(m)
        return records
    except Exception:
        return []


def _models_from_catalog() -> list[str]:
    """Model IDs from pi's models catalog file, in catalog order (see ``_catalog_models``).

    Layout: ``{"providers": {"<name>": {"models": [{"id": "..."}, ...]}}}``
    under ``$PI_CODING_AGENT_DIR/models.json`` (default ``~/.pi/agent``).
    """
    ids: list[str] = []
    for record in _catalog_models():
        mid = record.get("id")
        if isinstance(mid, str) and mid and mid not in ids:
            ids.append(mid)
    return ids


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


def _catalog_entry(model: str) -> dict | None:
    """The catalog record for ``model``, or ``None`` when the catalog names none.

    An exact ``id`` match wins. Otherwise a ``provider/id`` form is accepted on
    either side: a requested ``openai/gpt-5.1`` finds the record whose id is
    ``gpt-5.1``, and a record whose id is already ``openai/gpt-5.1`` is found by
    the plain id. Only the leading segment is dropped, so two providers offering
    a model of the same name stay two different models.
    """
    target = model.strip() if isinstance(model, str) else ""
    if not target:
        return None
    records = _catalog_models()
    for record in records:
        if record["id"] == target:
            return record
    for record in records:
        mid = record["id"]
        if "/" in target and mid == target.split("/", 1)[1]:
            return record
        if "/" in mid and mid.split("/", 1)[1] == target:
            return record
    return None


def model_thinking_levels(model: str, agent_cmd: str = "pi") -> tuple[str, ...]:
    """The thinking levels ``model`` supports, ordered by ``workflow.THINKING_LEVELS``.

    ``workflow.THINKING_LEVELS`` is the whole vocabulary a stage may name; this
    answers which of them the selected model can actually be given, read from the
    model's own record in pi's catalog (see ``_catalog_models``). The rule is
    pi's own (pi's ``docs/models.md``, "Map thinking levels"): ``reasoning`` says
    whether the model thinks at all, and ``thinkingLevelMap`` says which levels it
    is offered —

    * ``reasoning`` absent or falsy: ``("off",)``. A model that cannot think has
      exactly one level, whatever a stage asks for.
    * ``reasoning`` true: ``DEFAULT_THINKING_LEVELS`` minus every level the map
      sets to ``null`` (pi hides a level mapped to ``null``), plus ``xhigh`` and
      ``max``, which pi offers only when the map gives them a string. A level the
      map leaves out keeps pi's default mapping, so it stays available.

    In ``models.json`` the whole rule is data::

        {
          "providers": {
            "openai-codex": {"models": [
              {"id": "gpt-5.1-codex", "reasoning": true,
               "thinkingLevelMap": {"minimal": null, "xhigh": "xhigh"}},
              {"id": "gpt-5.1", "reasoning": true},
              {"id": "gpt-4.1", "reasoning": false}
            ]}
          }
        }

    ``gpt-5.1-codex`` -> ``off, low, medium, high, xhigh`` (``minimal`` is hidden
    by its ``null``, ``xhigh`` is mapped to a string so it is offered, ``max`` is
    not mapped so it is not); ``gpt-5.1`` -> the full ``DEFAULT_THINKING_LEVELS``;
    ``gpt-4.1`` -> ``("off",)``.

    A model may be named as ``provider/id`` — the id part is what is matched (see
    ``_catalog_entry``). This never raises, and answers ``DEFAULT_THINKING_LEVELS``
    whenever the catalog cannot say anything about the model: a non-``pi`` agent
    command (nothing here reads another agent's model records), a missing or
    malformed catalog, or a model the catalog does not list. That fallback is also
    the documented answer for a provider-backed run: ``provider_models`` reads the
    provider's ``/v1/models`` list, which names ids only, so no ``reasoning`` or
    ``thinkingLevelMap`` field is known for the selected model and the levels pi
    would offer by default are the honest answer.
    """
    try:
        record = _catalog_entry(model) if os.path.basename(agent_cmd) == "pi" else None
        if record is None:
            return DEFAULT_THINKING_LEVELS
        if not record.get("reasoning"):
            return ("off",)
        level_map = record.get("thinkingLevelMap")
        level_map = level_map if isinstance(level_map, dict) else {}
        offered = set(DEFAULT_THINKING_LEVELS) - {
            level for level, value in level_map.items() if value is None
        }
        offered |= {
            level for level in OPT_IN_THINKING_LEVELS
            if isinstance(level_map.get(level), str)
        }
        return tuple(level for level in THINKING_LEVELS if level in offered)
    except Exception:
        return DEFAULT_THINKING_LEVELS


# ``isolation.run`` ships exactly one directory into the sandbox: ``cwd``, the
# task worktree. A per-invocation ``--agent-dir`` (the provider temp catalog
# ``run_agent`` builds) lives outside it, so in an isolated run the catalog is
# copied into the work dir under this path and ``--agent-dir`` is rewritten to
# it. It is relative because the guest runs with the packed work dir as its
# cwd, it sits under ``.slop-churner/`` (already git-ignored by
# ``gitutil.ensure_excluded``, in every worktree of the repo) and it is deleted
# from the worktree again as soon as the agent call returns.
GUEST_AGENT_DIR = ".slop-churner/agent-env"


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


def _build_cmd(cfg: Config, prompt: str, tools: str | None = None, json_mode: bool = False,
               thinking: str | None = None) -> list[str]:
    """The argv for one agent invocation.

    ``thinking`` is the reasoning level to ask for, one of
    ``workflow.THINKING_LEVELS``: the call's own level when it names one,
    otherwise the run's ``cfg.thinking``. Only ``pi`` is given a ``--thinking``
    flag (it is the agent this flag belongs to — see pi's ``docs/cli-integration.md``),
    it sits directly after the ``--model`` block, and a blank effective level
    sends nothing at all, which is how an agent that thinks by default is left
    alone. ``cfg.thinking`` is already normalized by ``Config``; a level a caller
    hands here is sent as given, the same level ``workflow.normalize_thinking``
    produced for it.
    """
    cmd = [cfg.agent_cmd]
    if json_mode:
        cmd += ["--mode", "json"]
    cmd += ["-p", prompt]
    if cfg.model:
        cmd += ["--model", cfg.model]
    level = (thinking or cfg.thinking or "").strip()
    if level and os.path.basename(cfg.agent_cmd) == "pi":
        cmd += ["--thinking", level]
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
        if etype == "message_update":
            a = ev.get("assistantMessageEvent") or {}
            at = a.get("type")
            if at == "thinking_start":
                on_output("\n\u273b thinking\u2026\n")
            elif at == "thinking_delta":
                d = a.get("delta", "")
                if d:
                    on_output(d)
            elif at == "text_start":
                on_output("\n\u270e response\n")
            elif at == "text_delta":
                d = a.get("delta", "")
                if d:
                    on_output(d)
            elif at == "error":
                saw_error = True
                on_output(f"\n\u2717 {a.get('error') or 'agent stream error'}\n")
        elif etype == "tool_execution_start":
            name = ev.get("toolName", "tool")
            args = ev.get("args") or {}
            hint = args.get("command") or args.get("path") or args.get("file_path") or ""
            on_output(f"\n$ {name}" + (f" {hint}" if hint else "") + "\n")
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


def _stage_agent_dir(cfg: Config, host_dir: Path, guest_dir: Path) -> None:
    """Copy a ``--agent-dir`` catalog where the isolated guest can reach it.

    Only ``cwd`` travels into the sandbox, so the temp catalog ``run_agent``
    created is copied into the packed work dir (see ``GUEST_AGENT_DIR``). The
    guest also gets a bare shell environment — no host env vars cross the VM
    boundary — so the copy embeds the provider key literally instead of the
    ``$SLOP_CHURNER_PROVIDER_KEY`` reference the host copy uses.
    """
    key = cfg.provider_api_key or "local"
    guest_dir.mkdir(parents=True, exist_ok=True)
    for src in sorted(Path(host_dir).rglob("*")):
        rel = src.relative_to(host_dir)
        dst = guest_dir / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            text = src.read_text()
        except (OSError, UnicodeDecodeError):
            shutil.copyfile(src, dst)
            continue
        dst.write_text(text.replace("$SLOP_CHURNER_PROVIDER_KEY", key))


def _run_agent_isolated(cfg: Config, cmd: list[str], cwd: Path, *, timeout: int,
                        json_mode: bool, label: str, quiet: bool,
                        on_output: Callable[[str], None] | None,
                        agent_dir: str | None) -> AgentResult:
    """Run one agent invocation through the isolation layer (see isolation.py).

    Same contract as the local path: the argv ``_build_cmd`` produced is run
    with ``cwd`` as its working directory, ``on_output`` receives the output
    lines as they arrive, and a ``pi --mode json`` transcript is rebuilt into
    the final answer plus the failure diagnostics. The timeout and exit status
    come from the ``IsolatedResult`` instead of a locally watched process.
    """
    staged = cwd / GUEST_AGENT_DIR
    if agent_dir:
        _stage_agent_dir(cfg, Path(agent_dir), staged)
        cmd = cmd + ["--agent-dir", GUEST_AGENT_DIR, "--provider", "slop-churner"]
    try:
        with heartbeat(label, enabled=not quiet):
            res = isolation.run(cfg, cmd, cwd, timeout=timeout, on_output=on_output)
    finally:
        if agent_dir:
            # The guest sends its copy of the work dir back; drop the staged catalog
            # so it never reaches the worktree (or a commit).
            shutil.rmtree(staged, ignore_errors=True)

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
        # isolation.run already streamed every line; parse the transcript again
        # with a silent sink so the answer/diagnostics match the local path.
        final_text, aborted, saw_error, final_stop = _consume_json_lines(
            out.splitlines(keepends=True), _silent)
        result = _json_result(res.returncode, res.duration, final_text, aborted,
                              saw_error, final_stop)
        if not result.ok and res.error:
            result.error = f"{result.error}; {res.error}" if result.error else res.error
        return result

    # Non-pi agents: the isolated output already merges stdout and stderr.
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
    thinking: str | None = None,
) -> AgentResult:
    """Run a single fresh-context agent invocation and return its result.

    ``thinking`` is the reasoning level this call asks for (one of
    ``workflow.THINKING_LEVELS``); left out, the call runs at the run's
    ``cfg.thinking``. See ``_build_cmd`` for how the level becomes a flag —
    ``pi`` only, and nothing is sent for a blank level.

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
    cmd = _build_cmd(cfg, prompt, tools, json_mode=json_mode, thinking=thinking)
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


def run_agent(cfg: Config, prompt: str, thinking: str | None = None, **kwargs) -> AgentResult:
    """Run one agent invocation, setting up the provider catalog when there is one.

    ``thinking`` is the reasoning level this call asks for (one of
    ``workflow.THINKING_LEVELS``, ``cfg.thinking`` when unset) and is forwarded
    to ``_run_agent`` untouched, whichever path the run takes — plain, isolated
    or provider-backed.
    """
    if not cfg.provider_url:
        return _run_agent(cfg, prompt, thinking=thinking, **kwargs)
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
        return _run_agent(cfg, prompt, agent_dir=directory, thinking=thinking, **kwargs)
