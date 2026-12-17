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
  editing one run's review prompt changes what that run's review stage reports and
  what it sends — `runner.run_task` hands `Stage.prompt` to the prompt builders for
  every agent stage, shipped or added (`prompts.stage_body`) — not the one body
  every run with a review stage reads.
* `workflow_stages` / `workflow_edges` are one copy of the stage graph
  (`slop_churner/workflow.py`) per run, written by `seed_run_workflow` from
  `workflow.default_workflow()`: what a run was asked to do is history, and
  `get_workflow` reports it (`load_workflow` rebuilds the live `Workflow`)
  after a restart. `edit_workflow` is how that copy stops being fixed: it hands
  the run's graph to a callable that reshapes it with `Workflow`'s own
  `add_stage`/`remove_stage`/`set_edge`/`set_entry`/`set_terminal`, and writes
  the result back as one transaction only if the reshaped graph still validates —
  so a pipeline edit is all-or-nothing in the database exactly as it is in
  memory, and `add_stage`/`remove_stage`/`set_stage_edge` are the wrapped calls a
  web API builds on. Which edits a run may make at all is policy, and it lives
  here rather than in `workflow.py`: the shipped stages of a pipeline are not
  removable, the optional ones are.

DB location: $SLOP_CHURNER_DB, else ~/.slop-churner/slop-churner.db.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING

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


# What a stage's presentation is allowed to be. Neither is a security limit — a stage's command
# runs in the task's worktree under the same shell as the run's test command, and `isolation`
# is what contains it — both are about what a pipeline definition can hold and still be read:
# the label is drawn on a fixed-size node and the command is copied into the run's graph.
_STAGE_LABEL_LIMIT = 120
_STAGE_COMMAND_LIMIT = 2000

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
    -- Which stage of the run's pipeline this task is standing on (`Task.current_stage`,
    -- written by the runner at the start of every stage). Kept apart from `status` because a
    -- status cannot say it: `working` names no stage, and a run's own stages have keys no
    -- status map knows. NULL before the walk starts, after the terminal stage, and in every
    -- row written by a build that had no such column.
    current_stage TEXT,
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
    -- How a run_agent stage turns its agent's answer into an outcome:
    -- 'none' (the agent ran, so the stage passed) or 'verdict' (pass only on an
    -- APPROVE line). See workflow.GATES; the handlers that decide by exit code
    -- (run_tests / run_command) or not at all (the terminal) carry 'none' and
    -- ignore it. It is what lets two stages with the same handler behave
    -- differently, in the same way template_key does for the prompt they send.
    gate         TEXT NOT NULL DEFAULT 'verdict',
    -- The shell command a 'run_command' stage runs in the task's worktree, i.e.
    -- the stage's own gate ('ruff check .', 'npm audit'). NULL for every stage
    -- that runs no command of its own — including `test`, which runs the run's
    -- test command from the plan rather than one baked into the graph.
    command      TEXT,
    -- Which of a run's stages is its entry and which its terminal. Stored rather
    -- than read back off position/edges, because a graph the run reshaped can
    -- start or finish at a stage the shipped pipeline never used: `add_stage` with
    -- `before` puts the stage it inserts at the front, and `remove_stage` on the
    -- front stage hands the start to the stage it led to. *Declaring* a different
    -- entry or terminal is not an edit the web API makes (see `web._FIXED_POINT_KEYS`:
    -- the entry has no way in and the terminal is where the walk ends, so re-declaring
    -- either strands stages the run is not allowed to delete). This store's
    -- `set_entry_terminal`, and `Workflow`'s own `set_entry`/`set_terminal` under
    -- `edit_workflow`, are the library path for a relink that can hold the whole
    -- reshape in one `Workflow.batch`.
    is_entry     INTEGER NOT NULL DEFAULT 0,
    is_terminal  INTEGER NOT NULL DEFAULT 0,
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
        # Re-entrant because a graph edit is one critical section that calls the store's
        # own helpers inside it (`edit_workflow` holds this while it loads, mutates and
        # rewrites — see its docstring), and a held non-reentrant lock would deadlock against
        # the read it needs to start with.
        self._lock = threading.RLock()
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
                    # Rows written before a stage could be reshaped at all: today's
                    # gates ('verdict' is `Workflow`'s own default) and no command
                    # of their own, i.e. the pipeline those rows already ran.
                    "gate": "TEXT NOT NULL DEFAULT 'verdict'",
                    "command": "TEXT",
                    # Back-filled by `_backfill_entry_terminal`, which marks the
                    # entry/terminal such a database was already inferring.
                    "is_entry": "INTEGER NOT NULL DEFAULT 0",
                    "is_terminal": "INTEGER NOT NULL DEFAULT 0",
                }),
                ("workflow_edges", {
                    "source": "TEXT NOT NULL DEFAULT ''",
                    "outcome": "TEXT NOT NULL DEFAULT ''",
                    "target": "TEXT NOT NULL DEFAULT ''",
                }),
                ("tasks", {
                    # A task row from before a task knew which stage it was standing on: no
                    # such fact was recorded, so nothing is invented — the canvas falls back to
                    # the stage that task's step rows name.
                    "current_stage": "TEXT",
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
            # And the stage rows a previous build wrote have no entry/terminal
            # markers, because that build had no such columns: mark the pair its
            # rows already described. See _backfill_entry_terminal.
            self._backfill_entry_terminal()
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
                               current_stage, branch, worktree, last_error, summary,
                               updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (run_id, task_id) DO UPDATE SET
                title = excluded.title,
                description = excluded.description,
                status = excluded.status,
                iterations = excluded.iterations,
                -- Not COALESCE like the fields below: the runner's payload is the answer to
                -- "where is this task", and clearing it (the walk reached the terminal stage)
                -- is a fact that has to be written, not an absence to keep the old value over.
                current_stage = excluded.current_stage,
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
                t.get("current_stage"),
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
        it was stored.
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
                "template_key, optional, enabled, position, gate, command, "
                "is_entry, is_terminal) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, stage.key, stage.label, stage.handler, stage.template_key,
                 int(stage.optional), int(stage.enabled), position, stage.gate,
                 stage.command, int(stage.key == wf.entry), int(stage.key == wf.terminal)),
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
        """Entry and terminal: the rows marked as them, else the graph's own shape.

        ``is_entry``/``is_terminal`` are the answer now that a run can reshape its
        graph: both are properties of the graph rather than of a stage, and a
        reshaped graph can start or finish at a stage the shipped pipeline never
        used, so no rule about which row was seeded first says what this one starts
        at.

        The fallback is how a build before those columns named them — the stage
        seeded first is the entry (``_seed_run_workflow`` writes
        ``stages_in_order()``, which starts at the entry stage) and the last
        positioned stage with no outgoing edge is the terminal — and it is still
        what an unmigrated database's rows describe. ``_backfill_entry_terminal``
        writes that same answer into the flags once, so the fallback is only ever
        read from rows this build did not write.
        """
        from . import workflow

        entry = next((s["stage_key"] for s in stages if s["is_entry"]),
                     stages[0]["stage_key"])
        marked = next((s["stage_key"] for s in reversed(stages) if s["is_terminal"]),
                      None)
        if marked is not None:
            return entry, marked
        outgoing = {e["source"] for e in edges}
        terminal = next((s["stage_key"] for s in reversed(stages)
                         if s["stage_key"] not in outgoing), workflow.DONE)
        return entry, terminal

    def _backfill_entry_terminal(self) -> None:
        """Mark entry/terminal on stage rows a previous build wrote. Assumes the lock.

        Those rows have the columns (the migration above adds them) but nothing in
        them, and the pair such a graph was being run with is the pair its rows
        already describe — so the flags are filled with exactly what
        ``_entry_terminal``'s fallback would have answered, and no run's pipeline
        changes because its database gained columns.
        """
        runs = [row["run_id"] for row in self._conn.execute(
            "SELECT run_id FROM workflow_stages GROUP BY run_id HAVING SUM(is_entry) = 0"
        ).fetchall()]
        for run_id in runs:
            stage_rows = self._conn.execute(
                "SELECT * FROM workflow_stages WHERE run_id = ? ORDER BY position",
                (run_id,),
            ).fetchall()
            edge_rows = self._conn.execute(
                "SELECT * FROM workflow_edges WHERE run_id = ? ORDER BY rowid",
                (run_id,),
            ).fetchall()
            entry, terminal = self._entry_terminal(stage_rows, edge_rows)
            for key, flag in ((entry, "is_entry"), (terminal, "is_terminal")):
                self._conn.execute(
                    f"UPDATE workflow_stages SET {flag} = 1 "
                    "WHERE run_id = ? AND stage_key = ?",
                    (run_id, key),
                )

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
                    gate=s["gate"] or workflow.GATE_VERDICT,
                    command=s["command"],
                    # This run's own saved edit, which is what `Stage.prompt` means
                    # (NULL → the stage sends the body of the template its
                    # `template_key` names). `runner.run_task` applies that choice to
                    # every agent stage it walks, shipped or added, so a prompt edit
                    # this run made is what its own stages send.
                    prompt=s["prompt_body"],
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
          column the run's copy of that stage has;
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
                    "gate": s["gate"] or "verdict",
                    "command": s["command"],
                    # This run's own saved body, and only that: the body a stage
                    # sends when the run saved none is reported once, in `prompts`
                    # below, rather than duplicated on every stage row.
                    "prompt": s["prompt_body"],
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
        resetting one run's stage cannot undo another run's edit.

        The body is checked before anything is written — the same check `add_stage`
        runs on the body of a stage it creates (`_checked_prompt_body`): a stage whose
        handler sends no prompt has no text to store, and a body missing one of the
        placeholders its own contract names (`prompts.REQUIRED_PLACEHOLDERS` for its
        `template_key`, falling back to its stage key) is refused. Checking here is not
        belt-and-braces: `runner.run_task` renders every agent stage it walks from this
        column, so a stored body missing `{test_output}` would raise from
        `prompts.render_template` part-way through a run — mid-walk, with the task
        already in a worktree — instead of here, where a caller can still be told.
        Returns the updated `get_workflow` dict.
        """
        from . import workflow

        stage = self._stage_row(run_id, stage_key)
        if stage["handler"] != workflow.RUN_AGENT:
            raise SlopChurnerError(
                f"stage '{stage_key}' of run {run_id} runs handler "
                f"'{stage['handler']}', which sends no prompt, so it has no "
                f"instruction text to store (a stage that runs an agent uses "
                f"handler '{workflow.RUN_AGENT}')")
        body = self._checked_prompt_body(stage_key, self._template_key(stage), body)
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

    # -- reshaping one run's graph -------------------------------------------

    def edit_workflow(self, run_id: int,
                      mutate: Callable[["workflow.Workflow"], None]) -> dict[str, Any]:
        """Reshape one run's stage graph, or leave it exactly as it was.

        ``mutate`` is handed the run's live ``Workflow`` and uses ``Workflow``'s own
        reshaping calls on it (``add_stage``, ``remove_stage``, ``set_edge``,
        ``set_entry``, ``set_terminal``), each of which validates what it produced
        and puts the graph back if the result cannot be run. Two more checks are
        this method's:

        * the graph being reshaped is validated first, so a run whose stored rows
          were broken by something other than this edit is not quietly rewritten
          on top of the breakage;
        * the result is written as one transaction (see ``_write_workflow``), so
          there is no moment at which the run has the new stage but not the edge
          that reaches it.

        * the whole read-modify-write is one critical section (this method holds the
          store lock from loading the graph to writing the result), because the web
          server answers a request on its own thread and two reshapes of one run that
          each read the graph before the other wrote it end with one of the two
          pipelines silently gone — and both callers told "done".

        Raises `SlopChurnerError` — from ``mutate``, from ``validate()``, or from
        this store's own policy checks — and in every case `get_workflow` still
        reports the graph the run had before the call. Returns the updated
        `get_workflow` dict.
        """
        with self._lock:
            wf = self.load_workflow(run_id)
            if wf is None:
                raise SlopChurnerError(
                    f"run {run_id} has no workflow to edit (its stage rows were never "
                    f"seeded)"
                )
            wf.validate()
            # The whole reshape is validated once, at the end of `mutate`, rather than
            # after each call inside it: relinking a pipeline legitimately passes through
            # a graph no single intermediate step validates (moving the terminal means
            # one stage gains a way onward exactly as another stops leading on). A
            # refused block puts every call in it back — see `Workflow.batch`.
            with wf.batch():
                mutate(wf)
            self._write_workflow(run_id, wf)
            return self.get_workflow(run_id)

    def _write_workflow(self, run_id: int, wf: "workflow.Workflow") -> None:
        """Replace one run's stage and edge rows with ``wf``, in one transaction.

        Rewriting the whole copy instead of patching rows is what makes a reshape
        all-or-nothing in the database the way ``Workflow._reshaping`` makes it
        all-or-nothing in memory: a caller holding an error is holding a run that
        still has the pipeline it had, not half of the one it asked for. Safe to call
        with the lock already held by `edit_workflow` (the lock is re-entrant); the
        transaction is what keeps the delete-and-reinsert atomic against another
        connection.

        ``prompt_body`` is the one thing on a stage row that is not part of the
        graph object, so the saved bodies are read first and written back onto the
        stages that still have them. A stage the edit removed loses its body with
        it: re-adding the same key later is a new stage, not the old one coming
        back with its old instructions.

        Positions are ``stages_in_order()``'s traversal of the new graph — entry
        first, then breadth-first in edge-declaration order — which is what keeps
        ``get_workflow``'s stage list, the UI's node order and a resumed run's walk
        describing the same pipeline.
        """
        with self._lock:
            saved = {row["stage_key"]: row["prompt_body"] for row in self._conn.execute(
                "SELECT stage_key, prompt_body FROM workflow_stages WHERE run_id = ?",
                (run_id,),
            )}
            self._conn.execute("DELETE FROM workflow_edges WHERE run_id = ?", (run_id,))
            self._conn.execute("DELETE FROM workflow_stages WHERE run_id = ?", (run_id,))
            try:
                for position, stage in enumerate(wf.stages_in_order()):
                    self._conn.execute(
                        "INSERT INTO workflow_stages (run_id, stage_key, label, handler, "
                        "template_key, optional, enabled, position, gate, command, "
                        "is_entry, is_terminal, prompt_body) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (run_id, stage.key, stage.label, stage.handler,
                         stage.template_key, int(stage.optional), int(stage.enabled),
                         position, stage.gate, stage.command,
                         int(stage.key == wf.entry), int(stage.key == wf.terminal),
                         saved.get(stage.key, stage.prompt)),
                    )
                for edge in wf.edges:
                    self._conn.execute(
                        "INSERT INTO workflow_edges (run_id, source, outcome, target) "
                        "VALUES (?, ?, ?, ?)",
                        (run_id, edge.source, edge.outcome, edge.target),
                    )
                self._conn.commit()
            except Exception:
                # The rows the run had are gone from this connection until the
                # rollback lands, so nothing else can read a half-written graph.
                self._conn.rollback()
                raise

    def add_stage(self, run_id: int, *, stage_key: str, source: str | None = None,
                  outcome: str = "pass", before: str | None = None, label: str = "",
                  handler: str | None = None, template_key: str | None = None,
                  gate: str | None = None, command: str | None = None,
                  prompt: str | None = None, optional: bool = True) -> dict[str, Any]:
        """Add a stage to one run's pipeline, spliced onto a transition or a stage.

        The run's copy of the graph is what changes: no other run's pipeline, and
        no shipped default, is touched. Two ways to say where the stage goes, one
        of them required:

        * ``source``/``outcome`` name the transition to split: ``source="test"``
          with the default ``outcome="pass"`` puts the stage between a green test
          and whatever the run does next.
        * ``before`` names the stage to land in front of, taking over every
          transition that led to it. In front of the first stage of the pipeline
          it is the only way to add a stage at the front — there is no transition
          to split there — and the new stage becomes the stage an iteration
          starts from.

        Either way the store supplies the new stage's own ``'pass'`` edge on to the
        stage it interrupted plus a ``'fail'`` edge back to ``fix`` — see
        ``Workflow.add_stage`` and ``Workflow.insert_before`` for why a stage inside
        an iteration has to be able to fail.

        What the new stage *is* is one of three shapes, named by ``handler``:

        * ``run_agent`` (the default) — a fresh-context agent call. Its
          ``template_key`` names the prompt contract it sends, and defaults to
          ``review``: the one shipped body that hands an agent a change plus the
          test evidence and demands an ``APPROVE`` / ``REJECT: <reason>`` line,
          which is the contract a gate a user adds wants. Its own ``prompt`` body
          — validated against that contract's placeholders exactly as
          ``set_stage_prompt`` validates an edit — is where the stage is told what
          to actually check.
        * ``run_command`` — a shell command gate: ``command`` runs in the task's
          worktree and its exit code is the outcome.
        * ``run_tests`` / ``open_pr`` / ``''`` — today's test, PR and terminal
          handlers, for a graph that wants to re-aim one rather than add a check.

        Stages a run added are ``optional`` by default, which is what makes them
        removable by ``remove_stage`` and switchable by ``set_stage_enabled``: a
        stage you added is a stage you can take away.
        """
        from . import workflow

        key = self._checked_stage_key(stage_key)
        kind = (handler or workflow.RUN_AGENT).strip()
        if kind not in workflow.HANDLER_KINDS:
            raise SlopChurnerError(
                f"stage '{key}' names handler '{kind}', which the runner does not "
                f"implement (handlers: "
                f"{', '.join(h or "'(no-op: ends the walk)'" for h in workflow.HANDLER_KINDS)})"
            )
        outcome = (outcome or workflow.PASS).strip()
        if outcome not in workflow.OUTCOMES:
            raise SlopChurnerError(
                f"outcome '{outcome}' is neither '{workflow.PASS}' nor "
                f"'{workflow.FAIL}'"
            )

        is_agent = kind == workflow.RUN_AGENT
        if not is_agent and prompt is not None:
            raise SlopChurnerError(
                f"stage '{key}' runs handler '{kind}', which sends no prompt, so it "
                f"has no instruction body to store (a stage that runs an agent uses "
                f"handler '{workflow.RUN_AGENT}')"
            )
        if not is_agent and command is not None and kind != workflow.RUN_COMMAND:
            raise SlopChurnerError(
                f"stage '{key}' carries a command but runs handler '{kind}', which "
                f"runs no command of its own (use '{workflow.RUN_COMMAND}')"
            )

        template: str | None = None
        if is_agent:
            template = template_key or workflow.REVIEW
            builtins = sorted(k for k, body in prompts.DEFAULT_TEMPLATES.items() if body)
            if not prompts.DEFAULT_TEMPLATES.get(template):
                raise SlopChurnerError(
                    f"stage '{key}' names prompt template '{template}', which has no "
                    f"shipped body to send (built-in prompts: {', '.join(builtins)})"
                )
            if prompt is not None:
                self._checked_prompt_body(key, template, prompt)

        wanted = gate or (workflow.GATE_VERDICT if is_agent else workflow.GATE_NONE)
        label_text = self._checked_stage_label(
            label or key.replace("_", " ").title(), key)
        command_text = self._checked_stage_command(command, key)
        stage = workflow.Stage(
            key=key,
            label=label_text,
            handler=kind,
            template_key=template,
            optional=bool(optional),
            enabled=True,
            gate=wanted,
            command=command_text,
            prompt=prompt,
        )
        if (source is None) == (before is None):
            raise SlopChurnerError(
                "adding a stage needs one of 'source' (the transition to split) or "
                "'before' (the stage to land in front of), and not both"
            )
        if before is not None:
            # A stage the run has no row for is not a stage to land in front of.
            self._stage_row(run_id, before)
            return self.edit_workflow(
                run_id, lambda wf: wf.insert_before(stage, before))
        self._stage_row(run_id, source)  # a transition off a stage this run lacks
        return self.edit_workflow(
            run_id, lambda wf: wf.add_stage(stage, source=source, outcome=outcome))

    def remove_stage(self, run_id: int, stage_key: str) -> dict[str, Any]:
        """Take one of a run's *optional* stages out of its pipeline.

        The stage is spliced out rather than cut out: whatever led to it leads on
        to whatever it led on to (see ``Workflow.remove_stage``), so removing the
        review stage gives the run the ``test --pass--> pr`` pipeline a
        ``self_review=False`` run has always had, and the fix loop stays intact.

        Refused, like `set_stage_enabled`: a stage the graph does not mark
        ``optional``. A pipeline with its implement, test or PR stage deleted is
        not a smaller pipeline, it is one that cannot produce anything — and the
        entry, terminal and ``fix`` stages are refused by ``Workflow.remove_stage``
        on the same grounds.
        """
        from . import workflow

        stage = self._stage_row(run_id, stage_key)
        if not stage["optional"]:
            removable = ", ".join(self.optional_stage_keys(run_id)) or "no stages"
            raise SlopChurnerError(
                f"stage '{stage_key}' of run {run_id} is not optional and cannot be "
                f"removed (removable stages: {removable}; a stage you add with "
                f"'add_stage' is optional by default)"
            )
        return self.edit_workflow(run_id, lambda wf: wf.remove_stage(stage_key))

    def set_stage_label(self, run_id: int, stage_key: str, label: str) -> dict[str, Any]:
        """Rename one of a run's stages — the word on the node, not the key.

        ``stage_key`` is what the run's history is filed under — the ``stage`` column
        of every ``steps`` row, the ``stage`` field of every ``step`` event, and the
        name of the log file each stage wrote (``<iteration>-<stage_key>.log``) — so it
        is deliberately not editable after creation: renaming it would silently
        re-point history that is already written. ``label`` is presentation, and this
        is the call that changes it: empty after trimming is refused, because a stage
        with no name is a key the UI is showing as a label, and a label longer than
        ``_STAGE_LABEL_LIMIT`` is refused because it is what a stage node shows rather
        than what a stage is filed under.
        """
        self._stage_row(run_id, stage_key)
        text = (label or "").strip()
        if not text:
            raise SlopChurnerError(
                f"stage '{stage_key}' cannot be renamed to nothing: the label is what "
                f"the pipeline canvas and the stage log header show (its key, "
                f"'{stage_key}', is what history is filed under and does not change)"
            )
        text = self._checked_stage_label(text, stage_key)
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_stages SET label = ? WHERE run_id = ? AND stage_key = ?",
                (text, run_id, stage_key),
            )
            self._conn.commit()
        return self.get_workflow(run_id)

    def set_stage_edge(self, run_id: int, source: str, outcome: str,
                       target: str) -> dict[str, Any]:
        """Re-aim one of a run's transitions at another stage of the same run.

        The one transition that stage has for that outcome, which is the same rule
        ``workflow_edges``' ``(run_id, source, outcome)`` key enforces: this moves
        where a stage's ``'pass'`` (or ``'fail'``) leads, it does not add a second
        way onward. Both stages named must already be stages of this run — a graph
        cannot be pointed at a stage it does not have.
        """
        from . import workflow

        self._stage_row(run_id, source)
        self._stage_row(run_id, target)
        outcome = (outcome or workflow.PASS).strip()
        if outcome not in workflow.OUTCOMES:
            raise SlopChurnerError(
                f"outcome '{outcome}' is neither '{workflow.PASS}' nor "
                f"'{workflow.FAIL}'"
            )
        return self.edit_workflow(
            run_id, lambda wf: wf.set_edge(source, outcome, target))

    def remove_stage_edge(self, run_id: int, source: str, outcome: str) -> dict[str, Any]:
        """Unlink a transition — almost always a refusal, and correctly so.

        A stage left with no ``'pass'`` way onward can never finish and a gate left
        with no ``'fail'`` path passes everything, so ``Workflow.remove_edge``
        rejects that graph and this store keeps the run's rows untouched. It exists
        because a caller relinking a pipeline has to be able to unlink first, and
        because "no, that leaves 'test' with no way onward" is the answer that says
        so instead of storing a pipeline nothing will run.
        """
        from . import workflow

        self._stage_row(run_id, source)
        outcome = (outcome or workflow.PASS).strip()
        if outcome not in workflow.OUTCOMES:
            raise SlopChurnerError(
                f"outcome '{outcome}' is neither '{workflow.PASS}' nor "
                f"'{workflow.FAIL}'"
            )
        return self.edit_workflow(run_id, lambda wf: wf.remove_edge(source, outcome))

    def set_entry_terminal(self, run_id: int, *, entry: str | None = None,
                           terminal: str | None = None) -> dict[str, Any]:
        """Say which of a run's stages it starts at and which it finishes at.

        The library path, not the web API's: `PUT /api/runs/{id}/workflow` refuses
        `entry`/`terminal` because a *single* such edit strands stages the run is not
        allowed to delete — the entry has no way in, so moving it leaves the stage it
        moved off (and whatever only that stage reached) with nothing leading to it.
        Both moves here go through one `Workflow.batch`, which is what a relink needs
        (moving a terminal is a two-step reshape and no graph between the steps
        validates), and a refusal names the move and the stages it stranded — the same
        wording `Workflow.set_entry` gives a caller who moved it by hand.

        Needs at least one of the two, each naming a stage this run has. Both move
        what ``Workflow.validate()`` insists on (see ``Workflow.set_entry`` and
        ``set_terminal``): the stage that stops being the entry becomes an ordinary
        gate that needs a ``'fail'`` edge of its own, and the stage that stops being
        the terminal needs a ``'pass'`` edge to lead on to. A pipeline that wants a new
        *first* stage should get it from ``add_stage`` with ``before``, and one that
        wants to end the walk somewhere new from ``set_stage_edge``.
        """
        if entry is None and terminal is None:
            raise SlopChurnerError(
                "set_entry_terminal needs an 'entry' and/or a 'terminal' stage key"
            )
        if entry is not None:
            self._stage_row(run_id, entry)
        if terminal is not None:
            self._stage_row(run_id, terminal)

        def reshape(wf: "workflow.Workflow") -> None:
            # Entry first: which stages are gates is decided by which one is the
            # entry (see `Workflow.iteration_starts`), so re-aiming the graph's
            # edges against the new gate rules is what the second call sees.
            if entry is not None:
                wf.set_entry(entry)
            if terminal is not None:
                wf.set_terminal(terminal)

        return self.edit_workflow(run_id, reshape)

    # -- workflow internals ---------------------------------------------------

    @staticmethod
    def _checked_stage_key(stage_key: str) -> str:
        """A stage key this build can store, log and rebuild a graph from.

        Lower-case letters, digits and underscores, starting with a letter, at most
        32 of them: the same shape as the shipped stage keys, because a key is used
        as a log filename component (``runner._log`` names each stage's log after
        it), as the ``steps.stage`` value a task's history is grouped by, as the
        transcript key's suffix, and as a dict key in `state.json`. A key with a
        space or a slash in it is all four of those problems at once.
        """
        key = str(stage_key or "").strip()
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key):
            raise SlopChurnerError(
                f"stage key {stage_key!r} must be lower-case letters, digits and "
                f"underscores, starting with a letter and at most 32 characters "
                f"long (the shipped stages are 'implement', 'test', 'review', "
                f"'fix', 'pr', 'done')"
            )
        return key

    @staticmethod
    def _checked_stage_label(label: str, stage_key: str | None = None) -> str:
        """A stage name worth storing: not empty, and short enough to be a name.

        No shape rule, because it is the word on a node rather than an identifier — spaces,
        capitals and punctuation are the point of it — but a length cap, because it is drawn on a
        fixed-size node, printed in the transition list, and copied into every `get_workflow`
        answer for the run. The cap is generous for a stage name and small enough that a run's
        pipeline stays one screen of text rather than one paragraph.
        """
        text = str(label or "").strip()
        whose = f" of stage '{stage_key}'" if stage_key else ""
        if not text:
            raise SlopChurnerError(f"a stage label{whose} cannot be empty")
        if len(text) > _STAGE_LABEL_LIMIT:
            raise SlopChurnerError(
                f"the label{whose} is {len(text)} characters long, which is more than the "
                f"{_STAGE_LABEL_LIMIT} a stage node shows (the key, not the label, is what "
                f"history is filed under)"
            )
        return text

    @staticmethod
    def _checked_stage_command(command: str | None,
                               stage_key: str | None = None) -> str | None:
        """A command worth storing for a `run_command` stage, capped in length.

        Not a sandbox — the runner hands this to the same shell it runs the run's test command
        with, in the task's worktree, and `isolation=bubblewrap` is what contains it. The cap is
        about what belongs in a pipeline definition at all: a stage's command is stored on its
        row, copied into the run's graph in `state.json`, and redrawn on the canvas node.
        """
        if command is None:
            return None
        text = str(command).strip()
        if not text:
            return None
        whose = f" of stage '{stage_key}'" if stage_key else ""
        if len(text) > _STAGE_COMMAND_LIMIT:
            raise SlopChurnerError(
                f"the command{whose} is {len(text)} characters long, which is more than the "
                f"{_STAGE_COMMAND_LIMIT} a pipeline definition holds (a longer job belongs in a "
                f"script that stage's command runs, not in the stage)"
            )
        return text

    @staticmethod
    def _checked_prompt_body(stage_key: str, template_key: str, body: str) -> str:
        """A prompt body this stage can actually be sent with.

        The same contract `prompts.render_template` enforces when the prompt is
        built — checked here, as `set_stage_prompt` checks it, so a stage is never
        stored with text that would blow up the first time the run reaches it.
        The contract is the *template's* (the stage a run added borrows the review
        contract unless it names another), which is what a body has to carry to
        give that stage the task, the change and the evidence it exists to judge.
        """
        if not isinstance(body, str):
            raise SlopChurnerError(
                f"prompt for stage '{stage_key}' must be a string"
            )
        required = prompts.REQUIRED_PLACEHOLDERS.get(template_key, ())
        missing = [ph for ph in required if ph not in body]
        if missing:
            raise SlopChurnerError(
                f"prompt for stage '{stage_key}' is missing required placeholder(s) "
                f"of template '{template_key}': {', '.join(missing)}"
            )
        return body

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
