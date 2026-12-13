"""Offline tests for the per-run stage graph and the seeded prompt templates in
slop_churner/store.py.

`slop_churner/workflow.py` made the pipeline data (stages, edges, entry,
terminal) and `slop_churner/prompts.py` made every stage prompt a named body in
a registry. This task puts both in the database, where they stop being
build-time constants: `create_run` writes today's graph into
`workflow_stages`/`workflow_edges` for the new run (and the same call back-fills
runs a database already had), and `prompt_templates` is seeded once from
`prompts.DEFAULT_TEMPLATES` — only while the table is empty, which is what makes
"saved into the DB on first run" mean *saved*, not re-shipped on every restart.

What is covered:

* a fresh database is seeded with exactly `prompts.DEFAULT_TEMPLATES`' keys
  (including the empty bodies of the two stages that send no prompt), with the
  shipped bodies, `is_builtin = 1`, and the stage's own label; re-opening seeds
  nothing again;
* `create_run` gives the run 6 stages / 8 edges — the entry stage positioned
  first, `review` the one optional stage — and `get_workflow` reports them with
  entry/terminal, the edges in declaration order, and `prompts` per stage key;
* the stored graph round-trips: `load_workflow` answers
  `workflow.default_workflow()` exactly, `Workflow.from_dict(wf.to_dict())`
  equals it, and `get_workflow`'s rows carry the same content
  `Workflow.to_dict()` does;
* an edited prompt is stored, marked not-builtin, and survives a re-open
  untouched (the seed did not overwrite it), including as the body
  `prompts.render_template` is handed; a stage that does not belong to the run
  raises `SlopChurnerError` instead of storing a prompt nothing will read;
* `set_stage_enabled` turns `review` off (rows kept, `enabled = 0`, still
  there on reopen) and refuses to turn off `implement` / `test` / `pr` / `done`;
* `seed_run_workflow` re-seeds a run that has no rows of its own and leaves a
  run that has them (and its edits) exactly as they were;
* `reset_stage_prompt` puts the shipped body back and marks it builtin again,
  and refuses a stage that has no shipped body (`done`);
* a database written before these tables existed gains them, its pre-existing
  runs gain the default graph on the next open, a pre-existing `prompt_templates`
  table gains the missing columns and keeps its rows (no re-seed), and deleting a
  run takes its stages and edges with it.

Run:  python3 -m pytest -q tests/workflow_db_test.py
      python3 tests/workflow_db_test.py
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import prompts  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.store import Store  # noqa: E402
from slop_churner.workflow import (  # noqa: E402
    DONE,
    FAIL,
    FIX,
    IMPLEMENT,
    PASS,
    PR,
    REVIEW,
    TEST,
    Workflow,
    default_workflow,
)

#: The five stage keys `prompts.DEFAULT_TEMPLATES` ships a body for, which are
#: also the five keys `get_workflow` reports prompts for (`done` runs nothing at
#: all, so it is neither).
BUILTIN_KEYS = {"implement", "fix", "review", "test", "pr"}

#: An edit that keeps review's placeholder contract (see prompts.REQUIRED_PLACEHOLDERS).
CUSTOM_REVIEW = (
    "TASK {task_id}: {title}\n\n{description}\n\n{base}\n\nTEST RESULTS:\n{test_output}\n\n"
    "Review the diff, not the promises. Reply 'APPROVE' or 'REJECT: <reason>'.\n"
)

REVIEW_VALUES = {
    "{task_id}": "1",
    "{title}": "Add subtract",
    "{description}": "Add subtract(a, b).",
    "{base}": "BASE COMMIT: abc123",
    "{test_output}": "2 passed",
}


def check(name: str, cond: bool, detail: object = "") -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok - {name}")


def new_run(store: Store) -> int:
    return store.create_run("/tmp/repo", "add a subtract function", {})


def template_rows(store: Store) -> dict[str, dict[str, object]]:
    """Stored prompt templates as ``{key: {label, body, is_builtin}}``."""
    return {
        r["key"]: {"label": r["label"], "body": r["body"], "is_builtin": r["is_builtin"]}
        for r in store._conn.execute(
            "SELECT key, label, body, is_builtin FROM prompt_templates"
        ).fetchall()
    }


def stage_rows(store: Store, run_id: int) -> list[tuple[str, bool, bool, int]]:
    """``(stage_key, optional, enabled, position)``, in position order."""
    return [
        (r["stage_key"], bool(r["optional"]), bool(r["enabled"]), int(r["position"]))
        for r in store._conn.execute(
            "SELECT stage_key, optional, enabled, position FROM workflow_stages "
            "WHERE run_id = ? ORDER BY position",
            (run_id,),
        ).fetchall()
    ]


def edge_rows(store: Store, run_id: int) -> list[tuple[str, str, str]]:
    """``(source, outcome, target)``, in the order they were seeded."""
    return [
        (r["source"], r["outcome"], r["target"])
        for r in store._conn.execute(
            "SELECT source, outcome, target FROM workflow_edges WHERE run_id = ? "
            "ORDER BY rowid",
            (run_id,),
        ).fetchall()
    ]


def wf_stages(wf: dict) -> list[tuple[str, str, str, str | None, bool, bool, int]]:
    return [(s["stage_key"], s["label"], s["handler"], s["template_key"],
             s["optional"], s["enabled"], s["position"]) for s in wf["stages"]]


def wf_edges(wf: dict) -> list[tuple[str, str, str]]:
    return [(e["source"], e["outcome"], e["target"]) for e in wf["edges"]]


def expect_error(name: str, fn, *needles: str) -> None:
    """``fn()`` must raise SlopChurnerError naming each of ``needles``."""
    try:
        fn()
    except SlopChurnerError as exc:
        message = str(exc)
        for needle in needles:
            check(name, needle in message, message)
        return
    raise AssertionError(f"{name}: the store accepted a request it must refuse")


# ---------------------------------------------------------------------------
# The template table is seeded once, from the shipped registry
# ---------------------------------------------------------------------------

def test_fresh_db_is_seeded_with_the_builtin_templates(tmp: Path) -> None:
    store = Store(tmp / "fresh.db")
    rows = template_rows(store)

    check("seeded with exactly the built-in template keys",
          set(rows) == BUILTIN_KEYS == set(prompts.DEFAULT_TEMPLATES), set(rows))
    for key, body in prompts.DEFAULT_TEMPLATES.items():
        check(f"seeded the shipped body for '{key}'", rows[key]["body"] == body,
              rows[key]["body"][:40])
    check("the two stages that send no prompt have an empty body",
          rows["test"]["body"] == "" and rows["pr"]["body"] == "",
          {k: rows[k]["body"] for k in ("test", "pr")})
    check("everything seeded is marked builtin",
          all(r["is_builtin"] == 1 for r in rows.values()),
          {k: r["is_builtin"] for k, r in rows.items()})
    check("seeded labels are the stage's own label",
          rows["review"]["label"] == default_workflow().stage(REVIEW).label
          and rows["implement"]["label"] == "Implement",
          {k: r["label"] for k, r in rows.items()})

    # "Saved on first run" has to survive the second, third and Nth open.
    store.close()
    store = Store(tmp / "fresh.db")
    again = template_rows(store)
    check("re-opening does not seed a second copy", set(again) == set(rows), set(again))
    check("re-opening does not touch the bodies",
          {k: r["body"] for k, r in again.items()}
          == {k: r["body"] for k, r in rows.items()})
    check("re-opening does not flip is_builtin",
          all(r["is_builtin"] == 1 for r in again.values()))
    store.close()


# ---------------------------------------------------------------------------
# create_run writes today's graph into the run's rows
# ---------------------------------------------------------------------------

def test_create_run_seeds_the_default_workflow(tmp: Path) -> None:
    store = Store(tmp / "run.db")
    rid = new_run(store)
    wf = store.get_workflow(rid)

    check("a new run has a workflow", wf is not None, wf)
    check("the default workflow is 6 stages / 8 edges",
          (len(wf["stages"]), len(wf["edges"])) == (6, 8),
          (len(wf["stages"]), len(wf["edges"])))
    check("entry and terminal are implement and done",
          (wf["entry"], wf["terminal"]) == (IMPLEMENT, DONE),
          (wf["entry"], wf["terminal"]))

    expected = default_workflow()
    check("stages are the default graph's, entry first",
          [s["stage_key"] for s in wf["stages"]]
          == [stage.key for stage in expected.stages_in_order()],
          [s["stage_key"] for s in wf["stages"]])
    check("every stage keeps label/handler/template_key/optional/enabled",
          wf_stages(wf) == [
              (stage.key, stage.label, stage.handler, stage.template_key,
               stage.optional, stage.enabled, position)
              for position, stage in enumerate(expected.stages_in_order())
          ], wf_stages(wf))
    check("self-review is the run's only optional stage",
          [s["stage_key"] for s in wf["stages"] if s["optional"]] == [REVIEW],
          [s["stage_key"] for s in wf["stages"]])
    check("every stage starts enabled", all(s["enabled"] for s in wf["stages"]))
    check("position is the traversal order, entry at 0",
          [s["position"] for s in wf["stages"]] == list(range(6)),
          [s["position"] for s in wf["stages"]])
    check("edges are the default graph's eight, in declaration order",
          wf_edges(wf) == [(e.source, e.outcome, e.target) for e in expected.edges],
          wf_edges(wf))
    check("every stage the run has a prompt for carries the shipped body",
          set(wf["prompts"]) == BUILTIN_KEYS and
          all(wf["prompts"][k] == prompts.DEFAULT_TEMPLATES[k] for k in wf["prompts"]),
          sorted(wf["prompts"]))
    check("'done' has no prompt", DONE not in wf["prompts"], sorted(wf["prompts"]))

    check("stage_keys is the run's stages in order",
          store.stage_keys(rid) == [s["stage_key"] for s in wf["stages"]],
          store.stage_keys(rid))
    check("optional_stage_keys is just review", store.optional_stage_keys(rid) == [REVIEW])
    check("stage_prompt reads the same body get_workflow reports",
          store.stage_prompt(rid, REVIEW) == wf["prompts"][REVIEW])
    check("a stage that sends no prompt has an empty body, not None",
          store.stage_prompt(rid, TEST) == "")
    check("'done' sends no prompt at all", store.stage_prompt(rid, DONE) is None)
    store.close()


def test_get_workflow_round_trips_through_workflow(tmp: Path) -> None:
    """The stored rows are the graph: nothing about the round-trip is lossy.

    `position` and `stage_key` are DB bookkeeping (entry/terminal are properties
    of the graph, not columns), so the check that matters is that the rows
    rebuild the same `Workflow` — stage for stage, edge for edge, in the order
    `Workflow.to_dict` reports — and that that object survives `from_dict`.
    """
    store = Store(tmp / "round.db")
    rid = new_run(store)
    wf = store.get_workflow(rid)
    loaded = store.load_workflow(rid)
    expected = default_workflow()

    check("load_workflow answers an isinstance of Workflow",
          isinstance(loaded, Workflow), type(loaded))
    check("the loaded graph is the default graph", loaded == expected, loaded)
    check("the loaded graph validates", loaded.validate() is None)
    check("to_dict -> from_dict -> to_dict is stable",
          Workflow.from_dict(loaded.to_dict()).to_dict() == loaded.to_dict(),
          loaded.to_dict())
    check("from_dict keeps the graph equal to the one seeded",
          Workflow.from_dict(loaded.to_dict()) == expected)
    check("to_dict == from_dict(to_dict) == the graph the factory builds",
          loaded.to_dict() == expected.to_dict(), (loaded.to_dict(), expected.to_dict()))
    reported = {s["stage_key"]: {k: v for k, v in s.items() if k != "position"}
                for s in wf["stages"]}
    stored = {key: {**{k: v for k, v in stage.items() if k != "key"}, "stage_key": key}
              for key, stage in loaded.to_dict()["stages"].items()}
    check("get_workflow's stages are to_dict's stages plus position",
          reported == stored, (reported, stored))
    check("get_workflow's positions are stages_in_order's",
          [s["stage_key"] for s in wf["stages"]]
          == [stage.key for stage in loaded.stages_in_order()],
          [s["stage_key"] for s in wf["stages"]])
    check("get_workflow reports the same edges to_dict carries",
          wf_edges(wf) == [(e["source"], e["outcome"], e["target"])
                           for e in loaded.to_dict()["edges"]],
          (wf["edges"], loaded.to_dict()["edges"]))
    walked = [loaded.next_stage(k, o) for k, o in ((IMPLEMENT, PASS), (TEST, FAIL),
                                                   (REVIEW, PASS), (PR, PASS))]
    check("the loaded graph walks like the default graph",
          [stage.key if stage else None for stage in walked]
          == [TEST, FIX, PR, DONE], walked)
    check("the loaded graph keeps the entry/fix fail answers",
          loaded.next_stage(IMPLEMENT, FAIL) is None
          and loaded.next_stage(FIX, FAIL) is None)
    check("entry and terminal survive a reopen",
          (Store(tmp / "round.db")).get_workflow(rid)["entry"] == IMPLEMENT)

    # Every run gets its own copy of the graph, not a shared one.
    other = new_run(store)
    check("a second run has its own stage rows",
          len(store._conn.execute(
              "SELECT 1 FROM workflow_stages WHERE run_id = ?", (other,)).fetchall()) == 6)
    check("disabling a stage in one run leaves the other's alone",
          all(s["enabled"] for s in store.set_stage_enabled(rid, REVIEW, False)["stages"]
              if s["stage_key"] != REVIEW)
          and all(s["enabled"] for s in store.get_workflow(other)["stages"]),
          (store.get_workflow(rid)["stages"], store.get_workflow(other)["stages"]))
    store.close()


# ---------------------------------------------------------------------------
# A prompt edit is persisted, not re-shipped
# ---------------------------------------------------------------------------

def test_prompt_edit_survives_reopening(tmp: Path) -> None:
    store = Store(tmp / "edit.db")
    rid = new_run(store)

    updated = store.set_stage_prompt(rid, REVIEW, CUSTOM_REVIEW)
    check("set_stage_prompt returns the updated workflow",
          updated["prompts"][REVIEW] == CUSTOM_REVIEW, updated["prompts"][REVIEW])
    check("the stored body is the edit", store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW)
    rows = template_rows(store)
    check("the edited template is marked not-builtin", rows[REVIEW]["is_builtin"] == 0,
          rows[REVIEW]["is_builtin"])
    check("editing one stage leaves the others builtin",
          all(rows[k]["is_builtin"] == 1 for k in rows if k != REVIEW),
          {k: r["is_builtin"] for k, r in rows.items()})
    check("no template row was added by the edit", set(rows) == BUILTIN_KEYS, set(rows))

    store.close()
    store = Store(tmp / "edit.db")
    check("the edit survives reopening", store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW,
          store.stage_prompt(rid, REVIEW))
    check("the seed did not overwrite the edit",
          CUSTOM_REVIEW in store.get_workflow(rid)["prompts"][REVIEW]
          and prompts.DEFAULT_TEMPLATES[REVIEW] not in store.get_workflow(rid)["prompts"][REVIEW])
    check("the seed did not re-add or duplicate rows",
          set(template_rows(store)) == BUILTIN_KEYS)
    rendered = prompts.render_template(REVIEW, store.stage_prompt(rid, REVIEW), REVIEW_VALUES)
    check("the edit is the body the renderer is handed",
          "Review the diff, not the promises." in rendered
          and "Add subtract(a, b)." in rendered and "{task_id}" not in rendered,
          rendered)
    check("the shipped bodies of the stages nobody edited are untouched",
          all(store.stage_prompt(rid, key) == prompts.DEFAULT_TEMPLATES[key]
              for key in (IMPLEMENT, FIX, TEST, PR)))

    # An edit is per template, so both runs of this database read the same body
    # — and one run's stage label must not rename the template the others read.
    second = new_run(store)
    check("the edit shows up in a run created after it",
          store.get_workflow(second)["prompts"][REVIEW] == CUSTOM_REVIEW)
    store._conn.execute(
        "UPDATE workflow_stages SET label = 'Reviewer' WHERE run_id = ? AND stage_key = ?",
        (second, REVIEW),
    )
    store._conn.commit()
    wf = store.set_stage_prompt(second, REVIEW, CUSTOM_REVIEW + "Be picky.\n")
    check("a run's own stage label is reported for that run",
          [s["label"] for s in wf["stages"] if s["stage_key"] == REVIEW] == ["Reviewer"],
          wf["stages"])
    check("the shared template keeps the label the seed gave it",
          template_rows(store)[REVIEW]["label"] == default_workflow().stage(REVIEW).label,
          template_rows(store)[REVIEW])
    store.close()


def test_prompt_edits_reject_stages_the_run_does_not_have(tmp: Path) -> None:
    store = Store(tmp / "unknown.db")
    rid = new_run(store)

    expect_error("set_stage_prompt rejects an unknown stage",
                 lambda: store.set_stage_prompt(rid, "lint", "nope"), "lint")
    expect_error("the refusal names the run's real stages",
                 lambda: store.set_stage_prompt(rid, "lint", "nope"), IMPLEMENT, REVIEW)
    check("a refused edit stored nothing", set(template_rows(store)) == BUILTIN_KEYS,
          template_rows(store))
    expect_error("set_stage_prompt rejects a run that does not exist",
                 lambda: store.set_stage_prompt(999, REVIEW, "nope"), "999")
    expect_error("reset_stage_prompt rejects an unknown stage",
                 lambda: store.reset_stage_prompt(rid, "lint"), "lint")

    store.set_stage_prompt(rid, REVIEW, CUSTOM_REVIEW)
    restored = store.reset_stage_prompt(rid, REVIEW)
    check("reset_stage_prompt restores the shipped body exactly",
          restored["prompts"][REVIEW] == prompts.DEFAULT_TEMPLATES[REVIEW],
          restored["prompts"][REVIEW][:40])
    check("a reset template is builtin again",
          template_rows(store)[REVIEW]["is_builtin"] == 1)
    check("the stage's label is kept across an edit and a reset",
          template_rows(store)[REVIEW]["label"] == default_workflow().stage(REVIEW).label)
    expect_error("reset refuses a stage with no shipped body",
                 lambda: store.reset_stage_prompt(rid, DONE), DONE, REVIEW)

    # Where the placeholder contract lives: the store keeps text, the renderer
    # decides whether an agent can be given it (see prompts.REQUIRED_PLACEHOLDERS).
    broken = "Review {title} and reply APPROVE or REJECT.\n"
    store.set_stage_prompt(rid, REVIEW, broken)
    check("a body that drops a required placeholder is stored",
          store.stage_prompt(rid, REVIEW) == broken)
    try:
        prompts.render_template(REVIEW, store.stage_prompt(rid, REVIEW), REVIEW_VALUES)
    except SlopChurnerError as exc:
        check("rendering that body is what raises", "{base}" in str(exc), exc)
    else:
        raise AssertionError("render accepted a body missing a required placeholder")
    store.close()


# ---------------------------------------------------------------------------
# Turning the optional self-review off, and refusing to turn anything else off
# ---------------------------------------------------------------------------

def test_stage_enabled_takes_only_the_optional_stage_off(tmp: Path) -> None:
    store = Store(tmp / "enabled.db")
    rid = new_run(store)

    wf = store.set_stage_enabled(rid, REVIEW, False)
    check("review is off", [s for s in wf["stages"] if s["stage_key"] == REVIEW][0]["enabled"]
          is False, wf["stages"])
    check("the other stages are untouched",
          [s["stage_key"] for s in wf["stages"] if s["enabled"]]
          == [IMPLEMENT, TEST, FIX, PR, DONE], wf["stages"])
    check("an off stage keeps its rows (6 stages / 8 edges, review still optional)",
          (len(wf["stages"]), len(wf["edges"])) == (6, 8)
          and [s for s in wf["stages"] if s["stage_key"] == REVIEW][0]["optional"] is True,
          wf)
    check("the off review is still in the loaded graph, marked off",
          store.load_workflow(rid).stage(REVIEW).enabled is False
          and store.load_workflow(rid).validate() is None)
    check("set_stage_enabled returns the same dict get_workflow does",
          wf == store.get_workflow(rid), (wf, store.get_workflow(rid)))

    store.close()
    store = Store(tmp / "enabled.db")
    check("an off stage is still off after reopening",
          [s for s in store.get_workflow(rid)["stages"]
           if s["stage_key"] == REVIEW][0]["enabled"] is False)
    check("off does not re-seed the run", len(stage_rows(store, rid)) == 6,
          stage_rows(store, rid))

    expect_error("implement cannot be disabled",
                 lambda: store.set_stage_enabled(rid, IMPLEMENT, False), IMPLEMENT, REVIEW)
    expect_error("the refusal lists the stages that can be disabled",
                 lambda: store.set_stage_enabled(rid, IMPLEMENT, False), "optional")
    for key in (TEST, PR, DONE, FIX):
        expect_error(f"'{key}' is not optional either",
                     lambda key=key: store.set_stage_enabled(rid, key, False), key)
    check("nothing was disabled by the refusals",
          all(s["enabled"] for s in store.get_workflow(rid)["stages"]
              if s["stage_key"] != REVIEW),
          store.get_workflow(rid)["stages"])
    expect_error("an unknown stage is refused too",
                 lambda: store.set_stage_enabled(rid, "lint", False), "lint")

    wf = store.set_stage_enabled(rid, REVIEW, True)
    check("an optional stage can be turned back on",
          [s for s in wf["stages"] if s["stage_key"] == REVIEW][0]["enabled"] is True)
    store.close()


# ---------------------------------------------------------------------------
# The public seed: a run that has no rows of its own gets today's pipeline
# ---------------------------------------------------------------------------

def test_seed_run_workflow_fills_a_run_that_has_none(tmp: Path) -> None:
    """`seed_run_workflow` is the seed create_run uses, on its own too.

    A run whose rows were removed is the same case as a run a database wrote
    before these tables existed: the seed gives it today's graph. A run that
    already has rows is left exactly as it was, which is what keeps an edit
    through `set_stage_enabled` safe against a later seed.
    """
    store = Store(tmp / "seed.db")
    rid = new_run(store)
    store._conn.execute("DELETE FROM workflow_edges WHERE run_id = ?", (rid,))
    store._conn.execute("DELETE FROM workflow_stages WHERE run_id = ?", (rid,))
    store._conn.commit()
    check("a run with no rows has no workflow to report",
          store.get_workflow(rid) is None, store.get_workflow(rid))

    store.seed_run_workflow(rid)
    wf = store.get_workflow(rid)
    check("the seed puts the default graph back",
          (len(wf["stages"]), len(wf["edges"])) == (6, 8), wf)
    check("the reseeded graph is the default graph again",
          store.load_workflow(rid) == default_workflow(), wf)

    store.set_stage_enabled(rid, REVIEW, False)
    store.set_stage_prompt(rid, IMPLEMENT, "my pipeline prompt")
    store.seed_run_workflow(rid)
    wf = store.get_workflow(rid)
    check("seeding a run that already has rows keeps them",
          len(stage_rows(store, rid)) == 6 and len(edge_rows(store, rid)) == 8,
          stage_rows(store, rid))
    check("a seed does not undo a stage edit",
          [s for s in wf["stages"] if s["stage_key"] == REVIEW][0]["enabled"] is False,
          wf["stages"])
    check("a seed does not undo a prompt edit",
          store.stage_prompt(rid, IMPLEMENT) == "my pipeline prompt")
    store.close()


# ---------------------------------------------------------------------------
# Databases written before these tables existed
# ---------------------------------------------------------------------------

def make_pre_workflow_db(path: Path) -> None:
    """A database as it was written before workflows/prompts were persisted."""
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
    CREATE TABLE transcript (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id  INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        key     TEXT NOT NULL,
        line    TEXT NOT NULL
    );
    INSERT INTO runs (repo, prompt, params, created_at, updated_at)
    VALUES ('repo', 'old run one', '{}', 't', 't');
    INSERT INTO runs (repo, prompt, params, created_at, updated_at)
    VALUES ('repo', 'old run two', '{}', 't', 't');
    INSERT INTO steps (run_id, task_id, iteration, stage, ok, output, duration, created_at)
    VALUES (1, 1, 1, 'review', 1, 'APPROVE', 0.5, 't');
    """)
    conn.commit()
    conn.close()


def make_partial_template_table_db(path: Path) -> None:
    """A database whose prompt_templates table predates two of its columns."""
    conn = sqlite3.connect(str(path))
    conn.executescript("""
    CREATE TABLE runs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        repo        TEXT NOT NULL,
        prompt      TEXT NOT NULL,
        params      TEXT NOT NULL DEFAULT '{}',
        plan_test_cmd TEXT,
        archived    INTEGER NOT NULL DEFAULT 0,
        status      TEXT NOT NULL DEFAULT 'queued',
        error       TEXT,
        pr_url      TEXT,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        finished_at TEXT
    );
    CREATE TABLE prompt_templates (
        key   TEXT PRIMARY KEY,
        body  TEXT NOT NULL,
        label TEXT NOT NULL DEFAULT ''
    );
    INSERT INTO prompt_templates (key, body, label)
    VALUES ('implement', 'my own implement prompt', 'Implement');
    """)
    conn.commit()
    conn.close()


def test_old_db_gains_the_workflow_tables_and_its_runs_get_seeded(tmp: Path) -> None:
    old = tmp / "old.db"
    make_pre_workflow_db(old)
    store = Store(old)

    tables = {r[0] for r in store._conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    for table in ("prompt_templates", "workflow_stages", "workflow_edges"):
        check(f"old db gains the {table} table", table in tables, tables)
    check("old db keeps its runs", len(store.list_runs()) == 2, store.list_runs())
    check("old db keeps its step rows", len(store.get_steps(1)) == 1)

    # The pre-existing runs are back-filled with today's pipeline.
    for run_id in (1, 2):
        wf = store.get_workflow(run_id)
        check(f"pre-existing run {run_id} gains a workflow", wf is not None, wf)
        check(f"pre-existing run {run_id} gains 6 stages / 8 edges",
              (len(wf["stages"]), len(wf["edges"])) == (6, 8), wf)
        check(f"pre-existing run {run_id} gains the default graph",
              store.load_workflow(run_id) == default_workflow(), wf)
        check(f"pre-existing run {run_id} gains the shipped prompts",
              set(wf["prompts"]) == BUILTIN_KEYS, sorted(wf["prompts"]))
    check("the run ids were not renumbered by the back-fill",
          [r["id"] for r in store.list_runs(include_archived=True)] == [2, 1],
          store.list_runs())

    # A new run on the migrated database seeds itself like any other.
    rid = store.create_run("/tmp/repo", "a new run on an old db", {})
    check("a new run on a migrated db is seeded too",
          (len(store.get_workflow(rid)["stages"]), len(store.get_workflow(rid)["edges"]))
          == (6, 8), store.get_workflow(rid))
    check("a migrated db seeds its prompts once",
          set(template_rows(store)) == BUILTIN_KEYS, set(template_rows(store)))

    # Deleting a run takes its copy of the graph with it (ON DELETE CASCADE).
    store._conn.execute("DELETE FROM runs WHERE id = 1")
    store._conn.commit()
    check("deleting a run deletes its stage rows", stage_rows(store, 1) == [])
    check("deleting a run deletes its edge rows", edge_rows(store, 1) == [])
    check("deleting a run leaves the other run's graph intact",
          len(store.get_workflow(2)["stages"]) == 6, store.get_workflow(2))
    check("deleting a run does not delete the shared prompt templates",
          set(template_rows(store)) == BUILTIN_KEYS, set(template_rows(store)))
    store.close()

    # Re-opening a migrated database does not seed it a second time.
    store = Store(old)
    check("reopening does not double-seed stages", len(stage_rows(store, 2)) == 6,
          stage_rows(store, 2))
    check("reopening does not double-seed edges", len(edge_rows(store, 2)) == 8,
          edge_rows(store, 2))
    check("reopening does not re-seed prompts",
          len(template_rows(store)) == len(BUILTIN_KEYS), template_rows(store))
    store.close()


def test_old_template_table_gains_its_columns_and_keeps_its_rows(tmp: Path) -> None:
    """A prompt_templates table written by an earlier build is migrated, not rebuilt."""
    partial = tmp / "partial.db"
    make_partial_template_table_db(partial)
    store = Store(partial)

    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(prompt_templates)")}
    check("the old template table gains is_builtin", "is_builtin" in cols, cols)
    check("the old template table gains updated_at", "updated_at" in cols, cols)
    rows = template_rows(store)
    check("the migration keeps the row that was already there", set(rows) == {"implement"},
          set(rows))
    check("the stored edit survives the migration",
          rows["implement"]["body"] == "my own implement prompt", rows)
    check("a non-empty template table is not seeded over", "review" not in rows, set(rows))
    check("the migrated rows gain the default is_builtin",
          rows["implement"]["is_builtin"] == 1, rows["implement"]["is_builtin"])

    # The stages that have no row yet still report no prompt rather than None-crash,
    # and editing one creates its row.
    rid = store.create_run("/tmp/repo", "run on a half-migrated db", {})
    wf = store.get_workflow(rid)
    check("a run on a half-migrated db still gets its graph",
          (len(wf["stages"]), len(wf["edges"])) == (6, 8), wf)
    check("a stage with no template row reports its stored prompt as absent",
          store.stage_prompt(rid, REVIEW) is None and REVIEW not in wf["prompts"],
          sorted(wf["prompts"]))
    check("a missing template row is created by editing it",
          "review" in store.set_stage_prompt(rid, REVIEW, CUSTOM_REVIEW)["prompts"])
    store.close()

    fresh = Store(tmp / "fresh.db")
    check("a fresh database has every column straight from _SCHEMA",
          {r[1] for r in fresh._conn.execute("PRAGMA table_info(prompt_templates)")}
          == {"key", "label", "body", "is_builtin", "updated_at"})
    check("a fresh workflow_stages table has every column",
          {r[1] for r in fresh._conn.execute("PRAGMA table_info(workflow_stages)")}
          == {"run_id", "stage_key", "label", "handler", "template_key", "optional",
              "enabled", "position"})
    check("a fresh workflow_edges table has every column",
          {r[1] for r in fresh._conn.execute("PRAGMA table_info(workflow_edges)")}
          == {"run_id", "source", "outcome", "target"})
    fresh.close()


# ---------------------------------------------------------------------------


def main() -> int:
    for fn in (
        test_fresh_db_is_seeded_with_the_builtin_templates,
        test_create_run_seeds_the_default_workflow,
        test_get_workflow_round_trips_through_workflow,
        test_prompt_edit_survives_reopening,
        test_prompt_edits_reject_stages_the_run_does_not_have,
        test_stage_enabled_takes_only_the_optional_stage_off,
        test_seed_run_workflow_fills_a_run_that_has_none,
        test_old_db_gains_the_workflow_tables_and_its_runs_get_seeded,
        test_old_template_table_gains_its_columns_and_keeps_its_rows,
    ):
        with tempfile.TemporaryDirectory(prefix="slop-churner-workflow-db-") as d:
            fn(Path(d))
    print("\nWORKFLOW DB TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
