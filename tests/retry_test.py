"""Offline tests for retry/failure handling in slop-churner.

Covers:
  1. Dirty base repo fails affected tasks gracefully (no raise); state.failed() reflects it.
  2. auto_stash enabled: dirty base is stashed before the run and restored after.
  3. retry-failed reset logic: failed tasks become pending, done tasks stay done.

Run:  python3 tests/retry_test.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import engine, planner, runner  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.state import State, Status, Task  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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
  "test_cmd": "true",
  "tasks": [
    {
      "title": "Add a subtract function",
      "description": "Add subtract(a, b) to app.py returning a - b, with a test."
    }
  ]
}
"""


class StubAgent:
    """Fake agent: planner returns JSON; implementer edits a file."""

    def __init__(self):
        self.calls = 0

    def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
        self.calls += 1
        if "planning stage" in prompt:
            return AgentResult(True, PLAN_JSON, 0, 0.1)
        if "self-review stage" in prompt:
            return AgentResult(True, "APPROVE\n- looks complete", 0, 0.1)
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


def check(name: str, cond: bool) -> None:
    if not cond:
        raise AssertionError(name)
    print(f"ok - {name}")


# ---------------------------------------------------------------------------
# Test 1: Dirty base repo fails tasks gracefully without raising
# ---------------------------------------------------------------------------

def test_dirty_base_fails_gracefully(tmp: Path) -> None:
    """With auto_stash=False, a dirty base repo causes per-task failure, no crash."""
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

    # The run must NOT raise: tasks fail per-task with a remediation hint.
    report = engine.run(cfg, "add a subtract function")
    check("run completes without raising", True)
    check("no tasks done", report.done == [])
    check("failed task is listed in the report", len(report.failed) == 1)

    failed = report.failed[0]
    check("task status is failed", failed.status == Status.FAILED)
    err = failed.last_error or ""
    check("error explains the dirty base",
          "not clean" in err.lower() or "base preparation failed" in err.lower())
    check("error includes commit/stash remediation hint",
          "commit" in err and "stash" in err and "--auto-stash" in err)

    # State is saved so `slop-churner status` reports the failure.
    state = State.load(cfg.state_path)
    check("state saved", state is not None)
    assert state is not None
    check("state.failed() reflects the failure", len(state.failed()) == 1)
    check("state.failed()[0].status == FAILED", state.failed()[0].status == Status.FAILED)
    check("state.failed()[0].last_error is set", bool(state.failed()[0].last_error))


# ---------------------------------------------------------------------------
# Test 2: auto_stash enabled stashes dirty base before run, restores after
# ---------------------------------------------------------------------------

def test_auto_stash_stashes_and_restores(tmp: Path) -> None:
    """With auto_stash=True, a dirty base is stashed before the run and restored after."""
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)

    # Make the repo dirty: modify a tracked file and add an untracked file.
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n\n# local hack\n")
    (repo / "untracked.txt").write_text("temporary work\n")

    import slop_churner.gitutil as gu
    check("repo is dirty before run", not gu.is_clean(repo))

    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true", auto_stash=True)
    stub = StubAgent()
    planner.run_agent = stub
    runner.run_agent = stub

    report = engine.run(cfg, "add a subtract function")
    check("run completes with auto_stash", True)
    check("task done", len(report.done) == 1 and report.all_done)

    # After the run, the stash should be popped and the working tree restored.
    check("untracked file restored", (repo / "untracked.txt").exists())
    check("local modification restored", "# local hack" in (repo / "app.py").read_text())

    # The repo should NOT have a leftover stash entry.
    stash_list = subprocess.run(["git", "stash", "list"], cwd=str(repo),
                                capture_output=True, text=True).stdout
    check("no leftover stash entry", "slop-churner-auto-stash" not in stash_list)


# ---------------------------------------------------------------------------
# Test 3: retry-failed reset logic works against a saved state file
# ---------------------------------------------------------------------------

def test_retry_failed_reset_logic(tmp: Path) -> None:
    """retry-failed resets failed tasks to pending; done tasks stay done."""
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)

    # Build a state file with a mix of statuses: failed, done, pending.
    state = State(
        prompt="add a subtract function",
        base_branch="main",
        test_cmd="true",
        tasks=[
            Task(id=1, title="Task A", description="first task",
                 status=Status.FAILED, iterations=2, last_error="some error"),
            Task(id=2, title="Task B", description="second task",
                 status=Status.DONE, iterations=1),
            Task(id=3, title="Task C", description="third task",
                 status=Status.PENDING, iterations=0),
            Task(id=4, title="Task D", description="fourth task",
                 status=Status.FAILED, iterations=3, last_error="another error"),
        ],
    )
    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true", auto_stash=False)
    state.save(cfg.state_path)

    # Verify the state file was written correctly.
    loaded = State.load(cfg.state_path)
    check("state file loaded", loaded is not None)
    assert loaded is not None
    check("state has 4 tasks", len(loaded.tasks) == 4)
    check("state.failed() has 2 tasks", len(loaded.failed()) == 2)
    check("state.done() has 1 task", len(loaded.done()) == 1)

    # Simulate the retry-failed reset logic (as in cli.cmd_retry_failed):
    # failed tasks become PENDING, iterations reset to 0, last_error cleared.
    failed = loaded.failed()
    check("2 failed tasks found", len(failed) == 2)
    for task in failed:
        task.status = Status.PENDING
        task.iterations = 0
        task.last_error = None
    loaded.save(cfg.state_path)

    # Reload and verify the reset.
    after = State.load(cfg.state_path)
    check("state reloaded after reset", after is not None)
    assert after is not None
    check("no failed tasks after reset", len(after.failed()) == 0)
    check("done task still done", len(after.done()) == 1)
    check("done task status is DONE", after.done()[0].status == Status.DONE)
    check("done task id is 2", after.done()[0].id == 2)

    # The previously-failed tasks (id=1, id=4) are now PENDING.
    task1 = after.by_id(1)
    task4 = after.by_id(4)
    check("task 1 is PENDING", task1 is not None and task1.status == Status.PENDING)
    check("task 4 is PENDING", task4 is not None and task4.status == Status.PENDING)
    check("task 1 iterations reset to 0", task1 is not None and task1.iterations == 0)
    check("task 4 iterations reset to 0", task4 is not None and task4.iterations == 0)
    check("task 1 last_error cleared", task1 is not None and task1.last_error is None)
    check("task 4 last_error cleared", task4 is not None and task4.last_error is None)

    # The pending task (id=3) is still PENDING.
    task3 = after.by_id(3)
    check("task 3 still PENDING", task3 is not None and task3.status == Status.PENDING)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    tests = [
        ("dirty base fails gracefully", test_dirty_base_fails_gracefully),
        ("auto_stash stashes and restores", test_auto_stash_stashes_and_restores),
        ("retry-failed reset logic", test_retry_failed_reset_logic),
    ]
    for name, fn in tests:
        with tempfile.TemporaryDirectory(prefix="slop-churner-retry-") as d:
            fn(Path(d))
    print("\nRETRY TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
