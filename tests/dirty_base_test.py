"""Offline test: dirty base repo must fail per-task, not crash the run.

Run:  python3 tests/dirty_base_test.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import planner, runner  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.engine import run  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.state import State, Status  # noqa: E402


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


def dirty_tree(repo: Path) -> None:
    (repo / "scratch.py").write_text("x = 1\n")


def check(name: str, cond: bool) -> None:
    if not cond:
        raise AssertionError(name)
    print(f"ok - {name}")


def test_no_auto_stash_fails_per_task(tmp: Path) -> None:
    """--no-auto-stash against a dirty tree: task fails with a hint, run completes."""
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    dirty_tree(repo)

    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true", auto_stash=False)
    stub = StubAgent()
    planner.run_agent = stub
    runner.run_agent = stub

    # Must not raise (no traceback): the run completes with failed tasks.
    report = run(cfg, "add a subtract function")
    check("run completes without crashing", True)
    check("no tasks done", report.done == [])
    check("failed task is listed in the report", len(report.failed) == 1)
    failed = report.failed[0]
    check("task status is failed", failed.status == Status.FAILED)
    err = failed.last_error or ""
    check("error explains the dirty base", "not clean" in err or "base preparation failed" in err)
    check("error includes commit/stash remediation hint",
          "commit" in err and "stash" in err and "--auto-stash" in err)

    # State is saved so `slop-churner status` shows the failure.
    state = State.load(cfg.state_path)
    check("state saved", state is not None)
    assert state is not None
    check("persisted task is failed", state.tasks[0].status == Status.FAILED)
    check("persisted task has last_error", bool(state.tasks[0].last_error))


def test_auto_stash_proceeds(tmp: Path) -> None:
    """Default (auto-stash) against a dirty tree: the run still completes."""
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    dirty_tree(repo)

    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true", auto_stash=True)
    stub = StubAgent()
    planner.run_agent = stub
    runner.run_agent = stub

    report = run(cfg, "add a subtract function")
    check("run completes with auto-stash", True)
    check("task done", len(report.done) == 1 and report.all_done)

    # The dirty working tree was restored after the run.
    check("dirty file restored", (repo / "scratch.py").exists())
    st = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo),
                        capture_output=True, text=True).stdout
    check("working tree dirty again after run", "scratch.py" in st)


def main() -> int:
    for fn in (test_no_auto_stash_fails_per_task, test_auto_stash_proceeds):
        with tempfile.TemporaryDirectory(prefix="slop-churner-dirty-") as d:
            fn(Path(d))
    print("\nDIRTY-BASE TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
