"""Web UI + JSON API for slop-churner.

Serves a single-page dashboard where you can:
  - create a run from a prompt + tunable parameters,
  - review and edit the proposed plan, then approve or reject it,
  - read and edit the run's stage graph prompts (and turn the optional stage
    off) before approving,
  - watch jobs progress live (SSE),
  - browse every step's log (implement/fix, test, pr),
  - cancel a running job or retry a failed task.

Stdlib http.server + sqlite3, plus the optional `h2` package for cleartext
HTTP/2 (h2c, prior-knowledge on the same port). If `h2` is not installed the
server transparently falls back to HTTP/1.1 only.

With --tls-cert/--tls-key the same port serves HTTPS: the protocol is
negotiated via ALPN ("h2" when available, "http/1.1" otherwise), which is
what browsers (Chrome/Firefox) use for HTTP/2.

    slop-churner web [--host 127.0.0.1] [--port 8787] [--db PATH] [--open]
                     [--no-http2] [--tls-cert FILE --tls-key FILE]
"""
from __future__ import annotations

import json
import queue
import re
import select
import socket
import socketserver
import ssl
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

# Optional HTTP/2 support: the project is otherwise stdlib-only, so the
# whole h2c path is gated behind this import and degrades to HTTP/1.1.
try:
    import h2.config
    import h2.connection
    import h2.events
    from h2.exceptions import H2Error
    _H2 = True
    # h2 >= 4.2 emits RequestReceived; older 4.x emits the legacy Headers
    # event. Both expose .stream_id/.headers/.stream_ended identically.
    _H2_REQ_EVENT = (getattr(h2.events, "RequestReceived", None)
                     or h2.events.Headers)
except ImportError:  # h2 not installed -> HTTP/1.1 only
    _H2 = False

from . import (__version__, agent, engine, events, forge, gitutil, isolation, md,
               planner, prompts, workflow)
from .config import Config
from .errors import SlopChurnerError
from .state import State
from .store import Store, default_db_path

# RFC 7540 client connection preface ("prior knowledge" h2c detection).
_H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

# ---------------------------------------------------------------------------
# Live-event fan-out for SSE
# ---------------------------------------------------------------------------

class Hub:
    """Fan-out of engine events to any number of SSE subscribers per run."""

    def __init__(self) -> None:
        self._subs: dict[int, list[queue.Queue]] = {}
        self._lock = threading.Lock()

    def subscribe(self, run_id: int) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self._lock:
            self._subs.setdefault(run_id, []).append(q)
        return q

    def unsubscribe(self, run_id: int, q: queue.Queue) -> None:
        with self._lock:
            subs = self._subs.get(run_id)
            if subs and q in subs:
                subs.remove(q)
            if subs is not None and not subs:
                del self._subs[run_id]

    def publish(self, run_id: int, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs.get(run_id, ()))
        for q in subs:
            q.put(event)


class WebSink:
    """events.Sink that persists to the store and pushes live to subscribers."""

    def __init__(self, store: Store, hub: Hub, run_id: int) -> None:
        self.store = store
        self.hub = hub
        self.run_id = run_id

    def __call__(self, name: str, data: dict[str, Any]) -> None:
        try:
            self.store.apply_event(self.run_id, name, data)
        except Exception as exc:  # never let DB hiccups kill the run
            print(f"slop-churner web: store error: {exc}", file=sys.stderr)
        self.hub.publish(self.run_id, {"name": name, "data": data})


# ---------------------------------------------------------------------------
# Run workers
# ---------------------------------------------------------------------------

def _pr_warning(cli: str) -> str:
    """Human hint for an available-but-unauthenticated forge CLI."""
    hint = {
        "gh": "set GITHUB_TOKEN or run gh auth login",
        "glab": "set GITLAB_TOKEN or run glab auth login",
        "tgl": "run tgl auth login or set TGL_ACCOUNT and TGL_APP_PASSWORD",
    }.get(cli, f"run {cli} auth login")
    return f"{cli} not authenticated (no token?) — {hint}"


def _stored_self_review(wf: dict[str, Any] | None) -> bool | None:
    """What a run's stored graph says about self-review; None when it says nothing.

    ``PUT /api/runs/{id}/workflow`` turns the optional stage off by flipping
    ``workflow_stages.enabled`` (and only that: the node and its edges stay), so
    the stored graph — not the run's params — is the record of whether this run
    self-reviews. A graph that leaves the review stage out altogether (what
    ``workflow.default_workflow(self_review=False)`` writes) answers the same
    question the same way: it does not.

    Two shapes are read, because both are a run's own graph: ``Store.get_workflow``
    reports its stages as a positioned list of rows, while ``Workflow.to_dict()``
    — what ``State.workflow`` holds, and what a retry re-reads — has them keyed by
    stage key.

    None when the caller has no stored graph to ask, which is the one case left
    to fall back on ``Config``'s own default.
    """
    if not wf:
        return None
    stages = wf.get("stages") or {}
    if isinstance(stages, dict):
        review = stages.get(workflow.REVIEW)
        return bool(review and review.get("enabled"))
    for stage in stages:
        if stage.get("stage_key") == workflow.REVIEW:
            return bool(stage.get("enabled"))
    return False


def _build_cfg(params: dict[str, Any],
               stored_workflow: dict[str, Any] | None = None) -> Config:
    """The Config for one run's params, with self-review read off its graph.

    ``stored_workflow`` is that run's ``Store.get_workflow`` dict (its own copy of
    the stage graph, as ``PUT /api/runs/{id}/workflow`` may have edited it). It
    decides ``self_review`` whenever the caller has one, so an approval — a diff,
    an acceptance, a retry — cannot rebuild a Config that contradicts the pipeline
    the run was approved with. ``cfg.self_review`` is what seeds the default graph
    (``planner.build_state`` / ``engine._apply_workflow``), which is exactly the
    flag a toggled workflow must not be overridden by.
    """
    def _int(key: str, default: int | None) -> int | None:
        v = params.get(key)
        if v in (None, ""):
            return default
        return int(v)

    self_review = _stored_self_review(stored_workflow)
    if self_review is None:
        # No stored graph to ask (a run being created): Config's own default.
        self_review = params.get("self_review") is not False

    return Config(
        repo=Path(params.get("repo") or "."),
        base_branch=params.get("base") or None,
        agent_cmd=params.get("agent") or "pi",
        model=params.get("model") or None,
        provider_url=params.get("provider_url") or None,
        provider_api_key=params.get("provider_api_key") or None,
        max_iterations=_int("max_iterations", 3),
        max_tasks=_int("max_tasks", 8),
        budget=_int("budget", None),
        test_cmd=params.get("test_cmd") or None,
        pr_enabled=params.get("pr_enabled") is not False,
        agent_timeout=_int("agent_timeout", 1800),
        test_timeout=_int("test_timeout", 900),
        auto_stash=bool(params.get("auto_stash", True)),
        isolation=params.get("isolation") or "none",
        self_review=self_review,
    )


def _isolation_mode(params: dict[str, Any]) -> str:
    """The run's isolation mode, validated the way Config validates it.

    Absent/null means "none". Checked before the run row exists so a bad mode
    is a plain 400 instead of a doomed run.
    """
    mode = str(params.get("isolation") or "").strip().lower() or "none"
    if mode not in isolation.MODES:
        raise SlopChurnerError(
            f"isolation must be one of: {', '.join(isolation.MODES)}")
    return mode


#: Body keys that would reshape the graph itself. The workflow endpoints —
#: `PUT /api/runs/{id}/workflow` and `POST /api/runs/{id}/workflow/reset` alike —
#: edit what a stage *says* (and whether an optional stage runs), not which stages
#: The keys a workflow request uses to ask for a *graph* edit: a stage added, a
#: stage taken out, a transition re-aimed, a transition unlinked. One such key per
#: request, and never alongside `stages` field edits: a graph edit is applied by
#: `Store.edit_workflow` as one all-or-nothing step (see `Workflow.batch`), so
#: splitting it across a request that also carries other edits is how half a relink
#: gets stored while the other half is refused.
#: Checked for both endpoints because a reset is an edit too, and accepting the key
#: while dropping it is exactly the half-applied answer this rule exists to avoid.
_GRAPH_EDIT_KEYS: tuple[str, ...] = (
    "add_stage", "remove_stage", "set_edge", "remove_edge",
)

#: The two ends of the pipeline, which this API refuses to take as per-run settings.
#: `Workflow` and `Store` can move them (`set_entry`, `set_terminal`,
#: `set_entry_terminal`) because a programmatic relink can hold the whole reshape in
#: one `Workflow.batch`; a single per-run edit cannot, because the entry has no way
#: in and the terminal is where the walk ends — re-declaring either strands stages
#: the run is not allowed to delete. What a caller actually wants is here instead:
#: `add_stage` with `before` puts a stage in front of the first stage (and becomes
#: the stage the iteration starts at), `remove_stage` on that stage hands the start
#: back, and `set_edge` re-aims the transition that reaches the terminal.
_FIXED_POINT_KEYS: tuple[str, ...] = ("entry", "terminal")

#: A body that asks to replace the whole edge set at once, which nothing applies.
#: A graph here changes one validated operation at a time — `set_edge` re-aims one
#: transition, `add_stage`/`remove_stage` splice a stage in or out — and a bulk
#: `edges` list is the shape a caller would use to smuggle in a dozen changes,
#: half of which `validate()` would refuse. Refusing it names the calls that do
#: exist instead of applying the half that happens to pass.
_REFUSED_BODY_KEYS: tuple[str, ...] = ("edges",)


def _api_workflow(wf: dict[str, Any]) -> dict[str, Any]:
    """``Store.get_workflow`` rows in the shape the workflow endpoints answer with.

    The store reports the bodies in their own ``prompts`` map — each one already
    this run's own text, either the body ``PUT /api/runs/{id}/workflow`` saved on
    the run's stage row or the shipped body that row falls back to (see
    ``store.get_workflow``); the API puts each body on the stage it belongs to —
    next to the ``template_key`` it came from — plus ``default_prompt``, the
    shipped text ``POST /api/runs/{id}/workflow/reset`` puts back. A stage with no
    template at all (``done`` runs nothing) answers ``None`` for both instead of
    being left out, so a UI renders every stage it was handed.

    ``is_default`` separates the two ways a stage can be editable: ``optional``
    means a switch may be flipped or the stage taken out, ``is_default`` means it
    is a stage every pipeline ships. ``review`` is both; a stage the run added is
    only the first, which is what a canvas needs before offering to delete one.
    """
    return {
        "entry": wf["entry"],
        "terminal": wf["terminal"],
        "stages": [
            {
                **stage,
                "is_default": stage["stage_key"] in workflow.SHIPPED_STAGE_KEYS,
                "prompt": wf["prompts"].get(stage["stage_key"]),
                "default_prompt": prompts.DEFAULT_TEMPLATES.get(
                    stage["template_key"] or stage["stage_key"]),
            }
            for stage in wf["stages"]
        ],
        "edges": wf["edges"],
    }


def _workflow_graph(wf: dict[str, Any] | None) -> dict[str, Any] | None:
    """Restate ``Store.get_workflow`` rows as the graph ``Workflow.from_dict`` reads.

    The store reports a run's stages as a positioned *list* (what a UI iterates);
    ``workflow.Workflow`` wants them keyed by stage key, which is what
    ``Workflow.to_dict()`` writes and what ``State.workflow`` stores. ``engine.run``
    hands its ``workflow`` argument straight to ``state.workflow`` and the runner
    rebuilds it with ``from_dict``, so the restating happens here rather than in
    the store or the engine. ``None`` stays ``None``: a run with no stored graph
    gets the default one, exactly as a CLI run does.
    """
    if wf is None:
        return None
    return {
        "entry": wf["entry"],
        "terminal": wf["terminal"],
        "stages": {
            s["stage_key"]: {
                "key": s["stage_key"],
                "label": s["label"],
                "handler": s["handler"],
                "template_key": s["template_key"],
                "optional": bool(s["optional"]),
                "enabled": bool(s["enabled"]),
                # The three fields that say *what* a stage is rather than where it
                # sits: its gate, its own command, and the instruction body this run
                # saved for it (NULL while it saved none). `runner.run_task` picks a
                # stage's handler from the first two and renders its prompt from the
                # third, so a stored graph has to carry them or a run walks a
                # different pipeline than the record of it claims.
                "gate": s["gate"],
                "command": s["command"],
                "prompt": s["prompt"],
            }
            for s in wf["stages"]
        },
        "edges": [{"source": e["source"], "outcome": e["outcome"],
                   "target": e["target"]} for e in wf["edges"]],
    }


def _planning_worker(ctx: "ServerContext", run_id: int, params: dict[str, Any]) -> None:
    """Planning-only worker: build the plan for review, never execute a task.

    Ends in 'awaiting_approval' (awaiting explicit user approval) or
    'error'. Releases the repo claim either way.
    """
    ctx.workers[run_id] = threading.Event()
    try:
        ctx.store.set_run_status(run_id, "planning")
        # The run's own seeded graph decides self_review too: a run replanned
        # after an edit keeps the pipeline its graph describes.
        cfg = _build_cfg(params, ctx.store.get_workflow(run_id))
        # Stream the planner's live output to the UI over SSE; each line is
        # also persisted (transcript table) so it survives a page reload.
        sink = WebSink(ctx.store, ctx.hub, run_id)
        plan = planner.plan(cfg, params.get("prompt", ""), sink=sink)
        for t in plan.tasks:
            ctx.store.upsert_task(run_id, t.to_dict())
        ctx.store.set_plan_test_cmd(run_id, plan.test_cmd)
        ctx.hub.publish(run_id, {"name": "planned", "data": {
            "tasks": [t.to_dict() for t in plan.tasks],
            "test_cmd": plan.test_cmd,
        }})
        ctx.store.set_run_status(run_id, "awaiting_approval")
    except (SlopChurnerError, ValueError, OSError) as exc:
        ctx.hub.publish(run_id, {"name": "error", "data": {"message": str(exc)}})
        ctx.store.finish_run(run_id, "error", str(exc))
    except Exception as exc:  # unexpected
        ctx.hub.publish(run_id, {"name": "error", "data": {"message": f"internal error: {exc}"}})
        ctx.store.finish_run(run_id, "error", f"internal error: {exc}")
    finally:
        ctx.workers.pop(run_id, None)
        ctx.release_repo(params.get("repo") or ".", run_id)


def _worker(ctx: "ServerContext", run_id: int, params: dict[str, Any],
            only_task: int | None = None) -> None:
    """Execution worker: runs the stored (approved) plan for a run.

    A fresh execution uses the plan stored during the review stage;
    a retry reuses the existing plan/state and runs a single task.
    """
    cancel = threading.Event()
    ctx.workers[run_id] = cancel
    sink = WebSink(ctx.store, ctx.hub, run_id)

    def _close(status: str, error: str | None) -> None:
        ctx.store.finish_run(run_id, status, error)
        ctx.hub.publish(run_id, {"name": "closed", "data": {"status": status, "error": error}})

    try:
        ctx.store.set_run_status(run_id, "running")
        # Read the run's stored graph once, and let it answer twice: as the
        # pipeline the engine walks, and as the `self_review` the Config is built
        # with (so nothing downstream re-derives a stage the user turned off).
        stored_wf = ctx.store.get_workflow(run_id)
        cfg = _build_cfg(params, stored_wf)
        # This run's work is staged on its own branch; the base branch is
        # left unchanged when acceptance publishes the reviewed branch.
        cfg.run_branch = gitutil.run_branch_name(run_id)
        plan = None
        if only_task is None:
            # Fresh execution: build the plan from the stored, approved
            # one (set by _planning_worker / PUT /api/runs/{id}/plan).
            stored = ctx.store.get_plan(run_id)
            if stored is None or not stored["tasks"]:
                raise SlopChurnerError("no approved plan for this run")
            plan = planner.Plan(
                test_cmd=stored["test_cmd"],
                tasks=[planner.Task(id=int(t["task_id"]), title=t["title"],
                                    description=t["description"])
                       for t in stored["tasks"]],
            )
        report = engine.run(
            cfg,
            params.get("prompt", ""),
            # A fresh run executes the pre-supplied plan; a retry reuses
            # the existing plan and runs a single task.
            only=only_task,
            plan=plan,
            # This run's own stage graph, as the store seeded it and as
            # PUT /api/runs/{id}/workflow may have edited it: the engine writes
            # it to state.json before any task runs, so an approved run — and a
            # retry of one of its tasks — walks the pipeline the user approved
            # rather than today's hardcoded one.
            workflow=_workflow_graph(stored_wf),
            sink=sink,
            is_cancelled=cancel.is_set,
        )
        if cancel.is_set():
            _close("cancelled", None)
        elif report.done:
            # Work is staged on slop-churner/run-<id>; park until the user accepts
            # or rejects it. The repo claim stays held until then.
            _close("awaiting_acceptance", None)
        else:
            _close("failed", None)
    except (SlopChurnerError, ValueError, OSError) as exc:
        ctx.hub.publish(run_id, {"name": "error", "data": {"message": str(exc)}})
        _close("error", str(exc))
    except Exception as exc:  # unexpected
        ctx.hub.publish(run_id, {"name": "error", "data": {"message": f"internal error: {exc}"}})
        _close("error", f"internal error: {exc}")
    finally:
        ctx.workers.pop(run_id, None)
        row = ctx.store.get_run(run_id)
        if row is None or row["status"] != "awaiting_acceptance":
            ctx.release_repo(params.get("repo") or ".", run_id)


class ServerContext:
    def __init__(self, db_path: Path | str | None = None) -> None:
        self.store = Store(db_path)
        self.hub = Hub()
        self.workers: dict[int, threading.Event] = {}
        # resolved repo path -> active run id (one job per repo at a time)
        self.repo_runs: dict[str, int] = {}
        self._claim_lock = threading.Lock()

    def claim_repo(self, repo: str, run_id: int) -> int | None:
        """Reserve a repo for a new run. Returns the conflicting run id, if any.

        Only conflicts with runs that are *still active*; a finished run whose
        cleanup hasn't released its claim yet must not block us.
        """
        key = str(Path(repo).resolve())
        with self._claim_lock:
            cur = self.repo_runs.get(key)
            if cur is not None and cur in self.workers:
                return cur
            self.repo_runs[key] = run_id
            return None

    def release_repo(self, repo: str, run_id: int) -> None:
        key = str(Path(repo).resolve())
        with self._claim_lock:
            if self.repo_runs.get(key) == run_id:
                del self.repo_runs[key]


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    ctx: ServerContext  # injected by serve()
    server_version = f"slop-churner/{__version__}"

    # -- helpers ------------------------------------------------------------

    def _json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, code: int, text: str) -> None:
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            data = json.loads(self.rfile.read(n).decode())
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def log_message(self, fmt: str, *args: Any) -> None:  # quieter logs
        sys.stderr.write("slop-churner web: " + fmt % args + "\n")

    # -- routing ------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._html(200, _INDEX_HTML)
            elif path == "/api/health":
                self._json(200, {"ok": True, "version": __version__,
                                 "db": str(self.ctx.store.path)})
            elif path == "/api/forge":
                q = parse_qs(urlparse(self.path).query)
                target_repo = Path(q["repo"][0]).expanduser().resolve() if q.get("repo") else None
                infos = forge.check_forge(target_repo) if target_repo else forge.check_forge()
                self._json(200, {"forges": [
                    {"name": i.name, "available": i.available,
                     "authenticated": i.authenticated, "detail": i.detail}
                    for i in infos
                ]})
            elif path == "/api/isolation":
                self._isolation()
            elif path == "/api/models":
                q = parse_qs(urlparse(self.path).query)
                self._models({key: values[0] for key, values in q.items()})
            elif path == "/api/runs":
                q = parse_qs(urlparse(self.path).query)
                include_archived = (q.get("include_archived", [""])[0]
                                    .strip().lower() in ("1", "true"))
                runs = []
                for r in self.ctx.store.list_runs(include_archived=include_archived):
                    d = dict(r)
                    d["params"] = json.loads(d["params"])
                    d["params"].pop("provider_api_key", None)
                    d["running"] = r["id"] in self.ctx.workers
                    runs.append(d)
                self._json(200, {"runs": runs})
            elif m := re.fullmatch(r"/api/runs/(\d+)", path):
                self._get_run(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/tasks/(\d+)", path):
                self._get_task(int(m.group(1)), int(m.group(2)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/diff", path):
                self._diff(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/workflow", path):
                self._get_workflow(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/transcript", path):
                rid = int(m.group(1))
                if self.ctx.store.get_run(rid) is None:
                    self._json(404, {"error": "no such run"})
                else:
                    self._json(200, {"steps": self.ctx.store.transcript(rid)})
            elif m := re.fullmatch(r"/api/runs/(\d+)/events", path):
                self._sse(int(m.group(1)))
            else:
                self._json(404, {"error": "not found"})
        except BrokenPipeError:
            pass

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path == "/api/models":
                self._models(self._body())
            elif path == "/api/runs":
                self._create_run()
            elif m := re.fullmatch(r"/api/runs/(\d+)/cancel", path):
                self._cancel(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/approve", path):
                self._approve(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/reject", path):
                self._reject(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/accept", path):
                self._accept_run(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/discard", path):
                self._discard_run(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/archive", path):
                self._archive_run(int(m.group(1)), True)
            elif m := re.fullmatch(r"/api/runs/(\d+)/unarchive", path):
                self._archive_run(int(m.group(1)), False)
            elif m := re.fullmatch(r"/api/runs/(\d+)/workflow/reset", path):
                self._reset_workflow(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/retry/(\d+)", path):
                self._retry(int(m.group(1)), int(m.group(2)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/tasks/(\d+)/discuss", path):
                self._discuss_task(int(m.group(1)), int(m.group(2)))
            else:
                self._json(404, {"error": "not found"})
        except BrokenPipeError:
            pass

    def do_PUT(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if m := re.fullmatch(r"/api/runs/(\d+)/plan", path):
                self._update_plan(int(m.group(1)))
            elif m := re.fullmatch(r"/api/runs/(\d+)/workflow", path):
                self._update_workflow(int(m.group(1)))
            else:
                self._json(404, {"error": "not found"})
        except BrokenPipeError:
            pass

    # -- endpoints ------------------------------------------------------------

    def _available_models(self, params: dict[str, Any]) -> list[str]:
        command = params.get("agent") or "pi"
        if not isinstance(command, str):
            raise SlopChurnerError("agent must be a string")
        command = command.strip()
        if params.get("provider_api_key") and not isinstance(params["provider_api_key"], str):
            raise SlopChurnerError("provider API key must be a string")
        if params.get("provider_url"):
            if Path(command).name != "pi":
                raise SlopChurnerError("A provider URL is currently supported by the pi agent only")
            params["provider_url"] = agent.normalize_provider_url(params["provider_url"])
            return agent.provider_models(params["provider_url"], params.get("provider_api_key"))
        return agent.list_models(command)

    def _models(self, params: dict[str, Any]) -> None:
        try:
            self._json(200, {"models": self._available_models(params)})
        except (SlopChurnerError, TypeError, ValueError) as exc:
            self._json(400, {"error": str(exc), "models": []})

    def _require_available_model(self, params: dict[str, Any]) -> bool:
        try:
            models = self._available_models(params)
            if not models:
                raise SlopChurnerError("No models are available; connect a provider with an available model")
            if params.get("model") and params["model"] not in models:
                raise SlopChurnerError("The selected model is no longer available from the provider")
            params["model"] = params.get("model") or models[0]
            return True
        except (SlopChurnerError, TypeError, ValueError) as exc:
            self._json(400, {"error": str(exc)})
            return False

    def _isolation(self) -> None:
        """The sandbox modes plus this host's bubblewrap status.

        Same shape as GET /api/forge: the run form can ask whether
        `isolation: "bubblewrap"` is actually usable on this server. Detection
        never fails a request.
        """
        try:
            det = isolation.detect()
        except Exception as exc:  # a broken host probe must not 500 the API
            det = {"available": False, "binary": None, "version": None,
                   "sandbox": None, "net": "shared", "home": "host",
                   "detail": f"bubblewrap detection failed: {exc}"}
        self._json(200, {"modes": list(isolation.MODES), "bubblewrap": det})

    def _create_run(self) -> None:
        b = self._body()
        prompt = (b.get("prompt") or "").strip()
        if not prompt:
            self._json(400, {"error": "prompt is required"})
            return
        repo = (b.get("repo") or ".").strip()
        try:
            # Validated up front (and stored normalized) so approval/retry see
            # the same mode this request asked for.
            b["isolation"] = _isolation_mode(b)
        except SlopChurnerError as exc:
            self._json(400, {"error": str(exc)})
            return
        if not self._require_available_model(b):
            return
        # pr_enabled guard: opening a PR/MR needs a forge CLI on the server.
        # No CLI at all -> refuse; a CLI present but not authenticated is a
        # warning only (the run may still be useful, and auth can happen later).
        warnings: list[str] = []
        if b.get("pr_enabled"):
            infos = forge.check_forge(Path(repo).expanduser().resolve())
            available = [i for i in infos if i.available]
            if not available:
                detail = "no gh/glab/tgl CLI found on the server"
                if len(infos) == 1:
                    info = infos[0]
                    detail = (f"{info.name} required for this repository: {info.detail}"
                              if info.name else info.detail)
                self._json(400, {"error": f"pr_enabled but {detail}"})
                return
            if not any(i.authenticated for i in available):
                warnings.append(_pr_warning(available[0].name))
        try:
            run_id = self.ctx.store.create_run(repo, prompt, {k: b.get(k) for k in (
                "repo", "base", "agent", "model", "provider_url", "provider_api_key", "max_iterations", "max_tasks",
                "budget", "test_cmd", "pr_enabled", "auto_stash",
                "agent_timeout", "test_timeout", "isolation",
            )})
        except SlopChurnerError as exc:
            self._json(400, {"error": str(exc)})
            return
        # Validate config early (repo must be a git repo etc.) without running.
        try:
            _build_cfg({**(b or {}), "repo": repo}, self.ctx.store.get_workflow(run_id))
        except SlopChurnerError as exc:
            self.ctx.store.finish_run(run_id, "error", str(exc))
            self._json(400, {"error": str(exc), "run_id": run_id})
            return
        # One active job per repo: the state file and git repo are shared.
        conflict = self.ctx.claim_repo(repo, run_id)
        if conflict is not None:
            self.ctx.store.finish_run(run_id, "error", f"repo already in use by run {conflict}")
            self._json(409, {"error": f"a run for this repo is already active (#{conflict})",
                             "run_id": run_id})
            return
        # Planning-only stage: the run parks in 'awaiting_approval' until an
        # explicit POST /api/runs/{id}/approve starts execution.
        t = threading.Thread(target=_planning_worker, args=(self.ctx, run_id, b),
                             name=f"slop-churner-plan-{run_id}", daemon=True)
        t.start()
        payload: dict[str, Any] = {"run_id": run_id}
        if warnings:
            payload["warnings"] = warnings
        self._json(201, payload)

    def _update_plan(self, run_id: int) -> None:
        """Replace the run's task list (and its test cmd) while it awaits approval.

        Tasks and the test command are all this writes: `replace_tasks` rewrites
        `tasks` rows and the run's stage-graph rows are left exactly as they are.
        A self-review stage switched off through `PUT /api/runs/{id}/workflow` is
        therefore still off when the edited plan is approved — editing a plan is
        not a reason to hand the run a fresh default pipeline.
        """
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        if row["status"] != "awaiting_approval":
            self._json(409, {"error": "the plan can only be edited while the run is awaiting approval"})
            return
        b = self._body()
        raw = b.get("tasks")
        if not isinstance(raw, list) or not raw:
            self._json(400, {"error": "'tasks' must be a non-empty list"})
            return
        tasks: list[dict[str, Any]] = []
        for i, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                self._json(400, {"error": f"task #{i} is not an object"})
                return
            try:
                task_id = int(item.get("task_id"))
            except (TypeError, ValueError):
                self._json(400, {"error": f"task #{i} needs an integer task_id"})
                return
            title = str(item.get("title") or "").strip()
            description = str(item.get("description") or "").strip()
            if not title or not description:
                self._json(400, {"error": f"task #{i} is missing title or description"})
                return
            tasks.append({"task_id": task_id, "title": title, "description": description})
        test_cmd = b.get("test_cmd")
        if test_cmd is not None and not isinstance(test_cmd, str):
            self._json(400, {"error": "test_cmd must be a string or null"})
            return
        self.ctx.store.replace_tasks(run_id, tasks)
        self.ctx.store.set_plan_test_cmd(run_id, test_cmd or None)
        plan = self.ctx.store.get_plan(run_id)
        # Notify open UIs so the task list refreshes (same shape as the
        # engine's 'planned' event).
        self.ctx.hub.publish(run_id, {"name": "planned", "data": {
            "tasks": [{"id": t["task_id"], "title": t["title"],
                       "description": t["description"], "status": t["status"],
                       "iterations": t["iterations"]}
                      for t in plan["tasks"]],
            "test_cmd": plan["test_cmd"],
        }})
        self._json(200, {"ok": True, "plan": plan})

    def _get_workflow(self, run_id: int) -> None:
        """This run's stage graph, plus the prompt text each stage sends.

        Readable at *any* status: a running, failed or parked run still has the
        pipeline it was approved with, and showing it is the whole point of
        storing one per run. Only an unknown run is a 404.
        """
        if self.ctx.store.get_run(run_id) is None:
            self._json(404, {"error": "no such run"})
            return
        wf = self.ctx.store.get_workflow(run_id)
        if wf is None:  # a run row with no stage rows (never seeded)
            self._json(404, {"error": f"run {run_id} has no workflow"})
            return
        self._json(200, _api_workflow(wf))

    def _workflow_edit_gate(self, run_id: int) -> dict[str, Any] | None:
        """Status gate + the run's stored workflow for an edit; None when refused.

        The same gate `_update_plan` applies: a pipeline is only editable while
        the plan it belongs to is still up for review. Editing the graph of a
        run that is mid-flight would mean the run continuing under one pipeline
        and the record claiming another. Answers the 404/409 itself so the
        callers stay about the body.
        """
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return None
        if row["status"] != "awaiting_approval":
            self._json(409, {"error": "the workflow can only be edited while "
                                     "the run is awaiting approval"})
            return None
        wf = self.ctx.store.get_workflow(run_id)
        if wf is None:
            self._json(404, {"error": f"run {run_id} has no workflow"})
            return None
        return wf

    def _workflow_updated(self, run_id: int) -> None:
        """Answer an applied edit with the run's workflow and tell open UIs."""
        wf = _api_workflow(self.ctx.store.get_workflow(run_id))
        self.ctx.hub.publish(run_id, {"name": "workflow_updated", "data": wf})
        self._json(200, {"ok": True, "workflow": wf})

    def _refuse_graph_edit(self, body: dict[str, Any]) -> bool:
        """Refuse a *reset* that asks to reshape the graph; True if refused.

        `POST /api/runs/{id}/workflow/reset` puts one stage's prompt back; the graph
        keys belong to `PUT /api/runs/{id}/workflow`, where they are applied (see
        `_graph_edit`). Answering 200 while silently ignoring them would tell the
        caller their pipeline changed when it did not.
        """
        reshaping = [key for key in _GRAPH_EDIT_KEYS + _REFUSED_BODY_KEYS
                     + _FIXED_POINT_KEYS if key in body]
        if not reshaping:
            return False
        self._json(400, {"error": f"{', '.join(reshaping)} not supported here: a reset "
                                 "puts one stage's prompt back; a workflow request "
                                 "(PUT /api/runs/{id}/workflow) is what adds, removes "
                                 "or re-aims a stage"})
        return True

    def _graph_edit(self, run_id: int, wf: dict[str, Any], body: dict[str, Any]) -> bool:
        """Apply one graph edit to this run; True if the body asked for one.

        The store does the reshaping (`Store.edit_workflow` and the calls built on
        it): it validates the graph the operation produced — including its own rule
        that a stage this run did not add is the only kind it will delete — and
        writes the result as one transaction, so a refused edit leaves the run's
        pipeline exactly as it was. This layer only translates: the request's shape
        into the store's arguments, a `SlopChurnerError` into a 400 whose text says
        which rule the graph broke, and an applied edit into the `workflow_updated`
        answer every open UI redraws from.
        """
        ops = [key for key in _GRAPH_EDIT_KEYS if key in body]
        if not ops:
            return False
        if len(ops) > 1 or "stages" in body:
            self._json(400, {"error": f"a workflow request carries one edit: "
                                      f"{', '.join(ops)} cannot be combined with each "
                                      "other or with a 'stages' field edit (a graph "
                                      "edit is applied all-or-nothing)"})
            return True
        op = ops[0]
        value = body[op]
        stages = ", ".join(s["stage_key"] for s in wf["stages"])
        try:
            if op == "add_stage":
                if not isinstance(value, dict):
                    raise SlopChurnerError(
                        "'add_stage' must name the stage to add and where it goes: "
                        "'source' (the stage whose transition to split, with "
                        "'outcome') or 'before' (the stage to land in front of) "
                        f"(this run's stages: {stages})")
                extra = sorted(set(value) - {
                    "stage_key", "source", "outcome", "before", "label", "handler",
                    "template_key", "gate", "command", "prompt"})
                if extra:
                    raise SlopChurnerError(
                        f"'add_stage' carries unsupported field(s): {', '.join(extra)} "
                        "(a stage to add names stage_key, source or before, outcome, "
                        "label, handler, template_key, gate, command, prompt)")
                if bool(value.get("source")) == bool(value.get("before")):
                    raise SlopChurnerError(
                        "'add_stage' needs exactly one of 'source' (the stage whose "
                        f"transition to split — this run's stages: {stages}) or 'before' "
                        "(the stage to land in front of, which is how a stage goes at "
                        "the front of the pipeline)")
                self.ctx.store.add_stage(
                    run_id,
                    stage_key=value.get("stage_key") or "",
                    source=value.get("source"),
                    outcome=value.get("outcome") or workflow.PASS,
                    before=value.get("before"),
                    label=value.get("label") or "",
                    handler=value.get("handler"),
                    template_key=value.get("template_key"),
                    gate=value.get("gate"),
                    command=value.get("command"),
                    prompt=value.get("prompt"),
                )
            elif op == "remove_stage":
                if not isinstance(value, str) or not value.strip():
                    raise SlopChurnerError(
                        f"'remove_stage' must name a stage of this run to take out "
                        f"(its stages: {stages})")
                self.ctx.store.remove_stage(run_id, value.strip())
            elif op == "set_edge":
                if not isinstance(value, dict) or not value.get("source") \
                        or not value.get("target"):
                    raise SlopChurnerError(
                        "'set_edge' needs 'source', the 'outcome' it is the way out "
                        f"of, and the 'target' to point it at (stages: {stages})")
                self.ctx.store.set_stage_edge(
                    run_id, str(value["source"]), str(value.get("outcome") or workflow.PASS),
                    str(value["target"]))
            elif op == "remove_edge":
                if not isinstance(value, dict) or not value.get("source"):
                    raise SlopChurnerError(
                        f"'remove_edge' needs the 'source' stage and the 'outcome' "
                        f"to unlink (stages: {stages})")
                self.ctx.store.remove_stage_edge(
                    run_id, str(value["source"]), str(value.get("outcome") or workflow.PASS))
        except SlopChurnerError as exc:
            # The store's own words: which stage, which edge, which rule. The graph
            # the run had is still what `GET /api/runs/{id}/workflow` reports.
            self._json(400, {"error": str(exc)})
            return True
        self._workflow_updated(run_id)
        return True

    def _update_workflow(self, run_id: int) -> None:
        """Edit one run's pipeline: its stages' prompts and switches, or its graph.

        Body: ``{'stages': [{'stage_key': 'review', 'prompt': '…', 'enabled':
        true, 'label': '…'}, …]}`` — one entry per stage to change, in any order —
        or one graph operation (`add_stage`, `remove_stage`, `set_edge`,
        `remove_edge`; see `_graph_edit`). Two things are checked before anything is
        stored, so a request whose third stage is malformed cannot leave the first
        two edited:

        * the body carries either field edits or one graph edit, never both (a
          graph edit is stored all-or-nothing, field edits are stored stage by
          stage); nor does it carry `edges`, `entry` or `terminal`, which this API
          refuses outright (see `_REFUSED_BODY_KEYS`, `_FIXED_POINT_KEYS`);
        * each `prompt` must be text carrying that stage's
          `prompts.REQUIRED_PLACEHOLDERS` (the contract `prompts.render_template`
          enforces when the prompt is built — checked here so a run is never
          approved with a prompt that would blow up mid-flight), each `enabled`
          change must name a stage the graph marks `optional`, and each `label`
          must be a name rather than blanks — of a stage's two names, the key is
          the one history is already filed under and does not change.
        """
        wf = self._workflow_edit_gate(run_id)
        if wf is None:
            return
        b = self._body()
        bulk = [key for key in _REFUSED_BODY_KEYS if key in b]
        if bulk:
            self._json(400, {"error": f"{', '.join(bulk)} is not how this API changes a "
                                      "graph: use 'set_edge' to re-aim one transition, "
                                      "'remove_edge' to unlink one, and 'add_stage' / "
                                      "'remove_stage' to splice a stage in or out"})
            return
        fixed = [key for key in _FIXED_POINT_KEYS if key in b]
        if fixed:
            self._json(400, {"error": f"{', '.join(fixed)} are not per-run settings: the "
                                      "stage an iteration starts at has no stage leading "
                                      "into it, and the stage a task is finished at ends "
                                      "the walk, so re-declaring either strands stages "
                                      "this run may not delete. Add a stage in front of "
                                      "the first one with 'add_stage' and its 'before' "
                                      "field (that stage becomes the start), take it away "
                                      "again with 'remove_stage', or re-aim the "
                                      "transition that reaches the terminal with "
                                      "'set_edge'"})
            return
        if self._graph_edit(run_id, wf, b):
            return
        raw = b.get("stages")
        if not isinstance(raw, list) or not raw:
            self._json(400, {"error": "'stages' must be a non-empty list"})
            return

        known = {s["stage_key"]: s for s in wf["stages"]}
        prompted = ", ".join(sorted(key for key, body in prompts.DEFAULT_TEMPLATES.items()
                                    if body))
        optional = (", ".join(sorted(key for key, s in known.items() if s["optional"]))
                    or "no stages")
        edits: list[dict[str, Any]] = []
        seen: set[str] = set()
        for i, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                self._json(400, {"error": f"stage #{i} is not an object"})
                return
            stage_key = item.get("stage_key")
            if not isinstance(stage_key, str) or not stage_key.strip():
                self._json(400, {"error": f"stage #{i} needs a 'stage_key'"})
                return
            stage_key = stage_key.strip()
            stage = known.get(stage_key)
            if stage is None:
                self._json(404, {"error": f"run {run_id} has no stage '{stage_key}' "
                                         f"(stages: {', '.join(known)})"})
                return
            if stage_key in seen:
                self._json(400, {"error": f"stage '{stage_key}' is edited twice"})
                return
            seen.add(stage_key)
            extra = sorted(set(item) - {"stage_key", "prompt", "enabled", "label"})
            if extra:
                self._json(400, {"error": f"stage '{stage_key}' carries unsupported "
                                         f"field(s): {', '.join(extra)}"})
                return
            edit: dict[str, Any] = {"stage_key": stage_key}

            if "label" in item:
                # The name on the node, not the key it is filed under: `stage_key` is the
                # `stage` column of every `steps` row, the `stage` field of every `step`
                # event, and the name in each stage's log file, so renaming it would
                # silently re-point history that is already written.
                if not isinstance(item["label"], str):
                    self._json(400, {"error": f"stage '{stage_key}' 'label' must "
                                             "be a string"})
                    return
                if not item["label"].strip():
                    self._json(400, {"error": f"stage '{stage_key}' cannot be renamed to "
                                             "nothing: the label is the name the pipeline "
                                             "canvas shows (its key is what history is "
                                             "filed under, and that does not change)"})
                    return
                edit["label"] = item["label"]

            if "prompt" in item:
                text = item["prompt"]
                if not isinstance(text, str):
                    self._json(400, {"error": f"stage '{stage_key}' 'prompt' must "
                                             "be a string"})
                    return
                # A stage that sends no prompt has no text to edit: `run_tests`
                # runs a shell command and `open_pr` runs git, so their template
                # is empty (prompts.DEFAULT_TEMPLATES maps them to '') and storing
                # instructions for them would only look like it changed something.
                template_key = stage["template_key"] or stage_key
                if not (wf["prompts"].get(stage_key)
                        or prompts.DEFAULT_TEMPLATES.get(template_key)):
                    self._json(400, {"error": f"stage '{stage_key}' sends no prompt, "
                                             f"so it has no text to edit "
                                             f"(stages with a prompt: {prompted})"})
                    return
                required = (prompts.REQUIRED_PLACEHOLDERS.get(stage_key)
                            or prompts.REQUIRED_PLACEHOLDERS.get(template_key, ()))
                missing = [ph for ph in required if ph not in text]
                if missing:
                    self._json(400, {"error": f"prompt for stage '{stage_key}' is "
                                             f"missing required placeholder(s): "
                                             f"{', '.join(missing)}"})
                    return
                edit["prompt"] = text

            if "enabled" in item:
                enabled = item["enabled"]
                if not isinstance(enabled, bool):
                    self._json(400, {"error": f"stage '{stage_key}' 'enabled' must "
                                             "be a boolean"})
                    return
                if not stage["optional"]:
                    self._json(400, {"error": f"stage '{stage_key}' is not optional "
                                             "and cannot be turned on or off "
                                             f"(optional stages: {optional})"})
                    return
                edit["enabled"] = enabled

            if not any(key in edit for key in ("prompt", "enabled", "label")):
                self._json(400, {"error": f"stage '{stage_key}' must carry a 'prompt', "
                                         "an 'enabled' or a 'label' change"})
                return
            edits.append(edit)

        for e in edits:
            # Everything these calls can refuse was checked above, so a store refusal
            # here means the two layers disagree about the same request: answering 400
            # with the store's own words beats a connection error, and the calls run in
            # one loop after validation rather than saving as they are validated so a
            # request cannot half-apply.
            try:
                if "label" in e:
                    self.ctx.store.set_stage_label(run_id, e["stage_key"], e["label"])
                if "prompt" in e:
                    self.ctx.store.set_stage_prompt(run_id, e["stage_key"], e["prompt"])
                if "enabled" in e:
                    self.ctx.store.set_stage_enabled(run_id, e["stage_key"], e["enabled"])
            except SlopChurnerError as exc:
                self._json(400, {"error": str(exc)})
                return
        self._workflow_updated(run_id)

    def _reset_workflow(self, run_id: int) -> None:
        """Put one stage's prompt back to its shipped `prompts.DEFAULT_TEMPLATES` body.

        Body: ``{'stage_key': 'review'}``. Same status gate as the edit, and the
        same refusals: a request that asks to reshape the graph is refused before
        anything is reset (see `_GRAPH_EDIT_KEYS`), a stage the run does not have is
        a 404, and a stage that sends no prompt (400 — `run_tests` and `open_pr`
        ship an empty body) has no built-in text to go back to. A reset is an edit,
        just to the shipped text instead of the caller's own, so it is refused on
        the same grounds as one.
        """
        wf = self._workflow_edit_gate(run_id)
        if wf is None:
            return
        b = self._body()
        if self._refuse_graph_edit(b):
            return
        stage_key = b.get("stage_key")
        if not isinstance(stage_key, str) or not stage_key.strip():
            self._json(400, {"error": "'stage_key' must name a stage of this run"})
            return
        stage_key = stage_key.strip()
        stage = next((s for s in wf["stages"] if s["stage_key"] == stage_key), None)
        if stage is None:
            known = ", ".join(s["stage_key"] for s in wf["stages"])
            self._json(404, {"error": f"run {run_id} has no stage '{stage_key}' "
                                     f"(stages: {known})"})
            return
        template_key = stage["template_key"] or stage_key
        builtins = sorted(key for key, body in prompts.DEFAULT_TEMPLATES.items() if body)
        if not prompts.DEFAULT_TEMPLATES.get(template_key):
            self._json(400, {"error": f"stage '{stage_key}' has no built-in prompt to "
                                     f"restore (built-in prompts: {', '.join(builtins)})"})
            return
        self.ctx.store.reset_stage_prompt(run_id, stage_key)
        self._workflow_updated(run_id)

    def _approve(self, run_id: int) -> None:
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        if row["status"] != "awaiting_approval":
            self._json(409, {"error": "run is not awaiting approval"})
            return
        params = {**row["params"], "prompt": row["prompt"]}
        if not self._require_available_model(params):
            return
        # What gets approved is what the store holds: the edited plan *and* the
        # edited workflow. `_approve` re-reads the run row (not the params a
        # browser posted) and `_worker` re-reads the run's stage graph, so a
        # stage the user switched off here is still off in the run that starts.
        # Re-claim the repo for execution (the planning worker released it).
        conflict = self.ctx.claim_repo(params.get("repo") or ".", run_id)
        if conflict is not None and conflict != run_id:
            self._json(409, {"error": f"repo already in use by run {conflict}"})
            return
        self.ctx.store.set_run_status(run_id, "running")
        t = threading.Thread(target=_worker, args=(self.ctx, run_id, params),
                             name=f"slop-churner-run-{run_id}", daemon=True)
        t.start()
        self._json(200, {"ok": True})

    def _reject(self, run_id: int) -> None:
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        if row["status"] != "awaiting_approval":
            self._json(409, {"error": "run is not awaiting approval"})
            return
        # Close without executing anything; the repo claim was already
        # released when the planning worker finished.
        self.ctx.store.finish_run(run_id, "cancelled", None)
        self.ctx.hub.publish(run_id, {"name": "closed", "data": {"status": "cancelled", "error": None}})
        self._json(200, {"ok": True})

    def _get_run(self, run_id: int) -> None:
        d = self.ctx.store.get_run(run_id)
        if d is None:
            self._json(404, {"error": "no such run"})
            return
        d["running"] = run_id in self.ctx.workers
        d["params"].pop("provider_api_key", None)
        d["tasks"] = self.ctx.store.get_tasks(run_id)
        self._json(200, d)

    def _get_task(self, run_id: int, task_id: int) -> None:
        if self.ctx.store.get_run(run_id) is None:
            self._json(404, {"error": "no such run"})
            return
        tasks = self.ctx.store.get_tasks(run_id)
        task = next((t for t in tasks if t["task_id"] == task_id), None)
        if task is None:
            self._json(404, {"error": "no such task"})
            return
        # Steps rows go out as stored, including the review `verdict` column
        # ('approve' / 'reject' / 'skipped'; NULL for every other stage) so a
        # rejected review is tellable from an approved one in the UI.
        steps = self.ctx.store.get_steps(run_id, task_id)
        self._json(200, {"task": task, "steps": steps, "running": run_id in self.ctx.workers})

    def _diff(self, run_id: int) -> None:
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        params = {**row["params"], "prompt": row["prompt"]}
        try:
            cfg = _build_cfg(params, self.ctx.store.get_workflow(run_id))
        except SlopChurnerError as exc:
            self._json(400, {"error": str(exc)})
            return
        branch = gitutil.run_branch_name(run_id)
        if not gitutil.branch_exists(cfg.repo, branch):
            self._json(404, {"error": f"staging branch {branch} not found "
                                     "(run may not have staged any work)"})
            return
        # Reviewing from the staging checkout must still compare with the
        # original base, including older runs whose params omit --base.
        state = State.load(cfg.state_path)
        base = (state.base_branch if state and branch in (state.run_branch, state.accepted_branch)
                else cfg.base_branch)
        d = gitutil.diff_overview(cfg.repo, base, branch)
        d["run_branch"] = branch
        d["base_branch"] = base
        d["tasks"] = self.ctx.store.get_tasks(run_id)
        self._json(200, d)

    def _accept_run(self, run_id: int) -> None:
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        if row["status"] != "awaiting_acceptance":
            self._json(409, {"error": "run is not awaiting acceptance "
                                     f"(status: {row['status']})"})
            return
        body = self._body()
        if "pr_enabled" in body and not isinstance(body["pr_enabled"], bool):
            self._json(400, {"error": "pr_enabled must be a boolean"})
            return
        repo = row["repo"]
        # Another active run may have taken the repo in the meantime.
        conflict = self.ctx.claim_repo(repo, run_id)
        if conflict is not None and conflict != run_id:
            self._json(409, {"error": f"repo already in use by run {conflict}"})
            return
        params = {**row["params"], "prompt": row["prompt"]}
        try:
            cfg = _build_cfg(params, self.ctx.store.get_workflow(run_id))
            cfg.run_branch = gitutil.run_branch_name(run_id)
            state = State.load(cfg.state_path)
            if state is None or not state.run_branch:
                state = State(prompt=row["prompt"], base_branch=cfg.base_branch,
                              test_cmd=None, run_branch=cfg.run_branch,
                              pr_enabled=cfg.pr_enabled)
            else:
                state.run_branch = cfg.run_branch
            if "pr_enabled" in body:
                state.pr_enabled = body["pr_enabled"]
            pr_url = engine.accept_run(cfg, state,
                                       sink=WebSink(self.ctx.store, self.ctx.hub, run_id))
        except (SlopChurnerError, gitutil.GitError, OSError) as exc:
            self.ctx.release_repo(repo, run_id)
            self._json(409, {"error": f"accept failed: {exc}"})
            return
        self.ctx.store.finish_run(run_id, "accepted", None)
        self.ctx.release_repo(repo, run_id)
        self.ctx.hub.publish(run_id, {"name": "closed", "data": {"status": "accepted", "error": None}})
        self._json(200, {"ok": True, "status": "accepted", "pr_url": pr_url})

    def _discard_run(self, run_id: int) -> None:
        """Reject the finished run: discard its staging branch + worktrees."""
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        if row["status"] != "awaiting_acceptance":
            self._json(409, {"error": "run is not awaiting acceptance "
                                     f"(status: {row['status']})"})
            return
        repo = row["repo"]
        conflict = self.ctx.claim_repo(repo, run_id)
        if conflict is not None and conflict != run_id:
            self._json(409, {"error": f"repo already in use by run {conflict}"})
            return
        params = {**row["params"], "prompt": row["prompt"]}
        try:
            cfg = _build_cfg(params, self.ctx.store.get_workflow(run_id))
            cfg.run_branch = gitutil.run_branch_name(run_id)
            state = State.load(cfg.state_path)
            if state is None or not state.run_branch:
                state = State(prompt=row["prompt"], base_branch=cfg.base_branch,
                              test_cmd=None, run_branch=cfg.run_branch)
            else:
                state.run_branch = cfg.run_branch
            engine.reject_run(cfg, state)
        except (SlopChurnerError, gitutil.GitError, OSError) as exc:
            self.ctx.release_repo(repo, run_id)
            self._json(409, {"error": f"discard failed: {exc}"})
            return
        self.ctx.store.finish_run(run_id, "rejected", None)
        self.ctx.release_repo(repo, run_id)
        self.ctx.hub.publish(run_id, {"name": "closed", "data": {"status": "rejected", "error": None}})
        self._json(200, {"ok": True, "status": "rejected"})

    def _archive_run(self, run_id: int, archived: bool) -> None:
        if self.ctx.store.get_run(run_id) is None:
            self._json(404, {"error": "no such run"})
            return
        self.ctx.store.set_run_archived(run_id, archived)
        self._json(200, {"ok": True, "archived": archived})

    def _cancel(self, run_id: int) -> None:
        cancel = self.ctx.workers.get(run_id)
        if cancel is None:
            self._json(409, {"error": "run is not active"})
            return
        cancel.set()
        self._json(200, {"ok": True})

    def _discuss_task(self, run_id: int, task_id: int) -> None:
        """Discuss one planned task with the agent while awaiting approval."""
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        if row["status"] != "awaiting_approval":
            self._json(409, {"error": "tasks can only be discussed while the run is awaiting approval"})
            return
        b = self._body()
        message = b.get("message")
        if not isinstance(message, str) or not message.strip():
            self._json(400, {"error": "'message' must be a non-empty string"})
            return
        stored = self.ctx.store.get_plan(run_id)
        if stored is None or not stored["tasks"]:
            self._json(404, {"error": "no such task"})
            return
        # Rebuild the plan objects from the stored dicts (same pattern as _worker).
        tasks = [planner.Task(id=int(t["task_id"]), title=t["title"],
                              description=t["description"])
                 for t in stored["tasks"]]
        task = next((t for t in tasks if t.id == task_id), None)
        if task is None:
            self._json(404, {"error": "no such task"})
            return
        plan = planner.Plan(test_cmd=stored["test_cmd"], tasks=tasks)
        params = {**row["params"], "prompt": row["prompt"]}
        if not self._require_available_model(params):
            return
        try:
            cfg = _build_cfg(params, self.ctx.store.get_workflow(run_id))
        except SlopChurnerError as exc:
            self._json(400, {"error": str(exc)})
            return
        # Stream the discuss agent's live output to the UI over SSE (same
        # agent_output shape the engine uses; not persisted).
        def sink(name: str, data: dict[str, Any]) -> None:
            self.ctx.hub.publish(run_id, {"name": name, "data": {
                "stage": "discuss", "task_id": task_id,
                "line": data.get("line", ""),
            }})
        try:
            result = planner.discuss(
                cfg, row["prompt"], plan, tasks.index(task) + 1, task, message,
                sink=sink)
        except SlopChurnerError as exc:
            self._json(500, {"error": str(exc)})
            return
        if not result.ok:
            detail = (result.error or result.output or "agent failed").strip()
            self._json(500, {"error": detail})
            return
        # Render the reply as markdown server-side (safe-by-construction;
        # see the md module) so the UI can drop it in as HTML. The raw
        # text stays available for backwards compatibility.
        reply_html = md.render(result.output)
        # Tell open UIs the discussion is done (and carry the reply).
        self.ctx.hub.publish(run_id, {"name": "discuss", "data": {
            "task_id": task_id, "message": message, "reply": result.output,
            "reply_html": reply_html,
        }})
        self._json(200, {"ok": True, "reply": result.output,
                         "reply_html": reply_html})

    def _retry(self, run_id: int, task_id: int) -> None:
        row = self.ctx.store.get_run(run_id)
        if row is None:
            self._json(404, {"error": "no such run"})
            return
        if run_id in self.ctx.workers:
            self._json(409, {"error": "run is still active; cancel it first"})
            return
        if row["status"] == "awaiting_approval":
            self._json(409, {"error": "approve or reject the plan before retrying"})
            return
        if row["status"] == "awaiting_acceptance":
            self._json(409, {"error": "accept or reject the staged run before retrying"})
            return
        task = next((t for t in self.ctx.store.get_tasks(run_id) if t["task_id"] == task_id), None)
        if task is None:
            self._json(404, {"error": "no such task"})
            return
        if task["status"] == "done":
            self._json(409, {"error": "task is already done"})
            return
        # Reuse the original parameters as the prompt/config source.
        params = {**row["params"], "prompt": row["prompt"]}
        if not self._require_available_model(params):
            return
        conflict = self.ctx.claim_repo(params.get("repo") or ".", run_id)
        if conflict is not None and conflict != run_id:
            self._json(409, {"error": f"repo already in use by run {conflict}"})
            return
        self.ctx.store.set_run_status(run_id, "running")
        # Reset the task row so progress shows fresh — which includes the stage it is standing
        # on: a task put back in the queue is standing on none, and the row the retry starts from
        # is the failed run's last one, stage key and all.
        self.ctx.store.upsert_task(run_id, {**task, "status": "pending", "iterations": 0,
                                            "current_stage": None})
        t = threading.Thread(target=_worker, args=(self.ctx, run_id, params, task_id),
                             name=f"slop-churner-retry-{run_id}-{task_id}", daemon=True)
        t.start()
        self._json(200, {"ok": True})

    def _sse(self, run_id: int) -> None:
        if self.ctx.store.get_run(run_id) is None:
            self._json(404, {"error": "no such run"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = self.ctx.hub.subscribe(run_id)
        try:
            while True:
                try:
                    ev = q.get(timeout=15)
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.ctx.hub.unsubscribe(run_id, q)


def _load_index_html() -> str:
    p = Path(__file__).resolve().parent / "ui.html"
    if p.exists():
        return p.read_text()
    return "<h1>slop-churner</h1><p>UI asset 'ui.html' not found next to slop-churner/web.py</p>"


_INDEX_HTML = _load_index_html()


# ---------------------------------------------------------------------------
# Cleartext HTTP/2 (h2c) on the same port
#
# Every connection is sniffed on its first bytes: the h2 client connection
# preface (RFC 7540 "prior knowledge") drives an h2.connection.H2Connection,
# anything else falls back to the stdlib HTTP/1.1 Handler unchanged.
# Handler's routing (do_GET/do_POST/do_PUT) is reused as-is; only the I/O
# primitives differ.
# ---------------------------------------------------------------------------

if _H2:

    class _HeadReader:
        """rfile for the HTTP/1.1 fallback path: replays the leading bytes
        we already inspected for the h2 preface, then proxies to the socket.
        """

        def __init__(self, head: bytes, underlying: Any) -> None:
            self._head = head
            self._u = underlying

        def readline(self, n: int = -1) -> bytes:
            buf = self._head
            self._head = b""
            if b"\n" not in buf:
                buf += self._u.readline()
                if b"\n" not in buf:  # incomplete request line / EOF
                    self._head = buf
                    return b""
            line, rest = buf.split(b"\n", 1)
            if rest:
                self._head = rest + b"\n"
            return line + b"\n"

        def read(self, n: int = -1) -> bytes:
            if self._head:
                data, self._head = self._head, b""
                if n == -1:
                    return data + self._u.read()
                if len(data) >= n:
                    self._head = data[n:]
                    return data[:n]
                return data + self._u.read(n - len(data))
            return self._u.read(n)

    class _H2Handler(Handler):
        """One h2 request/stream, reusing Handler's endpoint methods.

        Same routing as the HTTP/1.1 Handler; only the request source and
        the response sink differ (response frames are written by the
        _H2Session after the endpoint method returns).
        """

        def __init__(self, session: "_H2Session", stream_id: int) -> None:
            self.session = session
            self.stream_id = stream_id
            self.path = "/"
            self.headers: dict[str, str] = {}
            self._request_body = b""
            # Defaults: an endpoint that blew up still gets a JSON 500.
            self._status = 500
            self._resp_headers: list[tuple[str, str]] = [
                ("content-type", "application/json")]
            self._chunks: list[bytes] = []
            self._streaming = False  # set by _sse(): stream handled out-of-band

        # -- response primitives (h2 replacements of send_response & co) ----

        def _emit(self, code: int, content_type: str, body: bytes) -> None:
            self._status = code
            self._resp_headers = [("content-type", content_type)]
            self._chunks = [body] if body else []

        def _json(self, code: int, payload: Any) -> None:
            self._emit(code, "application/json",
                       json.dumps(payload, default=str).encode())

        def _html(self, code: int, text: str) -> None:
            self._emit(code, "text/html; charset=utf-8", text.encode())

        def _body(self) -> dict[str, Any]:
            if not self._request_body:
                return {}
            try:
                data = json.loads(self._request_body.decode())
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        def _sse(self, run_id: int) -> None:
            if self.session.ctx.store.get_run(run_id) is None:
                self._json(404, {"error": "no such run"})
                return
            self._streaming = True
            q = self.session.ctx.hub.subscribe(run_id)
            try:
                self.session.send_head(self.stream_id, 200, {
                    "content-type": "text/event-stream",
                    "cache-control": "no-cache",
                })
                while self.stream_id not in self.session._dead:
                    try:
                        ev = q.get(timeout=15)
                        chunk = f"data: {json.dumps(ev)}\n\n".encode()
                    except queue.Empty:
                        chunk = b": ping\n\n"
                    self.session.send_data(self.stream_id, chunk)
            except (ConnectionError, OSError):
                pass  # normal EventSource close/reconnect
            except Exception as exc:  # unexpected streaming failure
                print(f"slop-churner web: h2 SSE stream {self.stream_id} "
                      f"ended: {exc}", file=sys.stderr)
            finally:
                self.session.ctx.hub.unsubscribe(run_id, q)

    class _H2Session:
        """One h2c connection: h2.connection.H2Connection on a raw socket.

        Handles SETTINGS, HEADERS, DATA, RST_STREAM and WINDOW_UPDATE;
        requests are mapped onto Handler's routing and responses are sent
        as HEADERS + DATA frames.

        h2.connection.H2Connection is not thread-safe, and every stream is
        served from its own worker thread (a long-lived stream such as SSE
        must not block the connection's read loop or the other multiplexed
        streams), so all ``self.conn`` access is serialized on
        ``self._lock``. Outbound DATA waits on the peer's flow-control
        window (``self._fc``), which the read loop refills as
        WINDOW_UPDATE frames arrive. Only run() touches the socket: concurrent
        SSLSocket reads/writes are unsafe even with the GIL. Workers queue h2
        frames under the lock and wake the connection's nonblocking I/O loop.
        """

        def __init__(self, sock: socket.socket, head: bytes,
                     ctx: ServerContext) -> None:
            self.sock = sock
            self.ctx = ctx
            self.conn = h2.connection.H2Connection(
                h2.config.H2Configuration(client_side=False,
                                          header_encoding="utf-8"))
            self.conn.initiate_connection()
            self._recv_buf = head
            self._heads: dict[int, list[tuple[str, str]]] = {}
            self._bodies: dict[int, list[bytes]] = {}
            self._lock = threading.Lock()          # guards self.conn (not thread-safe)
            self._fc = threading.Condition(self._lock)  # flow-control waiters
            self._dead: set[int] = set()           # streams reset/closed by peer
            self._streams: set[int] = set()        # every stream dispatched
            self._closed = False
            self._wake_r, self._wake_w = socket.socketpair()
            self._wake_r.setblocking(False)
            self._wake_w.setblocking(False)

        # -- low-level io ----------------------------------------------------

        def _drain(self) -> None:
            """Wake the socket owner to flush queued frames in wire order."""
            with self._lock:
                if self._closed:
                    return
                try:
                    self._wake_w.send(b"\0")
                except BlockingIOError:
                    pass  # already readable, so the owner will wake

        # -- stream writers ----------------------------------------------------

        def send_head(self, stream_id: int, status: int,
                      headers: dict[str, str]) -> None:
            with self._fc:
                if self._closed or stream_id in self._dead:
                    raise ConnectionError("stream closed")
                self.conn.send_headers(
                    stream_id,
                    [(":status", str(status))] + list(headers.items()),
                    end_stream=False)
            self._drain()

        def _send_payload(self, stream_id: int, payload: bytes,
                          end_stream: bool) -> None:
            """Send ``payload`` as DATA frames within the peer's window.

            Waits on ``self._fc`` (woken by WINDOW_UPDATE frames in
            run()) until flow-control space is available, instead of
            raising FlowControlError. Raises ConnectionError if the
            stream was reset in the meantime. The final frame carries
            END_STREAM when ``end_stream`` is set.
            """
            sent = 0
            total = len(payload)
            while sent < total:
                with self._fc:
                    if self._closed or stream_id in self._dead:
                        raise ConnectionError("stream reset by peer")
                    try:
                        window = self.conn.local_flow_control_window(stream_id)
                    except H2Error as exc:  # closed/reset stream
                        raise ConnectionError("stream closed") from exc
                    n = min(self.conn.max_outbound_frame_size, window,
                            total - sent)
                    if n <= 0:
                        self._fc.wait(timeout=1.0)  # WINDOW_UPDATE / reset
                        continue
                    self.conn.send_data(stream_id, payload[sent:sent + n],
                                        end_stream=(end_stream
                                                     and sent + n == total))
                self._drain()
                sent += n

        def send_data(self, stream_id: int, data: bytes) -> None:
            # Streaming (SSE): never END_STREAM. h2 does not fragment for
            # us: split to the peer's MAX_FRAME_SIZE (default 16384) and
            # honor its flow-control window.
            self._send_payload(stream_id, data, end_stream=False)

        def flush(self) -> None:
            self._drain()

        def _send_response(self, stream_id: int, h: _H2Handler) -> None:
            body = b"".join(h._chunks)
            with self._fc:
                if self._closed or stream_id in self._dead:
                    raise ConnectionError("stream closed")
                self.conn.send_headers(
                    stream_id,
                    [(":status", str(h._status))] + h._resp_headers,
                    end_stream=not body)
            self._drain()
            if body:  # the final DATA frame carries END_STREAM
                self._send_payload(stream_id, body, end_stream=True)

        # -- event handling ----------------------------------------------------

        def _dispatch(self, stream_id: int) -> None:
            headers = self._heads.pop(stream_id, [])
            body = b"".join(self._bodies.pop(stream_id, ()))
            pseudo = {k: v for k, v in headers if k.startswith(":")}
            fields = {k: v for k, v in headers if not k.startswith(":")}
            h = _H2Handler(self, stream_id)
            h.path = pseudo.get(":path", "/")
            h.headers = fields
            h._request_body = body
            method = pseudo.get(":method", "GET").upper()
            try:
                if method in ("GET", "HEAD"):
                    h.do_GET()
                elif method == "POST":
                    h.do_POST()
                elif method == "PUT":
                    h.do_PUT()
                else:
                    h._json(405, {"error": "method not allowed"})
            except Exception as exc:  # endpoint blew up: still answer
                print(f"slop-churner web: h2 stream {stream_id} error: {exc}",
                      file=sys.stderr)
            if h._streaming:
                return  # SSE already handled the stream out-of-band
            try:
                self._send_response(stream_id, h)
            except (H2Error, ConnectionError, OSError) as exc:
                # peer reset the stream / connection dropped: drop it
                print(f"slop-churner web: h2 stream {stream_id} dropped: {exc}",
                      file=sys.stderr)

        def _receive(self, data: bytes) -> bool:
            dispatch: list[int] = []
            with self._fc:
                events = self.conn.receive_data(data)
                for ev in events:
                    if isinstance(ev, h2.events.ConnectionTerminated):
                        return False
                    if isinstance(ev, h2.events.StreamReset):
                        self._dead.add(ev.stream_id)
                        self._heads.pop(ev.stream_id, None)
                        self._bodies.pop(ev.stream_id, None)
                    elif isinstance(ev, h2.events.DataReceived):
                        self.conn.acknowledge_received_data(
                            ev.flow_controlled_length, ev.stream_id)
                        self._bodies.setdefault(ev.stream_id, []).append(ev.data)
                        if ev.stream_ended:
                            dispatch.append(ev.stream_id)
                    elif isinstance(ev, _H2_REQ_EVENT):
                        self._heads[ev.stream_id] = list(ev.headers)
                        if ev.stream_ended:
                            dispatch.append(ev.stream_id)
                self._fc.notify_all()  # WINDOW_UPDATE / resets: wake senders
            for sid in dispatch:
                # SSE must not block receiving frames or other requests.
                with self._fc:
                    if sid in self._dead:
                        continue
                    self._streams.add(sid)
                threading.Thread(target=self._dispatch, args=(sid,),
                                 name="slop-churner-h2-stream",
                                 daemon=True).start()
            return True

        def run(self) -> None:
            try:
                self.sock.setblocking(False)
                if self._recv_buf and not self._receive(self._recv_buf):
                    return
                self._recv_buf = b""
                out = b""
                write_needs_read = write_needs_write = read_needs_write = False
                while True:
                    if not out:
                        with self._lock:
                            out = self.conn.data_to_send()
                    # TLS may have decrypted bytes buffered even when the fd
                    # is not readable. Reads can need writes and vice versa.
                    pending = (self.sock.pending()
                               if isinstance(self.sock, ssl.SSLSocket)
                               and not (write_needs_write or read_needs_write)
                               else 0)
                    readers, writers, _ = select.select(
                        [self._wake_r] + ([self.sock] if not (
                            write_needs_write or read_needs_write) else []),
                        [self.sock] if (out and not write_needs_read
                                        or read_needs_write) else [], [],
                        0 if pending else None)
                    if self._wake_r in readers:
                        while True:
                            try:
                                self._wake_r.recv(4096)
                            except BlockingIOError:
                                break
                    if out and not read_needs_write and (
                            self.sock in writers
                            or write_needs_read and self.sock in readers):
                        try:
                            n = self.sock.send(out)
                        except ssl.SSLWantReadError:
                            write_needs_read = True
                            write_needs_write = False
                        except ssl.SSLWantWriteError:
                            # OpenSSL requires retrying this exact write
                            # before any other operation that performs I/O.
                            write_needs_write = True
                            write_needs_read = False
                        except BlockingIOError:
                            write_needs_read = False
                        else:
                            if not n:
                                return
                            out = out[n:]
                            write_needs_read = write_needs_write = False
                    if not write_needs_write and (
                            pending or self.sock in readers
                            or read_needs_write and self.sock in writers):
                        try:
                            data = self.sock.recv(65536)
                        except ssl.SSLWantWriteError:
                            read_needs_write = True
                        except (ssl.SSLWantReadError, BlockingIOError):
                            read_needs_write = False
                        else:
                            read_needs_write = False
                            if not data or not self._receive(data):
                                return
            except (ConnectionError, OSError):
                pass  # peer closed
            except H2Error as exc:
                print(f"slop-churner web: h2 protocol error: {exc}", file=sys.stderr)
            finally:
                self._kill_streams()
                with self._lock:
                    self._wake_r.close()
                    self._wake_w.close()

        def _kill_streams(self) -> None:
            """Connection is over: fail every live stream and wake any
            senders parked on the flow-control window so they exit."""
            with self._fc:
                self._closed = True
                self._dead.update(self._streams)
                self._fc.notify_all()

    class _ThreadingTCPServer(socketserver.ThreadingTCPServer):
        daemon_threads = True
        allow_reuse_address = True

    class _DualRequestHandler:
        """Per-connection handler for _ThreadingTCPServer.

        Sniffs the first bytes: the h2 client preface (prior knowledge)
        means cleartext HTTP/2, anything else falls back to the stdlib
        HTTP/1.1 Handler unchanged.
        """

        def __init__(self, sock: socket.socket, addr: tuple,
                     server: Any) -> None:
            self.sock = sock
            self.addr = addr
            self.server = server
            try:
                ssl_ctx: ssl.SSLContext | None = getattr(server, "ssl_ctx", None)
                if ssl_ctx is not None:
                    # TLS: the handshake already picked the protocol via ALPN.
                    sock = ssl_ctx.wrap_socket(sock, server_side=True)
                    self.sock = sock
                    if (sock.selected_alpn_protocol() or "") == "h2" and _H2:
                        # RFC 7540: the client preface is required even when
                        # the protocol was negotiated via ALPN; h2 expects it
                        # as the first received data.
                        head = b""
                        while len(head) < len(_H2_PREFACE):
                            chunk = sock.recv(len(_H2_PREFACE) - len(head))
                            if not chunk:
                                break
                            head += chunk
                        _H2Session(sock, head, Handler.ctx).run()
                    else:
                        self._http11(b"")
                    return
                head = b""
                closed = False
                while len(head) < len(_H2_PREFACE):
                    chunk = sock.recv(len(_H2_PREFACE) - len(head))
                    if not chunk:
                        closed = True
                        break
                    head += chunk
                if _H2 and (head == _H2_PREFACE
                            or (closed and _H2_PREFACE.startswith(head))):
                    _H2Session(sock, head, Handler.ctx).run()
                else:
                    self._http11(head)
            except ssl.SSLError as exc:
                print(f"slop-churner web: TLS handshake failed: {exc}",
                      file=sys.stderr)
            finally:
                try:
                    sock.close()
                except OSError:
                    pass

        def _http11(self, head: bytes) -> None:
            # Bypass BaseHTTPRequestHandler.__init__/setup and wire the
            # already-inspected leading bytes back into rfile.
            h = Handler.__new__(Handler)
            h.server = self.server
            h.client_address = self.addr
            h.connection = self.sock
            h.request = self.sock
            h.rfile = _HeadReader(head, self.sock.makefile("rb"))
            h.wfile = self.sock.makefile("wb")
            try:
                h.handle()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
            except Exception as exc:
                h.log_message("error while processing request: %s", exc)
            finally:
                try:
                    h.wfile.close()
                except (OSError, ValueError):
                    pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _make_tls_context(cert: Path, key: Path, offer_h2: bool) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    try:
        ctx.set_alpn_protocols(["h2", "http/1.1"] if offer_h2 else ["http/1.1"])
    except ssl.SSLError as exc:  # incl. NotSupportedError
        raise SlopChurnerError(
            f"TLS ALPN is unavailable in this OpenSSL build: {exc}") from exc
    return ctx


def serve(host: str = "127.0.0.1", port: int = 8787,
          db: Path | str | None = None, open_browser: bool = False,
          http2: bool = True,
          tls_cert: Path | str | None = None,
          tls_key: Path | str | None = None) -> int:
    if bool(tls_cert) != bool(tls_key):
        raise SlopChurnerError("--tls-cert and --tls-key must be given together")
    ssl_ctx: ssl.SSLContext | None = None
    if tls_cert is not None:
        ssl_ctx = _make_tls_context(Path(tls_cert), Path(tls_key),
                                    offer_h2=http2 and _H2)
    ctx = ServerContext(db or default_db_path())
    Handler.ctx = ctx
    if (http2 and _H2) or ssl_ctx is not None:
        httpd: Any = _ThreadingTCPServer((host, port), _DualRequestHandler)
        if ssl_ctx is not None:
            proto = ("HTTP/2 (ALPN h2) + HTTP/1.1 over TLS"
                     if http2 and _H2 else "HTTP/1.1 over TLS")
        else:
            proto = "HTTP/2 (h2c) + HTTP/1.1"
    else:
        if http2:
            print("slop-churner web: 'h2' is not installed; serving HTTP/1.1 only",
                  file=sys.stderr)
        httpd = ThreadingHTTPServer((host, port), Handler)
        proto = "HTTP/1.1"
    httpd.ssl_ctx = ssl_ctx
    scheme = "https" if ssl_ctx is not None else "http"
    url = f"{scheme}://{host}:{port}/"
    print(f"slop-churner web: serving {url}  [{proto}]  (db: {ctx.store.path})")
    print("slop-churner web: press Ctrl-C to stop")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nslop-churner web: shutting down")
    finally:
        httpd.server_close()
        ctx.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
