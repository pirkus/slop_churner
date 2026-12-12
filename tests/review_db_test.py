"""Offline tests for the review verdict as a first-class column in the steps DB.

The self-review gate (slop_churner/runner.py) decides approve / reject from
`slop_churner/review.parse_verdict`, and history must be able to say which one
happened: `ok` alone says nothing about a review stage that ran successfully and
then refused the work. So the review `step` event carries `verdict`
('approve' / 'reject' / 'skipped'), `reason` and `issues`, and `steps.verdict`
stores it (NULL for every other stage).

Covered here:

* the event -> DB -> `Store.get_steps` round trip keeps the verdict (and a
  rejected review keeps `ok = 0`);
* review verdicts are groupable in SQL, i.e. "how many reviews were rejected?"
  is answerable from the database after a run;
* a database written before the column existed still opens and gains it
  (mirrors the runs plan_test_cmd/pr_url/archived migration);
* the runner really emits those fields, end to end with a stubbed reviewer that
  rejects once and approves on the fix iteration.

Run:  python3 -m pytest -q tests/review_db_test.py
      python3 tests/review_db_test.py
"""
from __future__ import annotations

import contextlib
import io
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import planner, runner  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.engine import run  # noqa: E402
from slop_churner.store import Store  # noqa: E402

REJECT_EVENT = {
    "task_id": 1,
    "iteration": 1,
    "stage": "review",
    "ok": False,
    "output": "REJECT: missing tests\n- no test added",
    "duration": 1.25,
    "verdict": "reject",
    "reason": "missing tests",
    "issues": ["no test added"],
}


def check(name: str, cond: bool) -> None:
    if not cond:
        raise AssertionError(name)
    print(f"ok - {name}")


def new_run(store: Store) -> int:
    return store.create_run("/tmp/repo", "add a subtract function", {})


def columns(store: Store, table: str) -> set[str]:
    return {r[1] for r in store._conn.execute(f"PRAGMA table_info({table})")}


# ---------------------------------------------------------------------------
# Event -> DB -> get_steps round trip
# ---------------------------------------------------------------------------

def test_review_step_round_trips_the_verdict(tmp: Path) -> None:
    """A rejected review survives the store with its verdict intact."""
    store = Store(tmp / "review.db")
    rid = new_run(store)
    store.apply_event(rid, "step", REJECT_EVENT)

    step = store.get_steps(rid)[0]
    check("stage preserved", step["stage"] == "review")
    check("rejected review stores ok=0", step["ok"] == 0)
    check("verdict preserved", step["verdict"] == "reject")
    check("verdict is plain TEXT", isinstance(step["verdict"], str))
    check("output still carries the reviewer's text",
          "missing tests" in step["output"])
    check("iteration/duration preserved",
          step["iteration"] == 1 and step["duration"] == 1.25)

    # add_step is the other writer; it must persist the verdict too.
    store.add_step(rid, REJECT_EVENT)
    store.add_step(rid, {"task_id": 1, "iteration": 2, "stage": "review",
                         "ok": True, "output": "APPROVE", "duration": 0.5,
                         "verdict": "approve", "reason": "", "issues": []})
    verdicts = [s["verdict"] for s in store.get_steps(rid)]
    check("add_step persists the verdict", verdicts == ["reject", "reject", "approve"])

    # Non-review stages have no verdict to record.
    store.apply_event(rid, "step", {"task_id": 1, "iteration": 1, "stage": "test",
                                    "ok": True, "output": "2 passed", "duration": 0.1})
    store.apply_event(rid, "step", {"task_id": 1, "iteration": 1, "stage": "implement",
                                    "ok": True, "output": "implemented", "duration": 0.2})
    test_step = next(s for s in store.get_steps(rid) if s["stage"] == "test")
    check("a step event without a verdict stores NULL", test_step["verdict"] is None)
    impl_step = next(s for s in store.get_steps(rid) if s["stage"] == "implement")
    check("old-style step events still work", impl_step["verdict"] is None)

    # The value survives a reopen.
    store.close()
    reopened = Store(tmp / "review.db")
    check("verdict survives reopen",
          [s["verdict"] for s in reopened.get_steps(rid)][:3] == ["reject", "reject", "approve"])
    reopened.close()


def test_review_verdicts_are_groupable_in_sql(tmp: Path) -> None:
    """'How many reviews were rejected?' is answerable straight from the DB."""
    store = Store(tmp / "group.db")
    rid = new_run(store)
    for i, (ok, verdict) in enumerate([(False, "reject"), (True, "approve"),
                                      (True, "skipped"), (False, "reject")], start=1):
        store.apply_event(rid, "step", {
            "task_id": 1, "iteration": i, "stage": "review", "ok": ok,
            "output": f"review {i}", "duration": 0.1, "verdict": verdict,
        })
    store.apply_event(rid, "step", {"task_id": 1, "iteration": 1, "stage": "test",
                                    "ok": True, "output": "1 passed", "duration": 0.1})

    rows = dict(store._conn.execute(
        "SELECT verdict, COUNT(*) FROM steps WHERE stage = 'review' GROUP BY verdict"
    ).fetchall())
    check("rejected reviews counted by verdict", rows == {"reject": 2, "approve": 1, "skipped": 1})
    check("verdict is NULL for non-review stages", store._conn.execute(
        "SELECT COUNT(*) FROM steps WHERE stage != 'review' AND verdict IS NOT NULL"
    ).fetchone()[0] == 0)
    rejected = store._conn.execute(
        "SELECT COUNT(*) FROM steps WHERE stage = 'review' AND ok = 0"
    ).fetchone()[0]
    check("ok=0 review rows are the rejected ones", rejected == 2)
    store.close()


# ---------------------------------------------------------------------------
# Migration for databases written before the column existed
# ---------------------------------------------------------------------------

def make_old_steps_db(path: Path) -> None:
    """A database as it was written before review verdicts were recorded."""
    conn = sqlite3.connect(str(path))
    conn.executescript("""
    CREATE TABLE runs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        repo        TEXT NOT NULL,
        prompt      TEXT NOT NULL,
        params      TEXT NOT NULL DEFAULT '{}',
        status      TEXT NOT NULL DEFAULT 'queued',
        error       TEXT,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        finished_at TEXT
    );
    CREATE TABLE tasks (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id      INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        task_id     INTEGER NOT NULL,
        title       TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        status      TEXT NOT NULL DEFAULT 'pending',
        iterations  INTEGER NOT NULL DEFAULT 0,
        branch      TEXT,
        worktree    TEXT,
        last_error  TEXT,
        summary     TEXT,
        updated_at  TEXT NOT NULL,
        UNIQUE (run_id, task_id)
    );
    CREATE TABLE steps (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id      INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        task_id     INTEGER NOT NULL,
        iteration   INTEGER NOT NULL DEFAULT 0,
        stage       TEXT NOT NULL,
        ok          INTEGER,
        output      TEXT,
        duration    REAL,
        created_at  TEXT NOT NULL
    );
    INSERT INTO runs (repo, prompt, params, created_at, updated_at)
    VALUES ('repo', 'prompt', '{}', 't', 't');
    INSERT INTO steps (run_id, task_id, iteration, stage, ok, output, duration, created_at)
    VALUES (1, 1, 1, 'review', 1, 'REJECT: missing tests', 0.5, 't');
    """)
    conn.commit()
    conn.close()


def test_old_db_gains_the_verdict_column(tmp: Path) -> None:
    """Opening a pre-migration database adds steps.verdict and keeps its rows."""
    old = tmp / "old.db"
    make_old_steps_db(old)
    store = Store(old)

    check("migrated steps table has verdict", "verdict" in columns(store, "steps"))
    rows = store.get_steps(1)
    check("legacy step rows survive the migration", len(rows) == 1)
    check("legacy review rows have no recorded verdict", rows[0]["verdict"] is None)
    check("legacy review rows keep their old ok", rows[0]["ok"] == 1)

    # New reviews are recorded from now on.
    store.apply_event(1, "step", REJECT_EVENT)
    check("new review verdicts are stored in the migrated db",
          store.get_steps(1)[-1]["verdict"] == "reject")
    store.close()

    # A freshly created database gets the column straight from _SCHEMA.
    fresh = Store(tmp / "fresh.db")
    check("fresh db has the verdict column", "verdict" in columns(fresh, "steps"))
    fresh.close()


# ---------------------------------------------------------------------------
# The runner really records the gate verdict it applied
# ---------------------------------------------------------------------------

PLAN_JSON = ('{"test_cmd": "true", "tasks": [{"title": "Add a subtract function", '
             '"description": "Add subtract(a, b) to app.py returning a - b."}]}')


class ReviewStub:
    """Stubbed agent: the reviewer rejects once, then approves on the fix pass."""

    def __init__(self, verdicts: list[str]):
        self.verdicts = list(verdicts)
        self.review_calls = 0

    def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
        if "planning stage" in prompt:
            return AgentResult(True, PLAN_JSON, 0, 0.1)
        if "self-review stage" in prompt:
            self.review_calls += 1
            v = self.verdicts[min(self.review_calls - 1, len(self.verdicts) - 1)]
            return AgentResult(True, v, 0, 0.1)
        app = cwd / "app.py"
        if "subtract" not in app.read_text():
            app.write_text("def add(a, b):\n    return a + b\n\n"
                           "def subtract(a, b):\n    return a - b\n")
        return AgentResult(True, "implemented subtract", 0, 0.1)


def green_tests(cfg, wt, test_cmd):
    return runner.StageResult(True, "2 passed", 0)


def test_runner_records_the_gate_verdict(tmp: Path) -> None:
    """The stored review rows say approve/reject, not just 'the agent ran'."""
    from tests.smoke import make_repo

    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true")
    store = Store(tmp / "run.db")
    rid = store.create_run(str(repo), "add a subtract function", {})

    stub = ReviewStub(["REJECT: missing tests\n- no test added\n- nothing verified",
                       "APPROVE"])
    planner.run_agent = stub
    runner.run_agent = stub
    runner.run_tests = green_tests

    seen: list[tuple[str, dict]] = []

    def sink(name: str, data: dict) -> None:
        seen.append((name, data))
        store.apply_event(rid, name, data)

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        report = run(cfg, "add a subtract function", sink=sink)
    assert report.all_done, report

    events = [p for n, p in seen if n == "step" and p["stage"] == "review"]
    check("both review attempts emitted a step event", len(events) == 2)
    check("rejected review event is ok=False", events[0]["ok"] is False)
    check("rejected review event names the verdict", events[0]["verdict"] == "reject")
    check("rejected review event carries the reason", events[0]["reason"] == "missing tests")
    check("rejected review event carries the issues",
          events[0]["issues"] == ["no test added", "nothing verified"])
    check("approved review event is ok=True", events[1]["ok"] is True)
    check("approved review event names the verdict", events[1]["verdict"] == "approve")

    rows = [s for s in store.get_steps(rid) if s["stage"] == "review"]
    check("review verdicts land in the DB", [s["verdict"] for s in rows] == ["reject", "approve"])
    check("rejected review row is a failed row", rows[0]["ok"] == 0)
    counts = dict(store._conn.execute(
        "SELECT verdict, COUNT(*) FROM steps WHERE stage = 'review' GROUP BY verdict"
    ).fetchall())
    check("the run's verdicts are groupable in SQL", counts == {"reject": 1, "approve": 1})
    store.close()


def test_skipped_review_is_recorded_as_skipped(tmp: Path) -> None:
    """A reviewer that cannot run leaves the stage advisory: verdict='skipped', ok=1."""
    from tests.smoke import make_repo

    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true")
    store = Store(tmp / "skipped.db")
    rid = store.create_run(str(repo), "add a subtract function", {})

    stub = ReviewStub(["APPROVE"])

    def unavailable_reviewer(cfg, prompt, *, cwd, **kw):
        # The reviewer stage alone models a missing agent binary.
        if "self-review stage" in prompt:
            return AgentResult(False, "sh: pi: command not found", 127, 0.1)
        return stub(cfg, prompt, cwd=cwd, **kw)

    planner.run_agent = stub
    runner.run_agent = unavailable_reviewer
    runner.run_tests = green_tests

    def sink(name: str, data: dict) -> None:
        store.apply_event(rid, name, data)

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        report = run(cfg, "add a subtract function", sink=sink)
    assert report.all_done, report

    rows = [s for s in store.get_steps(rid) if s["stage"] == "review"]
    check("skipped review is still a step row", len(rows) == 1)
    check("skipped review verdict is recorded", rows[0]["verdict"] == "skipped")
    check("skipped review does not fail the stage", rows[0]["ok"] == 1)
    store.close()


def main() -> int:
    for fn in (test_review_step_round_trips_the_verdict,
               test_review_verdicts_are_groupable_in_sql,
               test_old_db_gains_the_verdict_column,
               test_runner_records_the_gate_verdict,
               test_skipped_review_is_recorded_as_skipped):
        with tempfile.TemporaryDirectory(prefix="slop-churner-review-db-") as d:
            fn(Path(d))
    print("\nREVIEW DB TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
