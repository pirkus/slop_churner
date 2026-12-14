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
What a stage actually sends is its own row's `prompt_body`: the body the run it
belongs to saved, or, while it saved none, the body of the template row its
`template_key` names. Prompt bodies therefore belong to a run, not to a template
everybody shares.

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
  `Workflow.to_dict()` does — every field `to_dict` carries is a column of the
  table now, the stage's thinking level included, and a seeded row names the
  level the graph the seed built carried (`DEFAULT_THINKING` for a run seeded
  with no opinion);
* an edited prompt is stored on the editing run's own stage row and survives a
  re-open untouched (the seed did not overwrite it), including as the body
  `prompts.render_template` is handed; the shared template row keeps the shipped
  text, and another run of the same database — old or created after the edit —
  still reports its own body; a stage that does not belong to the run raises
  `SlopChurnerError` instead of storing a prompt nothing will read;
* `set_stage_enabled` turns `review` off (rows kept, `enabled = 0`, still
  there on reopen) and refuses to turn off `implement` / `test` / `pr` / `done`;
* `set_stage_thinking` stores one stage's reasoning level on that run's own row
  (`workflow_stages.thinking`, `DEFAULT_THINKING` on every stage of a freshly
  seeded run), reads the level through `workflow.normalize_thinking` (so
  `' High '` is `'high'` and a blank level is the default), survives reopening,
  belongs to the one run it was made for, and leaves the stage's prompt alone —
  while `set_stage_prompt`/`reset_stage_prompt` leave the level alone in turn;
  an unknown level is refused naming `THINKING_LEVELS`, and an unknown stage is
  refused naming the run's stages;
* `seed_run_workflow` re-seeds a run that has no rows of its own and leaves a
  run that has them (and its edits) exactly as they were;
* `reset_stage_prompt` drops that run's saved body so its stage sends the shipped
  one again (leaving every other run's edit alone), and refuses a stage that has
  no shipped body (`done`);
* a database written by a build that kept prompt edits in the shared template row
  (`is_builtin = 0`) gets those edits copied onto the stage rows that were sending
  them and the shared row back to the shipped text, so the same bodies are sent
  afterwards and each run's copy is its own to edit (see `_carry_over_template_edits`);
* a database written before these tables existed gains them, its pre-existing
  runs gain the default graph on the next open, a pre-existing `prompt_templates`
  table gains the missing columns and keeps its rows (no re-seed), a pre-existing
  `workflow_stages` table gains the `thinking` column and its existing rows read
  the default level (no re-seed), and deleting a run takes its stages and edges
  with it.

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
    DEFAULT_THINKING,
    DONE,
    FAIL,
    FIX,
    IMPLEMENT,
    PASS,
    PR,
    REVIEW,
    TEST,
    THINKING_LEVELS,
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


def saved_body(store: Store, run_id: int, stage_key: str) -> str | None:
    """What `workflow_stages.prompt_body` holds for one run's stage.

    The run's own saved edit, or None while it saved none — read straight off the
    column so a test can tell "this run saved it" from "somebody's edit leaked
    into the template row every run reads".
    """
    return store._conn.execute(
        "SELECT prompt_body FROM workflow_stages WHERE run_id = ? AND stage_key = ?",
        (run_id, stage_key),
    ).fetchone()["prompt_body"]


def saved_thinking(store: Store, run_id: int, stage_key: str) -> str:
    """What `workflow_stages.thinking` holds for one run's stage.

    Read straight off the column, so a test can tell "this run saved this level"
    from "some other run's level is being reported here".
    """
    return store._conn.execute(
        "SELECT thinking FROM workflow_stages WHERE run_id = ? AND stage_key = ?",
        (run_id, stage_key),
    ).fetchone()["thinking"]


def levels(wf: dict) -> dict[str, str]:
    """``stage_key -> thinking level`` for one `get_workflow` report."""
    return {s["stage_key"]: s["thinking"] for s in wf["stages"]}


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


def error_text(fn) -> str:
    """The message ``fn()`` must raise, for a check on what it does *not* say."""
    try:
        fn()
    except SlopChurnerError as exc:
        return str(exc)
    raise AssertionError("the store accepted a request it must refuse")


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
    check("every stage starts at the level the seeded graph carried",
          levels(wf) == {stage.key: stage.thinking
                         for stage in expected.stages_in_order()},
          levels(wf))
    check("a run seeded with no opinion thinks every stage at the default",
          levels(wf) == {s["stage_key"]: DEFAULT_THINKING for s in wf["stages"]},
          levels(wf))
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
    `Workflow.to_dict` reports — and that that object survives `from_dict`. Every
    field `to_dict` carries is a column `workflow_stages` holds now, the stage's
    thinking level included, so the comparison below is field for field over the
    whole stage and nothing has to be filtered out to make it pass.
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
    # The fields compared below are the table's own columns, and `workflow_stages`
    # has a column for every field a `Stage` is serialised with (a stage's own
    # `key` is the row's `stage_key`), so the comparison is field for field over
    # the whole stage — including `thinking`, which a seeded row names and
    # `load_workflow` hands back to the stage it rebuilds.
    columns = {r["name"] for r in store._conn.execute(
        "PRAGMA table_info(workflow_stages)").fetchall()}
    row_fields = columns - {"run_id", "prompt_body", "position"}
    check("a stage row reports exactly the workflow columns its table has",
          {k for k in reported[REVIEW]} == row_fields,
          (sorted(reported[REVIEW]), sorted(row_fields)))
    check("to_dict carries no field a column cannot hold",
          {k for k in stored[REVIEW]} == row_fields,
          (sorted(stored[REVIEW]), sorted(row_fields)))
    check("get_workflow's stages are to_dict's stages plus position, field for field",
          {key: {k: v for k, v in stage.items() if k in row_fields}
           for key, stage in stored.items()} == reported, (reported, stored))
    check("a seeded row names the level its stage had, and the loaded graph keeps it",
          levels(wf) == {key: stage.thinking for key, stage in loaded.stages.items()}
          and loaded.to_dict()["stages"][REVIEW]["thinking"] == DEFAULT_THINKING,
          levels(wf))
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
# A prompt edit belongs to the run that made it, and is persisted
# ---------------------------------------------------------------------------

def test_prompt_edit_is_the_run_s_own_and_survives_reopening(tmp: Path) -> None:
    """`set_stage_prompt` edits one run's stage, not the body every run reads.

    The stored text has to be read back after a restart (it is history, not a
    cache), and it has to stay this run's: an API that let run A's prompt edit show
    up in run B's workflow — and in the prompt run B's reviewer is sent — is the
    leak the per-run `prompt_body` column exists to stop.
    """
    store = Store(tmp / "edit.db")
    before_edit = new_run(store)  # a run that was parked before the edit happened
    rid = new_run(store)

    updated = store.set_stage_prompt(rid, REVIEW, CUSTOM_REVIEW)
    check("set_stage_prompt returns the updated workflow",
          updated["prompts"][REVIEW] == CUSTOM_REVIEW, updated["prompts"][REVIEW])
    check("the stored body is the edit", store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW)
    check("the edit is saved on this run's own stage row",
          saved_body(store, rid, REVIEW) == CUSTOM_REVIEW,
          saved_body(store, rid, REVIEW))
    rows = template_rows(store)
    check("the edit leaves the shared template row shipping its built-in body",
          rows[REVIEW]["body"] == prompts.DEFAULT_TEMPLATES[REVIEW]
          and rows[REVIEW]["is_builtin"] == 1, rows[REVIEW])
    check("the run that only existed before the edit still sends the shipped body",
          store.stage_prompt(before_edit, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW]
          and saved_body(store, before_edit, REVIEW) is None,
          store.stage_prompt(before_edit, REVIEW)[:60])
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
    check("reopening leaves the other run on the shipped body",
          store.stage_prompt(before_edit, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW],
          store.stage_prompt(before_edit, REVIEW)[:60])
    rendered = prompts.render_template(REVIEW, store.stage_prompt(rid, REVIEW), REVIEW_VALUES)
    check("the edit is the body the renderer is handed",
          "Review the diff, not the promises." in rendered
          and "Add subtract(a, b)." in rendered and "{task_id}" not in rendered,
          rendered)
    check("the shipped bodies of the stages nobody edited are untouched",
          all(store.stage_prompt(rid, key) == prompts.DEFAULT_TEMPLATES[key]
              for key in (IMPLEMENT, FIX, TEST, PR)))

    # A run created after the edit reads the template row too — so an edit made
    # for one run must not have gone there. One run's stage label is its own
    # bookkeeping and never renames the template other runs read.
    second = new_run(store)
    check("a run created after the edit sends the shipped body, not the edit",
          store.get_workflow(second)["prompts"][REVIEW] == prompts.DEFAULT_TEMPLATES[REVIEW],
          store.get_workflow(second)["prompts"][REVIEW][:60])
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
    check("editing the second run leaves the first run's edit alone",
          store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW
          and store.get_workflow(rid)["prompts"][REVIEW] == CUSTOM_REVIEW,
          store.stage_prompt(rid, REVIEW)[:60])
    check("the second run's edit is its own copy",
          store.stage_prompt(second, REVIEW) == CUSTOM_REVIEW + "Be picky.\n",
          store.stage_prompt(second, REVIEW)[:80])
    store.close()


def test_a_run_reset_leaves_other_runs_edits_alone(tmp: Path) -> None:
    """A reset is one run undoing its own edit, not editing the shared body.

    Both runs edited the same stage; resetting one must put that run back to the
    shipped text while the other keeps its own.
    """
    store = Store(tmp / "reset.db")
    a, b = new_run(store), new_run(store)
    store.set_stage_prompt(a, REVIEW, CUSTOM_REVIEW)
    other = CUSTOM_REVIEW.replace("Review the diff, not the promises.",
                                  "Review it line by line.")
    store.set_stage_prompt(b, REVIEW, other)

    restored = store.reset_stage_prompt(a, REVIEW)
    check("reset_stage_prompt restores the shipped body exactly",
          restored["prompts"][REVIEW] == prompts.DEFAULT_TEMPLATES[REVIEW],
          restored["prompts"][REVIEW][:40])
    check("the reset clears this run's saved body",
          saved_body(store, a, REVIEW) is None, saved_body(store, a, REVIEW))
    check("the other run keeps its own edit through it",
          store.stage_prompt(b, REVIEW) == other
          and saved_body(store, b, REVIEW) == other,
          store.stage_prompt(b, REVIEW)[:60])
    check("the shared template row still holds the shipped body",
          template_rows(store)[REVIEW]["body"] == prompts.DEFAULT_TEMPLATES[REVIEW],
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
    check("a reset leaves the template row builtin, as seeded",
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
# How hard each stage thinks, stored per run and per stage
# ---------------------------------------------------------------------------

def test_a_fresh_run_starts_every_stage_at_the_default_level(tmp: Path) -> None:
    """A seeded run's stage rows each name a level, and it is the graph's own.

    ``workflow_stages.thinking`` is a column of the stage, so what a fresh run
    reports is what the graph it was seeded from carried — today
    ``workflow.DEFAULT_THINKING`` for all six stages, because
    ``_seed_run_workflow`` seeds `default_workflow(self_review=True)`, which is
    built with no opinion about effort. The level is not a display detail either:
    ``load_workflow`` hands it back to the ``Stage`` it rebuilds, which is what
    ``runner`` hands that stage's agent call.
    """
    store = Store(tmp / "thinking.db")
    rid = new_run(store)
    wf = store.get_workflow(rid)

    check("every stage of a freshly seeded run reports a level",
          all("thinking" in s for s in wf["stages"]), wf["stages"])
    check("every stage of a freshly seeded run reports the default level",
          [s["thinking"] for s in wf["stages"]] == [DEFAULT_THINKING] * 6,
          levels(wf))
    check("the levels are the seeded graph's own",
          levels(wf) == {stage.key: stage.thinking
                         for stage in default_workflow().stages_in_order()},
          levels(wf))
    check("the level is stored on the stage row, not derived on read",
          [saved_thinking(store, rid, key) for key in (IMPLEMENT, TEST, REVIEW,
                                                       FIX, PR, DONE)]
          == [DEFAULT_THINKING] * 6,
          {key: saved_thinking(store, rid, key) for key in store.stage_keys(rid)})
    check("the loaded graph thinks where its rows say to",
          {stage.thinking for stage in store.load_workflow(rid).stages_in_order()}
          == {DEFAULT_THINKING}, levels(wf))

    store.close()
    store = Store(tmp / "thinking.db")
    check("reopening still reports the default level on every stage",
          [s["thinking"] for s in store.get_workflow(rid)["stages"]]
          == [DEFAULT_THINKING] * 6, levels(store.get_workflow(rid)))
    store.close()


def test_thinking_level_is_the_run_s_own_and_survives_reopening(tmp: Path) -> None:
    """`set_stage_thinking` edits one stage of one run, and keeps that edit.

    The level belongs on the stage so a pipeline can ask its steps for different
    effort; it belongs on *this run's* row so one run's picky fixer is nobody
    else's pipeline. Both halves are checked here, plus the point of storing it at
    all: the level read back after a restart is the level the rebuilt graph runs
    with.
    """
    store = Store(tmp / "thinking-edit.db")
    before = new_run(store)  # a run that was parked before the edit happened
    rid = new_run(store)

    updated = store.set_stage_thinking(rid, FIX, "high")
    check("set_stage_thinking returns the updated workflow",
          updated == store.get_workflow(rid), (updated["stages"], levels(updated)))
    check("the edited stage reports the new level", levels(updated)[FIX] == "high",
          levels(updated))
    check("no other stage of that run moved",
          {key: level for key, level in levels(updated).items() if key != FIX}
          == {key: DEFAULT_THINKING for key in levels(updated) if key != FIX},
          levels(updated))
    check("the level is saved on this run's own stage row",
          saved_thinking(store, rid, FIX) == "high", saved_thinking(store, rid, FIX))
    check("the run that only existed before the edit keeps its own levels",
          all(level == DEFAULT_THINKING
              for level in levels(store.get_workflow(before)).values()),
          levels(store.get_workflow(before)))
    check("the loaded graph runs the stage at the stored level",
          store.load_workflow(rid).stage(FIX).thinking == "high"
          and store.load_workflow(rid).stage(TEST).thinking == DEFAULT_THINKING
          and store.load_workflow(rid).validate() is None,
          {key: stage.thinking for key, stage in store.load_workflow(rid).stages.items()})
    check("a level edit touches no prompt of this run",
          store.get_workflow(rid)["prompts"] == store.get_workflow(before)["prompts"]
          and saved_body(store, rid, FIX) is None,
          sorted(store.get_workflow(rid)["prompts"]))

    store.close()
    store = Store(tmp / "thinking-edit.db")
    check("the level survives reopening", levels(store.get_workflow(rid))[FIX] == "high",
          levels(store.get_workflow(rid)))
    check("the reopened seed did not re-write the stage rows",
          len(stage_rows(store, rid)) == 6 and len(edge_rows(store, rid)) == 8,
          stage_rows(store, rid))
    check("the reopened graph still runs the stage at the stored level",
          store.load_workflow(rid) != default_workflow()
          and store.load_workflow(rid).stage(FIX).thinking == "high"
          and store.load_workflow(rid).validate() is None,
          store.load_workflow(rid).to_dict()["stages"][FIX])
    check("reopening leaves the other run on the default",
          all(level == DEFAULT_THINKING
              for level in levels(store.get_workflow(before)).values()),
          levels(store.get_workflow(before)))

    # Two runs of one database keep their own levels, in both directions.
    store.set_stage_thinking(before, FIX, "max")
    check("a second run's level is its own",
          levels(store.get_workflow(before))[FIX] == "max"
          and levels(store.get_workflow(rid))[FIX] == "high",
          {r: levels(store.get_workflow(r))[FIX] for r in (before, rid)})
    store.set_stage_thinking(rid, FIX, "minimal")
    check("editing one run cannot move the other's stage",
          levels(store.get_workflow(before))[FIX] == "max"
          and levels(store.get_workflow(rid))[FIX] == "minimal",
          {r: levels(store.get_workflow(r))[FIX] for r in (before, rid)})
    later = new_run(store)
    check("a run created after the edits starts on the default",
          all(level == DEFAULT_THINKING
              for level in levels(store.get_workflow(later)).values()),
          levels(store.get_workflow(later)))

    # normalize_thinking is the reader, so a level written sloppily is the same
    # level, and a level of "no opinion" is the default rather than an error.
    check("a level given padded and mixed-case is stored normalized",
          levels(store.set_stage_thinking(rid, REVIEW, "  High "))[REVIEW] == "high"
          and saved_thinking(store, rid, REVIEW) == "high",
          saved_thinking(store, rid, REVIEW))
    check("a blank level means the default level",
          levels(store.set_stage_thinking(rid, REVIEW, ""))[REVIEW] == DEFAULT_THINKING
          and levels(store.set_stage_thinking(rid, REVIEW, None))[REVIEW] == DEFAULT_THINKING,
          saved_thinking(store, rid, REVIEW))
    check("a stage that runs no agent carries a level too (and sends nothing)",
          levels(store.set_stage_thinking(rid, DONE, "off"))[DONE] == "off"
          and levels(store.set_stage_thinking(rid, TEST, "off"))[TEST] == "off",
          levels(store.get_workflow(rid)))
    check("a run whose stages name different levels is still a valid graph",
          store.load_workflow(rid).validate() is None, store.load_workflow(rid))

    # The two editors stay in their own column: a prompt edit is prompt-only and a
    # level edit is level-only.
    levels_before = levels(store.get_workflow(rid))
    store.set_stage_prompt(rid, REVIEW, CUSTOM_REVIEW)
    check("a prompt edit leaves every stage's level where it was",
          levels(store.get_workflow(rid)) == levels_before,
          (levels_before, levels(store.get_workflow(rid))))
    store.set_stage_thinking(rid, REVIEW, "xhigh")
    check("a level edit leaves the prompt this run saved alone",
          store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW
          and saved_body(store, rid, REVIEW) == CUSTOM_REVIEW,
          store.stage_prompt(rid, REVIEW)[:60])
    check("and leaves every other stage's prompt alone",
          {key: body for key, body in store.get_workflow(rid)["prompts"].items()
           if key != REVIEW}
          == {key: prompts.DEFAULT_TEMPLATES[key] for key in BUILTIN_KEYS - {REVIEW}},
          sorted(store.get_workflow(rid)["prompts"]))
    restored = store.reset_stage_prompt(rid, REVIEW)
    check("a prompt reset restores the shipped body and keeps the level",
          restored["prompts"][REVIEW] == prompts.DEFAULT_TEMPLATES[REVIEW]
          and levels(restored)[REVIEW] == "xhigh"
          and saved_thinking(store, rid, REVIEW) == "xhigh",
          (restored["prompts"][REVIEW][:40], levels(restored)))
    store.close()


def test_thinking_edits_reject_an_unknown_level_or_stage(tmp: Path) -> None:
    store = Store(tmp / "thinking-bad.db")
    rid = new_run(store)

    expect_error("set_stage_thinking refuses a level pi would not accept",
                 lambda: store.set_stage_thinking(rid, REVIEW, "whenever"), "whenever")
    expect_error("the refusal names the levels that are allowed",
                 lambda: store.set_stage_thinking(rid, REVIEW, "whenever"),
                 ", ".join(THINKING_LEVELS))
    expect_error("the refusal names the level a blank one stands for",
                 lambda: store.set_stage_thinking(rid, REVIEW, "whenever"),
                 DEFAULT_THINKING)
    for bad in ("yes", "extra-high", "9", "HIGHISH"):
        expect_error(f"'{bad}' is not a level either",
                     lambda bad=bad: store.set_stage_thinking(rid, REVIEW, bad),
                     bad.casefold())
    check("a refused level stored nothing",
          all(level == DEFAULT_THINKING
              for level in levels(store.get_workflow(rid)).values()),
          levels(store.get_workflow(rid)))

    expect_error("set_stage_thinking refuses a stage the run does not have",
                 lambda: store.set_stage_thinking(rid, "lint", "high"), "lint")
    expect_error("the refusal names the stages the run does have",
                 lambda: store.set_stage_thinking(rid, "lint", "high"), IMPLEMENT, REVIEW)
    expect_error("set_stage_thinking refuses a run that does not exist",
                 lambda: store.set_stage_thinking(999, REVIEW, "high"), "999")
    check("the stage is checked before the level is read",
          "lint" in error_text(lambda: store.set_stage_thinking(rid, "lint", "whenever")))
    check("so a broken request reports the stage, not the level it never got to",
          "whenever" not in error_text(
              lambda: store.set_stage_thinking(rid, "lint", "whenever")))
    check("nothing was stored by any of the refusals",
          all(saved_thinking(store, rid, key) == DEFAULT_THINKING
              for key in store.stage_keys(rid)),
          {key: saved_thinking(store, rid, key) for key in store.stage_keys(rid)})
    check("no level refusal touched a prompt either",
          all(saved_body(store, rid, key) is None for key in store.stage_keys(rid))
          and store.get_workflow(rid)["prompts"]
          == {key: prompts.DEFAULT_TEMPLATES[key] for key in BUILTIN_KEYS},
          {key: saved_body(store, rid, key) for key in store.stage_keys(rid)})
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
    store.set_stage_prompt(rid, REVIEW, CUSTOM_REVIEW)
    check("a stage whose template row is missing still gets its run's own body",
          CUSTOM_REVIEW in store.get_workflow(rid)["prompts"].values()
          and store.stage_prompt(rid, REVIEW) == CUSTOM_REVIEW,
          store.stage_prompt(rid, REVIEW)[:60])
    check("and editing it does not write a template row every run would read",
          REVIEW not in template_rows(store), set(template_rows(store)))
    store.close()

    fresh = Store(tmp / "fresh.db")
    check("a fresh database has every column straight from _SCHEMA",
          {r[1] for r in fresh._conn.execute("PRAGMA table_info(prompt_templates)")}
          == {"key", "label", "body", "is_builtin", "updated_at"})
    check("a fresh workflow_stages table has every column",
          {r[1] for r in fresh._conn.execute("PRAGMA table_info(workflow_stages)")}
          == {"run_id", "stage_key", "label", "handler", "template_key", "optional",
              "enabled", "position", "prompt_body", "thinking"})
    thinking_col = {r["name"]: r for r in fresh._conn.execute(
        "PRAGMA table_info(workflow_stages)").fetchall()}["thinking"]
    check("a fresh thinking column is NOT NULL and defaults to the default level",
          thinking_col["notnull"] == 1 and thinking_col["dflt_value"] == "'low'",
          tuple(thinking_col))
    check("a fresh workflow_edges table has every column",
          {r[1] for r in fresh._conn.execute("PRAGMA table_info(workflow_edges)")}
          == {"run_id", "source", "outcome", "target"})
    fresh.close()


def make_pre_thinking_db(path: Path) -> tuple[int, int]:
    """A database as the build before `workflow_stages.thinking` wrote it.

    Every table exactly as that build created it — including a `workflow_stages`
    with every column of its own *but* the level one — and two runs that were
    seeded with today's graph, so the migration has rows to give the column to
    rather than a run to re-seed. Returns the two run ids (inserted with explicit
    ids so the test can name them).
    """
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
        key        TEXT PRIMARY KEY,
        label      TEXT NOT NULL,
        body       TEXT NOT NULL,
        is_builtin INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE workflow_stages (
        run_id       INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        stage_key    TEXT NOT NULL,
        label        TEXT NOT NULL,
        handler      TEXT NOT NULL DEFAULT '',
        template_key TEXT,
        optional     INTEGER NOT NULL DEFAULT 0,
        enabled      INTEGER NOT NULL DEFAULT 1,
        position     INTEGER NOT NULL DEFAULT 0,
        prompt_body  TEXT,
        PRIMARY KEY (run_id, stage_key)
    );
    CREATE TABLE workflow_edges (
        run_id  INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        source  TEXT NOT NULL,
        outcome TEXT NOT NULL,
        target  TEXT NOT NULL,
        PRIMARY KEY (run_id, source, outcome)
    );
    INSERT INTO runs (id, repo, prompt, params, created_at, updated_at)
    VALUES (1, 'repo', 'old run one', '{}', 't', 't');
    INSERT INTO runs (id, repo, prompt, params, created_at, updated_at)
    VALUES (2, 'repo', 'old run two', '{}', 't', 't');
    """)

    wf = default_workflow(self_review=True)
    conn.executemany(
        "INSERT INTO prompt_templates (key, label, body, is_builtin, updated_at) "
        "VALUES (?, ?, ?, 1, 't')",
        [(key, wf.stage(key).label, body)
         for key, body in prompts.DEFAULT_TEMPLATES.items()],
    )
    for run_id in (1, 2):
        conn.executemany(
            "INSERT INTO workflow_stages (run_id, stage_key, label, handler, "
            "template_key, optional, enabled, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(run_id, stage.key, stage.label, stage.handler, stage.template_key,
              int(stage.optional), int(stage.enabled), position)
             for position, stage in enumerate(wf.stages_in_order())],
        )
        conn.executemany(
            "INSERT INTO workflow_edges (run_id, source, outcome, target) "
            "VALUES (?, ?, ?, ?)",
            [(run_id, edge.source, edge.outcome, edge.target) for edge in wf.edges],
        )
    conn.commit()
    conn.close()
    return 1, 2


def test_old_stage_rows_gain_the_thinking_column_and_read_low(tmp: Path) -> None:
    """A stage row written before levels were stored reads as the default.

    `CREATE TABLE IF NOT EXISTS` leaves an old `workflow_stages` untouched, so the
    column has to be added the way every other column this store grew was added —
    and a table full of run history cannot be re-seeded to get it, because these
    rows (and any edit they hold) *are* that history. What every existing row must
    then report is the level every stage of the graph that build seeded asked for.
    """
    db = tmp / "pre-thinking.db"
    a, b = make_pre_thinking_db(db)
    store = Store(db)

    cols = {r["name"]: r for r in store._conn.execute(
        "PRAGMA table_info(workflow_stages)").fetchall()}
    check("an old stage table gains the thinking column", "thinking" in cols,
          sorted(cols))
    check("the column the migration adds is NOT NULL and defaults to the default level",
          cols["thinking"]["notnull"] == 1 and cols["thinking"]["dflt_value"] == "'low'",
          tuple(cols["thinking"]))
    check("the migration fills every row that was already there",
          [r["thinking"] for r in store._conn.execute(
              "SELECT thinking FROM workflow_stages")] == [DEFAULT_THINKING] * 12,
          [r["thinking"] for r in store._conn.execute("SELECT thinking FROM workflow_stages")])

    for run_id in (a, b):
        wf = store.get_workflow(run_id)
        check(f"pre-existing run {run_id} reports the default level on every stage",
              [s["thinking"] for s in wf["stages"]] == [DEFAULT_THINKING] * 6,
              levels(wf))
        check(f"pre-existing run {run_id} keeps the graph its rows hold",
              store.load_workflow(run_id) == default_workflow()
              and store.load_workflow(run_id).validate() is None, levels(wf))
        check(f"pre-existing run {run_id} is not re-seeded to gain its levels",
              len(stage_rows(store, run_id)) == 6 and len(edge_rows(store, run_id)) == 8,
              stage_rows(store, run_id))
        check(f"pre-existing run {run_id} keeps the prompts its rows fall back to",
              set(wf["prompts"]) == BUILTIN_KEYS, sorted(wf["prompts"]))

    check("a migrated stage row is editable like any other",
          levels(store.set_stage_thinking(a, FIX, "high"))[FIX] == "high"
          and saved_thinking(store, a, FIX) == "high", saved_thinking(store, a, FIX))
    check("and editing one migrated run leaves the other's default alone",
          levels(store.get_workflow(b))[FIX] == DEFAULT_THINKING,
          {r: levels(store.get_workflow(r))[FIX] for r in (a, b)})
    later = new_run(store)
    check("a new run on the migrated db seeds its own levels from the graph",
          all(level == DEFAULT_THINKING
              for level in levels(store.get_workflow(later)).values())
          and saved_thinking(store, later, FIX) == DEFAULT_THINKING,
          levels(store.get_workflow(later)))
    store.close()

    store = Store(db)
    check("reopening does not add the column twice or reset a stored level",
          levels(store.get_workflow(a))[FIX] == "high"
          and len(stage_rows(store, a)) == 6,
          levels(store.get_workflow(a)))
    check("reopening leaves the untouched run on the default",
          all(level == DEFAULT_THINKING
              for level in levels(store.get_workflow(b)).values()),
          levels(store.get_workflow(b)))
    store.close()


# ---------------------------------------------------------------------------
# A database that shared one edited body between its runs
# ---------------------------------------------------------------------------

def make_shared_prompt_edit_db(path: Path) -> tuple[int, int]:
    """A database as a build before per-run bodies would have written it.

    Two runs, and the prompt edit stored the way that build stored it: in the one
    `prompt_templates` row both runs' review stages read (marked not-builtin so
    the seed would not ship over it), with no `workflow_stages.prompt_body` column
    to hold an edit per run. Returns the two run ids.
    """
    store = Store(path)
    a, b = new_run(store), new_run(store)
    store.close()

    conn = sqlite3.connect(str(path))
    conn.execute("ALTER TABLE workflow_stages DROP COLUMN prompt_body")
    conn.execute("UPDATE prompt_templates SET body = ?, is_builtin = 0 WHERE key = 'review'",
                 (CUSTOM_REVIEW,))
    conn.commit()
    conn.close()
    return a, b


def test_an_old_shared_template_edit_is_copied_onto_the_runs_that_sent_it(tmp: Path) -> None:
    """The per-run column must not change what a migrated run sends.

    A run whose review prompt was the edited shared body was *sending* that text.
    Opening the database with the new column copies it onto each run's own stage
    row and only then puts the shipped text back in the shared row, so nothing a
    run was doing changes — and what was shared stops being shared.
    """
    db = tmp / "shared.db"
    a, b = make_shared_prompt_edit_db(db)
    store = Store(db)

    check("the migrated stage rows gain the per-run body column",
          "prompt_body" in {r[1] for r in store._conn.execute(
              "PRAGMA table_info(workflow_stages)")},
          [r[1] for r in store._conn.execute("PRAGMA table_info(workflow_stages)")])
    for run_id in (a, b):
        check(f"run {run_id} keeps the body it was already sending",
              store.stage_prompt(run_id, REVIEW) == CUSTOM_REVIEW
              and store.get_workflow(run_id)["prompts"][REVIEW] == CUSTOM_REVIEW,
              store.stage_prompt(run_id, REVIEW)[:60])
        check(f"run {run_id} now holds that body on its own stage row",
              saved_body(store, run_id, REVIEW) == CUSTOM_REVIEW,
              saved_body(store, run_id, REVIEW)[:60])
        check(f"run {run_id} keeps the shipped body for the stages it never edited",
              store.stage_prompt(run_id, IMPLEMENT) == prompts.DEFAULT_TEMPLATES[IMPLEMENT],
              store.stage_prompt(run_id, IMPLEMENT)[:40])
    check("the shared row is the shipped text again, marked builtin",
          template_rows(store)[REVIEW]["body"] == prompts.DEFAULT_TEMPLATES[REVIEW]
          and template_rows(store)[REVIEW]["is_builtin"] == 1,
          template_rows(store)[REVIEW])

    # The point of the copy: a run created afterwards is not handed the edit.
    later = new_run(store)
    check("a run created after the migration sends the shipped body",
          store.stage_prompt(later, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW]
          and saved_body(store, later, REVIEW) is None,
          store.stage_prompt(later, REVIEW)[:60])
    check("and editing that run leaves the two migrated ones alone",
          store.set_stage_prompt(later, REVIEW, "TASK {task_id} {title} {description} "
                                 "{base} {test_output} mine.\n")["prompts"][REVIEW]
          != CUSTOM_REVIEW
          and store.stage_prompt(a, REVIEW) == CUSTOM_REVIEW
          and store.stage_prompt(b, REVIEW) == CUSTOM_REVIEW,
          [store.stage_prompt(r, REVIEW)[:40] for r in (a, b, later)])
    store.close()

    store = Store(db)
    check("reopening does not re-copy or re-ship anything",
          store.stage_prompt(a, REVIEW) == CUSTOM_REVIEW
          and store.stage_prompt(b, REVIEW) == CUSTOM_REVIEW
          and template_rows(store)[REVIEW]["body"] == prompts.DEFAULT_TEMPLATES[REVIEW],
          [store.stage_prompt(r, REVIEW)[:40] for r in (a, b)])
    store.close()


# ---------------------------------------------------------------------------


def main() -> int:
    for fn in (
        test_fresh_db_is_seeded_with_the_builtin_templates,
        test_create_run_seeds_the_default_workflow,
        test_get_workflow_round_trips_through_workflow,
        test_prompt_edit_is_the_run_s_own_and_survives_reopening,
        test_a_run_reset_leaves_other_runs_edits_alone,
        test_prompt_edits_reject_stages_the_run_does_not_have,
        test_stage_enabled_takes_only_the_optional_stage_off,
        test_a_fresh_run_starts_every_stage_at_the_default_level,
        test_thinking_level_is_the_run_s_own_and_survives_reopening,
        test_thinking_edits_reject_an_unknown_level_or_stage,
        test_seed_run_workflow_fills_a_run_that_has_none,
        test_old_db_gains_the_workflow_tables_and_its_runs_get_seeded,
        test_old_template_table_gains_its_columns_and_keeps_its_rows,
        test_old_stage_rows_gain_the_thinking_column_and_read_low,
        test_an_old_shared_template_edit_is_copied_onto_the_runs_that_sent_it,
    ):
        with tempfile.TemporaryDirectory(prefix="slop-churner-workflow-db-") as d:
            fn(Path(d))
    print("\nWORKFLOW DB TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
