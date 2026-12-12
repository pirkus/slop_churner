"""Offline test for slop_churner.store archive support and migration.

Also covers the `steps.verdict` column: what the self-review stage decided
('approve' / 'reject' / 'skipped') is part of the step record, and databases
written before it existed must gain the column (see tests/review_db_test.py for
the runner/API side of the same change).

Run:  python3 tests/store_test.py
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner.store import Store  # noqa: E402


def check(name: str, cond: bool) -> None:
    if not cond:
        raise AssertionError(name)
    print(f"ok - {name}")


def make_old_schema_db(path: Path) -> None:
    """Create a database with the pre-archived schema (no plan_test_cmd either)."""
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
    INSERT INTO runs (repo, prompt, params, created_at, updated_at)
    VALUES ('repo', 'prompt', '{}', 't', 't');
    INSERT INTO steps (run_id, task_id, iteration, stage, ok, output, duration, created_at)
    VALUES (1, 1, 1, 'review', 1, 'REJECT: missing tests', 0.5, 't');
    """)
    conn.commit()
    conn.close()


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="slop-churner-store-test-"))

    # Migration: a pre-existing database (created before archived existed)
    # must open cleanly and gain the column.
    old_db = tmp / "old.db"
    make_old_schema_db(old_db)
    s = Store(old_db)
    cols = {r[1] for r in s._conn.execute("PRAGMA table_info(runs)")}
    check("migrated db has archived column", "archived" in cols)
    check("migrated db has pr_url column", "pr_url" in cols)
    check("legacy runs retain empty PR metadata", s.get_run(1)["pr_url"] is None)
    check("migrated db keeps old rows", len(s.list_runs()) == 2)

    # steps.verdict: an old steps table gains the column, its rows survive.
    step_cols = {r[1] for r in s._conn.execute("PRAGMA table_info(steps)")}
    check("migrated db has steps.verdict column", "verdict" in step_cols)
    legacy = s.get_steps(1)
    check("migrated db keeps old step rows", len(legacy) == 1)
    check("legacy review step has no recorded verdict", legacy[0]["verdict"] is None)
    check("legacy step rows keep their old ok", legacy[0]["ok"] == 1)
    s.apply_event(1, "step", {"task_id": 1, "iteration": 2, "stage": "review",
                              "ok": False, "output": "REJECT: missing tests",
                              "duration": 0.5, "verdict": "reject",
                              "reason": "missing tests",
                              "issues": ["no test added"]})
    check("rejected review round-trips the verdict",
          s.get_steps(1)[-1]["verdict"] == "reject")
    check("rejected review round-trips as a failed step", s.get_steps(1)[-1]["ok"] == 0)

    # list_runs() omits archived runs by default.
    s.set_run_archived(1, True)
    check("new runs default to archived=0", s.get_run(2)["archived"] == 0)
    check("list_runs() omits archived", [r["id"] for r in s.list_runs()] == [2])
    check(
        "list_runs(include_archived=True) includes archived",
        sorted(r["id"] for r in s.list_runs(include_archived=True)) == [1, 2],
    )
    archived = {r["id"]: r["archived"] for r in s.list_runs(include_archived=True)}
    check("archived flag round-trips", archived == {1: 1, 2: 0})

    # Un-archiving puts the run back in the default listing.
    s.set_run_archived(1, False)
    check("un-archiving restores the run", sorted(r["id"] for r in s.list_runs()) == [1, 2])
    s.apply_event(1, "pr_created", {"ok": True, "url": "https://example.com/pr/1"})
    s.close()
    s = Store(old_db)
    check("PR URL survives reopen", s.get_run(1)["pr_url"] == "https://example.com/pr/1")
    s.apply_event(1, "pr_created", {"ok": False, "url": "", "error": "failed"})
    check("failed PR event preserves prior URL", s.get_run(1)["pr_url"] == "https://example.com/pr/1")
    s.close()

    # A freshly created database gets the column from _SCHEMA.
    fresh = Store(tmp / "fresh.db")
    cols = {r[1] for r in fresh._conn.execute("PRAGMA table_info(runs)")}
    check("fresh db has archived column", "archived" in cols)
    fresh_cols = {r[1] for r in fresh._conn.execute("PRAGMA table_info(steps)")}
    check("fresh db has steps.verdict column", "verdict" in fresh_cols)
    fresh.close()

    print("STORE TEST PASSED")


if __name__ == "__main__":
    main()
