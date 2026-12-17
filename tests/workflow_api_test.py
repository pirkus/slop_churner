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
  restore — answers 404 for an unknown run, and answers a *parked* run just as
  happily as one awaiting approval;
* a valid `PUT` saves a custom review prompt (a later `GET` reports it, the
  store says so directly) and publishes `workflow_updated` on the SSE stream so
  open UIs refresh;
* a `PUT` is refused — before anything is stored — when a prompt drops one of
  that stage's `prompts.REQUIRED_PLACEHOLDERS` (the message names the missing
  placeholders), when it turns a non-optional stage on or off, when it mixes a
  graph operation with `stages` field edits, when it carries `edges` (a bulk edge
  replacement this API does not do), or when it names a stage the run does not have;
* `PUT` also *reshapes* the graph, one operation per request: `add_stage` splices
  a stage into one of the run's transitions (the store supplies its `pass` edge on
  and its `fail` edge back to `fix`) or lands one in front of a stage with `before` —
  which takes over every transition that led to that stage, and in front of the first
  stage makes the new one the stage the run starts at (`remove_stage` on it hands the
  start back) — `remove_stage` takes out a stage the run
  added, and `set_edge` / `remove_edge` re-aim the graph —
  each answered with the whole updated workflow, published as `workflow_updated`,
  and each checked by `Workflow.validate()` plus the store's own rules first: a
  handler the runner does not implement, a command stage with no command, a
  duplicate or malformed key, an edge aimed at a stage the run lacks, unlinking the
  only way out of a green test, an added stage told both a transition to split and a
  stage to precede — all 400s naming the rule, and none of them
  storing any part of what they asked for;
* `entry` and `terminal` are refused as per-run settings outright: the stage an
  iteration starts at has no way in and the stage a task is finished at is where the
  walk ends, so re-declaring either strands stages the run may not delete — the
  refusal names `before`, `remove_stage` and `set_edge` as what moves the ends of a
  pipeline instead;
* `remove_stage` refuses a stage every pipeline ships ("not optional", naming what
  can go), takes a stage the run added out and puts the transition it interrupted
  back together, and takes the shipped-but-optional `review` stage out for good —
  which leaves `test --pass--> pr` and a graph the store still validates;
* a stage's *label* is editable through a stage entry (`{"stages": [{"stage_key": …,
  "label": …}]}`) while its `stage_key` is not: the rename leaves the graph, the edges
  and the saved prompt exactly as they were, refuses a label of nothing in the words
  the store refuses it in (the key is what history is filed under), and refuses a stage
  entry carrying a field that is not `prompt`/`enabled`/label rather than applying the
  half it understood;
* a stage one run added is that run's alone: a second parked run's graph, and a run
  created afterwards, are still the seeded six stages and eight edges — and the
  approved run of the reshaped one *walks* the stage the user added, step row and
  all, with `state.json` holding the graph `_worker` was handed;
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
* a prompt `PUT` stores is what the approved run's agent is actually *sent*, not only
  what `GET` reports: the review stage of a run whose body was edited carries the edit
  into the reviewer's prompt — with the task and the test stage's own output still
  filled into it — and the run still records the review verdict like any other;
* `POST …/workflow/reset` puts the shipped text back, refuses the graph keys with a
  message naming the endpoint that does reshape, and both edits are 409 once the run
  leaves `awaiting_approval`;
* two runs parked at once keep their own copy of everything these endpoints
  edit: each has its own graph (toggling one run's self-review leaves the
  other's on) and its own saved prompt bodies — a `PUT` on one run leaves the
  other, the stage it did not name, and a run created afterwards on the shipped
  text, and a reset through one run undoes that run's edit only;
* all of it over the same port's cleartext HTTP/2 as over HTTP/1.1, since the
  routes are dispatch-level (`tests/http2_smoke.py`'s h2c client).

Run:  python3 -m pytest -q tests/workflow_api_test.py
      python3 tests/workflow_api_test.py
"""
from __future__ import annotations

import json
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
    DONE,
    FIX,
    IMPLEMENT,
    PR,
    REVIEW,
    TEST,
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

    stub = smoke.StubAgent()
    tests = {"fail": False}

    def fake_tests(*_args, **_kw):
        if tests["fail"]:
            return runner.StageResult(False, "AssertionError: subtract missing", 1)
        return runner.StageResult(True, "2 passed", 0)

    real = (agent.list_models, planner.run_agent, runner.run_agent, runner.run_tests)
    agent.list_models = lambda *_args: ["stub-model"]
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
        (agent.list_models, planner.run_agent,
         runner.run_agent, runner.run_tests) = real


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


def planned_run(s: SimpleNamespace) -> int:
    """Create a run over HTTP and wait until it parks in 'awaiting_approval'."""
    rid = api_call("POST", f"{s.base}/api/runs", {
        "prompt": "add a subtract function",
        "repo": str(s.repo),
        "base": "main",
        "test_cmd": "true",
        "max_iterations": 2,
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
    """The API's answer rebuilt as a live `Workflow` (validatable, walkable).

    ``gate``/``command`` cross over because they are what a stage *is* — the runner
    picks a stage's handler from them. ``prompt``/``default_prompt`` do not, because
    what the API reports there is the body a stage *sends* (this run's edit, or the
    shipped body it falls back to), while `Stage.prompt` is only the edit: NULL for a
    stage whose run saved none, which is what `web._workflow_graph` hands the runner
    and what `default_workflow()` builds.
    """
    return Workflow.from_dict({
        "entry": wf["entry"],
        "terminal": wf["terminal"],
        "stages": {
            s["stage_key"]: {"key": s["stage_key"], "label": s["label"],
                             "handler": s["handler"], "template_key": s["template_key"],
                             "optional": s["optional"], "enabled": s["enabled"],
                             "gate": s["gate"], "command": s["command"]}
            for s in wf["stages"]
        },
        "edges": wf["edges"],
    })


def graph_shape(wf: Workflow) -> dict:
    """`to_dict()` without the prompt bodies, i.e. the graph's shape alone.

    "The graph is still the seeded one" is a claim about stages, edges, entry and
    terminal. Prompt bodies travel *inside* the graph object (`Stage.prompt`, so a
    resumed run sends what its own record says) without being part of that shape, so
    a stored graph and `default_workflow()` can differ in edited text and still be
    the same pipeline.
    """
    payload = wf.to_dict()
    for stage in payload["stages"].values():
        stage["prompt"] = None
    return payload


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


def test_reset_puts_the_builtin_prompt_back(tmp: Path) -> None:
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        api_call("PUT", url, {"stages": [{"stage_key": REVIEW, "prompt": CUSTOM_REVIEW}]})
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


def test_put_adds_a_stage_to_one_run_and_no_other(tmp: Path) -> None:
    """A stage inserted into one run's pipeline, over HTTP, is that run's alone."""
    with served(tmp) as s:
        rid = planned_run(s)
        other = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        before_prompt = stage(api_call("GET", url), REVIEW)["prompt"]

        answered: dict[str, dict] = {}

        def add() -> None:
            answered["resp"] = api_call("PUT", url, {"add_stage": {
                "stage_key": "lint", "source": TEST, "label": "Lint gate",
                "handler": "run_command", "command": "ruff check ."}})

        seen, add_done = collect_sse(s, rid, "workflow_updated", add)
        add_done.join(timeout=10)
        wf = answered["resp"]["workflow"]

        check("the new stage is a stage of this run's graph",
              stage(wf, "lint")["label"] == "Lint gate"
              and stage(wf, "lint")["handler"] == "run_command"
              and stage(wf, "lint")["command"] == "ruff check ."
              and stage(wf, "lint")["gate"] == "none",
              stage(wf, "lint"))
        check("a stage the run added is one the run can take away",
              stage(wf, "lint")["optional"] is True
              and stage(wf, "lint")["is_default"] is False, stage(wf, "lint"))
        check("and the stage every pipeline ships is marked as one",
              stage(wf, REVIEW)["is_default"] is True, stage(wf, REVIEW))

        def edge(source: str, outcome: str) -> str | None:
            row = next((e for e in wf["edges"]
                        if e["source"] == source and e["outcome"] == outcome), None)
            return row and row["target"]

        check("the transition it was spliced into now leads to it",
              edge(TEST, "pass") == "lint", wf["edges"])
        check("it leads on to what the transition led to, and back to fix when it fails",
              edge("lint", "pass") == REVIEW and edge("lint", "fail") == FIX, wf["edges"])
        stored = s.ctx.store.get_workflow(rid)
        check("the graph the answer carries is the one the store has",
              [(s2["stage_key"], s2["handler"], s2["gate"], s2["command"], s2["optional"])
               for s2 in wf["stages"]]
              == [(s2["stage_key"], s2["handler"], s2["gate"], s2["command"], s2["optional"])
                  for s2 in stored["stages"]]
              and wf["edges"] == stored["edges"],
              [(s2["stage_key"], s2["handler"]) for s2 in stored["stages"]])
        check("the event says the same graph the answer did",
              next(e for e in seen if e["name"] == "workflow_updated")["data"] == wf,
              [e["name"] for e in seen])
        check("a stage the run added sits after the stage it was spliced onto",
              stage(wf, "lint")["position"] == stage(wf, TEST)["position"] + 1,
              [(s2["stage_key"], s2["position"]) for s2 in wf["stages"]])

        check("the other run parked next to it was not touched",
              graph_shape(s.ctx.store.load_workflow(other))
              == graph_shape(default_workflow()),
              s.ctx.store.stage_keys(other))
        check("and its own GET still answers the shipped six stages",
              len(api_call("GET", f"{s.base}/api/runs/{other}/workflow")["stages"]) == 6)

        check("the seeded graph is still the shape a brand new run gets",
              graph_shape(s.ctx.store.load_workflow(api_call("POST", f"{s.base}/api/runs", {
                  "prompt": "add a multiply function", "repo": str(s.repo), "base": "main",
                  "test_cmd": "true", "max_iterations": 2})["run_id"]))
              == graph_shape(default_workflow()))


def test_put_removes_a_stage_the_run_added(tmp: Path) -> None:
    """Removing a stage is the splice undone, and only for a stage a run added."""
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        api_call("PUT", url, {"add_stage": {
            "stage_key": "lint", "source": TEST, "handler": "run_command",
            "command": "ruff check ."}})

        wf = api_call("PUT", url, {"remove_stage": "lint"})["workflow"]
        check("the stage is gone and the transition it interrupted is whole again",
              "lint" not in {s2["stage_key"] for s2 in wf["stages"]}
              and next(e for e in wf["edges"]
                       if e["source"] == TEST and e["outcome"] == "pass")["target"] == REVIEW,
              wf["edges"])
        check("the graph is byte for byte the one the run was seeded with",
              graph_shape(s.ctx.store.load_workflow(rid))
              == graph_shape(default_workflow()), s.ctx.store.load_workflow(rid))

        detail = expect_error("PUT", url, 400, {"remove_stage": IMPLEMENT})
        check("a stage every pipeline ships cannot be removed, and says what can",
              "not optional" in detail["error"] and "review" in detail["error"], detail)
        check("the refusal left the pipeline alone",
              graph_shape(s.ctx.store.load_workflow(rid))
              == graph_shape(default_workflow()), s.ctx.store.load_workflow(rid))

        # The shipped review stage is the optional one: taking it out is the graph
        # form of what its `enabled` switch does per run.
        wf = api_call("PUT", url, {"remove_stage": REVIEW})["workflow"]
        check("the optional shipped stage can be taken out",
              REVIEW not in {s2["stage_key"] for s2 in wf["stages"]}, wf["stages"])
        check("a green test now leads straight to the PR stage",
              next(e for e in wf["edges"]
                   if e["source"] == TEST and e["outcome"] == "pass")["target"] == PR,
              wf["edges"])
        check("and what remains is a pipeline the runner can walk",
              s.ctx.store.load_workflow(rid).validate() is None,
              s.ctx.store.load_workflow(rid))


def test_put_inserts_a_stage_at_the_front_of_the_pipeline(tmp: Path) -> None:
    """``before`` is how a run adds a stage before everything else."""
    with served(tmp) as s:
        rid = planned_run(s)
        other = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"

        wf = api_call("PUT", url, {"add_stage": {
            "stage_key": "triage", "before": IMPLEMENT, "label": "Triage",
            "handler": "run_agent", "template_key": "review"}})["workflow"]

        def edge(source: str, outcome: str) -> str | None:
            row = next((e for e in wf["edges"]
                        if e["source"] == source and e["outcome"] == outcome), None)
            return row and row["target"]

        check("the stage the run put in front is the stage the run starts at",
              wf["entry"] == "triage", wf["entry"])
        check("it leads on to the stage it preceded", edge("triage", "pass") == IMPLEMENT,
              wf["edges"])
        check("and the stage it preceded now states where its failure goes, which is "
              "where the runner already sent it",
              edge(IMPLEMENT, "fail") == FIX, wf["edges"])
        check("it is first in the order the walk takes",
              stage(wf, "triage")["position"] == 0
              and stage(wf, IMPLEMENT)["position"] == 1,
              [(s2["stage_key"], s2["position"]) for s2 in wf["stages"]])
        check("a stage the run added at the front is still one the run can take away",
              stage(wf, "triage")["optional"] is True
              and stage(wf, "triage")["is_default"] is False, stage(wf, "triage"))
        check("with an instruction body of its own to edit",
              "{task_id}" in stage(wf, "triage")["prompt"]
              and stage(wf, "triage")["template_key"] == "review",
              stage(wf, "triage")["prompt"][:60])
        check("the graph the store holds validates",
              s.ctx.store.load_workflow(rid).validate() is None,
              s.ctx.store.load_workflow(rid))
        check("the run parked next to it still starts at implement",
              api_call("GET", f"{s.base}/api/runs/{other}/workflow")["entry"]
              == IMPLEMENT)

        back = api_call("PUT", url, {"remove_stage": "triage"})["workflow"]
        check("taking the front stage out hands the start back to the stage it led to",
              back["entry"] == IMPLEMENT and "triage" not in
              {s2["stage_key"] for s2 in back["stages"]}, back["entry"])
        check("with nothing left pointing at the stage that went",
              not [e for e in back["edges"] if "triage" in (e["source"], e["target"])],
              back["edges"])
        check("and a pipeline the runner can still walk",
              s.ctx.store.load_workflow(rid).validate() is None,
              s.ctx.store.load_workflow(rid))


def test_put_renames_a_stage_without_renaming_its_key(tmp: Path) -> None:
    """The name on the node is editable; the key history is filed under is not."""
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        api_call("PUT", url, {"add_stage": {
            "stage_key": "lint", "source": TEST, "handler": "run_command",
            "command": "ruff check ."}})
        before = api_call("GET", url)

        wf = api_call("PUT", url, {"stages": [
            {"stage_key": REVIEW, "label": "Security pass"},
            {"stage_key": "lint", "label": "Ruff + bandit"}]})["workflow"]
        check("both stages carry the new names", stage(wf, REVIEW)["label"] == "Security pass"
              and stage(wf, "lint")["label"] == "Ruff + bandit",
              [(s2["stage_key"], s2["label"]) for s2 in wf["stages"]])
        check("the keys they are filed under are the keys they were",
              [s2["stage_key"] for s2 in wf["stages"]] == [s2["stage_key"]
                                                           for s2 in before["stages"]],
              [s2["stage_key"] for s2 in wf["stages"]])
        check("renaming moved nothing in the graph and edited no prompt",
              [(e["source"], e["outcome"], e["target"]) for e in wf["edges"]]
              == [(e["source"], e["outcome"], e["target"]) for e in before["edges"]]
              and stage(wf, "lint")["prompt"] == stage(before, "lint")["prompt"],
              wf["edges"])
        check("the name is stored, not applied on the way out",
              s.ctx.store.get_workflow(rid)["stages"][0]["label"]
              == wf["stages"][0]["label"], s.ctx.store.get_workflow(rid)["stages"][0])

        detail = expect_error("PUT", url, 400, {"stages": [{"stage_key": REVIEW,
                                                            "label": "   "}]})
        check("a stage renamed to nothing is refused, saying what the label is for",
              "renamed to nothing" in detail["error"]
              and "filed under" in detail["error"], detail)
        detail = expect_error("PUT", url, 400, {"stages": [{"stage_key": REVIEW,
                                                            "label": "x" * 300}]})
        check("a label too long for a stage node is refused with the cap named",
              "characters long" in detail["error"] and "120" in detail["error"], detail)
        detail = expect_error("PUT", url, 400, {"stages": [{"stage_key": REVIEW,
                                                            "stage_key_alias": "x"}]})
        check("and a stage entry carrying a field that is not prompt/enabled/label "
              "is refused rather than half-applied", "unsupported" in detail["error"],
              detail)
        check("neither refusal changed a name",
              [s2["label"] for s2 in api_call("GET", url)["stages"]]
              == [s2["label"] for s2 in wf["stages"]],
              [s2["label"] for s2 in api_call("GET", url)["stages"]])


def test_put_reaims_one_transition_of_the_graph(tmp: Path) -> None:
    """`set_edge` moves where one stage's outcome leads, and nothing else."""
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"

        def edge(source: str, outcome: str) -> str | None:
            row = next((e for e in wf["edges"]
                        if e["source"] == source and e["outcome"] == outcome), None)
            return row and row["target"]

        wf = api_call("PUT", url,
                      {"set_edge": {"source": FIX, "outcome": "pass",
                                    "target": REVIEW}})["workflow"]
        check("the repair stage now leads to the reviewer instead of back to the tests",
              edge(FIX, "pass") == REVIEW, wf["edges"])
        check("re-aiming is not adding: it is still the one way out of that stage",
              sum(1 for e in wf["edges"] if e["source"] == FIX and e["outcome"] == "pass") == 1,
              wf["edges"])
        check("no other transition moved",
              edge(TEST, "pass") == REVIEW and edge(TEST, "fail") == FIX
              and edge(PR, "pass") == DONE and edge(REVIEW, "fail") == FIX, wf["edges"])
        check("the stage set is untouched — only a link changed",
              [st["stage_key"] for st in wf["stages"]]
              == [IMPLEMENT, TEST, REVIEW, FIX, PR, DONE],
              [st["stage_key"] for st in wf["stages"]])
        check("and what the store holds is still a pipeline the runner can walk",
              s.ctx.store.load_workflow(rid).validate() is None,
              s.ctx.store.load_workflow(rid))

        api_call("PUT", url, {"set_edge": {"source": FIX, "outcome": "pass", "target": TEST}})
        check("the same call puts it back: the graph is byte for byte the seeded one again",
              graph_shape(s.ctx.store.load_workflow(rid))
              == graph_shape(default_workflow()), s.ctx.store.load_workflow(rid))


def test_put_refuses_a_graph_edit_that_breaks_the_walk(tmp: Path) -> None:
    """Every refusal is `validate()`'s or the store's, and none of them half-edits."""
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        shipped = graph_shape(s.ctx.store.load_workflow(rid))

        cases = [
            ({"add_stage": {"stage_key": "lint", "source": "nonsense",
                            "handler": "run_command", "command": "true"}},
             "nonsense", "a stage this run does not have"),
            ({"add_stage": {"stage_key": "lint", "source": TEST,
                            "handler": "teleport"}},
             "teleport", "a handler the runner does not implement"),
            ({"add_stage": {"stage_key": "lint", "source": TEST,
                            "handler": "run_command"}},
             "command", "a command stage with no command to run"),
            ({"add_stage": {"stage_key": TEST, "source": TEST,
                            "handler": "run_command", "command": "true"}},
             TEST, "a stage the run already has"),
            ({"add_stage": {"stage_key": "Lint Gate!", "source": TEST,
                            "handler": "run_command", "command": "true"}},
             "Lint Gate!", "a stage key the build cannot store"),
            ({"add_stage": {"stage_key": "lint", "source": TEST,
                            "handler": "run_agent", "prompt": "check it"}},
             "{task_id}", "a prompt that drops the contract's placeholders"),
            ({"stages": [{"stage_key": REVIEW, "prompt": CUSTOM_REVIEW}],
             "add_stage": {"stage_key": "lint", "source": TEST,
                           "handler": "run_command", "command": "true"}},
             "one edit", "a graph edit combined with a field edit"),
            ({"set_edge": {"source": TEST, "outcome": "pass", "target": "polish"}},
             "polish", "an edge aimed at a stage the run does not have"),
            ({"remove_edge": {"source": TEST, "outcome": "pass"}},
             "no way onward", "unlinking the only way out of a green test"),
            ({"add_stage": {"stage_key": "lint", "source": TEST, "before": REVIEW,
                            "handler": "run_command", "command": "true"}},
             "exactly one of", "an added stage told both where to splice and where to "
             "land"),
            ({"add_stage": {"stage_key": "lint", "handler": "run_command",
                            "command": "true"}},
             "exactly one of", "an added stage with nowhere to go"),
            ({"entry": FIX}, "not per-run settings", "re-declaring which stage the "
             "run starts at, which is not a per-run edit"),
            ({"terminal": REVIEW}, "not per-run settings", "re-declaring where the run "
             "ends, which strands the stage that was the end"),
        ]
        for body, needle, why in cases:
            detail = expect_error("PUT", url, 400, body)
            check(f"{list(body)[0]} refused: {why}",
                  needle in detail["error"], detail)
            check(f"{list(body)[0]} stored nothing ({why})",
                  graph_shape(s.ctx.store.load_workflow(rid)) == shipped,
                  s.ctx.store.load_workflow(rid))

        check("nothing ran and nothing was written: the run is still awaiting approval",
              api_call("GET", f"{s.base}/api/runs/{rid}")["status"] == "awaiting_approval"
              and s.ctx.store.stage_prompt(rid, REVIEW)
              == s.ctx.store.stage_prompt(rid, REVIEW), None)


def test_approved_run_walks_a_stage_the_run_added(tmp: Path) -> None:
    """The last step of the promise: approve it, and the run walks the new stage."""
    with served(tmp) as s:
        rid = planned_run(s)
        api_call("PUT", f"{s.base}/api/runs/{rid}/workflow", {"add_stage": {
            "stage_key": "lint", "source": TEST, "label": "Lint gate",
            "handler": "run_command", "command": "true"}})
        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})

        stages = [step["stage"] for step in
                  api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
        check("the run the user approved ran the stage they added, where they put it",
              run["status"] == "awaiting_acceptance"
              and stages == [IMPLEMENT, TEST, "lint", REVIEW, PR], stages)
        check("the new stage's own step says it passed",
              next(step for step in s.ctx.store.get_steps(rid)
                   if step["stage"] == "lint")["ok"] == 1,
              s.ctx.store.get_steps(rid))
        saved = State.load(Config(repo=s.repo, base_branch="main").state_path)
        check("state.json carries the graph the run was reshaped to",
              saved is not None and "lint" in saved.workflow["stages"],
              saved.workflow if saved else None)
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


def test_an_edited_stage_prompt_is_what_the_approved_run_sends(tmp: Path) -> None:
    """Approve a stage-prompt edit and the agent is sent what the canvas saved.

    The shortest path a user takes through this API: the editor on a node PUTs a body,
    `GET` reports it, and the walk the approval starts has to *send* it. The shipped
    `review` stage is the case that matters most — its prompt editor has been on the
    canvas the whole time, and the body it saved used to be stored, displayed and then
    ignored by the walk.
    """
    with served(tmp) as s:
        rid = planned_run(s)
        url = f"{s.base}/api/runs/{rid}/workflow"
        shipped = stage(api_call("GET", url), REVIEW)["default_prompt"]
        edited = shipped.replace("You are the self-review stage",
                                 "You are the self-review stage CANVAS-EDITED", 1)

        wf = api_call("PUT", url, {"stages": [{"stage_key": REVIEW, "prompt": edited}]})
        check("PUT stored the body on this run's review stage",
              stage(wf["workflow"], REVIEW)["prompt"] == edited,
              str(stage(wf["workflow"], REVIEW).get("prompt"))[:60])

        api_call("POST", f"{s.base}/api/runs/{rid}/approve")
        run = wait_for(f"{s.base}/api/runs/{rid}", "status",
                       {"awaiting_acceptance", "error", "failed"})
        stages = [step["stage"] for step in
                  api_call("GET", f"{s.base}/api/runs/{rid}/tasks/1")["steps"]]
        check("the run is an otherwise-ordinary one whose review stage ran",
              run["status"] == "awaiting_acceptance"
              and stages == [IMPLEMENT, TEST, REVIEW, PR], stages)

        sent = s.stub.review_prompts[0] if s.stub.review_prompts else ""
        check("the reviewer agent was sent the body this run saved",
              len(s.stub.review_prompts) == 1 and "CANVAS-EDITED" in sent, sent[:60])
        check("with the task and the test stage's output still filled into it",
              "Add a subtract function" in sent and "2 passed" in sent, sent[:120])
        check("and the run recorded the review verdict like any other run",
              next(step for step in s.ctx.store.get_steps(rid)
                   if step["stage"] == REVIEW)["verdict"] == "approve",
              len(s.ctx.store.get_steps(rid)))
        api_call("POST", f"{s.base}/api/runs/{rid}/discard")


# ---------------------------------------------------------------------------
# POST /api/runs/{id}/workflow/reset refuses the graph keys PUT applies
# ---------------------------------------------------------------------------

def test_reset_refuses_reshaping_the_graph(tmp: Path) -> None:
    """A reset puts a prompt back; the graph keys belong to `PUT`, and say so.

    The rule exists so a request is never half-applied: a reset that was handed
    `add_stage`/`remove_stage`/`entry`/`terminal` refuses the whole body rather
    than resetting the stage it understood and silently dropping the rest.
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
            check("reset says which endpoint does reshape",
                  "PUT /api/runs/{id}/workflow" in detail["error"], detail)

        check("nothing was reset: the edited prompt is still saved",
              s.ctx.store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW,
              s.ctx.store.stage_prompt(rid, REVIEW)[:60])
        check("and nothing was reshaped: the graph is byte for byte what it was",
              api_call("GET", url) == before, api_call("GET", url))
        check("the stored graph is still the seeded one",
              graph_shape(s.ctx.store.load_workflow(rid)) == graph_shape(default_workflow()),
              s.ctx.store.load_workflow(rid))
        check("a body that both reshapes and names an unknown stage is refused as a graph edit",
              "a reset puts one stage's prompt back" in expect_error(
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

        c = planned_run(s)  # created after every edit above, on the same repo
        check("a run created afterwards gets the shipped body, so the edits never "
              "landed in the template row runs share",
              stage(api_call("GET", f"{s.base}/api/runs/{c}/workflow"), REVIEW)["prompt"]
              == prompts.DEFAULT_TEMPLATES[REVIEW]
              and s.ctx.store.stage_prompt(c, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW],
              s.ctx.store.stage_prompt(c, REVIEW)[:60])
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
                  and "not how this API changes a graph" in json.loads(body)["error"], body)
        finally:
            cl.sock.close()
        check("the h2c edits are the run's stored edits",
              stage(api_call("GET", f"{s.base}/api/runs/{rid}/workflow"), REVIEW)["prompt"]
              == prompts.DEFAULT_TEMPLATES[REVIEW])


# ---------------------------------------------------------------------------

def main() -> int:
    for fn in (
        test_get_workflow_reports_the_seeded_graph,
        test_get_workflow_answers_a_run_that_left_approval,
        test_put_prompt_saves_and_streams_the_update,
        test_put_edits_several_stages_at_once,
        test_reset_puts_the_builtin_prompt_back,
        test_put_refuses_a_prompt_that_drops_a_placeholder,
        test_put_turns_only_the_optional_stage_off,
        test_put_adds_a_stage_to_one_run_and_no_other,
        test_put_removes_a_stage_the_run_added,
        test_put_inserts_a_stage_at_the_front_of_the_pipeline,
        test_put_renames_a_stage_without_renaming_its_key,
        test_put_reaims_one_transition_of_the_graph,
        test_put_refuses_a_graph_edit_that_breaks_the_walk,
        test_approved_run_walks_a_stage_the_run_added,
        test_an_edited_stage_prompt_is_what_the_approved_run_sends,
        test_reset_refuses_reshaping_the_graph,
        test_two_runs_keep_their_own_prompts_and_their_own_graphs,
        test_approved_run_walks_the_edited_graph,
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
