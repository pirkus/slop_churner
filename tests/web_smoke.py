"""End-to-end test for the web UI/API: creates runs over HTTP with a stubbed
agent and verifies the plan-review flow (create -> awaiting_approval ->
edit plan -> approve -> execute), plus tasks, step logs and SSE events land
correctly in the SQLite store.

Run:  python3 tests/web_smoke.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tests.smoke as smoke  # reuse repo fixture + plan JSON  # noqa: E402
from slop_churner import planner, runner, forge  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.web import Handler, ServerContext, _H2  # noqa: E402

if _H2:  # boot the dual h2c/HTTP1.1 server when h2 is available
    from slop_churner.web import _DualRequestHandler, _ThreadingTCPServer  # noqa: E402


def sh(cwd, *a):
    smoke.sh(cwd, *a)


def make_repo(root: Path) -> None:
    smoke.make_repo(root)


class StubAgent:
    """Planner returns JSON; implementer edits a file. Tests flip once (red -> green)."""

    def __init__(self):
        self.test_attempts = 0
        self.fail_always = False
        # Scripted reviewer answers (oldest first) for the next runs; once the
        # list runs out the reviewer approves as usual.
        self.review_verdicts: list[str] = []

    def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
        time.sleep(0.2)  # give the SSE client a window to observe a live event
        # Simulate streaming agent output: emit a few lines while the
        # "agent" is still running (i.e. before this call returns).
        on_output = kw.get("on_output")
        if on_output is not None:
            for i in range(1, 4):
                on_output(f"stub agent line {i}\n")
        if "planning stage" in prompt:
            return AgentResult(True, smoke.PLAN_JSON, 0, 0.2)
        if "self-review stage" in prompt:
            if self.review_verdicts:
                return AgentResult(True, self.review_verdicts.pop(0), 0, 0.2)
            return AgentResult(True, "APPROVE\n- looks complete", 0, 0.2)
        if "discuss stage" in prompt:
            return AgentResult(True, "**DISCUSS-REPLY**", 0, 0.2)
        app = cwd / "app.py"
        if "subtract" not in app.read_text():
            app.write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def subtract(a, b):\n    return a - b\n"
            )
        return AgentResult(True, "implemented subtract", 0, 0.2)


def flaky_tests(cfg, wt, test_cmd):
    flaky_tests.n = getattr(flaky_tests, "n", 0) + 1
    if stub.fail_always:
        return runner.StageResult(False, "always failing: " + "x" * 40, 1)
    if flaky_tests.n == 1:
        return runner.StageResult(False, "AssertionError: subtract missing", 1)
    return runner.StageResult(True, "2 passed", 0)


def api_call(method: str, url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def wait_for(url: str, key: str, values, timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = api_call("GET", url)
        if d.get(key) in values:
            return d
        time.sleep(0.2)
    raise TimeoutError(f"{key} never reached {values}")


def expect_error(method: str, url: str, code: int, body: dict | None = None) -> None:
    try:
        api_call(method, url, body)
    except urllib.error.HTTPError as e:
        assert e.code == code, f"expected {code}, got {e.code}"
        return
    raise AssertionError(f"expected HTTP {code} for {method} {url}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-web-smoke-"))
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    remote = tmp / "remote.git"
    sh(tmp, "git", "init", "--bare", str(remote))
    sh(repo, "git", "remote", "add", "origin", str(remote))
    sh(repo, "git", "push", "origin", "main")
    initial_remote = subprocess.check_output(
        ["git", "--git-dir", str(remote), "rev-parse", "main"], text=True).strip()

    # Stub the agent + tests (patch where they are looked up at call time).
    global stub
    from slop_churner import agent, isolation
    agent.list_models = lambda _command="pi": ["stub-model"]
    stub = StubAgent()
    planner.run_agent = stub
    runner.run_agent = stub
    real_run_tests = runner.run_tests
    runner.run_tests = flaky_tests
    pr_ok = {"value": False}
    def fake_create_pr(*args, **kwargs):
        if not pr_ok["value"]:
            return forge.PRResult(False, "", "", "authentication failed for test")
        return forge.PRResult(True, "https://example.com/pr/42", "", "")
    forge.create_pr = fake_create_pr

    # Boot the server in-process on a random port. With h2 installed this is
    # the dual-protocol (h2c + HTTP/1.1) server, so every HTTP/1.1 assertion
    # below also exercises the preface sniffing + fallback path.
    db = tmp / "slop-churner.db"
    ctx = ServerContext(db)
    Handler.ctx = ctx
    if _H2:
        httpd = _ThreadingTCPServer(("127.0.0.1", 0), _DualRequestHandler)
    else:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    # -- health -------------------------------------------------------------
    h = api_call("GET", f"{base}/api/health")
    assert h["ok"] and str(db) in h["db"], h

    # -- index page ----------------------------------------------------------
    with urllib.request.urlopen(f"{base}/") as r:
        page = r.read().decode()
    assert "<form id=\"newrun\">" in page and "EventSource" in page
    # Plan review UI: awaiting_approval must render an editable plan with
    # add/remove-task, an optional test cmd, approve (PUT /plan + approve)
    # and reject actions, and the SSE handler must refresh on 'planned'.
    for needle in (
        "awaiting_approval", "planReview", "Add task", "Approve and start",
        "Reject", "remove", 'plan_test_cmd', 'method: "PUT"',
        "/plan", "/approve", "/reject", 'name === "planned"',
        # per-task discuss button + panel (POST /tasks/{id}/discuss)
        "Discuss this task", "discuss", "/discuss",
        # discussion reply renders server-side markdown (d.reply_html)
        "reply_html", "dresp.innerHTML",
        # acceptance gate UI
        "awaiting_acceptance", "diffReview", "Accept", "/diff",
        'doAction("accept")', 'doAction("discard")', "Reject",
        # transcript pane (persisted history + live streaming) + SSE handler
        "transcript", "tstep", "/transcript", 'name === "agent_output"',
        # review verdict shown on the step card chip (s.verdict from the DB/event)
        "stageLabel", "s.verdict", '"rejected"',
        # workflow canvas: stage graph, labelled edges, per-stage prompt editors
        "workflowPanel", "wfnode", "wfarc", "wfedge", "wfprompt", "wferr",
        "Save", "Reset to default", "/workflow", 'name === "workflow_updated"',
        # the graph itself is editable now: a + on a transition opens the insert form
        # and Remove takes a stage the run added back out (see workflow_canvas_test.js)
        "wfaddform", "Insert stage", "wfremove",
        # the stage a task stopped on is read off the run's own records, and the
        # canvas re-flags on every task_updated (see workflow_canvas_test.js)
        "wfNoteTranscript", "wfNoteFailedStage", "wfFollowTask", "wfFlagTask",
        # PR/MR availability-aware checkbox (server-side gh/glab detection)
        'id="f-pr" checked', "Accept — create PR", "Open pull request", "open a PR/MR after accepting the changes", "f-pr-hint",
        "pr_enabled", "/api/forge", "loadForgeStatus", "formwarn",
        # Live provider discovery and no free-text fallback for missing models.
        'id="f-provider-url"', 'id="f-provider-key"', '<select id="f-model"',
        "No models available", "/api/models", "loadModels", "setModelField",
    ):
        assert needle in page, f"ui.html is missing {needle!r}"

    # -- create run 1: parks in awaiting_approval, nothing executes ----------
    r1 = api_call("POST", f"{base}/api/runs", {
        "prompt": "add a subtract function",
        "repo": str(repo),
        "test_cmd": "true",
        "max_iterations": 3,
    })
    rid = r1["run_id"]
    assert rid >= 1
    # No pr_enabled -> the 201 body is exactly {"run_id": ...} (no warnings).
    assert set(r1.keys()) == {"run_id"}, r1
    run = wait_for(f"{base}/api/runs/{rid}", "status", {"awaiting_approval", "error"})
    assert run["status"] == "awaiting_approval", run
    assert len(run["tasks"]) == 1
    t1 = run["tasks"][0]
    assert t1["title"] == "Add a subtract function"
    assert t1["status"] == "pending" and t1["iterations"] == 0, t1
    # No task may have executed while awaiting approval.
    assert "def subtract" not in (repo / "app.py").read_text()

    # -- edit the plan while awaiting approval (PUT /plan) --------------------
    edited = {
        "tasks": [
            {"task_id": 1, "title": "Add a subtract function (edited)",
             "description": "Add subtract(a, b) to app.py returning a - b, with a test."},
            {"task_id": 2, "title": "Add a multiply function",
             "description": "Add multiply(a, b) to app.py returning a * b."},
        ],
        "test_cmd": "true",
    }
    api_call("PUT", f"{base}/api/runs/{rid}/plan", edited)
    run = api_call("GET", f"{base}/api/runs/{rid}")
    assert run["status"] == "awaiting_approval", run
    assert [t["task_id"] for t in run["tasks"]] == [1, 2], run["tasks"]
    assert run["tasks"][0]["title"] == "Add a subtract function (edited)"
    assert run["tasks"][1]["title"] == "Add a multiply function"
    assert all(t["status"] == "pending" and t["iterations"] == 0 for t in run["tasks"])
    assert ctx.store.get_plan(rid)["test_cmd"] == "true"
    # Still nothing executed.
    assert "def subtract" not in (repo / "app.py").read_text()

    # -- plan edit validation (while still awaiting approval) ------------------
    expect_error("PUT", f"{base}/api/runs/{rid}/plan", 400, {"tasks": []})
    expect_error("PUT", f"{base}/api/runs/{rid}/plan", 400,
                 {"tasks": [{"task_id": 1, "title": "x"}]})
    expect_error("PUT", f"{base}/api/runs/{rid}/plan", 400,
                 {"tasks": [{"task_id": 1, "title": "x", "description": "d"}],
                  "test_cmd": 42})

    # -- discuss a task while awaiting approval (POST /tasks/{id}/discuss) ----
    d = api_call("POST", f"{base}/api/runs/{rid}/tasks/1/discuss",
                 {"message": "why split this?"})
    assert d["ok"] is True and d["reply"] == "**DISCUSS-REPLY**", d
    # Server-side markdown rendering: **bold** yields a <strong> tag in reply_html.
    assert "<strong>DISCUSS-REPLY</strong>" in d["reply_html"], d
    # Validation: empty/missing message -> 400; unknown task -> 404.
    expect_error("POST", f"{base}/api/runs/{rid}/tasks/1/discuss", 400, {"message": ""})
    expect_error("POST", f"{base}/api/runs/{rid}/tasks/1/discuss", 400, {})
    expect_error("POST", f"{base}/api/runs/{rid}/tasks/99/discuss", 404,
                 {"message": "why split this?"})
    # Still nothing executed.
    assert "def subtract" not in (repo / "app.py").read_text()

    # -- SSE: subscribe, then approve; live events must stream ----------------
    conn = HTTPConnection("127.0.0.1", port, timeout=30)
    conn.request("GET", f"/api/runs/{rid}/events")
    resp = conn.getresponse()
    assert resp.status == 200 and "text/event-stream" in resp.getheader("Content-Type")
    threading.Thread(
        target=lambda: api_call("POST", f"{base}/api/runs/{rid}/approve"),
        daemon=True,
    ).start()
    seen = []
    deadline = time.time() + 30
    while time.time() < deadline:
        line = resp.fp.readline()
        if not line:
            break
        if line.startswith(b"data: "):
            seen.append(json.loads(line[6:]))
        if any(e["name"] == "closed" for e in seen):
            break
    conn.close()
    names = [e["name"] for e in seen]
    for expected in ("planned", "agent_output", "task_updated", "step",
                     "run_review", "closed"):
        assert expected in names, f"missing {expected} in SSE stream: {names}"
    # agent_output lines must be delivered WHILE the agent is still running:
    # the first implement agent_output precedes the implement 'step' event
    # (the step only fires once the agent call has returned).
    ao_idx = [i for i, e in enumerate(seen)
              if e["name"] == "agent_output" and e["data"].get("stage") == "implement"]
    assert ao_idx, f"no implement agent_output in SSE stream: {names}"
    step_idx = [i for i, e in enumerate(seen)
                if e["name"] == "step" and e["data"].get("stage") == "implement"]
    assert step_idx, f"no implement step in SSE stream: {names}"
    assert ao_idx[0] < step_idx[0], \
        f"agent_output ({ao_idx[0]}) must arrive before step ({step_idx[0]}): {names}"
    ao = seen[ao_idx[0]]["data"]
    assert ao["task_id"] == 1 and ao["line"].startswith("stub agent line"), ao

    # -- transcript: agent output is persisted and replayable (reload-safe) --
    tr = api_call("GET", f"{base}/api/runs/{rid}/transcript")
    tsteps = tr["steps"]
    assert tsteps, "transcript must have steps"
    assert tsteps[0]["key"] == "planning", tsteps[0]
    assert "stub agent line 3" in tsteps[0]["text"], tsteps[0]
    impl = [s for s in tsteps if s["key"] == "1:implement"]
    assert impl and "stub agent line 1" in impl[0]["text"], tsteps
    assert impl[0]["label"] == "task 1 / implement", impl

    # The run parks in awaiting_acceptance: work is staged, base untouched.
    run = wait_for(f"{base}/api/runs/{rid}", "status",
                   {"awaiting_acceptance", "error", "failed"})
    assert run["status"] == "awaiting_acceptance", run
    assert [t["task_id"] for t in run["tasks"]] == [1, 2]
    t1 = run["tasks"][0]
    assert t1["title"] == "Add a subtract function (edited)", t1
    assert t1["status"] == "done"
    assert t1["iterations"] == 2, "expected implement->fail->fix->pass"
    t2 = run["tasks"][1]
    assert t2["status"] == "done"
    assert "def subtract" not in (repo / "app.py").read_text(), \
        "base branch must stay clean while the run awaits acceptance"

    # -- diff endpoint --------------------------------------------------------
    d = api_call("GET", f"{base}/api/runs/{rid}/diff")
    assert d["run_branch"] == f"slop-churner/run-{rid}", d
    assert d["base_branch"] == "main", d
    assert d["added"] > 0 and d["deleted"] >= 0, d
    assert any(f["path"] == "app.py" and f["added"] > 0 for f in d["files"]), d
    assert any(f["patch"] and "def subtract" in f["patch"] for f in d["files"]), d
    assert d["commits"], d
    assert [t["task_id"] for t in d["tasks"]] == [1, 2], d

    remote_before = subprocess.check_output(
        ["git", "--git-dir", str(remote), "for-each-ref", "--format=%(refname)"],
        text=True).strip()
    assert remote_before == "refs/heads/main", remote_before
    assert subprocess.check_output(
        ["git", "--git-dir", str(remote), "rev-parse", "main"], text=True).strip() == initial_remote

    # A staging checkout must not turn a default-base review into an empty diff.
    sh(repo, "git", "checkout", f"slop-churner/run-{rid}")
    staging_diff = api_call("GET", f"{base}/api/runs/{rid}/diff")
    assert staging_diff["base_branch"] == "main", staging_diff
    assert staging_diff["files"], staging_diff
    sh(repo, "git", "checkout", "main")

    # Failed PR creation keeps the run pending and leaves local edits intact.
    dirty_text = "# local change that must survive acceptance\n"
    (repo / "app.py").write_text(dirty_text)
    try:
        api_call("POST", f"{base}/api/runs/{rid}/accept")
    except urllib.error.HTTPError as exc:
        detail = json.loads(exc.read())
        assert exc.code == 409, (exc.code, detail)
        assert "authentication failed for test" in detail["error"], detail
    else:
        raise AssertionError("failed PR creation must not accept the run")
    assert (repo / "app.py").read_text() == dirty_text
    assert api_call("GET", f"{base}/api/runs/{rid}")["status"] == "awaiting_acceptance"
    assert subprocess.check_output(
        ["git", "--git-dir", str(remote), "rev-parse", "main"], text=True).strip() == initial_remote
    assert str(repo.resolve()) not in ctx.repo_runs, "failed accept must release repo claim"
    sh(repo, "git", "restore", "app.py")

    # Retry from the staging checkout: publish a PR without changing main.
    pr_ok["value"] = True
    sh(repo, "git", "checkout", f"slop-churner/run-{rid}")
    accepted = api_call("POST", f"{base}/api/runs/{rid}/accept")
    assert accepted["pr_url"] == "https://example.com/pr/42", accepted
    run = wait_for(f"{base}/api/runs/{rid}", "status", {"accepted", "error"})
    assert run["status"] == "accepted" and run["pr_url"] == accepted["pr_url"], run
    remote_main = subprocess.check_output(
        ["git", "--git-dir", str(remote), "rev-parse", "main"], text=True).strip()
    local_main = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "main"], text=True).strip()
    assert remote_main == local_main == initial_remote
    assert "def subtract" in subprocess.check_output(
        ["git", "--git-dir", str(remote), "show", f"slop-churner/run-{rid}:app.py"], text=True)
    sh(repo, "git", "checkout", "main")
    assert "def subtract" not in (repo / "app.py").read_text()
    expect_error("POST", f"{base}/api/runs/{rid}/accept", 409)
    expect_error("POST", f"{base}/api/runs/{rid}/discard", 409)
    assert api_call("GET", f"{base}/api/runs/{rid}/diff")["files"]

    # -- step logs ------------------------------------------------------------
    task = api_call("GET", f"{base}/api/runs/{rid}/tasks/{t1['task_id']}")
    stages = [(s["stage"], bool(s["ok"])) for s in task["steps"]]
    assert ("implement", True) in stages, stages
    assert ("test", False) in stages, stages
    assert ("fix", True) in stages, stages
    assert ("test", True) in stages, stages
    assert ("pr", True) in stages, stages
    test_fail = next(s for s in task["steps"]
                     if s["stage"] == "test" and not s["ok"])
    assert "AssertionError" in test_fail["output"], test_fail["output"]
    assert all(s["duration"] is not None for s in task["steps"])

    # -- accepted work remains on its PR branch, with base unchanged ---------
    assert "def subtract" not in (repo / "app.py").read_text()

    # -- runs list -------------------------------------------------------------
    lst = api_call("GET", f"{base}/api/runs")["runs"]
    assert any(r["id"] == rid and r["n_done"] == 2 and r["n_tasks"] == 2
               and r["status"] == "accepted" for r in lst), lst

    # -- archive / unarchive ---------------------------------------------------
    a = api_call("POST", f"{base}/api/runs/{rid}/archive")
    assert a == {"ok": True, "archived": True}, a
    # Archived runs are hidden from the default list...
    lst = api_call("GET", f"{base}/api/runs")["runs"]
    assert all(r["id"] != rid for r in lst), lst
    # ...but still listed when include_archived is set (1 or true).
    for val in ("1", "true"):
        lst = api_call("GET", f"{base}/api/runs?include_archived={val}")["runs"]
        archived_row = next(r for r in lst if r["id"] == rid)
        assert archived_row["archived"] == 1, archived_row
    # An archived run is still fully readable by id.
    run = api_call("GET", f"{base}/api/runs/{rid}")
    assert run["status"] == "accepted" and run["archived"] == 1, run
    assert len(run["tasks"]) == 2, run
    # Unarchive restores it to the default list.
    u = api_call("POST", f"{base}/api/runs/{rid}/unarchive")
    assert u == {"ok": True, "archived": False}, u
    lst = api_call("GET", f"{base}/api/runs")["runs"]
    row = next(r for r in lst if r["id"] == rid)
    assert row["archived"] == 0, row
    # Unknown run -> 404 (both directions).
    expect_error("POST", f"{base}/api/runs/999999/archive", 404)
    expect_error("POST", f"{base}/api/runs/999999/unarchive", 404)

    # -- plan review endpoints reject once the run is no longer awaiting -------
    expect_error("PUT", f"{base}/api/runs/{rid}/plan", 409, edited)
    expect_error("POST", f"{base}/api/runs/{rid}/approve", 409)
    expect_error("POST", f"{base}/api/runs/{rid}/reject", 409)
    # Discuss is refused once the run is no longer awaiting approval.
    expect_error("POST", f"{base}/api/runs/{rid}/tasks/1/discuss", 409,
                 {"message": "why split this?"})

    # -- store plan API: get_plan / replace_tasks -------------------------------
    # Migration: an old-schema DB (no plan_test_cmd) must gain the column.
    from slop_churner.store import Store
    old_db = tmp / "old-schema.db"
    import sqlite3 as _s3
    _c = _s3.connect(str(old_db))
    _c.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
               "repo TEXT NOT NULL, prompt TEXT NOT NULL, "
               "params TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL, "
               "error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
               "finished_at TEXT)")
    _c.execute("INSERT INTO runs (repo, prompt, params, status, created_at, updated_at) "
               "VALUES ('r', 'p', '{}', 'queued', 't', 't')")
    _c.commit(); _c.close()
    _s = Store(old_db)
    old_cols = {r[1] for r in _s._conn.execute("PRAGMA table_info(runs)")}
    assert "plan_test_cmd" in old_cols, old_cols
    _s.set_plan_test_cmd(1, "pytest -q")
    assert _s.get_plan(1) == {"test_cmd": "pytest -q", "tasks": []}
    _s.close()

    plan = ctx.store.get_plan(rid)
    assert plan is not None and plan["test_cmd"] == "true", plan
    assert [t["task_id"] for t in plan["tasks"]] == [1, 2]
    assert ctx.store.get_plan(999999) is None

    cur_tasks = ctx.store.get_tasks(rid)
    new_tasks = [
        {"task_id": 7, "title": "fresh one", "description": "d7"},
        {"task_id": 9, "title": "fresh two", "description": "d9"},
    ]
    ctx.store.replace_tasks(rid, new_tasks)
    replaced = ctx.store.get_tasks(rid)
    assert [t["task_id"] for t in replaced] == [7, 9], replaced
    assert [t["title"] for t in replaced] == ["fresh one", "fresh two"]
    assert all(t["status"] == "pending" for t in replaced)
    plan = ctx.store.get_plan(rid)
    assert [t["task_id"] for t in plan["tasks"]] == [7, 9]
    # restore the original task list so the run stays consistent
    ctx.store.replace_tasks(rid, [{"task_id": t["task_id"], "title": t["title"],
                                   "description": t["description"]} for t in cur_tasks])
    assert [t["task_id"] for t in ctx.store.get_tasks(rid)] == [1, 2]

    # -- validation errors ------------------------------------------------------
    try:
        api_call("POST", f"{base}/api/runs", {"prompt": "", "repo": str(repo)})
        raise AssertionError("expected 400 for empty prompt")
    except urllib.error.HTTPError as e:
        assert e.code == 400

    # -- forge: /api/forge endpoint + server-side pr_enabled guard ------------
    from slop_churner import forge as forge_mod
    from slop_churner.forge import ForgeInfo
    real_check = forge_mod.check_forge
    try:
        # GET /api/forge returns the gh/glab status list (one entry per CLI).
        forge_mod.check_forge = lambda *_args: [
            ForgeInfo(name="gh", available=True, authenticated=True, detail="ok"),
            ForgeInfo(name="glab", available=False, authenticated=False,
                      detail="not on PATH"),
        ]
        fg = api_call("GET", f"{base}/api/forge")
        assert [f["name"] for f in fg["forges"]] == ["gh", "glab"], fg
        assert fg["forges"][0] == {"name": "gh", "available": True,
                                  "authenticated": True, "detail": "ok"}, fg
        assert fg["forges"][1]["available"] is False, fg
        assert all(set(f) == {"name", "available", "authenticated", "detail"}
                   for f in fg["forges"]), fg

        # pr_enabled with no CLI on the machine -> 400, and no run is created.
        forge_mod.check_forge = lambda *_args: [
            ForgeInfo(name="gh", available=False, authenticated=False,
                      detail="not on PATH"),
            ForgeInfo(name="glab", available=False, authenticated=False,
                      detail="not on PATH"),
        ]
        try:
            api_call("POST", f"{base}/api/runs",
                     {"prompt": "x", "repo": str(repo), "pr_enabled": True})
            raise AssertionError("expected 400 for pr_enabled with no CLI")
        except urllib.error.HTTPError as e:
            assert e.code == 400, e.code
            assert json.loads(e.read().decode()) == {
                "error": "pr_enabled but no gh/glab/tgl CLI found on the server"}

        # pr_enabled with a CLI present but unauthenticated -> 201 + warnings
        # naming the first available CLI.
        forge_mod.check_forge = lambda *_args: [
            ForgeInfo(name="gh", available=True, authenticated=False,
                      detail="gh auth status failed (no token?)"),
            ForgeInfo(name="glab", available=False, authenticated=False,
                      detail="not on PATH"),
        ]
        rfg = api_call("POST", f"{base}/api/runs", {
            "prompt": "add a subtract function", "repo": str(repo),
            "base": "main", "test_cmd": "true", "pr_enabled": True})
        assert "run_id" in rfg and rfg.get("warnings"), rfg
        assert any("gh not authenticated" in w for w in rfg["warnings"]), rfg
        ridfg = rfg["run_id"]
        runfg = wait_for(f"{base}/api/runs/{ridfg}", "status",
                         {"awaiting_approval", "error"})
        assert runfg["status"] == "awaiting_approval", runfg
        api_call("POST", f"{base}/api/runs/{ridfg}/reject")
        assert api_call("GET", f"{base}/api/runs/{ridfg}")["status"] == "cancelled"

        # Repo-specific discovery and warnings must name Tangled's client.
        probed_repos = []
        def tangled_check(target=None):
            probed_repos.append(target)
            return [ForgeInfo(name="tgl", available=True, authenticated=False,
                              detail="not logged in")]
        forge_mod.check_forge = tangled_check
        fg = api_call("GET", f"{base}/api/forge?" + urllib.parse.urlencode({"repo": str(repo)}))
        assert [f["name"] for f in fg["forges"]] == ["tgl"], fg
        assert probed_repos[-1] == repo.resolve(), probed_repos
        rfg = api_call("POST", f"{base}/api/runs", {
            "prompt": "add a subtract function", "repo": str(repo),
            "base": "main", "test_cmd": "true", "pr_enabled": True})
        assert any("tgl auth login" in w for w in rfg["warnings"]), rfg
        assert probed_repos[-1] == repo.resolve(), probed_repos
        ridfg = rfg["run_id"]
        wait_for(f"{base}/api/runs/{ridfg}", "status", {"awaiting_approval"})
        api_call("POST", f"{base}/api/runs/{ridfg}/reject")

        forge_mod.check_forge = lambda *_args: [
            ForgeInfo(name="tgl", available=False, authenticated=False, detail="not on PATH")]
        try:
            api_call("POST", f"{base}/api/runs", {
                "prompt": "x", "repo": str(repo), "pr_enabled": True})
        except urllib.error.HTTPError as exc:
            assert exc.code == 400 and "tgl required" in json.loads(exc.read())["error"]
        else:
            raise AssertionError("missing target CLI must be reported before creating a run")
    finally:
        forge_mod.check_forge = real_check

    # -- run 2: failing task -> approve -> fail -> retry ------------------------
    stub.fail_always = True
    r2 = api_call("POST", f"{base}/api/runs", {
        "prompt": "add a subtract function",
        "repo": str(repo),
        "base": "main",
        "test_cmd": "true",
        "max_iterations": 2,
    })
    rid2 = r2["run_id"]
    run2 = wait_for(f"{base}/api/runs/{rid2}", "status", {"awaiting_approval", "error"})
    assert run2["status"] == "awaiting_approval", run2
    # Retrying before approval must be refused.
    expect_error("POST", f"{base}/api/runs/{rid2}/retry/{run2['tasks'][0]['task_id']}", 409)
    api_call("POST", f"{base}/api/runs/{rid2}/approve")
    run2 = wait_for(f"{base}/api/runs/{rid2}", "status", {"done", "error", "failed"})
    assert run2["status"] == "failed", run2
    assert run2["tasks"][0]["status"] == "failed"
    assert "always failing" in run2["tasks"][0]["last_error"]

    # What the workflow canvas flags a failure from (see slop_churner/ui.html's
    # wfNoteTranscript / wfNoteFailedStage): the run's own records name the
    # stage the task stopped on, so a page loaded onto an already-failed run
    # flags a node without having watched the failure live.
    tid2 = run2["tasks"][0]["task_id"]
    keys = [s["key"] for s in api_call("GET", f"{base}/api/runs/{rid2}/transcript")["steps"]]
    ran = [k.split(":", 1)[1] for k in keys if k.startswith(f"{tid2}:")]
    assert ran and ran[-1] in ("implement", "fix", "review"), keys
    step_rows = api_call("GET", f"{base}/api/runs/{rid2}/tasks/{tid2}")["steps"]
    assert step_rows and step_rows[-1]["stage"] == "test", step_rows

    # retry the failed task with tests back to green (reuses the existing plan)
    stub.fail_always = False
    flaky_tests.n = 0
    api_call("POST", f"{base}/api/runs/{rid2}/retry/{run2['tasks'][0]['task_id']}")
    run2 = wait_for(f"{base}/api/runs/{rid2}", "status",
                    {"awaiting_acceptance", "error"})
    assert run2["status"] == "awaiting_acceptance", run2
    assert run2["tasks"][0]["status"] == "done"
    # Retrying while awaiting acceptance must be refused.
    expect_error("POST", f"{base}/api/runs/{rid2}/retry/{run2['tasks'][0]['task_id']}", 409)

    # -- discard: staging work is thrown away ---------------------------------
    api_call("POST", f"{base}/api/runs/{rid2}/discard")
    run2 = api_call("GET", f"{base}/api/runs/{rid2}")
    assert run2["status"] == "rejected", run2
    branches = subprocess.run(["git", "branch"], cwd=str(repo),
                              capture_output=True, text=True).stdout
    assert f"slop-churner/run-{rid2}" not in branches, branches
    wts = subprocess.run(["git", "worktree", "list"], cwd=str(repo),
                         capture_output=True, text=True).stdout
    assert wts.count("\n") <= 1, f"worktrees should be cleaned up:\n{wts}"

    # -- run 3: reject the plan -> cancelled, nothing executed -------------------
    r3 = api_call("POST", f"{base}/api/runs", {
        "prompt": "add a subtract function",
        "repo": str(repo),
        "base": "main",
        "test_cmd": "true",
    })
    rid3 = r3["run_id"]
    run3 = wait_for(f"{base}/api/runs/{rid3}", "status", {"awaiting_approval", "error"})
    assert run3["status"] == "awaiting_approval", run3
    api_call("POST", f"{base}/api/runs/{rid3}/reject")
    run3 = api_call("GET", f"{base}/api/runs/{rid3}")
    assert run3["status"] == "cancelled", run3
    assert run3["tasks"][0]["status"] == "pending" and run3["tasks"][0]["iterations"] == 0
    assert run3["running"] is False

    # -- run 4: repo claim was released by the rejected run ----------------------
    r4 = api_call("POST", f"{base}/api/runs", {
        "prompt": "add a subtract function",
        "repo": str(repo),
        "base": "main",
        "test_cmd": "true",
    })
    rid4 = r4["run_id"]
    assert api_call("GET", f"{base}/api/runs/{rid4}")["status"] in (
        "planning", "awaiting_approval", "error"), "repo claim should be free"
    wait_for(f"{base}/api/runs/{rid4}", "status", {"awaiting_approval", "error"})
    api_call("POST", f"{base}/api/runs/{rid4}/reject")

    # -- run 5: isolation=bubblewrap through the web API ----------------------
    # GET /api/isolation reports the modes plus what this host can actually do,
    # the same way /api/forge reports gh/glab.
    iso = api_call("GET", f"{base}/api/isolation")
    assert set(iso) == {"modes", "bubblewrap"}, iso
    assert sorted(iso["modes"]) == ["bubblewrap", "none"], iso
    assert isinstance(iso["bubblewrap"]["available"], bool), iso
    assert "detail" in iso["bubblewrap"], iso

    # Stand in for the isolation layer: no sandbox, but the real code paths run.
    iso_state = {"checked": [], "runs": []}
    real_require, real_isolation_run = (isolation.require_bubblewrap,
                                        isolation.run)

    def fake_require_bubblewrap(cfg):
        iso_state["checked"].append(cfg.isolation)

    def fake_isolation_run(cfg, argv, cwd, *, timeout, shell=False, capture=True,
                           env=None, ro_binds=(), rw_binds=(), on_output=None):
        iso_state["runs"].append({"mode": cfg.isolation, "argv": argv,
                                  "shell": shell})
        if on_output is not None:
            on_output("isolated stub\n")
        return isolation.IsolatedResult(True, "2 passed in the sandbox", 0, 0.2)

    isolation.require_bubblewrap = fake_require_bubblewrap
    isolation.run = fake_isolation_run
    try:
        # An unusable mode is refused before a run row exists.
        rows_before = len(ctx.store.list_runs(include_archived=True))
        try:
            api_call("POST", f"{base}/api/runs",
                     {"prompt": "x", "repo": str(repo), "isolation": "docker"})
            raise AssertionError("expected 400 for isolation=docker")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400, exc.code
            detail = json.loads(exc.read().decode())
            assert detail == {"error": "isolation must be one of: none, bubblewrap"}, detail
        assert len(ctx.store.list_runs(include_archived=True)) == rows_before, \
            "a rejected isolation mode must not create a run"

        r5 = api_call("POST", f"{base}/api/runs", {
            "prompt": "add a subtract function",
            "repo": str(repo),
            "base": "main",
            "test_cmd": "true",
            "max_iterations": 2,
            "isolation": "bubblewrap",
        })
        rid5 = r5["run_id"]
        run5 = wait_for(f"{base}/api/runs/{rid5}", "status", {"awaiting_approval", "error"})
        assert run5["status"] == "awaiting_approval", run5
        assert run5["params"]["isolation"] == "bubblewrap", run5["params"]
        # Planning must not touch the sandbox layer.
        assert iso_state == {"checked": [], "runs": []}, iso_state

        # Review the plan, then approve: the mode rides along in the stored params.
        api_call("PUT", f"{base}/api/runs/{rid5}/plan", {
            "tasks": [{"task_id": 1, "title": "Add a subtract function (edited)",
                       "description": "Add subtract(a, b) to app.py returning a - b."}],
            "test_cmd": "true"})
        run5 = api_call("GET", f"{base}/api/runs/{rid5}")
        assert run5["params"]["isolation"] == "bubblewrap", run5["params"]
        # A run with no isolation field (older rows) means 'none'.
        assert api_call("GET", f"{base}/api/runs/{rid4}")["params"]["isolation"] == "none"

        # Real run_tests here (not the flaky stub) so the test stage genuinely
        # travels through the isolation layer with cfg.isolation == bubblewrap.
        runner.run_tests = real_run_tests
        api_call("POST", f"{base}/api/runs/{rid5}/approve")
        run5 = wait_for(f"{base}/api/runs/{rid5}", "status",
                        {"awaiting_acceptance", "error", "failed"})
        assert run5["status"] == "awaiting_acceptance", run5
        assert run5["tasks"][0]["status"] == "done", run5["tasks"]
        assert run5["params"]["isolation"] == "bubblewrap", run5["params"]
        assert iso_state["checked"] == ["bubblewrap"], iso_state
        assert iso_state["runs"], "the test stage must run through the isolation layer"
        assert all(r["mode"] == "bubblewrap" for r in iso_state["runs"]), iso_state
        assert all(r["argv"] == "true" and r["shell"] is True for r in iso_state["runs"]), iso_state
        assert "def subtract" in subprocess.check_output(
            ["git", "-C", str(repo), "show", f"slop-churner/run-{rid5}:app.py"],
            text=True)
        assert "def subtract" not in (repo / "app.py").read_text()
        # Parked for acceptance like any other run; discard cleans it up.
        api_call("POST", f"{base}/api/runs/{rid5}/discard")
        assert api_call("GET", f"{base}/api/runs/{rid5}")["status"] == "rejected"
    finally:
        isolation.require_bubblewrap = real_require
        isolation.run = real_isolation_run
        runner.run_tests = flaky_tests

    # -- run 6: a rejected review is on the record with its verdict -------------
    # The review gate feeds a rejection back into the fix loop like a red test,
    # and the step row says so: `verdict` is 'reject' with ok=0, while the
    # approving retry records 'approve'. Without it every review row in history
    # looks approved.
    flaky_tests.n = 5  # tests stay green: the review is the only failing gate
    stub.review_verdicts = ["REJECT: missing tests\n- no test added", "APPROVE"]
    r6 = api_call("POST", f"{base}/api/runs", {
        "prompt": "add a subtract function",
        "repo": str(repo),
        "base": "main",
        "test_cmd": "true",
        "max_iterations": 3,
    })
    rid6 = r6["run_id"]
    run6 = wait_for(f"{base}/api/runs/{rid6}", "status", {"awaiting_approval", "error"})
    assert run6["status"] == "awaiting_approval", run6
    api_call("POST", f"{base}/api/runs/{rid6}/approve")
    run6 = wait_for(f"{base}/api/runs/{rid6}", "status",
                    {"awaiting_acceptance", "error", "failed"})
    assert run6["status"] == "awaiting_acceptance", run6
    assert run6["tasks"][0]["status"] == "done", run6["tasks"]

    # Run-detail steps JSON: the verdict rides along with every step, and only
    # the rejected review is a failed step.
    task6 = api_call("GET", f"{base}/api/runs/{rid6}/tasks/1")
    steps6 = task6["steps"]
    assert [(s["stage"], bool(s["ok"]), s["verdict"]) for s in steps6] == [
        ("implement", True, None),
        ("test", True, None),
        ("review", False, "reject"),
        ("fix", True, None),
        ("test", True, None),
        ("review", True, "approve"),
        ("pr", True, None),
    ], steps6
    rejected = next(s for s in steps6 if s["stage"] == "review" and not s["ok"])
    assert rejected["verdict"] == "reject", rejected
    assert rejected["iteration"] == 1, rejected
    assert "REJECT: missing tests" in rejected["output"], rejected
    assert rejected["duration"] is not None, rejected
    approved = next(s for s in steps6 if s["stage"] == "review" and s["ok"])
    assert approved["verdict"] == "approve" and approved["iteration"] == 2, approved
    # 'How many reviews were rejected?' is answerable in SQL.
    counts = dict(ctx.store._conn.execute(
        "SELECT verdict, COUNT(*) FROM steps WHERE stage = 'review' AND run_id = ? "
        "GROUP BY verdict", (rid6,)).fetchall())
    assert counts == {"reject": 1, "approve": 1}, counts
    # The rejection reached the fix agent, and the work landed after the retry.
    assert "def subtract" in subprocess.check_output(
        ["git", "-C", str(repo), "show", f"slop-churner/run-{rid6}:app.py"], text=True)
    api_call("POST", f"{base}/api/runs/{rid6}/discard")
    assert api_call("GET", f"{base}/api/runs/{rid6}")["status"] == "rejected"

    # -- cancel endpoint on a finished run must 409 ------------------------------
    try:
        api_call("POST", f"{base}/api/runs/{rid}/cancel")
        raise AssertionError("expected 409")
    except urllib.error.HTTPError as e:
        assert e.code == 409

    # -- cleartext HTTP/2 (h2c) on the same port ---------------------------------
    # NOTE: must run before the run-count assertions below (SSE check creates
    # a run row).
    if _H2:
        import tests.http2_smoke as h2smoke
        h2smoke.h2_checks(ctx, port, db)
    else:
        print("\nh2 not installed; skipping HTTP/2 checks")

    # -- DB file actually on disk -------------------------------------------------
    assert db.exists()
    import sqlite3
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 8
    assert conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0] >= 11
    conn.close()

    httpd.shutdown()
    print("\nWEB SMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
