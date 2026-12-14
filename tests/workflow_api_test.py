"""Tests for the per-run workflow endpoints of the web API.

`slop_churner/store.py` seeds every run with today's stage graph plus the
shipped prompt bodies, `slop_churner/workflow.py` is that graph, and
`slop_churner/engine.py` takes it as `workflow=`. What was missing is the door a
user walks through: `GET`/`PUT /api/runs/{id}/workflow` and
`POST /api/runs/{id}/workflow/reset` in `slop_churner/web.py` — endpoints for
*this run's* workflow, in the sense that nothing one run edits through them is
any other run's.

Covered here, over HTTP with a stubbed agent (the `tests/web_smoke.py` style):

* `GET /api/runs/{id}/workflow` reports the seeded graph — 6 stages, 8 edges,
  entry/terminal, each stage's prompt next to the built-in body a reset would
  restore, each stage's own `thinking` level — answers 404 for an unknown run, and
  answers a *parked* run just as happily as one awaiting approval;
* the same answer names `thinking_levels`: the levels *this run's* model supports,
  read from the run's stored `agent`/`model` params against a stubbed
  `$PI_CODING_AGENT_DIR/models.json` catalog (pi's rule: `minimal` mapped to null
  is hidden, `xhigh` mapped to a string is offered, unmapped `max` is not),
  `agent.DEFAULT_THINKING_LEVELS` for a provider-backed run — whose model came
  from a `/v1/models` list that names ids only — and no provider API key anywhere
  in what the endpoint reports;
* a valid `PUT` saves a custom review prompt (a later `GET` reports it, the
  store says so directly) and publishes `workflow_updated` on the SSE stream so
  open UIs refresh;
* a `PUT` is refused — before anything is stored — when a prompt drops one of
  that stage's `prompts.REQUIRED_PLACEHOLDERS` (the message names the missing
  placeholders), when it turns a non-optional stage on or off, when it carries
  `edges`/`entry`/`terminal`/`add_stage`/`remove_stage`, or when it names a
  stage the run does not have;
* `POST …/workflow/reset` is refused the same way for the same keys — a reset is
  an edit, so a body asking to reshape the graph is a 400 there too and nothing
  is reset, rather than 200 with the stage reset and the graph keys dropped;
* only the `optional` stage (self-review) can be toggled, and switching it off
  really does take it out of the approved run: the step history has no review
  row, the reviewer agent is never called, and `state.json` holds the graph
  `_worker` handed to the engine — which a later retry walks too; and the same
  `PUT` switches it back on, so the run approved after the way back does call
  the reviewer again (a checkbox the UI cannot re-check would strand a user with
  a one-way switch — `tests/workflow_canvas_test.js` holds the UI end of that);
* the toggle survives everything between flipping it and approving: `GET` reports
  the review stage with `enabled` 0 (the stored column, not a coerced flag),
  editing the plan through `PUT /api/runs/{id}/plan` leaves the run's workflow
  rows untouched, and the Config `_worker` builds — `self_review` read off the
  stored graph — says the same "no" the graph says, so the approved run records
  exactly implement/test/pr;
* `POST …/workflow/reset` puts the shipped text back, and both edits are 409
  once the run leaves `awaiting_approval`; a reset is prompt-only, so the level a
  stage was edited to is still there after one;
* two runs parked at once keep their own copy of everything these endpoints
  edit: each has its own graph (toggling one run's self-review leaves the
  other's on) and its own saved prompt bodies — a `PUT` on one run leaves the
  other, the stage it did not name, and a run created afterwards on the shipped
  text, and a reset through one run undoes that run's edit only; and one run's
  stage levels are its own too — editing one run's level leaves the level another
  run parked beside it, and a run created afterwards, on the default;
* the edited level is what the approved run actually runs at: the stub agent
  records the argv `agent._build_cmd` built from the level the runner handed that
  call, so a stage edited to `high` is seen to send `--thinking high` while the
  agent stage nobody edited stays at `DEFAULT_THINKING`, and the graph the run was
  approved with (`state.json`) holds every level the `PUT` named;
* all of it over the same port's cleartext HTTP/2 as over HTTP/1.1, since the
  routes are dispatch-level (`tests/http2_smoke.py`'s h2c client).

Run:  python3 -m pytest -q tests/workflow_api_test.py
      python3 tests/workflow_api_test.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.smoke as smoke  # reuse repo fixture + plan JSON + stub agent  # noqa: E402
from slop_churner import agent, planner, prompts, runner  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.state import State  # noqa: E402
from slop_churner.web import Handler, ServerContext, _H2, _build_cfg  # noqa: E402
from slop_churner.workflow import (  # noqa: E402
    DEFAULT_THINKING,
    DONE,
    FIX,
    IMPLEMENT,
    PR,
    REVIEW,
    TEST,
    THINKING_LEVELS,
    Workflow,
    default_workflow,
)

if _H2:  # boot the dual h2c/HTTP1.1 server when h2 is available, as web_smoke does
    from slop_churner.web import _DualRequestHandler, _ThreadingTCPServer  # noqa: E402

#: The stage keys the store reports a prompt for (`done` runs nothing at all).
PROMPTED_STAGES = (IMPLEMENT, TEST, REVIEW, PR, FIX)

#: An edit to the self-review prompt that keeps its placeholder contract
#: (prompts.REQUIRED_PLACEHOLDERS['review']).
CUSTOM_REVIEW = (
    "SELF-REVIEW {task_id}: {title}\n\n{description}\n\n"
    "BASE COMMIT: {base}\nTEST RESULTS: {test_output}\n\n"
    "Approve only when every acceptance criterion is demonstrably met.\n"
)

#: And the fix stage's own, carrying {task_id} {title} {stage} {iteration} {error}.
CUSTOM_FIX = (
    "FIX {task_id}: {title} failed in stage {stage} (iteration {iteration})\n"
    "{error}\nMake the smallest change that closes it.\n"
)


def check(name: str, cond: bool, detail=None) -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail!r}")
    print(f"ok - {name}")


# ---------------------------------------------------------------------------
# Server + stubbed agent harness
# ---------------------------------------------------------------------------

#: Which prompt body belongs to which agent stage: how a test can tell what a
#: handler sent (and at what level) without trusting the stage name the runner
#: reports about itself. The `tests/workflow_runner_test.py` markers.
PROMPT_MARKERS = (
    (IMPLEMENT, "You are the implementation stage"),
    (FIX, "You are the fix stage"),
    (REVIEW, "You are the self-review stage"),
)


def stage_of_call(prompt: str, label: str | None) -> str:
    """Which stage of the graph made this agent call.

    The prompt body is the primary answer; the label the runner builds
    (`'task 1: implement'`) is the fallback for a stage whose prompt this run
    edited away from its shipped body.
    """
    for stage, marker in PROMPT_MARKERS:
        if marker in prompt:
            return stage
    for stage in (IMPLEMENT, TEST, REVIEW, FIX, PR, DONE):
        if label and stage in label:
            return stage
    raise AssertionError(f"stub agent was sent a prompt for no known stage: {prompt[:60]!r}")


def thinking_of(argv: list[str]) -> str | None:
    """The level `argv` asks pi for, or None when it asks for none.

    The `tests/thinking_test.py` reader, applied to the argv a stubbed web run's
    agent recorded instead of the argv a stub binary reported being invoked with.
    """
    return argv[argv.index("--thinking") + 1] if "--thinking" in argv else None


class RecordingAgent(smoke.StubAgent):
    """`tests/smoke.py`'s stub, plus the argv each agent stage call was built at.

    `runner.run_agent` is swapped for this, so the level a run's stage row stores
    is visible end to end: `runner` hands each agent stage's `Stage.thinking` to
    `run_agent(thinking=…)`, and this records the argv `agent._build_cmd` builds
    from that level — the same way `tests/workflow_runner_test.py` sees it. The
    planner's own call is not a stage of the graph and is handed no level, so it
    is run but not recorded.
    """

    def __init__(self) -> None:
        super().__init__()
        #: (stage key, argv) for every agent *stage* call, in call order.
        self.argv: list[tuple[str, list[str]]] = []

    def __call__(self, cfg, prompt, **kw):
        if "thinking" in kw:
            stage = stage_of_call(prompt, kw.get("label"))
            self.argv.append((stage, agent._build_cmd(cfg, prompt, json_mode=True,
                                                      thinking=kw["thinking"])))
        return super().__call__(cfg, prompt, **kw)

    def levels(self) -> dict[str, list[str]]:
        """``stage key -> the `--thinking` level(s) that stage's calls asked for``."""
        out: dict[str, list[str]] = {}
        for stage, argv in self.argv:
            out.setdefault(stage, []).append(thinking_of(argv))
        return out


@contextmanager
def model_catalog(directory: Path, models: list[dict]):
    """Point `$PI_CODING_AGENT_DIR` at a stubbed pi catalog for the block.

    `agent.model_thinking_levels` reads nothing but `$PI_CODING_AGENT_DIR/models
    .json`, so writing one is how a test says what a run's model supports without
    a pi install or a network. Restoring the variable afterwards is what a machine
    that has a real catalog needs — the same guard `tests/models_test.py` keeps.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "models.json").write_text(json.dumps(
        {"providers": {"prov-a": {"models": models}}}))
    old = os.environ.get("PI_CODING_AGENT_DIR")
    os.environ["PI_CODING_AGENT_DIR"] = str(directory)
    try:
        yield directory
    finally:
        if old is None:
            os.environ.pop("PI_CODING_AGENT_DIR", None)
        else:
            os.environ["PI_CODING_AGENT_DIR"] = old


@contextmanager
def served(tmp: Path):
    """Boot the web API in-process with the agent stubbed and tests scripted.

    Yields `ctx / base / port / repo / stub / tests`. `tests["fail"]` switches
    the test stage red or green, so a run can be made to fail (for the retry
    check) without touching anything but the stage outcome. Tests are green by
    default: then which stages *ran* is decided by the workflow graph alone.
    """
    repo = tmp / "proj"
    repo.mkdir()
    smoke.make_repo(repo)

    stub = RecordingAgent()
    tests = {"fail": False}

    def fake_tests(*_args, **_kw):
        if tests["fail"]:
            return runner.StageResult(False, "AssertionError: subtract missing", 1)
        return runner.StageResult(True, "2 passed", 0)

    real = (agent.list_models, agent.provider_models,
            planner.run_agent, runner.run_agent, runner.run_tests)
    agent.list_models = lambda *_args: ["stub-model"]
    # A provider-backed run is asked the same offline question: its model list is
    # handed over rather than fetched over the network.
    agent.provider_models = lambda *_args: ["stub-provider-model"]
    planner.run_agent = stub
    runner.run_agent = stub
    runner.run_tests = fake_tests

    ctx = ServerContext(tmp / "slop-churner.db")
    Handler.ctx = ctx
    if _H2:
        httpd = _ThreadingTCPServer(("127.0.0.1", 0), _DualRequestHandler)
    else:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield SimpleNamespace(ctx=ctx, base=f"http://127.0.0.1:{port}", port=port,
                              repo=repo, stub=stub, tests=tests)
    finally:
        httpd.shutdown()
        ctx.store.close()
        (agent.list_models, agent.provider_models,
         planner.run_agent, runner.run_agent, runner.run_tests) = real


def api_call(method: str, url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def expect_error(method: str, url: str, code: int,
                 body: dict | None = None) -> dict:
    """Send a request that must fail with ``code``; answer its error body."""
    try:
        api_call(method, url, body)
    except urllib.error.HTTPError as exc:
        detail = json.loads(exc.read().decode())
        assert exc.code == code, f"expected {code}, got {exc.code}: {detail}"
        return detail
    raise AssertionError(f"expected HTTP {code} for {method} {url}")


def wait_for(url: str, key: str, values: set[str], timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = api_call("GET", url)
        if d.get(key) in values:
            return d
        time.sleep(0.1)
    raise TimeoutError(f"{key} never reached {values}")


def wait_for_claim(s: SimpleNamespace, run_id: int, timeout: float = 30) -> None:
    """Wait until ``run_id``'s worker has let go of the repo.

    The claim is what makes "one active run per repo" true, and a parked run
    only gives it up in the worker's own cleanup — which lands a moment after
    its status does. A test that wants a *second* run on the same repo has to
    wait for that, or its `POST /api/runs` is a 409 about the first run.
    """
    deadline = time.time() + timeout
    while run_id in s.ctx.workers:
        time.sleep(0.05)
        if time.time() > deadline:
            raise TimeoutError(f"run {run_id} never released the repo claim")


def planned_run(s: SimpleNamespace, **params: object) -> int:
    """Create a run over HTTP and wait until it parks in 'awaiting_approval'.

    Extra keyword arguments land in the POST body, which is how a test creates a
    run on a particular model or provider — the params `thinking_levels` is built
    from.
    """
    rid = api_call("POST", f"{s.base}/api/runs", {
        "prompt": "add a subtract function",
        "repo": str(s.repo),
        "base": "main",
        "test_cmd": "true",
        "max_iterations": 2,
        **params,
    })["run_id"]
    run = wait_for(f"{s.base}/api/runs/{rid}", "status", {"awaiting_approval", "error"})
    assert run["status"] == "awaiting_approval", run
    return rid


def collect_sse(s: SimpleNamespace, run_id: int, want: str, fire,
                timeout: float = 30) -> tuple[list[dict], threading.Thread]:
    """Open the SSE stream, run ``fire()``, and collect events until ``want``.

    Returns the events plus the thread that ran ``fire()``: the publish happens
    before the endpoint's response is written, so a caller that wants the
    response joins that thread first.
    """
    conn = HTTPConnection("127.0.0.1", s.port, timeout=timeout)
    conn.request("GET", f"/api/runs/{run_id}/events")
    resp = conn.getresponse()
    assert resp.status == 200 and "text/event-stream" in resp.getheader("Content-Type")
    seen: list[dict] = []
    worker = threading.Thread(target=fire, daemon=True)
    worker.start()
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            line = resp.fp.readline()
            if not line:
                break
            if line.startswith(b"data: "):
                seen.append(json.loads(line[6:]))
                if any(e["name"] == want for e in seen):
                    return seen, worker
    finally:
        conn.close()
    raise AssertionError(f"no '{want}' event on the SSE stream: "
                         f"{[e['name'] for e in seen]}")


def stage(wf: dict, key: str) -> dict:
    """The ``workflow`` entry for one stage key."""
    return next(s for s in wf["stages"] if s["stage_key"] == key)


def raw_stage_flags(store, run_id: int) -> dict[str, int]:
    """``workflow_stages.enabled`` exactly as the DB stores it (0/1).

    The API reports a stage's switch as a JSON boolean; reading the column itself
    is how a test can say the switch really is the stored 0 rather than something
    a caller inferred.
    """
    with sqlite3.connect(str(store.path), timeout=10) as con:
        con.row_factory = sqlite3.Row
        return {r["stage_key"]: int(r["enabled"]) for r in con.execute(
            "SELECT stage_key, enabled FROM workflow_stages WHERE run_id = ?",
            (run_id,))}


def as_workflow(wf: dict) -> Workflow:
    """The API's answer rebuilt as a live `Workflow` (validatable, walkable)."""
    return Workflow.from_dict({
        "entry": wf["entry"],
        "terminal": wf["terminal"],
        "stages": {
            s["stage_key"]: {"key": s["stage_key"], "label": s["label"],
                             "handler": s["handler"], "template_key": s["template_key"],
                             "optional": s["optional"], "enabled": s["enabled"]}
            for s in wf["stages"]
        },
        "edges": wf["edges"],
    })


# ---------------------------------------------------------------------------
# GET /api/runs/{id}/workflow
# ---------------------------------------------------------------------------

def test_get_workflow_reports_the_seeded_graph(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        wf = api_call("GET", f"{s.base}/api/runs/{rid}/workflow")

        check("GET answers a new run with today's pipeline",
              (len(wf["stages"]), len(wf["edges"])) == (6, 8), wf)
        check("entry/terminal are the pipeline's own",
              (wf["entry"], wf["terminal"]) == (IMPLEMENT, DONE), wf)
        check("stages come back in traversal order, entry first",
              [x["stage_key"] for x in wf["stages"]]
              == [IMPLEMENT, TEST, REVIEW, FIX, PR, DONE], wf["stages"])
        check("every stage carries what the editor needs",
              all({"stage_key", "label", "handler", "template_key", "optional",
                   "enabled", "position", "prompt", "default_prompt"} <= set(x)
                  for x in wf["stages"]), wf["stages"])
        check("positions walk the traversal",
              [x["position"] for x in wf["stages"]] == list(range(6)), wf["stages"])
        check("edges are the graph's own transitions",
              {(e["source"], e["outcome"], e["target"]) for e in wf["edges"]}
              == {(IMPLEMENT, "pass", TEST), (TEST, "pass", REVIEW),
                  (TEST, "fail", FIX), (REVIEW, "pass", PR),
                  (REVIEW, "fail", FIX), (PR, "fail", FIX),
                  (PR, "pass", DONE), (FIX, "pass", TEST)}, wf["edges"])

        review = stage(wf, REVIEW)
        check("self-review is the optional stage, and it is on",
              review["optional"] is True and review["enabled"] is True, review)
        check("an agent stage reports the template its prompt comes from",
              review["template_key"] == REVIEW, review)
        check("a stage's prompt is the shipped body until it is edited",
              review["prompt"] == prompts.DEFAULT_TEMPLATES[REVIEW], review["prompt"])
        check("default_prompt is the text a reset restores",
              review["default_prompt"] == prompts.DEFAULT_TEMPLATES[REVIEW])
        check("every prompted stage starts on its built-in body",
              all(stage(wf, key)["prompt"] == prompts.DEFAULT_TEMPLATES[key]
                  for key in PROMPTED_STAGES),
              {x["stage_key"]: x["prompt"] for x in wf["stages"]})
        check("the two stages that run no agent have an empty body, not null",
              [stage(wf, TEST)["prompt"], stage(wf, PR)["prompt"]] == ["", ""], wf)
        check("'done' sends no prompt at all",
              stage(wf, DONE)["prompt"] is None
              and stage(wf, DONE)["default_prompt"] is None, stage(wf, DONE))
        check("the graph the API reports rebuilds into today's validated Workflow",
              as_workflow(wf) == default_workflow(), wf)

        check("an unknown run is a 404",
              expect_error("GET", f"{s.base}/api/runs/999999/workflow", 404))


def test_get_workflow_reports_thinking_levels_from_the_runs_model(tmp: Path) -> None:
    """Every stage names a level, and the run names the levels its model offers.

    Two different questions, answered in one payload. ``thinking`` per stage is
    ``workflow_stages.thinking`` — what this run's stages *ask for*, which a
    freshly seeded run (seeded with no opinion about effort) answers
    ``workflow.DEFAULT_THINKING`` for all six. ``thinking_levels`` beside the
    graph is what ``pi`` can be told for *this run's* model, which
    ``agent.model_thinking_levels`` answers from pi's model catalog: a level the
    model maps to null is hidden, one it maps to a string is offered, and an
    unmapped ``max`` is not offered. A stubbed catalog is therefore the whole
    fixture — and the fallback the catalog cannot answer is checked alongside it.
    """
    with served(tmp) as s:
        with model_catalog(tmp / "agentdir", [
            # What the stubbed `pi` offers, hence what a run created here selects.
            {"id": "stub-model", "reasoning": True,
             "thinkingLevelMap": {"minimal": None, "xhigh": "xhigh"}},
            # The id the stubbed provider lists. The catalog calls it a model that
            # cannot reason at all, and none of that is what a provider-backed run
            # reports: its model was picked from /v1/models, which names ids only.
            {"id": "stub-provider-model", "reasoning": False},
        ]):
            rid = planned_run(s)
            wf = api_call("GET", f"{s.base}/api/runs/{rid}/workflow")

            check("every stage of a freshly seeded run reports the default level",
                  [st["thinking"] for st in wf["stages"]] == [DEFAULT_THINKING] * 6,
                  [st["thinking"] for st in wf["stages"]])
            check("thinking_levels is this run's model's own list, read from the catalog",
                  wf["thinking_levels"] == ["off", "low", "medium", "high", "xhigh"],
                  wf["thinking_levels"])
            check("which is the model's mapping rather than the vocabulary: 'minimal' is mapped to null and 'max' is unmapped",
                  "minimal" not in wf["thinking_levels"]
                  and "max" not in wf["thinking_levels"], wf["thinking_levels"])
            check("every level it offers is one a stage can be set to",
                  set(wf["thinking_levels"]) <= set(THINKING_LEVELS), wf["thinking_levels"])
            check("and every stage already sits on a level the run offers",
                  all(st["thinking"] in wf["thinking_levels"] for st in wf["stages"]),
                  [st["thinking"] for st in wf["stages"]])

            wait_for_claim(s, rid)  # the repo claim the next run on it needs back
            provider = planned_run(s, provider_url="http://provider.test",
                                   provider_api_key="sekret-key")
            wf = api_call("GET", f"{s.base}/api/runs/{provider}/workflow")
            check("a provider-backed run falls back to pi's default levels",
                  wf["thinking_levels"] == list(agent.DEFAULT_THINKING_LEVELS),
                  wf["thinking_levels"])
            check("even though the catalog had an answer for that id: a /v1/models list names ids only",
                  wf["thinking_levels"] != ["off"]
                  and "high" in wf["thinking_levels"], wf["thinking_levels"])
            check("the provider's key is nowhere in what the workflow endpoint answers",
                  "sekret-key" not in json.dumps(wf), json.dumps(wf)[:200])
            check("and nowhere in the run row a browser reads either",
                  "sekret-key" not in json.dumps(api_call("GET", f"{s.base}/api/runs/{provider}")))


def test_get_workflow_answers_a_run_that_left_approval(tmp: Path) -> None:
    """A running/parked run still shows its graph — not plan-review only."""
    with served(tmp) as s:
        rid = planned_run(s)
        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        check("the approved run parked for acceptance",
              run["status"] == "awaiting_acceptance", run)

        wf = api_call("GET", f"{s.base}/api/runs/{rid}/workflow")
        check("a run awaiting acceptance still reports its full graph",
              (len(wf["stages"]), len(wf["edges"]), wf["entry"]) == (6, 8, IMPLEMENT),
              wf)
        check("and it reports the prompt text too",
              stage(wf, REVIEW)["prompt"] == prompts.DEFAULT_TEMPLATES[REVIEW])
        # Discarding releases the repo claim the next test wants.
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


# ---------------------------------------------------------------------------
# PUT /api/runs/{id}/workflow
# ---------------------------------------------------------------------------

def test_put_prompt_saves_and_streams_the_update(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        body = {"stages": [{"stage_key": REVIEW, "prompt": CUSTOM_REVIEW}]}
        answered: dict[str, dict] = {}

        def put() -> None:
            answered["resp"] = api_call("PUT", url, body)

        seen, put_done = collect_sse(s, rid, "workflow_updated", put)
        put_done.join(timeout=10)
        ev = next(e for e in seen if e["name"] == "workflow_updated")
        check("the edit is published for open UIs",
              stage(ev["data"], REVIEW)["prompt"] == CUSTOM_REVIEW, ev["data"])
        check("the published event carries the whole graph, not just the edit",
              (len(ev["data"]["stages"]), len(ev["data"]["edges"])) == (6, 8), ev["data"])
        check("PUT answers with the same updated workflow it published",
              answered["resp"]["ok"] is True
              and answered["resp"]["workflow"] == ev["data"], answered["resp"])

        wf = api_call("GET", f"{s.base}/api/runs/{rid}/workflow")
        check("a later GET reports the edited prompt",
              stage(wf, REVIEW)["prompt"] == CUSTOM_REVIEW, stage(wf, REVIEW))
        check("and still names the built-in body beside it",
              stage(wf, REVIEW)["default_prompt"] == prompts.DEFAULT_TEMPLATES[REVIEW])
        check("the edit landed in the store the run executes from",
              s.ctx.store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW)
        check("the other stages were untouched",
              stage(wf, IMPLEMENT)["prompt"] == prompts.DEFAULT_TEMPLATES[IMPLEMENT]
              and stage(wf, REVIEW)["enabled"] is True, wf["stages"])
        check("the plan review gate is unaffected",
              api_call("GET", f"{s.base}/api/runs/{rid}")["status"] == "awaiting_approval")
        check("editing a prompt executes nothing",
              "subtract" not in (s.repo / "app.py").read_text())


def test_put_edits_several_stages_at_once(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        resp = api_call("PUT", f"{s.base}/api/runs/{rid}/workflow", {"stages": [
            {"stage_key": REVIEW, "prompt": CUSTOM_REVIEW, "enabled": False},
            {"stage_key": FIX, "prompt": CUSTOM_FIX},
        ]})
        wf = resp["workflow"]
        check("PUT answers with the updated workflow",
              resp["ok"] is True
              and stage(wf, REVIEW)["prompt"] == CUSTOM_REVIEW
              and stage(wf, REVIEW)["enabled"] is False
              and stage(wf, FIX)["prompt"] == CUSTOM_FIX, resp)
        wf = api_call("GET", f"{s.base}/api/runs/{rid}/workflow")
        check("both edits are stored",
              stage(wf, REVIEW)["prompt"] == CUSTOM_REVIEW
              and stage(wf, FIX)["prompt"] == CUSTOM_FIX
              and stage(wf, REVIEW)["enabled"] is False, wf["stages"])


def test_put_thinking_edits_one_stages_level(tmp: Path) -> None:
    """A ``thinking``-only stage entry is an edit like a prompt or a switch.

    ``PUT {"stages": [{"stage_key": "test", "thinking": "high"}]}`` names a stage
    that runs no agent, which is accepted on purpose: every stage of the graph
    carries a level so the graph stays uniform, and a stage that runs no agent
    sends nothing (see `workflow`'s "How hard a stage thinks"). What moves is this
    run's own ``workflow_stages.thinking`` row, and nothing else about the stage.
    """
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        answered: dict[str, dict] = {}

        def put() -> None:
            answered["resp"] = api_call("PUT", url, {"stages": [
                {"stage_key": TEST, "thinking": "high"}]})

        seen, put_done = collect_sse(s, rid, "workflow_updated", put)
        put_done.join(timeout=10)
        ev = next(e for e in seen if e["name"] == "workflow_updated")
        check("a level is accepted for a stage that runs no agent",
              stage(ev["data"], TEST)["thinking"] == "high", ev["data"])
        check("the published event carries the whole graph, levels included",
              (len(ev["data"]["stages"]), len(ev["data"]["edges"])) == (6, 8)
              and all("thinking" in st for st in ev["data"]["stages"]), ev["data"])
        check("PUT answers with the same updated workflow it published",
              answered["resp"]["ok"] is True
              and answered["resp"]["workflow"] == ev["data"], answered["resp"])

        wf = api_call("GET", url)
        check("a later GET reports high for the stage it was named for",
              stage(wf, TEST)["thinking"] == "high", stage(wf, TEST))
        check("...and the default level for every stage it did not name",
              [stage(wf, key)["thinking"] for key in (IMPLEMENT, REVIEW, FIX, PR, DONE)]
              == [DEFAULT_THINKING] * 5,
              [stage(wf, key)["thinking"] for key in (IMPLEMENT, REVIEW, FIX, PR, DONE)])
        check("the level landed on this run's stage row, and is what the rebuilt Workflow says",
              s.ctx.store.load_workflow(rid).stage(TEST).thinking == "high"
              and s.ctx.store.load_workflow(rid).stage(REVIEW).thinking == DEFAULT_THINKING,
              {st["stage_key"]: st["thinking"] for st in wf["stages"]})
        check("the same stage's prompt and switch are where they were",
              stage(wf, TEST)["prompt"] == prompts.DEFAULT_TEMPLATES[TEST]
              and stage(wf, TEST)["enabled"] is True, stage(wf, TEST))
        check("editing a level executes nothing",
              "subtract" not in (s.repo / "app.py").read_text())

        resp = api_call("PUT", url, {"stages": [
            {"stage_key": REVIEW, "prompt": CUSTOM_REVIEW,
             "enabled": False, "thinking": "  Medium "}]})
        check("one stage entry can carry all three edits at once",
              stage(resp["workflow"], REVIEW)["prompt"] == CUSTOM_REVIEW
              and stage(resp["workflow"], REVIEW)["enabled"] is False
              and stage(resp["workflow"], REVIEW)["thinking"] == "medium",
              resp["workflow"])
        check("the level is read through workflow.normalize_thinking, so case and spaces do not matter",
              s.ctx.store.load_workflow(rid).stage(REVIEW).thinking == "medium",
              s.ctx.store.load_workflow(rid).stage(REVIEW).thinking)
        check("null means 'no opinion', which is the default level rather than an error",
              stage(api_call("PUT", url, {"stages": [
                  {"stage_key": FIX, "thinking": None}]})["workflow"], FIX)["thinking"]
              == DEFAULT_THINKING)
        check("an edit that names a level the run's model does not offer is still the graph the user wrote",
              stage(api_call("PUT", url, {"stages": [
                  {"stage_key": FIX, "thinking": "max"}]})["workflow"], FIX)["thinking"]
              == "max")


def test_put_refuses_an_unknown_thinking_level(tmp: Path) -> None:
    """A level the vocabulary does not name is a 400, named by the levels that are.

    `workflow.normalize_thinking` is the one reader of a level and the one place
    that message exists, so the API hands its answer back with the stage it was
    about: the whole vocabulary is named, the request stores nothing, and a
    request refused on its level is refused before the *valid* edit beside it in
    the same body is written.
    """
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"

        detail = expect_error("PUT", url, 400, {"stages": [
            {"stage_key": REVIEW, "thinking": "very-hard"}]})
        check("the refusal names the stage and every level that is allowed",
              "unknown thinking level" in detail["error"] and REVIEW in detail["error"]
              and all(level in detail["error"] for level in THINKING_LEVELS), detail)
        check("nothing was stored",
              all(s.ctx.store.load_workflow(rid).stage(key).thinking == DEFAULT_THINKING
                  for key in s.ctx.store.stage_keys(rid)),
              {key: s.ctx.store.load_workflow(rid).stage(key).thinking
               for key in s.ctx.store.stage_keys(rid)})

        detail = expect_error("PUT", url, 400, {"stages": [
            {"stage_key": REVIEW, "prompt": CUSTOM_REVIEW},
            {"stage_key": FIX, "thinking": "ultra"}]})
        check("a level refused halfway through a body undoes the valid edit beside it",
              "unknown thinking level" in detail["error"]
              and s.ctx.store.stage_prompt(rid, REVIEW)
              == prompts.DEFAULT_TEMPLATES[REVIEW], detail)

        check("a level that is not text is refused as a bad field rather than coerced",
              "string" in expect_error("PUT", url, 400, {"stages": [
                  {"stage_key": FIX, "thinking": 3}]})["error"])
        check("an entry naming only a level still has to name a stage this run has",
              "has no stage 'polish'" in expect_error("PUT", url, 404, {"stages": [
                  {"stage_key": "polish", "thinking": "high"}]})["error"])
        check("so a stage the run does not have stays a 404 whatever it carries",
              all(s.ctx.store.load_workflow(rid).stage(key).thinking == DEFAULT_THINKING
                  for key in s.ctx.store.stage_keys(rid)))


def test_reset_puts_the_builtin_prompt_back(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        api_call("PUT", url, {"stages": [
            {"stage_key": REVIEW, "prompt": CUSTOM_REVIEW, "thinking": "high"}]})
        check("edited before the reset",
              s.ctx.store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW)

        seen, _reset_done = collect_sse(
            s, rid, "workflow_updated",
            lambda: api_call("POST", f"{url}/reset", {"stage_key": REVIEW}))
        ev = seen[-1]
        check("the reset is the event that was published",
              ev["name"] == "workflow_updated", seen)
        check("reset restores the shipped text",
              stage(ev["data"], REVIEW)["prompt"] == prompts.DEFAULT_TEMPLATES[REVIEW],
              stage(ev["data"], REVIEW))
        check("and a later GET agrees",
              stage(api_call("GET", url), REVIEW)["prompt"]
              == prompts.DEFAULT_TEMPLATES[REVIEW])
        check("a reset is prompt-only: the level this run edited stays where it put it",
              stage(api_call("GET", url), REVIEW)["thinking"] == "high"
              and s.ctx.store.load_workflow(rid).stage(REVIEW).thinking == "high",
              stage(api_call("GET", url), REVIEW))

        detail = expect_error("POST", f"{url}/reset", 404, {"stage_key": "polish"})
        check("reset of a stage the run does not have is a 404 naming what it has",
              "has no stage 'polish'" in detail["error"]
              and all(key in detail["error"] for key in PROMPTED_STAGES + (DONE,)),
              detail)
        expect_error("POST", f"{url}/reset", 400, {})
        expect_error("POST", f"{url}/reset", 400, {"stage_key": 7})
        check("a stage with no built-in body has nothing to restore",
              "no built-in prompt" in expect_error("POST", f"{url}/reset", 400,
                                                   {"stage_key": DONE})["error"])


def test_put_refuses_a_prompt_that_drops_a_placeholder(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        shipped = s.ctx.store.stage_prompt(rid, REVIEW)
        # review's contract is {task_id} {title} {description} {base} {test_output}.
        broken = "Review {task_id}: {title}\n{description}\nTEST RESULTS: {test_output}\n"

        detail = expect_error("PUT", url, 400,
                              {"stages": [{"stage_key": REVIEW, "prompt": broken}]})
        check("the refusal names the missing placeholder",
              "{base}" in detail["error"] and REVIEW in detail["error"], detail)
        check("nothing was stored", s.ctx.store.stage_prompt(rid, REVIEW) == shipped)

        detail = expect_error("PUT", url, 400,
                              {"stages": [{"stage_key": FIX, "prompt": "fix it: {title}"}]})
        check("each stage is held to its own contract",
              "{error}" in detail["error"] and "{stage}" in detail["error"]
              and "{iteration}" in detail["error"], detail)
        detail = expect_error("PUT", url, 400,
                              {"stages": [{"stage_key": IMPLEMENT,
                                           "prompt": "implement {title}"}]})
        check("the implement stage's own placeholders are named",
              "{task_id}" in detail["error"] and "{description}" in detail["error"],
              detail)
        check("a prompt that is not text is refused",
              "string" in expect_error("PUT", url, 400,
                                       {"stages": [{"stage_key": REVIEW,
                                                    "prompt": 42}]})["error"])

        expect_error("PUT", url, 404, {"stages": [
            {"stage_key": REVIEW, "prompt": CUSTOM_REVIEW},
            {"stage_key": "polish", "prompt": "sharpen it"},
        ]})
        check("a request refused halfway through stores nothing at all",
              s.ctx.store.stage_prompt(rid, REVIEW) == shipped)
        check("an empty or missing 'stages' list is refused",
              "non-empty list" in expect_error("PUT", url, 400,
                                               {"stages": []})["error"])
        check("an entry with nothing to change is refused",
              "must carry" in expect_error("PUT", url, 400,
                                           {"stages": [{"stage_key": REVIEW}]})["error"])
        check("the stages that run no agent have no prompt to edit or reset",
              all("sends no prompt" in expect_error(
                      "PUT", url, 400,
                      {"stages": [{"stage_key": key, "prompt": "finish"}]})["error"]
                  and "no built-in prompt" in expect_error(
                      "POST", f"{url}/reset", 400, {"stage_key": key})["error"]
                  for key in (TEST, PR, DONE)))
        check("a stage edited twice is refused",
              "twice" in expect_error("PUT", url, 400, {"stages": [
                  {"stage_key": REVIEW, "prompt": CUSTOM_REVIEW},
                  {"stage_key": REVIEW, "prompt": CUSTOM_REVIEW}]})["error"])


def test_put_turns_only_the_optional_stage_off(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"

        detail = expect_error("PUT", url, 400,
                              {"stages": [{"stage_key": IMPLEMENT, "enabled": False}]})
        check("turning the implement stage off is refused, and says what is optional",
              "not optional" in detail["error"] and REVIEW in detail["error"], detail)
        check("so is turning a non-optional stage *on*",
              "not optional" in expect_error("PUT", url, 400,
                                             {"stages": [{"stage_key": TEST,
                                                          "enabled": True}]})["error"])
        check("'enabled' has to be a boolean",
              "boolean" in expect_error("PUT", url, 400,
                                        {"stages": [{"stage_key": REVIEW,
                                                     "enabled": "off"}]})["error"])

        resp = api_call("PUT", url, {"stages": [{"stage_key": REVIEW, "enabled": False}]})
        check("the optional stage does turn off",
              stage(resp["workflow"], REVIEW)["enabled"] is False, resp["workflow"])
        wf = api_call("GET", url)
        check("the node stays in the graph, only its switch changed",
              len(wf["stages"]) == 6 and REVIEW in {e["source"] for e in wf["edges"]},
              wf)
        check("the stored graph is still validatable, with the stage off",
              s.ctx.store.load_workflow(rid).validate() is None
              and s.ctx.store.load_workflow(rid).stage(REVIEW).enabled is False)
        check("turning it back on works",
              stage(api_call("PUT", url,
                             {"stages": [{"stage_key": REVIEW, "enabled": True}]})
                    ["workflow"], REVIEW)["enabled"] is True)


def test_put_refuses_reshaping_the_graph(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        shipped = s.ctx.store.stage_prompt(rid, REVIEW)
        bodies = [
            {"stages": [{"stage_key": REVIEW, "prompt": CUSTOM_REVIEW}],
             "edges": [{"source": TEST, "outcome": "pass", "target": PR}]},
            {"stages": [{"stage_key": REVIEW, "enabled": False}], "entry": FIX},
            {"terminal": REVIEW},
            {"add_stage": {"stage_key": "lint", "handler": "run_tests"}},
            {"remove_stage": REVIEW},
        ]
        for body in bodies:
            detail = expect_error("PUT", url, 400, body)
            named = sorted(k for k in body if k != "stages") or sorted(body)
            check(f"{named[0]} is refused as a graph edit",
                  "stage order/edges are not editable yet" in detail["error"], detail)
        check("a refused graph edit stores nothing",
              s.ctx.store.stage_prompt(rid, REVIEW) == shipped
              and stage(api_call("GET", url), REVIEW)["optional"] is True)
        check("a stage field the API does not edit is refused too",
              "unsupported field" in expect_error("PUT", url, 400,
                                                  {"stages": [{"stage_key": REVIEW,
                                                               "label": "Reviewer"}]})["error"])
        detail = expect_error("PUT", url, 400, {"entry": FIX})
        check("while a graph-edit refusal spells out what is editable, thinking included",
              "'prompt'" in detail["error"] and "'thinking' level" in detail["error"]
              and "'enabled' switch" in detail["error"], detail)


# ---------------------------------------------------------------------------
# POST /api/runs/{id}/workflow/reset refuses the same reshaping `PUT` refuses
# ---------------------------------------------------------------------------

def test_reset_refuses_reshaping_the_graph(tmp: Path) -> None:
    """A reset is an edit, so it is refused on the same grounds as one.

    The rule exists so a request is never half-applied: `PUT` refuses outright,
    and `POST …/workflow/reset` must answer the same way rather than reset the
    stage it understood and silently drop the `edges`/`entry`/`terminal`/
    `add_stage`/`remove_stage` it was also handed.
    """
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        api_call("PUT", url, {"stages": [{"stage_key": REVIEW, "prompt": CUSTOM_REVIEW}]})
        before = api_call("GET", url)

        bodies = [
            {"stage_key": REVIEW,
             "edges": [{"source": TEST, "outcome": "pass", "target": PR}]},
            {"stage_key": REVIEW, "entry": FIX},
            {"stage_key": REVIEW, "terminal": REVIEW},
            {"stage_key": REVIEW, "add_stage": {"stage_key": "lint", "handler": "run_tests"}},
            {"stage_key": REVIEW, "remove_stage": REVIEW},
            # A body that asks only to reshape: refused as a graph edit, before
            # the missing 'stage_key' it also has.
            {"remove_stage": REVIEW},
        ]
        for body in bodies:
            detail = expect_error("POST", f"{url}/reset", 400, body)
            named = sorted(k for k in body if k != "stage_key")
            check(f"reset refuses {named[0]} the way PUT does",
                  "stage order/edges are not editable yet" in detail["error"], detail)

        check("nothing was reset: the edited prompt is still saved",
              s.ctx.store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW,
              s.ctx.store.stage_prompt(rid, REVIEW)[:60])
        check("and nothing was reshaped: the graph is byte for byte what it was",
              api_call("GET", url) == before, api_call("GET", url))
        check("the stored graph is still the seeded one",
              s.ctx.store.load_workflow(rid) == default_workflow(),
              s.ctx.store.load_workflow(rid))
        check("a body that both reshapes and names an unknown stage is refused as a graph edit",
              "not editable yet" in expect_error(
                  "POST", f"{url}/reset", 400,
                  {"stage_key": "polish", "remove_stage": REVIEW})["error"])


# ---------------------------------------------------------------------------
# Every half of a workflow edit belongs to the run it was made for
# ---------------------------------------------------------------------------

#: Run B's own edit to the same stage: the same placeholder contract, text a test
#: can tell apart from run A's edit and from the shipped body.
CUSTOM_REVIEW_B = (
    "SELF-REVIEW {task_id}: {title}\n\n{description}\n\n"
    "BASE COMMIT: {base}\nTEST RESULTS: {test_output}\n\n"
    "Reject whatever the tests do not demonstrate.\n"
)


def test_two_runs_keep_their_own_prompts_and_their_own_graphs(tmp: Path) -> None:
    """Two runs parked at once: nothing one of them edits is the other's.

    `Store` seeds every run with its own copy of the stage graph, and
    `PUT /api/runs/{id}/workflow` saves a prompt body on *that run's* stage row
    (`workflow_stages.prompt_body`), falling back to the shipped template body only
    while the run has saved none. A prompt edit is therefore as much this run's
    business as a stage switch is — which is what a test with only one run could
    never tell. Both directions are checked: an edit must not reach a run that was
    already parked, a run created afterwards, or a run's own other stages; and a
    reset must undo one run's edit rather than the body everybody reads.
    """
    with served(tmp) as s:
        a = planned_run(s)
        wait_for_claim(s, a)
        b = planned_run(s)
        wait_for_claim(s, b)
        url_a, url_b = f"{s.base}/api/runs/{a}/workflow", f"{s.base}/api/runs/{b}/workflow"

        check("both runs hold a copy of the graph of their own",
              [st["stage_key"] for st in api_call("GET", url_a)["stages"]]
              == [st["stage_key"] for st in api_call("GET", url_b)["stages"]]
              and (len(api_call("GET", url_b)["stages"]),
                   len(api_call("GET", url_b)["edges"])) == (6, 8),
              api_call("GET", url_b))
        check("both start on the shipped bodies",
              all(stage(api_call("GET", url), key)["prompt"]
                  == prompts.DEFAULT_TEMPLATES[key]
                  for url in (url_a, url_b) for key in (IMPLEMENT, REVIEW)),
              stage(api_call("GET", url_b), REVIEW)["prompt"][:60])

        api_call("PUT", url_a, {"stages": [{"stage_key": REVIEW, "enabled": False}]})
        check("turning run A's self-review off leaves run B's on",
              stage(api_call("GET", url_b), REVIEW)["enabled"] is True
              and s.ctx.store.load_workflow(b).stage(REVIEW).enabled is True
              and s.ctx.store.load_workflow(a).stage(REVIEW).enabled is False,
              (stage(api_call("GET", url_a), REVIEW), stage(api_call("GET", url_b), REVIEW)))

        api_call("PUT", url_a, {"stages": [{"stage_key": REVIEW, "prompt": CUSTOM_REVIEW}]})
        check("run A reports the body it saved",
              stage(api_call("GET", url_a), REVIEW)["prompt"] == CUSTOM_REVIEW
              and s.ctx.store.stage_prompt(a, REVIEW) == CUSTOM_REVIEW,
              stage(api_call("GET", url_a), REVIEW)["prompt"][:60])
        check("run B still reads the shipped body: run A's edit did not become its prompt",
              stage(api_call("GET", url_b), REVIEW)["prompt"]
              == prompts.DEFAULT_TEMPLATES[REVIEW]
              and s.ctx.store.stage_prompt(b, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW],
              s.ctx.store.stage_prompt(b, REVIEW)[:60])
        check("what run B would reset to is the shipped body as well",
              stage(api_call("GET", url_b), REVIEW)["default_prompt"]
              == prompts.DEFAULT_TEMPLATES[REVIEW],
              stage(api_call("GET", url_b), REVIEW)["default_prompt"][:60])
        check("run B's stage switch stayed its own through all of that",
              stage(api_call("GET", url_b), REVIEW)["enabled"] is True
              and stage(api_call("GET", url_a), REVIEW)["enabled"] is False,
              (stage(api_call("GET", url_a), REVIEW), stage(api_call("GET", url_b), REVIEW)))

        api_call("PUT", url_b, {"stages": [{"stage_key": REVIEW, "prompt": CUSTOM_REVIEW_B}]})
        check("each run holds a copy of its own, not two names for one body",
              s.ctx.store.stage_prompt(a, REVIEW) == CUSTOM_REVIEW
              and s.ctx.store.stage_prompt(b, REVIEW) == CUSTOM_REVIEW_B,
              [s.ctx.store.stage_prompt(r, REVIEW)[:40] for r in (a, b)])
        check("the stage neither run edited is still the shipped body for both",
              all(s.ctx.store.stage_prompt(r, IMPLEMENT)
                  == prompts.DEFAULT_TEMPLATES[IMPLEMENT] for r in (a, b)),
              [s.ctx.store.stage_prompt(r, IMPLEMENT)[:40] for r in (a, b)])

        check("a reset through run B puts the shipped body back for run B alone",
              stage(api_call("POST", f"{url_b}/reset", {"stage_key": REVIEW})["workflow"],
                    REVIEW)["prompt"] == prompts.DEFAULT_TEMPLATES[REVIEW]
              and s.ctx.store.stage_prompt(a, REVIEW) == CUSTOM_REVIEW,
              s.ctx.store.stage_prompt(a, REVIEW)[:60])

        api_call("PUT", url_a, {"stages": [{"stage_key": FIX, "thinking": "high"}]})
        check("a level is as much one run's business as a prompt is: run B kept the default",
              stage(api_call("GET", url_a), FIX)["thinking"] == "high"
              and s.ctx.store.load_workflow(a).stage(FIX).thinking == "high"
              and stage(api_call("GET", url_b), FIX)["thinking"] == DEFAULT_THINKING
              and s.ctx.store.load_workflow(b).stage(FIX).thinking == DEFAULT_THINKING,
              (stage(api_call("GET", url_a), FIX)["thinking"],
               stage(api_call("GET", url_b), FIX)["thinking"]))

        c = planned_run(s)  # created after every edit above, on the same repo
        check("a run created afterwards gets the shipped body, so the edits never "
              "landed in the template row runs share",
              stage(api_call("GET", f"{s.base}/api/runs/{c}/workflow"), REVIEW)["prompt"]
              == prompts.DEFAULT_TEMPLATES[REVIEW]
              and s.ctx.store.stage_prompt(c, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW],
              s.ctx.store.stage_prompt(c, REVIEW)[:60])
        check("...and it gets the default level too, so they never landed in a stage row either",
              all(st["thinking"] == DEFAULT_THINKING
                  for st in api_call("GET", f"{s.base}/api/runs/{c}/workflow")["stages"]),
              [st["thinking"] for st in api_call("GET", f"{s.base}/api/runs/{c}/workflow")["stages"]])
        check("and run A is still the only one holding its edit",
              s.ctx.store.stage_prompt(a, REVIEW) == CUSTOM_REVIEW,
              s.ctx.store.stage_prompt(a, REVIEW)[:60])


# ---------------------------------------------------------------------------
# The edited graph is what the run (and a retry) walks
# ---------------------------------------------------------------------------

def test_approved_run_walks_the_edited_graph(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        api_call("PUT", f"{s.base}/api/runs/{rid}/workflow",
                 {"stages": [{"stage_key": REVIEW, "enabled": False}]})
        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        check("with self-review switched off the run still finished",
              run["status"] == "awaiting_acceptance"
              and run["tasks"][0]["status"] == "done", run)

        stages = [step["stage"] for step in
                  api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
        check("no self-review ran: the graph's review node was skipped",
              stages == [IMPLEMENT, TEST, PR], stages)
        check("the reviewer agent was never called", not s.stub.review_prompts,
              s.stub.review_prompts)
        saved = State.load(Config(repo=s.repo, base_branch="main").state_path)
        check("state.json carries the edited graph _worker handed to the engine",
              saved is not None
              and Workflow.from_dict(saved.workflow).stage(REVIEW).enabled is False,
              saved.workflow if saved else None)
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


def test_edited_thinking_level_is_what_the_run_asks_its_agent_for(tmp: Path) -> None:
    """The level a stage was edited to is the ``--thinking`` flag its agent call carried.

    The whole point of editing a level over the API is the run that gets approved:
    `web._workflow_graph` carries the stored `workflow_stages.thinking` column into
    the graph `_worker` hands `engine.run`, `runner` hands that stage's
    `Stage.thinking` to `run_agent(thinking=…)`, and `agent._build_cmd` turns it
    into the flag on the argv. The stub agent records that argv (the
    `tests/workflow_runner_test.py` pattern), so what is asserted is the flag each
    call asked for — per stage, and not the level `cfg.thinking` seeded the graph
    with. Two stages are edited and one of them (`fix`) is a stage this run never
    reaches, because the stub repo's tests are green: its level is seen in the
    approved graph instead, which is the other half of what a stored level is for.
    """
    with served(tmp) as s:
        rid = planned_run(s)
        api_call("PUT", f"{s.base}/api/runs/{rid}/workflow", {"stages": [
            {"stage_key": REVIEW, "thinking": "high"},
            {"stage_key": FIX, "thinking": "off"},
        ]})
        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        check("the run whose stages were edited finished",
              run["status"] == "awaiting_acceptance"
              and run["tasks"][0]["status"] == "done", run)
        check("the run's agent stages ran, the edited one included",
              [step["stage"] for step in
               api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
              == [IMPLEMENT, TEST, REVIEW, PR], run)

        levels = s.stub.levels()
        check("the edited stage asked pi for the level it was edited to",
              levels.get(REVIEW) == ["high"], (levels, s.stub.argv))
        check("while the agent stage nobody edited still ran at the level it was seeded with",
              levels.get(IMPLEMENT) == [DEFAULT_THINKING], (levels, s.stub.argv))
        check("which is a --thinking flag on the argv each call was built from",
              all("--thinking" in argv for _, argv in s.stub.argv), s.stub.argv)

        saved = State.load(Config(repo=s.repo, base_branch="main").state_path)
        graph = Workflow.from_dict(saved.workflow) if saved else None
        check("state.json holds the graph the run was approved with, levels included",
              saved is not None
              and graph.stage(REVIEW).thinking == "high"
              and graph.stage(FIX).thinking == "off"
              and graph.stage(IMPLEMENT).thinking == DEFAULT_THINKING,
              saved.workflow if saved else None)
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


def test_toggle_off_survives_plan_edits_and_approval(tmp: Path) -> None:
    """A toggled stage stays toggled until the run that was approved with it runs.

    `PUT /api/runs/{id}/workflow` writes one column — `workflow_stages.enabled` —
    and everything between that write and the run is a reader of it: `_update_plan`
    (which rewrites the task list and must not re-seed the graph on the way),
    `_approve` (which re-reads the *stored* run row rather than whatever a browser
    posted), `_worker` (which hands the stored graph to the engine) and
    `_build_cfg`'s `self_review`, the flag that seeds a default graph in
    `planner.build_state` / `engine._apply_workflow` and so the one place a stored
    workflow could still be overridden by a Config.
    """
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        api_call("PUT", url, {"stages": [{"stage_key": REVIEW, "enabled": False}]})

        wf = api_call("GET", url)
        check("GET reports the review stage as not enabled",
              stage(wf, REVIEW)["enabled"] is False, wf["stages"])
        check("...in the stored column it reports from, which is 0",
              raw_stage_flags(s.ctx.store, rid)[REVIEW] == 0,
              raw_stage_flags(s.ctx.store, rid))

        api_call("PUT", f"{s.base}/api/runs/{rid}/plan", {
            "tasks": [{"task_id": 1, "title": "add subtract",
                       "description": "subtract(a, b), plus a test for it"}],
            "test_cmd": "true"})
        after_plan = api_call("GET", url)
        check("editing the plan does not hand the run a fresh pipeline",
              after_plan == wf, [stage(after_plan, REVIEW)["enabled"]])
        check("the stored graph still has the stage off",
              s.ctx.store.load_workflow(rid).stage(REVIEW).enabled is False,
              s.ctx.store.load_workflow(rid).stage(REVIEW))

        params = api_call("GET", f"{s.base}/api/runs/{rid}")["params"]
        cfg = _build_cfg({**params, "repo": str(s.repo)}, s.ctx.store.get_workflow(rid))
        check("_build_cfg reads self_review off the stored workflow",
              cfg.self_review is False, cfg.self_review)
        check("so the pipeline a self_review-off Config seeds has no review stage "
              "either — the web run and a CLI run off by flag describe the same loop",
              REVIEW not in default_workflow(self_review=cfg.self_review).stages,
              sorted(default_workflow(self_review=cfg.self_review).stages))
        check("while a run with no stored graph keeps Config's own default",
              _build_cfg({"repo": str(s.repo)}).self_review is True)

        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        check("the edited plan is what got approved",
              run["status"] == "awaiting_acceptance"
              and run["tasks"][0]["title"] == "add subtract", run["tasks"])

        stages = [step["stage"] for step in
                  api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
        check("the approved run ran implement/test/pr, in that order",
              stages == [IMPLEMENT, TEST, PR], stages)
        recorded = [step["stage"] for step in s.ctx.store.get_steps(rid)]
        check("its recorded step rows hold no review row either",
              recorded == [IMPLEMENT, TEST, PR], recorded)
        check("the reviewer agent was never called", not s.stub.review_prompts,
              s.stub.review_prompts)

        saved = State.load(Config(repo=s.repo, base_branch="main").state_path)
        check("the approved run wrote a state file", saved is not None, saved)
        graph = Workflow.from_dict(saved.workflow)
        check("state.json holds the graph the run was approved with, review off",
              saved is not None and graph.stage(REVIEW).enabled is False,
              saved.workflow if saved else None)
        check("and a Config built from that graph is off too, so a retry cannot "
              "re-derive a stage the user removed",
              _build_cfg({**params, "repo": str(s.repo)}, saved.workflow).self_review
              is False)
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


def test_toggling_the_stage_back_on_puts_it_back_in_the_run(tmp: Path) -> None:
    """The switch is two-way all the way down to the run that gets approved.

    The same `PUT …/workflow` that turns self-review off turns it back on: one
    stage entry, `enabled: true`, writing the stored column back to 1. That is
    the direction a UI can strand a user in (a checkbox left `disabled` after a
    successful toggle is a switch that only flips one way), so it is checked here
    end to end as well as in `tests/workflow_canvas_test.js`: the run approved
    after the way back *on* really does call the reviewer again.
    """
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        api_call("PUT", url, {"stages": [{"stage_key": REVIEW, "enabled": False}]})
        check("the stage starts off",
              s.ctx.store.load_workflow(rid).stage(REVIEW).enabled is False,
              raw_stage_flags(s.ctx.store, rid))

        api_call("PUT", url, {"stages": [{"stage_key": REVIEW, "enabled": True}]})
        wf = api_call("GET", url)
        check("the same PUT turns it back on",
              stage(wf, REVIEW)["enabled"] is True, wf["stages"])
        check("...by writing the stored column back to 1",
              raw_stage_flags(s.ctx.store, rid)[REVIEW] == 1,
              raw_stage_flags(s.ctx.store, rid))
        check("and every stage of the shipped pipeline is enabled again",
              all(stage(wf, k)["enabled"] for k in
                  (IMPLEMENT, TEST, REVIEW, PR, FIX, DONE)),
              [stage(wf, k)["enabled"] for k in (IMPLEMENT, TEST, REVIEW, PR, FIX, DONE)])

        params = api_call("GET", f"{s.base}/api/runs/{rid}")["params"]
        cfg = _build_cfg({**params, "repo": str(s.repo)}, s.ctx.store.get_workflow(rid))
        check("so the Config _worker builds says self-review again",
              cfg.self_review is True, cfg.self_review)

        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        check("the run approved after the way back on finished",
              run["status"] == "awaiting_acceptance", run["status"])

        stages = [step["stage"] for step in
                  api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
        check("the review stage it was switched back on for really ran",
              stages == [IMPLEMENT, TEST, REVIEW, PR], stages)
        check("which is to say the reviewer agent was called",
              len(s.stub.review_prompts) == 1, s.stub.review_prompts)

        saved = State.load(Config(repo=s.repo, base_branch="main").state_path)
        check("state.json holds the graph with review back in it",
              saved is not None and Workflow.from_dict(saved.workflow)
              .stage(REVIEW).enabled is True, saved.workflow if saved else None)
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


def test_retry_reuses_the_stored_workflow(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        s.tests["fail"] = True  # the only failing gate is the test stage
        api_call("PUT", f"{s.base}/api/runs/{rid}/workflow",
                 {"stages": [{"stage_key": REVIEW, "enabled": False}]})
        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status", {"failed", "error"})
        check("the run failed on the red test stage", run["status"] == "failed", run)
        check("and never reached the review stage",
              [step["stage"] for step in
               api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
              == [IMPLEMENT, TEST, FIX, TEST], run)

        # A retry re-enters through the stored workflow, not a fresh default one.
        s.tests["fail"] = False
        api_call("POST", f"{s.base}/api/runs/{rid}/retry/1")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        check("the retried task finished", run["status"] == "awaiting_acceptance"
              and run["tasks"][0]["status"] == "done", run)
        stages = [step["stage"] for step in
                  api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
        check("the retry still ran no self-review", REVIEW not in stages, stages)
        check("the retry walked test -> pr straight from the green test",
              stages[-3:] == [IMPLEMENT, TEST, PR], stages)
        check("the reviewer agent was never called", not s.stub.review_prompts,
              s.stub.review_prompts)
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


def test_workflow_edits_close_once_the_run_leaves_approval(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"

        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        check("the run executed rather than staying under review",
              run["status"] == "awaiting_acceptance", run)

        for detail in (expect_error("PUT", url, 409,
                                    {"stages": [{"stage_key": REVIEW,
                                                 "prompt": CUSTOM_REVIEW}]}),
                       expect_error("POST", f"{url}/reset", 409,
                                    {"stage_key": REVIEW})):
            check("an edit after approval is refused in the plan-edit wording",
                  detail["error"] == "the workflow can only be edited while "
                                     "the run is awaiting approval", detail)
        check("the prompt stayed as approved",
              s.ctx.store.stage_prompt(rid, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW])
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


def test_workflow_endpoints_answer_over_http2_too(tmp: Path) -> None:
    """The web API serves HTTP/1.1 and cleartext HTTP/2 on one port; the new
    routes are dispatch-level, so both protocols must reach them."""
    if not _H2:
        print("skipping HTTP/2 check (h2 not installed)")
        return
    import socket

    from tests.http2_smoke import H2Client

    with served(tmp) as s:
        rid = planned_run(s)
        cl = H2Client(socket.create_connection(("127.0.0.1", s.port), timeout=10))
        try:
            status, headers, body = cl.request("GET", f"/api/runs/{rid}/workflow")
            check("GET /workflow answers over h2c",
                  status == 200
                  and headers.get("content-type") == "application/json"
                  and len(json.loads(body)["stages"]) == 6, body)

            status, _, body = cl.request(
                "PUT", f"/api/runs/{rid}/workflow",
                json.dumps({"stages": [{"stage_key": REVIEW,
                                        "prompt": CUSTOM_REVIEW}]}).encode())
            check("PUT /workflow answers over h2c with the edited body",
                  status == 200
                  and stage(json.loads(body)["workflow"], REVIEW)["prompt"]
                  == CUSTOM_REVIEW, body)

            status, _, body = cl.request(
                "POST", f"/api/runs/{rid}/workflow/reset",
                json.dumps({"stage_key": REVIEW}).encode())
            check("POST /workflow/reset answers over h2c",
                  status == 200
                  and stage(json.loads(body)["workflow"], REVIEW)["prompt"]
                  == prompts.DEFAULT_TEMPLATES[REVIEW], body)

            status, _, body = cl.request(
                "PUT", f"/api/runs/{rid}/workflow",
                json.dumps({"stages": [{"stage_key": REVIEW,
                                        "enabled": False}],
                            "edges": []}).encode())
            check("the same refusals hold over h2c",
                  status == 400
                  and "not editable yet" in json.loads(body)["error"], body)
        finally:
            cl.sock.close()
        check("the h2c edits are the run's stored edits",
              stage(api_call("GET", f"{s.base}/api/runs/{rid}/workflow"), REVIEW)["prompt"]
              == prompts.DEFAULT_TEMPLATES[REVIEW])


# ---------------------------------------------------------------------------

def main() -> int:
    for fn in (
        test_get_workflow_reports_the_seeded_graph,
        test_get_workflow_reports_thinking_levels_from_the_runs_model,
        test_get_workflow_answers_a_run_that_left_approval,
        test_put_prompt_saves_and_streams_the_update,
        test_put_edits_several_stages_at_once,
        test_put_thinking_edits_one_stages_level,
        test_put_refuses_an_unknown_thinking_level,
        test_reset_puts_the_builtin_prompt_back,
        test_put_refuses_a_prompt_that_drops_a_placeholder,
        test_put_turns_only_the_optional_stage_off,
        test_put_refuses_reshaping_the_graph,
        test_reset_refuses_reshaping_the_graph,
        test_two_runs_keep_their_own_prompts_and_their_own_graphs,
        test_approved_run_walks_the_edited_graph,
        test_edited_thinking_level_is_what_the_run_asks_its_agent_for,
        test_toggle_off_survives_plan_edits_and_approval,
        test_toggling_the_stage_back_on_puts_it_back_in_the_run,
        test_retry_reuses_the_stored_workflow,
        test_workflow_edits_close_once_the_run_leaves_approval,
        test_workflow_endpoints_answer_over_http2_too,
    ):
        with tempfile.TemporaryDirectory(prefix="slop-churner-workflow-api-") as d:
            fn(Path(d))
    print("\nWORKFLOW API TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
