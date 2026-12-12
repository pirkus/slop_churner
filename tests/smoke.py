"""Offline smoke test: drives the whole slop-churner loop with a stubbed agent.

Run:  python3 tests/smoke.py
"""
from __future__ import annotations

import contextlib
import io
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import planner, runner  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.engine import run  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402


def sh(cwd, *a):
    subprocess.run(a, cwd=str(cwd), check=True, capture_output=True)


def make_repo(root: Path) -> None:
    sh(root, "git", "init", "-b", "main")
    sh(root, "git", "config", "user.email", "slop-churner@test")
    sh(root, "git", "config", "user.name", "slop-churner")
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    )
    sh(root, "git", "add", "-A")
    sh(root, "git", "commit", "-m", "init")


PLAN_JSON = """
{
  "test_cmd": "python3 -m pytest -q || python3 -m unittest discover -q || true",
  "tasks": [
    {
      "title": "Add a subtract function",
      "description": "Add subtract(a, b) to app.py returning a - b, with a test."
    }
  ]
}
"""


class StubAgent:
    """Fake agent: planner returns JSON; implementer edits a file; tests flip once."""

    def __init__(self):
        self.calls = 0
        self.test_attempts = 0
        self.review_prompts: list[str] = []

    def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
        self.calls += 1
        if "planning stage" in prompt:
            return AgentResult(True, PLAN_JSON, 0, 0.1)
        if "self-review stage" in prompt:
            self.review_prompts.append(prompt)
            return AgentResult(True, "APPROVE\n- looks complete", 0, 0.1)
        # implement / fix
        app = cwd / "app.py"
        if "subtract" not in app.read_text():
            app.write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def subtract(a, b):\n    return a - b\n"
            )
            (cwd / "test_app.py").write_text(
                "from app import add, subtract\n\n"
                "def test_add():\n    assert add(1, 2) == 3\n\n"
                "def test_sub():\n    assert subtract(5, 2) == 3\n"
            )
        return AgentResult(True, "implemented subtract", 0, 0.1)


def stub_tests(cfg, wt, test_cmd):
    # First test run fails (simulates a red build), second passes.
    stub_tests.n = getattr(stub_tests, "n", 0) + 1
    if stub_tests.n == 1:
        return runner.StageResult(False, "AssertionError: subtract missing", 1)
    return runner.StageResult(True, "2 passed", 0)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-smoke-"))
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)

    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true")
    stub = StubAgent()
    planner.run_agent = stub          # patch where it's used
    runner.run_agent = stub
    runner.run_tests = stub_tests     # exercise the fix loop

    report = run(cfg, "add a subtract function")
    print("report.all_done =", report.all_done)
    print("report.done     =", [t.title for t in report.done])
    print("report.failed   =", [t.title for t in report.failed])

    # Assertions -------------------------------------------------------------
    assert report.all_done, "expected all tasks to complete"
    assert len(report.done) == 1

    # The change must be STAGED on the run branch, not yet in main.
    branches = subprocess.run(["git", "branch"], cwd=str(repo),
                              capture_output=True, text=True).stdout
    assert "slop-churner/run" in branches, f"staging branch should exist:\n{branches}"
    sh(repo, "git", "checkout", "slop-churner/run")
    staged = "def subtract" in (repo / "app.py").read_text()
    assert staged, "subtract should be staged on the run branch"
    sh(repo, "git", "checkout", "main")
    assert "def subtract" not in (repo / "app.py").read_text(), \
        "main must stay clean until the run is accepted"

    # Accept the run: the review branch stays available and main is unchanged.
    from slop_churner import engine
    from slop_churner.state import State
    state = State.load(cfg.state_path)
    assert state is not None and state.run_branch == "slop-churner/run", \
        "state must record the staging branch"

    # The reviewer must be handed real evidence: the pre-task baseline commit
    # the runner recorded, and the test stage's own output.
    base = state.tasks[0].base_commit
    assert base and re.fullmatch(r"[0-9a-f]{4,40}", base), \
        f"state must record the task's pre-task baseline commit: {state.tasks[0].to_dict()}"
    assert stub.review_prompts, "expected a self-review prompt"
    rp = stub.review_prompts[0]
    assert f"BASE COMMIT: {base}" in rp, rp
    assert f"git diff {base}..HEAD" in rp and f"git log --oneline {base}..HEAD" in rp, rp
    assert "TEST RESULTS:" in rp and "2 passed" in rp, rp
    assert "MUST emit REJECT" in rp, rp
    engine.accept_run(cfg, state)
    assert "def subtract" not in (repo / "app.py").read_text(), \
        "acceptance must not merge into main"
    sh(repo, "git", "log", "--oneline", "-5")

    # No leftover task worktrees; retain the accepted staging branch.
    wts = subprocess.run(["git", "worktree", "list"], cwd=str(repo),
                         capture_output=True, text=True).stdout
    assert wts.count("\n") <= 1, f"expected no extra worktrees, got:\n{wts}"
    branches = subprocess.run(["git", "branch"], cwd=str(repo),
                              capture_output=True, text=True).stdout
    assert "slop-churner/run" in branches, f"accepted branch must remain for review:\n{branches}"
    assert state.run_branch is None, "state must clear run_branch after accept"

    # PR creation defaults to enabled; an explicit opt-out only pushes the branch.
    assert cfg.pr_enabled is True, "pr_enabled must default to True"
    from slop_churner.cli import build_parser
    args = build_parser().parse_args(["run", "x"])
    assert args.pr is True, "PR creation must default to enabled"
    args = build_parser().parse_args(["run", "x", "--pr"])
    assert args.pr is True, "--pr must be a store_true flag"
    from slop_churner.web import _build_cfg
    assert _build_cfg({"repo": repo, "base": "main"}).pr_enabled is True
    assert _build_cfg({"repo": repo, "base": "main", "pr_enabled": None}).pr_enabled is True
    assert build_parser().parse_args(["run", "x", "--no-pr"]).pr is False
    assert _build_cfg({"repo": repo, "base": "main", "pr_enabled": True}).pr_enabled is True

    # Reject path on a fresh repo: staging work is discarded, base untouched.
    tmp2 = Path(tempfile.mkdtemp(prefix="slop-churner-smoke-reject-"))
    repo2 = tmp2 / "proj"
    repo2.mkdir()
    make_repo(repo2)
    cfg2 = Config(repo=repo2, base_branch="main", agent_cmd="pi",
                  max_iterations=3, test_cmd="true")
    planner.run_agent = stub
    runner.run_agent = stub
    stub_tests.n = 1  # start green
    r2 = run(cfg2, "add a subtract function")
    assert r2.all_done
    state2 = State.load(cfg2.state_path)
    assert state2.run_branch == "slop-churner/run"

    # diff_overview should report the staged change while it is pending.
    from slop_churner import gitutil
    ov = gitutil.diff_overview(repo2, "main", "slop-churner/run")
    assert any(f["path"] == "app.py" and f["added"] > 0 for f in ov["files"]), ov
    assert ov["added"] > 0 and ov["deleted"] >= 0
    assert any("app.py" in f["patch"] for f in ov["files"] if f["patch"])
    assert ov["commits"], "commit list should not be empty"
    # Missing-branch path degrades gracefully.
    ov2 = gitutil.diff_overview(repo2, "main", "slop-churner/nope")
    assert ov2["files"] == [] and ov2["added"] == 0

    engine.reject_run(cfg2, state2)
    branches = subprocess.run(["git", "branch"], cwd=str(repo2),
                              capture_output=True, text=True).stdout
    assert "slop-churner/" not in branches, f"staging branch should be gone:\n{branches}"
    assert "def subtract" not in (repo2 / "app.py").read_text(), \
        "main must be untouched after reject"
    wts = subprocess.run(["git", "worktree", "list"], cwd=str(repo2),
                         capture_output=True, text=True).stdout
    assert wts.count("\n") <= 1, f"worktrees should be cleaned up, got:\n{wts}"

    print("\nSMOKE TEST PASSED")
    return 0


def main_plan_supplied() -> int:
    """engine.run with a pre-supplied planner.Plan: planner agent must never run."""
    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-smoke-plan-"))
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)

    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true")

    plan = planner.Plan(
        test_cmd=None,
        tasks=[
            planner.Task(id=1, title="Add a subtract function",
                         description="Add subtract(a, b) to app.py returning a - b, with a test."),
            planner.Task(id=2, title="Add a multiply function",
                         description="Add multiply(a, b) to app.py returning a * b, with a test."),
        ],
    )

    class ImplStub:
        """Fake implementer/fixer agent; counts any planner-stage prompts it sees."""

        def __init__(self):
            self.planner_calls = 0

        def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
            if "planning stage" in prompt:
                self.planner_calls += 1
                raise AssertionError(
                    "planner agent must not be invoked with a pre-supplied plan"
                )
            if "self-review stage" in prompt:
                return AgentResult(True, "APPROVE\n- looks complete", 0, 0.1)
            app = cwd / "app.py"
            src = app.read_text()
            if "subtract" not in src:
                src += "\n\ndef subtract(a, b):\n    return a - b\n"
            if "multiply" not in src:
                src += "\n\ndef multiply(a, b):\n    return a * b\n"
            app.write_text(src)
            return AgentResult(True, "implemented", 0, 0.1)

    stub = ImplStub()
    planner.run_agent = stub          # patch where it's used (should never fire)
    runner.run_agent = stub
    stub_tests.n = 0                  # reset red-once counter
    runner.run_tests = stub_tests

    report = run(cfg, "add subtract and multiply", plan=plan)

    # Assertions -------------------------------------------------------------
    assert stub.planner_calls == 0, "planner agent must not be called"
    assert report.all_done, "expected all tasks to complete"
    assert len(report.done) == 2
    assert [t.id for t in report.done] == [1, 2]

    # Both supplied tasks must be staged on the run branch...
    branches = subprocess.run(["git", "branch"], cwd=str(repo),
                              capture_output=True, text=True).stdout
    assert "slop-churner/run" in branches, f"staging branch should exist:\n{branches}"
    sh(repo, "git", "checkout", "slop-churner/run")
    staged_src = (repo / "app.py").read_text()
    assert "def subtract" in staged_src and "def multiply" in staged_src, \
        "both supplied tasks should be staged on the run branch"
    sh(repo, "git", "checkout", "main")
    assert "def subtract" not in (repo / "app.py").read_text(), \
        "main stays unchanged throughout acceptance"

    # Acceptance retains both staged tasks without merging them into main.
    from slop_churner import engine
    from slop_churner.state import State
    state = State.load(cfg.state_path)
    engine.accept_run(cfg, state)
    main_src = (repo / "app.py").read_text()
    assert "def subtract" not in main_src and "def multiply" not in main_src, \
        "acceptance must keep the base unchanged"
    staged_src = subprocess.check_output(
        ["git", "show", "slop-churner/run:app.py"], cwd=str(repo), text=True)
    assert "def subtract" in staged_src and "def multiply" in staged_src

    # No leftover task worktrees; the accepted branch remains for review.
    wts = subprocess.run(["git", "worktree", "list"], cwd=str(repo),
                         capture_output=True, text=True).stdout
    assert wts.count("\n") <= 1, f"expected no extra worktrees, got:\n{wts}"
    branches = subprocess.run(["git", "branch"], cwd=str(repo),
                              capture_output=True, text=True).stdout
    assert "slop-churner/run" in branches, f"accepted branch must remain for review:\n{branches}"

    print("\nSMOKE TEST (pre-supplied plan) PASSED")
    return 0


def main_streaming() -> int:
    """run_agent streams stdout lines to on_output as they arrive."""
    from slop_churner import agent

    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-stream-"))
    # agent_cmd must accept the "-p <prompt>" args slop-churner passes it.
    script = tmp / "fake_agent"
    script.write_text("#!/bin/sh\necho a\nsleep 0.3\necho b\n")
    script.chmod(0o755)
    err_script = tmp / "fake_err"
    err_script.write_text("#!/bin/sh\necho out\n1>&2 echo err-line\nexit 3\n")
    err_script.chmod(0o755)
    slow_script = tmp / "fake_slow"
    slow_script.write_text("#!/bin/sh\necho early\nsleep 5\n")
    slow_script.chmod(0o755)

    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    cfg = Config(repo=repo, base_branch="main", agent_cmd=str(script))


    # 1) on_output receives every line, in order, BEFORE the process exits.
    seen: list[tuple[str, float]] = []
    t0 = time.time()
    r = agent.run_agent(cfg, "hello", cwd=tmp, label="stream test", quiet=True,
                        on_output=lambda line: seen.append((line, time.time())))
    t1 = time.time()
    assert r.ok and r.returncode == 0, r
    assert r.output == "a\nb", r.output
    assert [ln for ln, _ in seen] == ["a\n", "b\n"], seen
    # 'a' arrives while the child is still in its sleep (i.e. it is truly
    # streamed, not buffered until exit), and both lines precede the return.
    assert seen[0][1] - t0 < 0.25, "first line must arrive before the 0.3s sleep ends"
    assert all(t < t1 for _, t in seen)

    # 2) on_output=None keeps the old contract (stdout + [stderr] suffix).
    cfg2 = Config(repo=tmp / "proj", base_branch="main", agent_cmd=str(err_script))
    r2 = agent.run_agent(cfg2, "hello", cwd=tmp, label="err test", quiet=True)
    assert not r2.ok and r2.returncode == 3, r2
    assert r2.output == "out\n\n[stderr]\nerr-line", r2.output

    # 3) timeout kills the process and returns returncode -1.
    cfg3 = Config(repo=tmp / "proj", base_branch="main", agent_cmd=str(slow_script))
    streamed: list[str] = []
    r3 = agent.run_agent(cfg3, "hello", cwd=tmp, label="slow", quiet=True,
                         timeout=1, on_output=streamed.append)
    assert not r3.ok and r3.returncode == -1, r3
    assert "agent timed out after 1s" in r3.output, r3.output
    assert r3.output.endswith("early"), r3.output
    assert streamed == ["early\n"], streamed

    # 4) missing binary still maps to 127.
    cfg4 = Config(repo=tmp / "proj", base_branch="main", agent_cmd="definitely-not-a-real-agent")
    r4 = agent.run_agent(cfg4, "hello", cwd=tmp, label="missing", quiet=True)
    assert not r4.ok and r4.returncode == 127, r4
    assert "agent command not found" in r4.output, r4.output

    print("\nSMOKE TEST (streaming) PASSED")
    return 0


def main_pr() -> int:
    """cfg.pr_enabled defers forge.create_pr until explicit acceptance.

    Covers: success (URL printed), failure (notice + pr_created event),
    unexpected exception (run outcome unchanged), and pr disabled (no call).
    """
    from slop_churner import forge as forge_mod

    stub = StubAgent()
    calls: list[dict] = []
    mode = {"next": "ok"}

    def fake_create_pr(repo, base, head, title, body):
        calls.append(dict(repo=repo, base=base, head=head, title=title, body=body))
        m = mode["next"]
        if m == "ok":
            return forge_mod.PRResult(True, "https://example.com/pr/1", "created", "")
        if m == "fail":
            return forge_mod.PRResult(False, "", "", "no gh/glab CLI found on PATH")
        raise RuntimeError("boom: unexpected forge failure")

    forge_mod.create_pr = fake_create_pr

    def one_case(expect_call: bool, expect_event: bool):
        tmp = Path(tempfile.mkdtemp(prefix="slop-churner-smoke-pr-"))
        repo = tmp / "proj"
        repo.mkdir()
        make_repo(repo)
        remote = tmp / "remote.git"
        sh(tmp, "git", "init", "--bare", str(remote))
        sh(repo, "git", "remote", "add", "origin", str(remote))
        sh(repo, "git", "push", "origin", "main")
        cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                     max_iterations=3, test_cmd="true", pr_enabled=expect_call)
        planner.run_agent = stub
        runner.run_agent = stub
        runner.run_tests = stub_tests
        stub_tests.n = 1  # first test run red, second green
        seen: list[tuple[str, dict]] = []
        report = run(cfg, "add a subtract function",
                     sink=lambda ev, payload: seen.append((ev, payload)))
        assert report.all_done, "PR path must not change the run outcome"
        count_before = len(calls)
        assert not any(n == "pr_created" for n, p in seen), "no PR before acceptance"
        from slop_churner import engine
        from slop_churner.state import State
        state = State.load(cfg.state_path)
        from slop_churner.errors import SlopChurnerError
        try:
            engine.accept_run(cfg, state, sink=lambda ev, payload: seen.append((ev, payload)))
        except SlopChurnerError:
            assert mode["next"] != "ok", "successful PR should accept"
            assert State.load(cfg.state_path).run_branch is not None
        else:
            assert mode["next"] == "ok" or not expect_call
            assert State.load(cfg.state_path).run_branch is None
        assert len(calls) == count_before + int(expect_call)
        pr_events = [p for n, p in seen if n == "pr_created"]
        if expect_call:
            assert len(pr_events) == (1 if expect_event else 0), \
                f"expected {'a pr_created event' if expect_event else 'no event'}: {seen}"
            c = calls[-1]
            assert c["base"] == "main", c
            assert c["head"] == "slop-churner/run", c
            assert c["title"] == "slop-churner: add a subtract function", c
            assert "1. Add a subtract function \u2014 done" in c["body"], c["body"]
        else:
            assert not calls, "forge.create_pr must not be called with --pr unset"
            assert not pr_events, "no pr_created event when pr is disabled"
        return pr_events[0] if pr_events else None

    # 0) Explicit PR opt-out: forge is not called.
    one_case(expect_call=False, expect_event=False)

    # 1) Success: URL reported in the event payload.
    mode["next"] = "ok"
    ev = one_case(expect_call=True, expect_event=True)
    assert ev == {"url": "https://example.com/pr/1", "ok": True, "error": None}, ev

    # 2) Failure (e.g. no gh/glab CLI): notice + event, run still completes.
    mode["next"] = "fail"
    ev = one_case(expect_call=True, expect_event=True)
    assert ev == {"url": "", "ok": False, "error": "no gh/glab CLI found on PATH"}, ev

    # 3) Unexpected exception: reported and left retryable.
    mode["next"] = "raise"
    one_case(expect_call=True, expect_event=True)

    print("\nSMOKE TEST (pr) PASSED")
    return 0


class ReviewStub:
    """Fake agent that also answers the self-review stage with scripted verdicts.

    ``infra=True`` models a reviewer that cannot run at all (missing binary /
    timeout): the runner skips the advisory stage instead of gating on it.
    """

    def __init__(self, verdicts, infra: bool = False):
        self.verdicts = list(verdicts)
        self.review_calls = 0
        self.review_prompts: list[str] = []
        self.fix_prompts: list[str] = []
        self.infra = infra

    def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
        if "planning stage" in prompt:
            return AgentResult(True, PLAN_JSON, 0, 0.1)
        if "fix stage" in prompt:
            self.fix_prompts.append(prompt)
        if "self-review stage" in prompt:
            self.review_calls += 1
            self.review_prompts.append(prompt)
            if self.infra:
                return AgentResult(False, "sh: pi: command not found", 127, 0.1)
            v = self.verdicts[min(self.review_calls - 1, len(self.verdicts) - 1)]
            if kw.get("on_output"):
                kw["on_output"](v + "\n")
            return AgentResult(True, v, 0, 0.1)
        # implement / fix
        app = cwd / "app.py"
        if "subtract" not in app.read_text():
            app.write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def subtract(a, b):\n    return a - b\n"
            )
        return AgentResult(True, "implemented subtract", 0, 0.1)


def main_review() -> int:
    """Self-review stage: APPROVE -> DONE + review log; REJECT then APPROVE
    -> fix iteration; self_review=False -> no review call, no review log.

    The gate is `slop_churner.review.parse_verdict(agent.output)`, not a match
    on the reviewer's first line, and it fails closed:

    * a verdict buried under prose / bullets / markdown still decides the stage
      (both APPROVE and REJECT), in both directions;
    * a review that states no APPROVE/REJECT verdict token at all is treated as
      a rejection — the task goes back through the fix loop and the next fix
      prompt says why (`no APPROVE/REJECT verdict line` + the reviewer's text);
    * only a reviewer that cannot be consulted at all — an infra failure, or an
      agent that ran but produced nothing — skips the stage and lets the run
      continue into the PR stage.

    Every review attempt is also reported as a `step` event carrying `verdict`
    ('approve' / 'reject' / 'skipped'), `reason` and `issues`, with `ok` set to
    the gate's decision — so history can tell a rejected review from an
    approved one (see `steps.verdict` in slop_churner/store.py and
    tests/review_db_test.py).

    A review that is still rejecting when the iteration budget runs out is a
    reportable failure, not just a stage name: `task.last_error` leads with
    `review rejected (iteration i/N): <reason>` plus the reviewer's bullets, and
    the run report / CLI failure line say `review rejected` with the findings
    underneath (see `runner._review_rejection_error`).
    """

    def one_case(verdicts, self_review=True, infra=False, max_iterations=3):
        tmp = Path(tempfile.mkdtemp(prefix="slop-churner-smoke-review-"))
        repo = tmp / "proj"
        repo.mkdir()
        make_repo(repo)
        cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                     max_iterations=max_iterations, test_cmd="true",
                     self_review=self_review)
        stub = ReviewStub(verdicts, infra=infra)
        planner.run_agent = stub
        runner.run_agent = stub
        stub_tests.n = 1  # tests start green
        seen: list[tuple[str, dict]] = []
        # The runner reports the gate decision on stdout; capture it so the
        # assertions can check what the user is actually told.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            report = run(cfg, "add a subtract function",
                         sink=lambda ev, payload: seen.append((ev, payload)))
        return cfg, stub, seen, report, out.getvalue()

    # 1) APPROVE: task completes DONE and a NN-review.log exists.
    cfg, stub, seen, report, out = one_case(["APPROVE\n- looks good"])
    assert report.all_done and report.done[0].status.value == "done", report
    assert stub.review_calls == 1, stub.review_calls
    assert "review: APPROVE" in out, out
    assert "NO VERDICT" not in out, out
    logs = list(cfg.log_dir.glob("task*-*/[0-9][0-9]-review.log"))
    assert logs, f"expected a review log under {cfg.log_dir}, got: " \
                 f"{[str(p) for p in cfg.log_dir.rglob('*')]}"
    assert "APPROVE" in logs[0].read_text()
    steps = [p for n, p in seen if n == "step"]
    assert any(p["stage"] == "review" and p["ok"] for p in steps), steps
    # The step event records the gate verdict, not just that the reviewer ran.
    review_steps = [p for p in steps if p["stage"] == "review"]
    assert review_steps[0]["verdict"] == "approve", review_steps
    assert review_steps[0]["ok"] is True, review_steps
    assert review_steps[0]["issues"] == ["looks good"], review_steps
    assert any(n == "agent_output" and p["stage"] == "review" for n, p in seen)
    # The reviewer was given the evidence it needs to reject against: the
    # pre-task baseline commit and the test stage's output.
    assert stub.review_prompts, stub.review_calls
    rp = stub.review_prompts[0]
    base = rp.split("BASE COMMIT: ", 1)[1].splitlines()[0].strip()
    assert re.fullmatch(r"[0-9a-f]{4,40}", base), rp
    assert f"git diff {base}..HEAD" in rp, rp
    assert "TEST RESULTS:" in rp and "MUST emit REJECT" in rp, rp

    # 2) REJECT then APPROVE: one fix iteration (iterations == 2), then DONE.
    cfg, stub, seen, report, out = one_case([
        "REJECT: subtract not added\n- missing subtract",
        "APPROVE",
    ])
    assert report.all_done and report.done[0].status.value == "done", report
    assert report.done[0].iterations == 2, report.done[0].iterations
    assert stub.review_calls == 2, stub.review_calls
    stages = [p["stage"] for n, p in seen if n == "step"]
    assert stages[:6] == ["implement", "test", "review", "fix", "test", "review"], stages
    # Both review attempts are on record with the verdict they produced.
    review_steps = [p for n, p in seen if n == "step" and p["stage"] == "review"]
    assert [(p["ok"], p["verdict"]) for p in review_steps] == [(False, "reject"),
                                                               (True, "approve")], review_steps
    assert review_steps[0]["reason"] == "subtract not added", review_steps
    assert review_steps[0]["issues"] == ["missing subtract"], review_steps
    # The fix loop was really invoked, citing the failed review stage.
    assert any("PROBLEM: review" in p for p in stub.fix_prompts), stub.fix_prompts
    assert "review: REJECTED — subtract not added" in out, out
    # The fix iteration is labelled after the stage that actually failed.
    assert "fix (after review failure)" in out, out
    # The rejection itself (not just the stage name) reaches the implementer.
    assert any("REJECT: subtract not added" in p for p in stub.fix_prompts), \
        stub.fix_prompts

    # Change still staged on the run branch after the review-driven fix.
    branches = subprocess.run(["git", "branch"], cwd=str(cfg.repo),
                              capture_output=True, text=True).stdout
    assert "slop-churner/run" in branches, branches
    sh(cfg.repo, "git", "checkout", "slop-churner/run")
    assert "def subtract" in (cfg.repo / "app.py").read_text(), \
        "subtract should be staged on the run branch"
    sh(cfg.repo, "git", "checkout", "main")

    # 3) self_review=False: no review agent call, no review log.
    cfg, stub, seen, report, out = one_case(["REJECT: should never be asked"],
                                            self_review=False)
    assert report.all_done, report
    assert stub.review_calls == 0, stub.review_calls
    assert not list(cfg.log_dir.glob("task*-*/[0-9][0-9]-review.log")), \
        "no review log may be written when self_review is False"
    stages = [p["stage"] for n, p in seen if n == "step"]
    assert "review" not in stages, stages
    assert "review:" not in out, out

    # 4) Verdict buried under prose and bullets: parse_verdict scans the whole
    #    output, so the APPROVE still approves and nothing is re-run. This is
    #    the review output the old first-line string match used to rubber-stamp
    #    for the wrong reason (slop_churner/review.py).
    cfg, stub, seen, report, out = one_case([
        "All checks done. Summary of findings:\n\n"
        "- Completeness ok\n"
        "- APPROVE\n"
    ])
    assert report.all_done and report.done[0].status.value == "done", report
    assert stub.review_calls == 1, stub.review_calls
    assert report.done[0].iterations == 1, report.done[0].iterations
    stages = [p["stage"] for n, p in seen if n == "step"]
    assert stages == ["implement", "test", "review", "pr"], stages
    assert "review: APPROVE" in out, out
    assert "NO VERDICT" not in out and "REJECTED" not in out, out

    # 5) REJECT buried under prose/markdown also reaches the fix loop.
    cfg, stub, seen, report, out = one_case([
        "All tests pass and the diff matches the task spec. Final checks are:\n"
        "\n"
        "- one nit\n"
        "- **REJECT** — no test was added\n",
        "APPROVE",
    ])
    assert report.all_done and report.done[0].status.value == "done", report
    assert report.done[0].iterations == 2, report.done[0].iterations
    assert stub.review_calls == 2, stub.review_calls
    assert "review: REJECTED — no test was added" in out, out
    assert any("PROBLEM: review" in p for p in stub.fix_prompts), stub.fix_prompts

    # 6) No verdict token anywhere: fail closed. The reviewer ran fine (rc 0),
    #    so this is a failed gate, not an infra skip: back through the fix loop,
    #    with the next fix prompt saying that no verdict was emitted.
    cfg, stub, seen, report, out = one_case([
        "I inspected the diff; everything seems reasonable and matches the spec.",
        "APPROVE",
    ])
    assert report.all_done and report.done[0].status.value == "done", report
    assert stub.review_calls == 2, stub.review_calls
    assert report.done[0].iterations == 2, report.done[0].iterations
    stages = [p["stage"] for n, p in seen if n == "step"]
    assert stages[:6] == ["implement", "test", "review", "fix", "test",
                          "review"], stages
    review_steps = [p for n, p in seen if n == "step" and p["stage"] == "review"]
    assert review_steps[0]["ok"] is False and review_steps[0]["verdict"] == "reject", \
        f"the gate failed, so the review step failed: {review_steps}"
    assert review_steps[0]["reason"] == "reviewer emitted no APPROVE/REJECT verdict line", \
        review_steps
    assert review_steps[1]["verdict"] == "approve", review_steps
    assert "review: NO VERDICT — reviewer emitted no " \
           "APPROVE/REJECT line; re-running" in out, out
    assert "review: APPROVE" in out, out
    assert "fix (after review failure)" in out, out
    fixes = [p for p in stub.fix_prompts if "PROBLEM: review" in p]
    assert fixes, stub.fix_prompts
    assert any("no APPROVE/REJECT verdict line" in p for p in fixes), fixes
    assert any("everything seems reasonable" in p for p in fixes), \
        "the reviewer's own output should reach the fix prompt"
    log = fixes[0].split("LAST FAILURE LOG:", 1)[1].lstrip("\n")
    assert log.startswith("review rejected: reviewer emitted no "
                         "APPROVE/REJECT verdict line"), log

    # 7) A reviewer that produced nothing at all is not a review: the stage
    #    stays advisory (like an agent that cannot run) instead of looping.
    cfg, stub, seen, report, out = one_case([""])
    assert report.all_done and report.done[0].status.value == "done", report
    assert stub.review_calls == 1, stub.review_calls
    stages = [p["stage"] for n, p in seen if n == "step"]
    assert stages == ["implement", "test", "review", "pr"], stages
    assert "review: reviewer produced no output; skipping self-review" in out, out
    assert "NO VERDICT" not in out and "REJECTED" not in out, out
    skipped = [p for n, p in seen if n == "step" and p["stage"] == "review"][0]
    assert (skipped["verdict"], skipped["ok"]) == ("skipped", True), skipped
    assert skipped["reason"] == "reviewer produced no output", skipped

    # 8) Reviewer unavailable (missing agent binary / timeout): unchanged
    #    advisory path — print the skip and fall through to the PR stage.
    cfg, stub, seen, report, out = one_case(["APPROVE"], infra=True)
    assert report.all_done and report.done[0].status.value == "done", report
    assert stub.review_calls == 1, stub.review_calls
    assert report.done[0].iterations == 1, report.done[0].iterations
    stages = [p["stage"] for n, p in seen if n == "step"]
    assert stages == ["implement", "test", "review", "pr"], stages
    assert "review: agent unavailable" in out, out
    assert "skipping self-review" in out, out
    assert "NO VERDICT" not in out and "REJECTED" not in out, out
    assert not stub.fix_prompts, stub.fix_prompts
    skipped = [p for n, p in seen if n == "step" and p["stage"] == "review"][0]
    assert (skipped["verdict"], skipped["ok"]) == ("skipped", True), skipped
    assert skipped["reason"].startswith("reviewer unavailable: sh: pi"), skipped

    # 9) Still REJECTING on the last allowed iteration: the failure has to say
    #    what the reviewer found. `stage=review` + the tail of a 4000-char review
    #    transcript left the run report quoting one arbitrary final line of
    #    prose, so a task that burned its last iteration on a rejection was
    #    reported as a failure with no findings at all.
    from slop_churner.state import State as _State
    rejection = ("REJECT: acceptance criterion N not implemented\n"
                 "- criterion N missing\n"
                 "- no test for N")
    cfg, stub, seen, report, out = one_case([rejection], max_iterations=2)
    assert not report.all_done and len(report.failed) == 1, report
    task = report.failed[0]
    assert task.status.value == "failed" and task.iterations == 2, task.to_dict()
    assert stub.review_calls == 2, stub.review_calls
    stages = [p["stage"] for n, p in seen if n == "step"]
    assert stages == ["implement", "test", "review", "fix", "test", "review"], stages

    err = task.last_error or ""
    assert err.startswith("review rejected (iteration 2/2): "
                          "acceptance criterion N not implemented"), err
    assert "- criterion N missing" in err and "- no test for N" in err, err
    assert "--- reviewer output ---" in err, err
    transcript = err.split("--- reviewer output ---", 1)[1]
    assert "REJECT: acceptance criterion N not implemented" in transcript, transcript
    assert len(err) <= 4000, len(err)
    assert "stage=review" not in err, err

    # The reviewer's findings reach the user live and in the run report.
    assert out.count("review: REJECTED — acceptance criterion N not implemented") == 2, out
    assert "    ✗ failed — review rejected" in out, out
    assert "(see .slop-churner/logs)" not in out, out
    lines = out.splitlines()
    at = [i for i, l in enumerate(lines)
          if l.startswith("    ✗ 1. Add a subtract function")
          and l.endswith("— review rejected")]
    assert at, out
    assert lines[at[0] + 1:at[0] + 3] == ["        - criterion N missing",
                                          "        - no test for N"], lines[at[0]:at[0] + 4]

    # …and through state.json / the task_updated event the DB is built from.
    updated = [p for n, p in seen if n == "task_updated"]
    assert any((p.get("last_error") or "").startswith("review rejected (iteration 2/2)")
               for p in updated), updated
    state = _State.load(cfg.state_path)
    assert state is not None and state.tasks[0].last_error == err, state.tasks[0]

    # A rejected task keeps its worktree, findings and transcript inspectable.
    wt = Path(task.worktree or "")
    assert wt.is_dir(), f"failed task worktree must stay in place: {task.worktree}"
    assert "def subtract" in (wt / "app.py").read_text(), (wt / "app.py").read_text()
    review_logs = list(cfg.log_dir.glob("task*-*/[0-9][0-9]-review.log"))
    assert len(review_logs) == 2, [str(p) for p in review_logs]

    # 10) A long review transcript still fits the 4000-char cap without burying
    #     the verdict: the header and bullets survive, the quoted output is the
    #     part that gets trimmed.
    long_review = ("REJECT: acceptance criterion Z not implemented\n"
                   "- criterion Z missing\n\n"
                   + "reviewer analysis of the diff\n" * 1200)
    cfg, stub, seen, report, out = one_case([long_review], max_iterations=1)
    assert not report.all_done and len(report.failed) == 1, report
    err = report.failed[0].last_error or ""
    assert err.startswith("review rejected (iteration 1/1): "
                          "acceptance criterion Z not implemented"), err[:200]
    assert "- criterion Z missing" in err, err[:400]
    assert "--- reviewer output ---" in err, err[:400]
    assert "...[truncated]..." in err, err[-400:]
    assert len(err) <= 4000, len(err)

    print("\nSMOKE TEST (self-review) PASSED")
    return 0


def main_state_review() -> int:
    """Status.REVIEW exists, is non-terminal, and Task round-trips it."""
    import json

    from slop_churner.state import State, Status, Task, TERMINAL

    assert Status.REVIEW.value == "review"
    assert Status.REVIEW not in TERMINAL, "REVIEW is a non-terminal status"

    t = Task(id=1, title="t", description="d", status=Status.REVIEW)
    d = t.to_dict()
    assert d["status"] == "review", d
    t2 = Task.from_dict(d)
    assert t2.status is Status.REVIEW
    assert t2.title == t.title and t2.description == t.description
    assert t2.iterations == 0 and t2.last_error is None

    # The pre-task baseline round-trips through to_dict/from_dict, and a task
    # written before the field existed still loads (with no baseline).
    assert t.base_commit is None, "base_commit must default to None"
    t.base_commit = "abc1234"
    assert t.to_dict()["base_commit"] == "abc1234", t.to_dict()
    assert Task.from_dict(t.to_dict()).base_commit == "abc1234"
    assert Task.from_dict({k: v for k, v in d.items() if k != "base_commit"}).base_commit is None

    # Config: self_review defaults to True, can be turned off.
    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-state-"))
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    assert Config(repo=repo, base_branch="main", agent_cmd="pi").self_review is True
    assert Config(repo=repo, base_branch="main", agent_cmd="pi",
                  self_review=False).self_review is False

    # State.save/load keeps the baseline, and a state.json written before the
    # key existed still loads.
    st = State(prompt="p", base_branch="main", test_cmd="true", tasks=[t])
    st.save(tmp / "state.json")
    loaded = State.load(tmp / "state.json")
    assert loaded is not None and loaded.tasks[0].base_commit == "abc1234", \
        "state.json must round-trip base_commit"
    raw = json.loads((tmp / "state.json").read_text())
    raw["tasks"][0].pop("base_commit")
    (tmp / "state.json").write_text(json.dumps(raw))
    legacy = State.load(tmp / "state.json")
    assert legacy is not None and legacy.tasks[0].base_commit is None, \
        "an old state.json without base_commit must still load"

    print("\nSMOKE TEST (state/review) PASSED")
    return 0


def main_auto_stash() -> int:
    """Auto-stash: dirty repo is stashed before run, popped after."""
    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-smoke-stash-"))
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)

    # Make the repo dirty: modify a tracked file and add an untracked file.
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n\n# local hack\n")
    (repo / "untracked.txt").write_text("temporary work\n")

    # Confirm it's dirty before we start.
    import slop_churner.gitutil as gu
    assert not gu.is_clean(repo), "repo should be dirty before run"

    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true", auto_stash=True)
    stub = StubAgent()
    planner.run_agent = stub
    runner.run_agent = stub
    runner.run_tests = stub_tests
    stub_tests.n = 1  # start green

    report = run(cfg, "add a subtract function")
    assert report.all_done, f"run should succeed with auto_stash: {report.failed}"

    # After the run, the stash should be popped and the working tree restored.
    # The untracked file should be back, and app.py should have the local hack.
    assert (repo / "untracked.txt").exists(), \
        "untracked file should be restored after stash pop"
    assert "# local hack" in (repo / "app.py").read_text(), \
        "local modification should be restored after stash pop"
    # The repo should NOT have a stash entry left over.
    stash_list = subprocess.run(["git", "stash", "list"], cwd=str(repo),
                                capture_output=True, text=True).stdout
    assert "slop-churner-auto-stash" not in stash_list, \
        f"stash should be popped, but got: {stash_list}"

    print("\nSMOKE TEST (auto-stash) PASSED")
    return 0


def main_no_auto_stash() -> int:
    """auto_stash=False: dirty repo fails per-task (no traceback), run completes."""
    from slop_churner.state import State as _State
    from slop_churner.state import Status as _Status

    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-smoke-nostash-"))
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)

    # Make the repo dirty.
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n\n# dirty\n")

    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true", auto_stash=False)
    stub = StubAgent()
    planner.run_agent = stub
    runner.run_agent = stub
    runner.run_tests = stub_tests
    stub_tests.n = 1

    # The run must NOT raise (no traceback): the dirty base makes the affected
    # task(s) fail per-task with a remediation hint, and the run completes.
    report = run(cfg, "add a subtract function")
    assert len(report.failed) == 1, f"expected the task to fail: {report.failed}"
    failed = report.failed[0]
    assert failed.status == _Status.FAILED
    err = failed.last_error or ""
    assert "not clean" in err.lower() or "base preparation failed" in err.lower(), err
    assert "commit" in err and "stash" in err and "--auto-stash" in err, err

    # State is saved so `slop-churner status` reports the failure.
    state = _State.load(cfg.state_path)
    assert state is not None and state.tasks[0].status == _Status.FAILED
    assert state.tasks[0].last_error

    print("\nSMOKE TEST (no-auto-stash) PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main() or main_plan_supplied() or main_streaming()
                      or main_pr() or main_review() or main_state_review()
                      or main_auto_stash() or main_no_auto_stash())
