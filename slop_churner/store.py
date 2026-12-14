"""SQLite persistence for runs, tasks and per-step logs.

The web UI is the primary consumer, but the store is deliberately UI-free:
it just maps slop-churner's event stream (see engine.run/runner.run_task `sink`)
into a small local database so history survives restarts.

Two things that started out as code live here as data:

* `prompt_templates` is the shipped instruction text per stage key, seeded once
  from `prompts.DEFAULT_TEMPLATES` (only when the table is empty, so a body this
  database stored survives every later restart). A run's stage rows point at it
  through `workflow_stages.template_key`, and each of those rows also carries the
  body *this run* edited (`workflow_stages.prompt_body`, NULL while it edited
  none). That per-run column is what `set_stage_prompt` writes and what
  `stage_prompt`/`get_workflow` read, with the template row as the fallback:
  editing one run's review prompt changes what that run's review stage reports,
  not the one body every run with a review stage reads.
* `workflow_stages` / `workflow_edges` are one copy of the stage graph
  (`slop_churner/workflow.py`) per run, written by `seed_run_workflow` from
  `workflow.default_workflow()`: what a run was asked to do is history, and
  `get_workflow` reports it (`load_workflow` rebuilds the live `Workflow`)
  after a restart. Each stage row carries how hard that stage thinks
  (`workflow_stages.thinking`, one of `workflow.THINKING_LEVELS` — the caller of
  `set_stage_thinking` validates the level with `workflow.normalize_thinking`,
  and a row written before the column existed reads as the default `'low'`), so
  the pipeline a run stored keeps the effort its own stages were built to ask
  for: one run's fixer thinking at `high` is that run's fix stage only, and
  `load_workflow` hands the stored level straight back to the rebuilt `Stage`.

DB location: $SLOP_CHURNER_DB, else ~/.slop-churner/slop-churner.db.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TYPE_CHECKING

from . import prompts
from .errors import SlopChurnerError

if TYPE_CHECKING:
    from . import workflow


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def transcript_label(key: str) -> str:
    """Human label for a transcript step key ('1:implementing' -> 'task 1 / implementing')."""
    if ":" in key:
        tid, stage = key.split(":", 1)
        return f"task {tid} / {stage}"
    return key


def template_label(key: str) -> str:
    """Human label for a prompt template key ('implement' -> 'Implement').

    Used for the template rows of stages the default workflow has no stage for
    (a hand-built graph can name one); the seeded rows carry the stage's own
    label instead (see `_seed_prompt_templates`).
    """
    return key.replace("_", " ").title()


def default_db_path() -> Path:
    return Path(os.environ.get("SLOP_CHURNER_DB") or "~/.slop-churner/slop-churner.db").expanduser()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    repo        TEXT NOT NULL,
    prompt      TEXT NOT NULL,
    params      TEXT NOT NULL DEFAULT '{}',
    -- Approved plan for this run: the test_cmd the planner settled on
    -- (see apply_event "planned"). Stored as its own column so plans can
    -- be edited/replaced per run without touching the immutable `params`.
    plan_test_cmd TEXT,
    archived    INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'queued',
    error       TEXT,
    pr_url      TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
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
CREATE TABLE IF NOT EXISTS steps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    task_id     INTEGER NOT NULL,
    iteration   INTEGER NOT NULL DEFAULT 0,
    stage       TEXT NOT NULL,
    ok          INTEGER,
    -- What the self-review stage decided: 'approve' / 'reject' / 'skipped'
    -- (see runner.run_task's review block). NULL for every other stage, so
    -- `ok` alone cannot tell an approved review from a rejected one.
    verdict     TEXT,
    output      TEXT,
    duration    REAL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_steps_run ON steps (run_id, task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_run ON tasks (run_id);
CREATE TABLE IF NOT EXISTS transcript (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    -- Identifies the agent step a line belongs to: the step's label
    -- (e.g. 'planning') or '<task_id>:<stage>'. Consecutive rows with the
    -- same key are one transcript step.
    key     TEXT NOT NULL,
    line    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transcript_run ON transcript(run_id);
CREATE TABLE IF NOT EXISTS prompt_templates (
    -- The shipped instruction text per stage key ('implement', 'fix',
    -- 'review', and the prompt-less 'test' / 'pr' with an empty body), i.e.
    -- what a stage sends until one of its runs edits its own. `key` is the same
    -- string Stage.template_key carries and prompts.DEFAULT_TEMPLATES is keyed
    -- by, so a stored body can be handed straight to prompts.render_template.
    key        TEXT PRIMARY KEY,
    label      TEXT NOT NULL,
    body       TEXT NOT NULL,
    -- 1 while the body is the shipped one; 0 once this database's copy was
    -- edited (by a build that stored edits here rather than per run).
    is_builtin INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_stages (
    -- One run's copy of the stage graph (slop_churner/workflow.py): seeded
    -- from workflow.default_workflow() by seed_run_workflow, then editable
    -- per run without touching any other run's pipeline.
    run_id       INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    stage_key    TEXT NOT NULL,
    label        TEXT NOT NULL,
    handler      TEXT NOT NULL DEFAULT '',
    -- The prompt_templates row this stage's prompt comes from (NULL for a
    -- stage that sends no prompt: 'test', 'pr', 'done').
    template_key TEXT,
    -- optional: a user may legitimately turn this stage off (only
    -- 'review' qualifies today); enabled: the run-time switch.
    optional     INTEGER NOT NULL DEFAULT 0,
    enabled      INTEGER NOT NULL DEFAULT 1,
    -- The stage's reasoning/thinking level: one of workflow.THINKING_LEVELS
    -- ('off' ... 'max'), validated against that vocabulary by the caller
    -- (workflow.normalize_thinking, which is also what maps a caller's blank
    -- level to workflow.DEFAULT_THINKING). 'low' is that same default, so a
    -- row written before a level was stored per stage asks for the effort
    -- every stage of that build's graph asked for.
    thinking     TEXT NOT NULL DEFAULT 'low',
    -- Position in workflow.default_workflow().stages_in_order(): the entry
    -- stage is 0, so entry/terminal are recoverable from the rows.
    position     INTEGER NOT NULL DEFAULT 0,
    -- The prompt body *this run's* stage sends once it has been edited
    -- (`set_stage_prompt`). NULL means the run edited none, so the stage sends
    -- the body of the `prompt_templates` row its `template_key` names. Per run
    -- on purpose: a workflow edit belongs to the run it was made for, and every
    -- other run keeps reading the shipped body its own NULL column falls back to.
    prompt_body  TEXT,
    PRIMARY KEY (run_id, stage_key)
);
CREATE TABLE IF NOT EXISTS workflow_edges (
    -- One transition: how `source` ended ('pass' / 'fail') and the stage to
    -- run next. Rows are inserted in the graph's declaration order, which is
    -- what makes successors()/stages_in_order() come back unchanged.
    run_id  INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    source  TEXT NOT NULL,
    outcome TEXT NOT NULL,
    target  TEXT NOT NULL,
    PRIMARY KEY (run_id, source, outcome)
);
"""


class Store:
    """Thread-safe wrapper over a local SQLite database."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path or default_db_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # Migration for databases created before plan_test_cmd existed:
            # CREATE TABLE IF NOT EXISTS leaves old runs tables untouched, so
            # add the column if it is missing.
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(runs)")}
            if "plan_test_cmd" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN plan_test_cmd TEXT")
            if "pr_url" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN pr_url TEXT")
            if "archived" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            # Same for databases created before review verdicts were recorded:
            # old review rows keep a NULL verdict (their `ok` is all history
            # has for them).
            step_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(steps)")}
            if "verdict" not in step_cols:
                self._conn.execute("ALTER TABLE steps ADD COLUMN verdict TEXT")
            # And the same for a database that already has one of the workflow
            # tables but not every column of it: those rows are run history, so
            # add whatever column is missing rather than refuse the file. A
            # database with no such table gets it complete from _SCHEMA above.
            for table, new_columns in (
                ("prompt_templates", {
                    "label": "TEXT NOT NULL DEFAULT ''",
                    "body": "TEXT NOT NULL DEFAULT ''",
                    "is_builtin": "INTEGER NOT NULL DEFAULT 1",
                    "updated_at": "TEXT NOT NULL DEFAULT ''",
                }),
                ("workflow_stages", {
                    "label": "TEXT NOT NULL DEFAULT ''",
                    "handler": "TEXT NOT NULL DEFAULT ''",
                    "template_key": "TEXT",
                    "optional": "INTEGER NOT NULL DEFAULT 0",
                    "enabled": "INTEGER NOT NULL DEFAULT 1",
                    "position": "INTEGER NOT NULL DEFAULT 0",
                    # A stage row from before prompts were stored per run: no
                    # edit of its own, so it reads the template row — which is
                    # exactly what such a database's stage rows were sending.
                    "prompt_body": "TEXT",
                    # A stage row from before a level was stored per stage: the
                    # level the whole graph that build seeded asked for.
                    "thinking": "TEXT NOT NULL DEFAULT 'low'",
                }),
                ("workflow_edges", {
                    "source": "TEXT NOT NULL DEFAULT ''",
                    "outcome": "TEXT NOT NULL DEFAULT ''",
                    "target": "TEXT NOT NULL DEFAULT ''",
                }),
            ):
                cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                for name, ddl in new_columns.items():
                    if name not in cols:
                        self._conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
                        )
            self._seed_prompt_templates()
            # Back-fill: every run this database has that has no stage rows of
            # its own (i.e. every run written before these tables existed) gains
            # today's pipeline now. See seed_run_workflow.
            for row in self._conn.execute(
                "SELECT id FROM runs r "
                "WHERE NOT EXISTS (SELECT 1 FROM workflow_stages w WHERE w.run_id = r.id)"
            ).fetchall():
                self._seed_run_workflow(int(row["id"]))
            self._carry_over_template_edits()
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- runs ---------------------------------------------------------------

    def create_run(self, repo: str, prompt: str, params: dict[str, Any]) -> int:
        with self._lock:
            if params.get("provider_api_key"):
                # Authenticated providers need the key for approval and retries.
                # Keep the database containing that credential private.
                for suffix in ("", "-wal", "-shm"):
                    path = self.path.with_name(self.path.name + suffix)
                    if path.exists():
                        path.chmod(0o600)
            cur = self._conn.execute(
                "INSERT INTO runs (repo, prompt, params, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'queued', ?, ?)",
                (str(repo), prompt, json.dumps(params), _now(), _now()),
            )
            # Same transaction as the run row: a run is never visible without
            # its own copy of the default stage graph (see seed_run_workflow).
            run_id = int(cur.lastrowid)
            self._seed_run_workflow(run_id)
            self._conn.commit()
            return run_id

    def set_run_status(self, run_id: int, status: str, error: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET status = ?, error = COALESCE(?, error), updated_at = ? WHERE id = ?",
                (status, error, _now(), run_id),
            )
            self._conn.commit()

    def finish_run(self, run_id: int, status: str, error: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET status = ?, error = COALESCE(?, error), "
                "updated_at = ?, finished_at = ? WHERE id = ?",
                (status, error, _now(), _now(), run_id),
            )
            self._conn.commit()

    def append_transcript(self, run_id: int, key: str, line: str) -> None:
        """Persist one live agent-output line (replayable after reload)."""
        if not line:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO transcript (run_id, key, line) VALUES (?, ?, ?)",
                (run_id, key, line),
            )
            self._conn.commit()

    def transcript(self, run_id: int) -> list[dict[str, Any]]:
        """Replay a run's agent output as ordered steps.

        Returns ``[{key, label, text}, ...]`` — consecutive lines from the
        same step are joined into one entry.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, line FROM transcript WHERE run_id = ? ORDER BY id",
                (run_id,),
            ).fetchall()
        steps: list[dict[str, Any]] = []
        for r in rows:
            key = r["key"]
            if steps and steps[-1]["key"] == key:
                steps[-1]["text"] += r["line"]
            else:
                steps.append({"key": key, "label": transcript_label(key),
                              "text": r["line"]})
        return steps

    def set_plan_test_cmd(self, run_id: int, test_cmd: str | None) -> None:
        """Store (or clear) the approved plan's test_cmd for a run."""
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET plan_test_cmd = ?, updated_at = ? WHERE id = ?",
                (test_cmd, _now(), run_id),
            )
            self._conn.commit()

    def get_plan(self, run_id: int) -> dict[str, Any] | None:
        """Return the stored plan for a run: ``{test_cmd, tasks}``.

        ``tasks`` is the current ordered task list; ``test_cmd`` is the
        approved plan command (None if no plan has been recorded yet).
        Returns None if the run does not exist.
        """
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            row = self._conn.execute(
                "SELECT plan_test_cmd FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            tasks = [dict(r) for r in self._conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? ORDER BY task_id", (run_id,)
            ).fetchall()]
            return {"test_cmd": row["plan_test_cmd"], "tasks": tasks}

    def set_run_archived(self, run_id: int, archived: bool) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET archived = ?, updated_at = ? WHERE id = ?",
                (1 if archived else 0, _now(), run_id),
            )
            self._conn.commit()

    def list_runs(self, include_archived: bool = False) -> list[sqlite3.Row]:
        where = "" if include_archived else "WHERE r.archived = 0"
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            return self._conn.execute(
                f"""
                SELECT r.*,
                       (SELECT COUNT(*) FROM tasks t WHERE t.run_id = r.id) AS n_tasks,
                       (SELECT COUNT(*) FROM tasks t WHERE t.run_id = r.id AND t.status = 'done') AS n_done
                FROM runs r {where} ORDER BY r.id DESC
                """
            ).fetchall()

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["params"] = json.loads(d["params"])
            return d

    # -- tasks --------------------------------------------------------------

    def _upsert_task(self, run_id: int, t: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT INTO tasks (run_id, task_id, title, description, status, iterations,
                               branch, worktree, last_error, summary, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (run_id, task_id) DO UPDATE SET
                title = excluded.title,
                description = excluded.description,
                status = excluded.status,
                iterations = excluded.iterations,
                branch = COALESCE(excluded.branch, tasks.branch),
                worktree = COALESCE(excluded.worktree, tasks.worktree),
                last_error = COALESCE(excluded.last_error, tasks.last_error),
                summary = COALESCE(excluded.summary, tasks.summary),
                updated_at = excluded.updated_at
            """,
            (
                run_id,
                int(t["id"]),
                t.get("title", ""),
                t.get("description", ""),
                t.get("status", "pending"),
                int(t.get("iterations", 0)),
                t.get("branch"),
                t.get("worktree"),
                t.get("last_error"),
                t.get("summary"),
                _now(),
            ),
        )

    def upsert_task(self, run_id: int, t: dict[str, Any]) -> None:
        with self._lock:
            self._upsert_task(run_id, t)
            self._conn.commit()

    def replace_tasks(self, run_id: int, tasks: list[dict[str, Any]]) -> None:
        """Replace the run's whole task list with a fresh ordered one.

        Deletes every existing task row for the run, then inserts the given
        tasks in order (each dict needs ``task_id``, ``title``,
        ``description``; ``task_id`` is the ordering key). Reuses
        ``_upsert_task`` so new rows keep the standard defaults.
        """
        with self._lock:
            self._conn.execute("DELETE FROM tasks WHERE run_id = ?", (run_id,))
            for t in tasks:
                self._upsert_task(run_id, {
                    "id": int(t["task_id" if "task_id" in t else t["id"]]),
                    "title": t.get("title", ""),
                    "description": t.get("description", ""),
                })
            self._conn.commit()

    def get_tasks(self, run_id: int) -> list[dict[str, Any]]:
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? ORDER BY task_id", (run_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    # -- steps --------------------------------------------------------------

    def add_step(self, run_id: int, s: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO steps (run_id, task_id, iteration, stage, ok, verdict, output, duration, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    int(s["task_id"]),
                    int(s.get("iteration", 0)),
                    s.get("stage", ""),
                    None if s.get("ok") is None else int(bool(s["ok"])),
                    s.get("verdict"),
                    s.get("output"),
                    s.get("duration"),
                    _now(),
                ),
            )
            self._conn.commit()

    def get_steps(self, run_id: int, task_id: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            if task_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM steps WHERE run_id = ? ORDER BY id", (run_id,)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM steps WHERE run_id = ? AND task_id = ? ORDER BY id",
                    (run_id, task_id),
                ).fetchall()
            return [dict(r) for r in rows]

    # -- workflow and prompt templates ----------------------------------------

    def _seed_prompt_templates(self) -> None:
        """Write the shipped prompt bodies into an *empty* template table.

        "Only when the table is empty" is the point: `prompt_templates` is what a
        stage falls back to when its run saved no body of its own, so reseeding on
        every open would overwrite what this database stores. A database whose
        templates were deleted from under slop-churner is the one case that gets
        the shipped set back.

        The keys are `prompts.DEFAULT_TEMPLATES`' own (which already carries the
        empty bodies of the two stages that send no prompt), plus those two
        named explicitly so "every pipeline stage key is a template key" holds
        even if the registry stops listing them. Assumes the lock is held.
        """
        if self._conn.execute("SELECT COUNT(*) FROM prompt_templates").fetchone()[0]:
            return
        from . import workflow

        labels = {stage.key: stage.label
                  for stage in workflow.default_workflow().stages.values()}
        bodies = dict(prompts.DEFAULT_TEMPLATES)
        for key in (workflow.TEST, workflow.PR):
            bodies.setdefault(key, "")
        for key, body in bodies.items():
            # The stage's own label where there is one ('review' -> 'Self-review'),
            # so the prompt editor and the stage list name the same thing.
            label = labels.get(key) or template_label(key)
            self._conn.execute(
                "INSERT INTO prompt_templates (key, label, body, is_builtin, updated_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (key, label, body, _now()),
            )

    def _carry_over_template_edits(self) -> None:
        """Move a pre-per-run prompt edit onto the runs that were sending it.

        A build before `workflow_stages.prompt_body` kept one body per template
        and every run read it, so a prompt edited in one run's editor was already
        being sent by every other run with that stage. That is exactly what the
        per-run column exists to stop, and the fix must not silently change what a
        run sends: each run already sending the edited text gets it copied into its
        own stage row (where it can now be edited or reset on its own), and only
        then is the shared row put back to the shipped text it is meant to hold.
        Nothing in this build writes a not-builtin template row — the seed ships
        them and `set_stage_prompt` edits run rows — so the query has work to do
        exactly once per leftover shared body (including a body someone edited in
        the table by hand, which lands as a copy on every run that reads it).
        A fresh database has nothing to carry. Assumes the lock.
        """
        edited = self._conn.execute(
            "SELECT key, body FROM prompt_templates WHERE is_builtin = 0"
        ).fetchall()
        if not edited:
            return
        for row in edited:
            # COALESCE mirrors `_template_key`: a stage with no template_key of
            # its own reads the row named after its stage key.
            self._conn.execute(
                "UPDATE workflow_stages SET prompt_body = ? "
                "WHERE COALESCE(template_key, stage_key) = ? AND prompt_body IS NULL",
                (row["body"], row["key"]),
            )
            shipped = prompts.DEFAULT_TEMPLATES.get(row["key"])
            if shipped is not None:
                self._conn.execute(
                    "UPDATE prompt_templates SET body = ?, is_builtin = 1, updated_at = ? "
                    "WHERE key = ?",
                    (shipped, _now(), row["key"]),
                )

    def _seed_run_workflow(self, run_id: int) -> None:
        """Write the default stage graph into ``run_id``'s rows. Assumes the lock.

        Idempotent: a run that already has stage rows keeps them (and every edit
        made through `set_stage_enabled` or `set_stage_prompt`), which is what
        lets the same call seed a new run at create time and back-fill
        pre-existing runs at open time.

        Stages are written in `Workflow.stages_in_order()` order — entry first,
        ``position`` recording the traversal — and edges in the order the graph
        declares them: edge order is what makes ``successors()`` and
        ``stages_in_order()`` answer the same way a loaded graph answered before
        it was stored. Each row also carries the level the graph built that stage
        at (`Stage.thinking`), so the seeded pipeline keeps the effort its stages
        asked for rather than flattening them to the column default.
        """
        if self._conn.execute(
            "SELECT 1 FROM workflow_stages WHERE run_id = ? LIMIT 1", (run_id,)
        ).fetchone() is not None:
            return
        from . import workflow

        wf = workflow.default_workflow(self_review=True)
        for position, stage in enumerate(wf.stages_in_order()):
            self._conn.execute(
                "INSERT INTO workflow_stages (run_id, stage_key, label, handler, "
                "template_key, optional, enabled, position, thinking) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, stage.key, stage.label, stage.handler, stage.template_key,
                 int(stage.optional), int(stage.enabled), position, stage.thinking),
            )
        for edge in wf.edges:
            self._conn.execute(
                "INSERT INTO workflow_edges (run_id, source, outcome, target) "
                "VALUES (?, ?, ?, ?)",
                (run_id, edge.source, edge.outcome, edge.target),
            )

    def seed_run_workflow(self, run_id: int) -> None:
        """Give ``run_id`` today's pipeline (see `_seed_run_workflow`).

        `create_run` seeds a new run itself, in the transaction that inserts the
        run row; this is the same seed for a caller holding a run that has none.
        `Store.__init__` uses it to back-fill the runs a database wrote before
        these tables existed, so an old run still has a pipeline to show.
        """
        with self._lock:
            self._seed_run_workflow(run_id)
            self._conn.commit()

    def _workflow_rows(
        self, run_id: int
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row]] | None:
        """``(stage rows, edge rows)`` for one run, in the order they were seeded.

        None when the run has no stage rows: an unknown run, or one whose
        workflow was never seeded.
        """
        with self._lock:
            stages = self._conn.execute(
                "SELECT * FROM workflow_stages WHERE run_id = ? ORDER BY position",
                (run_id,),
            ).fetchall()
            if not stages:
                return None
            edges = self._conn.execute(
                "SELECT * FROM workflow_edges WHERE run_id = ? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        return stages, edges

    @staticmethod
    def _entry_terminal(stages: list[sqlite3.Row],
                        edges: list[sqlite3.Row]) -> tuple[str, str]:
        """Entry and terminal read back off a run's rows.

        Neither is a column, because both are properties of the graph rather
        than of a stage: ``entry`` is the stage that was seeded first
        (`_seed_run_workflow` writes `stages_in_order()`, which starts at the
        entry stage) and ``terminal`` the last positioned stage with no outgoing
        edge — the stage a task is finished when it reaches.
        """
        from . import workflow

        outgoing = {e["source"] for e in edges}
        terminal = next((s["stage_key"] for s in reversed(stages)
                         if s["stage_key"] not in outgoing), workflow.DONE)
        return stages[0]["stage_key"], terminal

    def load_workflow(self, run_id: int) -> workflow.Workflow | None:
        """A run's rows rebuilt as a live `Workflow` (walkable, validatable).

        Same graph `get_workflow` reports, in object form: `next_stage`,
        `gates()`, `validate()` and `to_dict()` all work on it, and a graph
        seeded by `seed_run_workflow` round-trips through `Workflow.from_dict`
        unchanged. Does not validate — a caller about to run the graph should.
        """
        from . import workflow

        rows = self._workflow_rows(run_id)
        if rows is None:
            return None
        stage_rows, edge_rows = rows
        entry, terminal = self._entry_terminal(stage_rows, edge_rows)
        return workflow.Workflow(
            stages={
                s["stage_key"]: workflow.Stage(
                    key=s["stage_key"],
                    label=s["label"],
                    handler=s["handler"],
                    template_key=s["template_key"],
                    optional=bool(s["optional"]),
                    enabled=bool(s["enabled"]),
                    thinking=workflow.normalize_thinking(s["thinking"]),
                )
                for s in stage_rows
            },
            edges=[workflow.Edge(source=e["source"], outcome=e["outcome"],
                                 target=e["target"]) for e in edge_rows],
            entry=entry,
            terminal=terminal,
        )

    def get_workflow(self, run_id: int) -> dict[str, Any] | None:
        """A run's stage graph and the prompt text its stages send.

        ``{entry, terminal, stages: [...], edges: [...], prompts: {...}}`` — the
        same content `Workflow.to_dict()` reports, in DB form:

        * ``stages`` in ``position`` order (entry first), each carrying every
          column the run's copy of that stage has — including ``thinking``, the
          level that stage asks its agent to reason at (one of
          ``workflow.THINKING_LEVELS``; every stage of a run ``seed_run_workflow``
          built reports ``workflow.DEFAULT_THINKING``, which is what the stages of
          a run seeded with no opinion ask for);
        * ``edges`` in declaration order, as ``{source, outcome, target}``;
        * ``prompts`` maps stage key to the body that stage's agent is sent.
          Each one is *this run's*: the body saved for it through
          `set_stage_prompt`, or, while the run saved none, the body of the
          template row its stage reads. A stage with no ``template_key`` falls
          back to the template row named after it, which is what gives ``test``
          and ``pr`` their empty bodies; ``done`` has no template row at all and
          is absent from ``prompts``.

        None when the run has no workflow rows (see `_workflow_rows`).
        """
        rows = self._workflow_rows(run_id)
        if rows is None:
            return None
        stage_rows, edge_rows = rows
        entry, terminal = self._entry_terminal(stage_rows, edge_rows)
        stage_prompts: dict[str, str] = {}
        for s in stage_rows:
            body = self._stage_body(s)
            if body is not None:
                stage_prompts[s["stage_key"]] = body
        return {
            "entry": entry,
            "terminal": terminal,
            "stages": [
                {
                    "stage_key": s["stage_key"],
                    "label": s["label"],
                    "handler": s["handler"],
                    "template_key": s["template_key"],
                    "optional": bool(s["optional"]),
                    "enabled": bool(s["enabled"]),
                    "position": int(s["position"]),
                    "thinking": s["thinking"],
                }
                for s in stage_rows
            ],
            "edges": [
                {"source": e["source"], "outcome": e["outcome"], "target": e["target"]}
                for e in edge_rows
            ],
            "prompts": stage_prompts,
        }

    def stage_keys(self, run_id: int) -> list[str]:
        """The run's stage keys in ``position`` order (empty when it has none)."""
        rows = self._workflow_rows(run_id)
        if rows is None:
            return []
        return [s["stage_key"] for s in rows[0]]

    def optional_stage_keys(self, run_id: int) -> list[str]:
        """The stages of this run a user may turn off (``set_stage_enabled``)."""
        rows = self._workflow_rows(run_id)
        if rows is None:
            return []
        return [s["stage_key"] for s in rows[0] if s["optional"]]

    def stage_prompt(self, run_id: int, stage_key: str) -> str | None:
        """The body one of a run's stages would send its agent.

        This run's saved body when it saved one for that stage, otherwise the
        template body its stage reads — the same lookup `get_workflow` reports, for
        a caller that wants one stage instead of the whole map. None for a stage
        with no template row (``done``) as well as for a stage the run's graph does
        not have, so a caller reading a prompt in order to show it does not have to
        tell the two absences apart. Editing a stage this does not know about is the
        error `set_stage_prompt` raises.
        """
        with self._lock:
            stage = self._conn.execute(
                "SELECT stage_key, template_key, prompt_body FROM workflow_stages "
                "WHERE run_id = ? AND stage_key = ?",
                (run_id, stage_key),
            ).fetchone()
        if stage is None:
            return None
        return self._stage_body(stage)

    def set_stage_prompt(self, run_id: int, stage_key: str, body: str) -> dict[str, Any]:
        """Store the instruction text one of a run's stages sends.

        The body lands on this run's own stage row (`workflow_stages.prompt_body`)
        and nowhere else: every other run keeps sending what its own row says,
        which for an untouched run is the shipped body its template row holds. A
        workflow edit therefore belongs to the run it was made for — `GET
        /api/runs/{id}/workflow` on another run still reports its own text, and
        resetting one run's stage cannot undo another run's edit. Which
        placeholders a body has to carry is `prompts.REQUIRED_PLACEHOLDERS`'
        contract, enforced where the prompt is built (`prompts.render_template`)
        rather than here: the store keeps text, the renderer decides whether it can
        be sent to an agent.
        Returns the updated `get_workflow` dict.
        """
        self._stage_row(run_id, stage_key)
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_stages SET prompt_body = ? "
                "WHERE run_id = ? AND stage_key = ?",
                (str(body), run_id, stage_key),
            )
            self._conn.commit()
        return self.get_workflow(run_id)

    def reset_stage_prompt(self, run_id: int, stage_key: str) -> dict[str, Any]:
        """Put one of a run's stages back to the body its template ships.

        Drops this run's saved body (`prompt_body` goes NULL again), so the stage
        reads the `prompt_templates` row its `template_key` names — the shipped
        text, which is what a template row holds in this build (the leftover
        shared edit an older database can still carry is put back by
        `_carry_over_template_edits`).
        No other run is touched: a reset is one run undoing its own edit, not one
        run editing the body everybody reads. Raises `SlopChurnerError` for a
        stage with no shipped body to go back to. Returns the updated
        `get_workflow` dict.
        """
        stage = self._stage_row(run_id, stage_key)
        key = self._template_key(stage)
        if key not in prompts.DEFAULT_TEMPLATES:
            raise SlopChurnerError(
                f"no built-in prompt template for stage '{stage_key}' "
                f"(built-in templates: {', '.join(sorted(prompts.DEFAULT_TEMPLATES))})"
            )
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_stages SET prompt_body = NULL "
                "WHERE run_id = ? AND stage_key = ?",
                (run_id, stage_key),
            )
            self._conn.commit()
        return self.get_workflow(run_id)

    def set_stage_enabled(self, run_id: int, stage_key: str, enabled: bool) -> dict[str, Any]:
        """Turn one of a run's *optional* stages on or off.

        Refuses to turn off a stage the graph does not mark ``optional`` — today
        only ``review`` qualifies (see `Config.self_review`). A run with no
        implement or test stage is not the same pipeline with one step missing,
        it is a pipeline that cannot produce anything, so that is a broken
        request rather than a setting. Turning a stage off keeps its rows and
        flips ``enabled``: the node stays in the graph, which is what lets it be
        turned back on (`workflow.default_workflow` instead expresses a stage
        the run never had by leaving it out of the graph entirely).
        Returns the updated `get_workflow` dict.
        """
        stage = self._stage_row(run_id, stage_key)
        if not enabled and not stage["optional"]:
            optional = ", ".join(self.optional_stage_keys(run_id)) or "no stages"
            raise SlopChurnerError(
                f"stage '{stage_key}' of run {run_id} is not optional and cannot "
                f"be disabled (optional stages: {optional})"
            )
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_stages SET enabled = ? WHERE run_id = ? AND stage_key = ?",
                (int(bool(enabled)), run_id, stage_key),
            )
            self._conn.commit()
        return self.get_workflow(run_id)

    def set_stage_thinking(self, run_id: int, stage_key: str,
                           level: str | None) -> dict[str, Any]:
        """Set how hard one of a run's stages asks its agent to think.

        ``level`` is read through `workflow.normalize_thinking`: blank or ``None``
        means `workflow.DEFAULT_THINKING`, ``' HIGH '`` is the same level as
        ``'high'``, and a level outside `workflow.THINKING_LEVELS` is a
        `SlopChurnerError` naming the levels that exist. Like a prompt edit, it
        lands on this run's own stage row (`workflow_stages.thinking`) and
        nowhere else, so a pipeline can ask its steps for different effort — a
        run's fixer thinking at ``high`` behind that run's tester thinking at
        ``low`` — without touching any other run's pipeline or any other stage of
        this one. The stored level is what `load_workflow` hands the rebuilt
        `Stage`, hence what `runner` hands that stage's `run_agent` call, hence
        the ``--thinking`` flag that stage's agent is given (see `workflow`'s "How
        hard a stage thinks"); a stage that runs no agent still carries one, so
        the graph stays uniform, and sends nothing. Only the level changes here:
        `set_stage_prompt`/`reset_stage_prompt` keep the prompt text to themselves.
        Raises `SlopChurnerError` for a stage the run's graph does not have (see
        `_stage_row`). Returns the updated `get_workflow` dict.
        """
        self._stage_row(run_id, stage_key)
        from . import workflow

        level = workflow.normalize_thinking(level)
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_stages SET thinking = ? WHERE run_id = ? AND stage_key = ?",
                (level, run_id, stage_key),
            )
            self._conn.commit()
        return self.get_workflow(run_id)

    # -- workflow internals ---------------------------------------------------

    def _stage_row(self, run_id: int, stage_key: str) -> sqlite3.Row:
        """The run's row for ``stage_key``; `SlopChurnerError` when it has none.

        An edit that names a stage the run's graph does not have is a broken
        request, not a no-op: storing a prompt no stage will ever read saves an
        edit that never takes effect, and the caller would never hear about it.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workflow_stages WHERE run_id = ? AND stage_key = ?",
                (run_id, stage_key),
            ).fetchone()
        if row is None:
            known = ", ".join(self.stage_keys(run_id)) or "(no stages)"
            raise SlopChurnerError(
                f"run {run_id} has no stage '{stage_key}' (stages: {known})"
            )
        return row

    @staticmethod
    def _template_key(stage: sqlite3.Row) -> str:
        """The template row a stage's prompt comes from.

        ``template_key`` when the stage has one (implement / review / fix),
        otherwise the stage key itself: the two stages that run no agent have no
        ``template_key``, but they do have an empty-bodied template row, so the
        editor has something to show for them.
        """
        return stage["template_key"] or stage["stage_key"]

    def _stage_body(self, stage: sqlite3.Row) -> str | None:
        """The body one stage row sends: this run's saved edit, else its default.

        `workflow_stages.prompt_body` is the text saved through `set_stage_prompt`
        for *this* run; NULL means this run saved none, and the stage sends the
        body its template row holds (the shipped text, seeded once per database).
        Never a merge of the two: an edit replaces the body whole, so what the
        workflow editor shows for a stage is what that stage sends. None when
        neither exists — a stage whose template was never seeded and that has no
        saved body has no text to report.
        """
        if stage["prompt_body"] is not None:
            return stage["prompt_body"]
        return self._template_body(self._template_key(stage))

    def _template_body(self, key: str) -> str | None:
        """The body a template row holds; None when this database has no such row.

        The row a stage reads is named by `_template_key`, and an edit never
        writes here: `set_stage_prompt` stores on the run's own stage row, so what
        this row holds stays the text every run that saved none sends.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM prompt_templates WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else row["body"]

    # -- event stream ---------------------------------------------------------

    def apply_event(self, run_id: int, name: str, data: dict[str, Any]) -> None:
        """Fold one engine event into the database."""
        if name == "pr_created" and data.get("ok"):
            with self._lock:
                self._conn.execute("UPDATE runs SET pr_url = ? WHERE id = ?",
                                   (data.get("url"), run_id))
                self._conn.commit()
            return
        with self._lock:
            if name == "planned":
                # Persist the approved plan: its test_cmd plus the task list.
                if data.get("test_cmd") is not None:
                    self._conn.execute(
                        "UPDATE runs SET plan_test_cmd = ? WHERE id = ?",
                        (data["test_cmd"], run_id),
                    )
                for t in data.get("tasks", []):
                    self._upsert_task(run_id, t)
            elif name == "task_updated":
                self._upsert_task(run_id, data)
            elif name == "agent_output":
                # Live-streamed agent output: forwarded to SSE subscribers
                # AND persisted so the transcript survives a page reload.
                # (The 'step' event still carries the final per-stage output.)
                key = (data.get("label")
                       or f'{data.get("task_id", "")}:{data.get("stage", "")}')
                line = data.get("line", "")
                if line:
                    self._conn.execute(
                        "INSERT INTO transcript (run_id, key, line) VALUES (?, ?, ?)",
                        (run_id, key, line),
                    )
            elif name == "step":
                self._conn.execute(
                    "INSERT INTO steps (run_id, task_id, iteration, stage, ok, verdict, output, duration, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        int(data["task_id"]),
                        int(data.get("iteration", 0)),
                        data.get("stage", ""),
                        None if data.get("ok") is None else int(bool(data["ok"])),
                        data.get("verdict"),
                        data.get("output"),
                        data.get("duration"),
                        _now(),
                    ),
                )
            self._conn.execute(
                "UPDATE runs SET updated_at = ? WHERE id = ?", (_now(), run_id)
            )
            self._conn.commit()
