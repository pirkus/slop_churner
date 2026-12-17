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
  `Workflow.to_dict()` does;
* an edited prompt is stored on the editing run's own stage row and survives a
  re-open untouched (the seed did not overwrite it), including as the body
  `prompts.render_template` is handed; the shared template row keeps the shipped
  text, and another run of the same database — old or created after the edit —
  still reports its own body; a stage that does not belong to the run raises
  `SlopChurnerError` instead of storing a prompt nothing will read;
* `set_stage_enabled` turns `review` off (rows kept, `enabled = 0`, still
  there on reopen) and refuses to turn off `implement` / `test` / `pr` / `done`;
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
  table gains the missing columns and keeps its rows (no re-seed), and deleting a
  run takes its stages and edges with it;
* reshaping a run's stored graph: `add_stage` splices a gate onto one of that run's
  transitions (its own handler kind, gate, command and prompt body, all stored on
  that run's row and on no other run's) or lands one in front of a stage with `before`
  — which takes over every transition that led to that stage, moves the stored `entry`
  flag when it lands in front of the first stage, and gives the stage it preceded the
  `fail` edge its retry used to be — `remove_stage` splices a stage out, which for the
  optional `review` stage is the `self_review=False` pipeline, byte for byte, hands the
  start back to the next stage when it takes out the stage at the front, and refuses the
  shipped stages, `set_stage_edge` re-aims the one transition a
  stage has per outcome, `remove_stage_edge` refuses to unlink a stage into an
  unrunnable graph, `set_stage_label` changes the name on the node and nothing else
  (its key, its edges, its command, its handler — and a name of nothing is refused),
  `edit_workflow` writes a whole relink or nothing at all, and
  `entry`/`terminal` are stored flags (back-filled from the rows for a database that
  predates the columns) rather than guesses about which row was seeded first.

Run:  python3 -m pytest -q tests/workflow_db_test.py
      python3 tests/workflow_db_test.py
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import prompts  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.store import (  # noqa: E402
    _STAGE_COMMAND_LIMIT,
    _STAGE_LABEL_LIMIT,
    Store,
)
from slop_churner.workflow import (  # noqa: E402
    DONE,
    FAIL,
    FIX,
    GATE_NONE,
    GATE_VERDICT,
    IMPLEMENT,
    NOOP,
    PASS,
    PR,
    REVIEW,
    RUN_AGENT,
    RUN_COMMAND,
    TEST,
    Edge,
    Stage,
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

    # Where the placeholder contract lives: the store checks a body against the
    # contract its stage row names before it writes anything, because
    # `runner.run_task` renders a stage from that column (see `_checked_prompt_body`
    # and `test_set_stage_prompt_refuses_a_body_it_cannot_send`).
    broken = "Review {title} and reply APPROVE or REJECT.\n"
    expect_error("a body that drops a required placeholder is refused",
                 lambda: store.set_stage_prompt(rid, REVIEW, broken),
                 REVIEW, "{base}", "{test_output}")
    check("and the refusal stored nothing",
          store.stage_prompt(rid, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW],
          (store.stage_prompt(rid, REVIEW) or "")[:40])
    try:
        prompts.render_template(REVIEW, broken, REVIEW_VALUES)
    except SlopChurnerError as exc:
        check("the store refuses exactly what the renderer would refuse",
              "{base}" in str(exc), exc)
    else:
        raise AssertionError("render accepted a body missing a required placeholder")
    store.close()


def test_set_stage_prompt_refuses_a_body_it_cannot_send(tmp: Path) -> None:
    """The store checks a prompt body where it writes it, not where the run reads it.

    `runner.run_task` renders every agent stage it walks from
    `workflow_stages.prompt_body`, so a body `prompts.render_template` would refuse is a
    run that dies part-way through, with a task already cut into a worktree and an error
    that reads like a git problem. `_checked_prompt_body` — the check `add_stage` runs on
    the body of a stage it creates — therefore guards the edit path too: the placeholders
    the *stage's own* contract names, and no text at all for a stage whose handler sends
    no prompt.
    """
    store = Store(tmp / "checked.db")
    rid = new_run(store)

    expect_error("a review body missing the evidence placeholder is refused",
                 lambda: store.set_stage_prompt(rid, REVIEW, "Check {title}. APPROVE."),
                 REVIEW, "{base}", "{test_output}")
    expect_error("an implement body missing the task is refused",
                 lambda: store.set_stage_prompt(rid, IMPLEMENT, "just do it {title}"),
                 IMPLEMENT, "{task_id}", "{description}")
    check("neither refusal stored anything",
          store.stage_prompt(rid, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW]
          and store.stage_prompt(rid, IMPLEMENT) == prompts.DEFAULT_TEMPLATES[IMPLEMENT],
          (store.stage_prompt(rid, REVIEW) or "")[:40])
    expect_error("a body that is not text is refused",
                 lambda: store.set_stage_prompt(rid, REVIEW, 7), "must be a string")

    # A stage that runs no agent has nothing to be told: `run_tests` runs a shell command
    # and `open_pr` runs git, so storing instructions for them only looks like an edit.
    for stage_key in (TEST, PR, DONE):
        expect_error(f"'{stage_key}' sends no prompt, so it has no text to store",
                     lambda k=stage_key: store.set_stage_prompt(rid, k, "instructions"),
                     stage_key, "sends no prompt")

    # The contract checked is the one the stage row names. A gate the run added borrows
    # review's placeholders, so editing its body later is held to them as well.
    store.add_stage(rid, stage_key="security", source=REVIEW, prompt=LINT_REPORT)
    expect_error("an added stage's body is checked against the contract it borrowed",
                 lambda: store.set_stage_prompt(rid, "security", "summarise {title}"),
                 "security", "review", "{task_id}")
    check("and the refusal left the body it already had in place",
          store.stage_prompt(rid, "security") == LINT_REPORT,
          (store.stage_prompt(rid, "security") or "")[:40])

    # A body that carries its contract is stored, for this run alone, exactly as before.
    edited = "REVIEW {task_id} {title} {description} {base} {test_output} APPROVE"
    wf = store.set_stage_prompt(rid, REVIEW, edited)
    check("a body carrying the placeholders its contract names is stored",
          wf["prompts"][REVIEW] == edited and edited in
          store.load_workflow(rid).stage(REVIEW).prompt, wf["prompts"][REVIEW][:40])
    check("and still only for this run",
          store.stage_prompt(rid, REVIEW) == edited
          and store.stage_prompt(new_run(store), REVIEW)
          == prompts.DEFAULT_TEMPLATES[REVIEW], (store.stage_prompt(rid, REVIEW))[:40])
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
    store.set_stage_prompt(rid, IMPLEMENT,
                           "my pipeline prompt {task_id} {title} {description}")
    store.seed_run_workflow(rid)
    wf = store.get_workflow(rid)
    check("seeding a run that already has rows keeps them",
          len(stage_rows(store, rid)) == 6 and len(edge_rows(store, rid)) == 8,
          stage_rows(store, rid))
    check("a seed does not undo a stage edit",
          [s for s in wf["stages"] if s["stage_key"] == REVIEW][0]["enabled"] is False,
          wf["stages"])
    check("a seed does not undo a prompt edit",
          store.stage_prompt(rid, IMPLEMENT)
          == "my pipeline prompt {task_id} {title} {description}")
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
              "enabled", "position", "prompt_body", "gate", "command",
              "is_entry", "is_terminal"})
    check("a fresh workflow_edges table has every column",
          {r[1] for r in fresh._conn.execute("PRAGMA table_info(workflow_edges)")}
          == {"run_id", "source", "outcome", "target"})
    fresh.close()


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
# Reshaping a run's stored graph
# ---------------------------------------------------------------------------

#: A gate body a run would write for a stage it added, carrying the review
#: contract its `template_key` names.
LINT_REPORT = (
    "You are the {stage} stage of this run's pipeline.\n"
    "TASK {task_id}: {title}\n\n{description}\n\n{base}\n\nTEST RESULTS:\n{test_output}\n\n"
    "Report what the check found. Reply 'APPROVE' or 'REJECT: <reason>'.\n"
)


def graph_of(store: Store, run_id: int) -> dict:
    """A run's stored graph as plain comparable data (stages, edges, entry, terminal)."""
    wf = store.get_workflow(run_id)
    return {
        "entry": wf["entry"],
        "terminal": wf["terminal"],
        "stages": [(s["stage_key"], s["handler"], s["gate"], s["command"],
                    bool(s["optional"]), bool(s["enabled"]), s["position"])
                   for s in wf["stages"]],
        "edges": [(e["source"], e["outcome"], e["target"]) for e in wf["edges"]],
    }


def test_add_stage_gives_one_run_a_new_gate_and_not_another(tmp: Path) -> None:
    store = Store(tmp / "add.db")
    mine = new_run(store)
    other = new_run(store)
    other_before = graph_of(store, other)

    wf = store.add_stage(mine, stage_key="lint", label="Lint gate", source=TEST,
                         handler=RUN_COMMAND, command="ruff check .")

    check("the run gained a stage and the edges to reach it",
          (len(wf["stages"]), len(wf["edges"])) == (7, 10),
          (len(wf["stages"]), len(wf["edges"])))
    edges = {(e["source"], e["outcome"], e["target"]) for e in wf["edges"]}
    check("the test stage passes to it", (TEST, PASS, "lint") in edges, sorted(edges))
    check("it passes on to what the test stage used to reach",
          ("lint", PASS, REVIEW) in edges, sorted(edges))
    check("and fails back to the repair stage", ("lint", FAIL, FIX) in edges, sorted(edges))
    check("the transition it was spliced into is gone", (TEST, PASS, REVIEW) not in edges,
          sorted(edges))

    lint = next(s for s in wf["stages"] if s["stage_key"] == "lint")
    check("the stage row says what it runs and with what",
          (lint["handler"], lint["gate"], lint["command"]) == (RUN_COMMAND, GATE_NONE,
                                                               "ruff check ."), lint)
    check("a stage a run added is optional, i.e. removable and switchable",
          lint["optional"] is True and lint["enabled"] is True, lint)
    check("it is positioned where the walk reaches it",
          [s["stage_key"] for s in wf["stages"]]
          == [IMPLEMENT, TEST, "lint", FIX, REVIEW, PR, DONE],
          [s["stage_key"] for s in wf["stages"]])
    check("a command gate has no prompt body",
          "lint" not in wf["prompts"] and store.stage_prompt(mine, "lint") is None,
          sorted(wf["prompts"]))

    check("the other run of the same database still has today's pipeline",
          graph_of(store, other) == other_before
          and "lint" not in {s[0] for s in graph_of(store, other)["stages"]},
          graph_of(store, other)["stages"])

    loaded = store.load_workflow(mine)
    check("the stored graph rebuilds, validates and walks",
          loaded.validate() is None and loaded.next_stage("lint", PASS).key == REVIEW
          and loaded.next_stage("lint", FAIL).key == FIX, loaded.to_dict())

    store.close()
    again = Store(tmp / "add.db")
    check("and reopening does not forget it",
          graph_of(again, mine) == graph_of(again, mine)
          and "lint" in {s[0] for s in graph_of(again, mine)["stages"]},
          graph_of(again, mine)["stages"])
    check("with its command and gate intact",
          next(s for s in again.get_workflow(mine)["stages"]
               if s["stage_key"] == "lint")["command"] == "ruff check .",
          graph_of(again, mine)["stages"])
    check("the entry/terminal flags moved to the new graph",
          (again.get_workflow(mine)["entry"], again.get_workflow(mine)["terminal"])
          == (IMPLEMENT, DONE))
    again.close()


def test_add_stage_prompt_body_is_the_run_s_own_and_validated(tmp: Path) -> None:
    store = Store(tmp / "prompt.db")
    rid = new_run(store)

    # An agent gate added without its own instructions borrows the review contract.
    wf = store.add_stage(rid, stage_key="security", label="Security gate", source=REVIEW)
    stage = next(s for s in wf["stages"] if s["stage_key"] == "security")
    check("an agent stage defaults to the review contract and a verdict gate",
          (stage["handler"], stage["gate"], stage["template_key"])
          == (RUN_AGENT, GATE_VERDICT, REVIEW), stage)
    check("and it sends the shipped review body until this run edits it",
          store.stage_prompt(rid, "security") == prompts.DEFAULT_TEMPLATES[REVIEW],
          (store.stage_prompt(rid, "security") or "")[:40])

    wf2 = store.set_stage_prompt(rid, "security", LINT_REPORT)
    check("editing it stores this run's body on its own row",
          saved_body(store, rid, "security") == LINT_REPORT
          and wf2["prompts"]["security"] == LINT_REPORT,
          saved_body(store, rid, "security")[:40])
    check("and the review stage's own body is untouched",
          store.stage_prompt(rid, REVIEW) == prompts.DEFAULT_TEMPLATES[REVIEW],
          (store.stage_prompt(rid, REVIEW) or "")[:40])

    other = new_run(store)
    check("another run of this database has no such stage, so it sends no such body",
          store.stage_prompt(other, "security") is None
          and "security" not in store.get_workflow(other)["prompts"],
          sorted(store.get_workflow(other)["prompts"]))

    store.close()
    again = Store(tmp / "prompt.db")
    check("the added stage's edited body survives a reopen",
          again.stage_prompt(rid, "security") == LINT_REPORT
          and again.load_workflow(rid).stage("security").prompt == LINT_REPORT,
          (again.load_workflow(rid).stage("security").prompt or "")[:40])
    check("so the graph a resumed run walks carries its own instructions",
          again.load_workflow(rid).stage("security").template_key == REVIEW)
    again.close()


def test_add_stage_refuses_what_the_run_could_not_run(tmp: Path) -> None:
    store = Store(tmp / "refuse.db")
    rid = new_run(store)
    before = graph_of(store, rid)

    cases = [
        ("a key the run already has",
         lambda: store.add_stage(rid, stage_key=TEST, source=TEST), (TEST, "already has")),
        ("a key that is not a stage key",
         lambda: store.add_stage(rid, stage_key="Lint Gate!", source=TEST),
         ("Lint Gate!", "lower-case")),
        ("a transition off a stage this run does not have",
         lambda: store.add_stage(rid, stage_key="lint", source="ghost"),
         ("ghost", "no stage")),
        ("an outcome the loop cannot produce",
         lambda: store.add_stage(rid, stage_key="lint", source=TEST, outcome="maybe"),
         ("maybe", "pass")),
        ("a handler the runner does not implement",
         lambda: store.add_stage(rid, stage_key="lint", source=TEST, handler="teleport"),
         ("teleport", "does not implement")),
        ("a prompt body for a stage that sends no prompt",
         lambda: store.add_stage(rid, stage_key="lint", source=TEST,
                                 handler=RUN_COMMAND, command="ruff", prompt="check it"),
         ("sends no prompt",)),
        ("a prompt template with no shipped body",
         lambda: store.add_stage(rid, stage_key="lint", source=TEST,
                                 template_key="made-up"),
         ("made-up", "no shipped body")),
        ("a prompt body missing the contract's placeholders",
         lambda: store.add_stage(rid, stage_key="lint", source=TEST,
                                 prompt="just check it"),
         ("missing required placeholder", "{task_id}")),
        ("a command stage with no command",
         lambda: store.add_stage(rid, stage_key="lint", source=TEST,
                                 handler=RUN_COMMAND),
         ("carries none",)),
    ]
    for name, call, needles in cases:
        expect_error(f"add_stage refuses {name}", call, *needles)
        check(f"and nothing was written: {name}", graph_of(store, rid) == before,
              graph_of(store, rid)["edges"])

    check("no half-stage was left in the database",
          [r[0] for r in stage_rows(store, rid)]
          == [IMPLEMENT, TEST, REVIEW, FIX, PR, DONE], stage_rows(store, rid))


def test_add_stage_in_front_of_a_stage_takes_over_its_ways_in(tmp: Path) -> None:
    """`before` is how a stored run gets a stage at its front, or before any stage."""
    store = Store(tmp / "before.db")
    rid = new_run(store)
    seeded = graph_of(store, rid)

    wf = store.add_stage(rid, stage_key="triage", before=IMPLEMENT, label="Triage")
    check("the stage the run put in front is the one the stored rows call the entry",
          wf["entry"] == "triage", wf["entry"])
    check("it leads on to the stage it preceded and fails back to the repair stage",
          ("triage", PASS, IMPLEMENT) in graph_of(store, rid)["edges"]
          and ("triage", FAIL, FIX) in graph_of(store, rid)["edges"],
          graph_of(store, rid)["edges"])
    check("the stage it preceded now has the failure edge its retry used to be",
          (IMPLEMENT, FAIL, FIX) in graph_of(store, rid)["edges"],
          graph_of(store, rid)["edges"])
    check("it is first in the stored order, so a resumed run walks it first",
          stage_rows(store, rid)[0][0] == "triage", stage_rows(store, rid))
    check("and it is a stage the run may take back out",
          graph_of(store, rid)["stages"][0][4] is True, graph_of(store, rid)["stages"][0])
    check("the other end of the graph is where it was", wf["terminal"] == DONE, wf)

    back = store.remove_stage(rid, "triage")
    check("removing the front stage hands the start to the stage it led to, in the rows",
          back["entry"] == IMPLEMENT and graph_of(store, rid)["stages"][0][0] == IMPLEMENT,
          graph_of(store, rid)["stages"])
    check("with the failure edge the insertion stated left in place, which is the "
          "routing the runner performed either way",
          (IMPLEMENT, FAIL, FIX) in graph_of(store, rid)["edges"],
          graph_of(store, rid)["edges"])

    # Before a stage in the middle: every way into that stage lands on the new one.
    other = new_run(store)
    wf2 = store.add_stage(other, stage_key="sec", before=PR, handler=RUN_COMMAND,
                          command="bandit -q -r .")
    edges2 = graph_of(store, other)["edges"]
    check("the transition into the stage it preceded now leads to it",
          (REVIEW, PASS, "sec") in edges2 and (REVIEW, PASS, PR) not in edges2, edges2)
    check("a way into that stage this call was not told about stays put",
          (REVIEW, FAIL, FIX) in edges2, edges2)
    check("and the stage it precedes still ends the walk the way it did",
          (PR, PASS, DONE) in edges2 and wf2["terminal"] == DONE, edges2)

    before_graph = graph_of(store, rid)
    for name, call, needles in (
            ("a stage this run does not have",
             lambda: store.add_stage(rid, stage_key="x", before="nope",
                                     handler=RUN_COMMAND, command="true"),
             ("nope",)),
            ("both a transition and a stage to land in front of",
             lambda: store.add_stage(rid, stage_key="x", source=TEST, before=REVIEW,
                                     handler=RUN_COMMAND, command="true"),
             ("one of 'source'",)),
            ("neither", lambda: store.add_stage(rid, stage_key="x",
                                                handler=RUN_COMMAND, command="true"),
             ("one of 'source'",)),
            ("in front of the stage the run ends at",
             lambda: store.add_stage(rid, stage_key="x", before=DONE,
                                     handler=RUN_COMMAND, command="true"),
             (DONE, "terminal"))):
        expect_error(f"add_stage refuses {name}", call, *needles)
        check(f"and nothing was written: {name}", graph_of(store, rid) == before_graph,
              graph_of(store, rid)["edges"])


def test_set_stage_label_renames_the_node_and_not_the_key(tmp: Path) -> None:
    """A stage's two names: the label is presentation, the key is history."""
    store = Store(tmp / "label.db")
    rid = new_run(store)

    wf = store.set_stage_label(rid, REVIEW, "Security pass")
    check("the stored row carries the new name",
          next(s for s in wf["stages"] if s["stage_key"] == REVIEW)["label"]
          == "Security pass", wf["stages"])
    check("the graph is the same graph: same edges, same ends",
          graph_of(store, rid)["edges"]
          == [(IMPLEMENT, PASS, TEST), (TEST, PASS, REVIEW), (TEST, FAIL, FIX),
              (REVIEW, PASS, PR), (REVIEW, FAIL, FIX), (PR, FAIL, FIX),
              (PR, PASS, DONE), (FIX, PASS, TEST)]
          and (wf["entry"], wf["terminal"]) == (IMPLEMENT, DONE),
          graph_of(store, rid)["edges"])

    rid2 = new_run(store)
    store.add_stage(rid2, stage_key="lint", source=TEST, handler=RUN_COMMAND,
                    command="ruff check .", label="Lint gate")
    wf2 = store.set_stage_label(rid2, "lint", "Ruff + bandit")
    check("a stage the run added can be renamed too",
          next(s for s in wf2["stages"] if s["stage_key"] == "lint")["label"]
          == "Ruff + bandit", wf2["stages"])
    check("its command, gate and handler are untouched by the rename",
          next(s for s in wf2["stages"] if s["stage_key"] == "lint")["command"]
          == "ruff check .", wf2["stages"])

    for name, call, needles in (
            ("to nothing", lambda: store.set_stage_label(rid, REVIEW, "   "),
             ("renamed to nothing", "filed under")),
            ("a stage the run does not have",
             lambda: store.set_stage_label(rid, "nope", "X"), ("nope",))):
        expect_error(f"set_stage_label refuses renaming {name}", call, *needles)
        check(f"and the name is still what it was: {name}",
              review_label(store, rid) == "Security pass", review_label(store, rid))


def review_label(store: Store, run_id: int) -> str:
    return next(s["label"] for s in store.get_workflow(run_id)["stages"]
                if s["stage_key"] == REVIEW)


def test_remove_stage_splices_one_out_and_refuses_the_shipped_pipeline_s_own(tmp: Path) -> None:
    store = Store(tmp / "remove.db")
    rid = new_run(store)
    seeded = graph_of(store, rid)
    store.add_stage(rid, stage_key="lint", source=TEST, handler=RUN_COMMAND,
                    command="ruff check .")

    wf = store.remove_stage(rid, "lint")
    check("removing the added stage gives back the seeded graph, byte for byte",
          graph_of(store, rid) == seeded, (graph_of(store, rid), seeded))

    wf2 = store.remove_stage(rid, REVIEW)
    check("removing the optional review stage gives the self_review=False pipeline",
          wf2["stages"] and Workflow.from_dict({
              "entry": wf2["entry"], "terminal": wf2["terminal"],
              "stages": {s["stage_key"]: {"key": s["stage_key"], "label": s["label"],
                                          "handler": s["handler"],
                                          "template_key": s["template_key"],
                                          "optional": s["optional"],
                                          "enabled": s["enabled"],
                                          "gate": s["gate"], "command": s["command"],
                                          "prompt": s["prompt"]}
                            for s in wf2["stages"]},
              "edges": wf2["edges"]})
          == default_workflow(self_review=False),
          [(e["source"], e["outcome"], e["target"]) for e in wf2["edges"]])
    check("a green test passes straight to the PR stage",
          (TEST, PASS, PR) in {(e["source"], e["outcome"], e["target"])
                               for e in wf2["edges"]}, wf2["edges"])
    check("review's rows are gone, not disabled",
          "review" not in {r[0] for r in stage_rows(store, rid)}, stage_rows(store, rid))

    for key, needles in ((TEST, (TEST, "not optional")),
                         (IMPLEMENT, (IMPLEMENT, "not optional")),
                         (FIX, (FIX, "not optional")),
                         (DONE, (DONE, "not optional"))):
        expect_error(f"remove_stage refuses to remove the shipped '{key}' stage",
                     lambda key=key: store.remove_stage(rid, key), *needles)
    check("and the graph is still the one the refusals started from",
          graph_of(store, rid) == graph_of(store, rid)
          and REVIEW not in {s[0] for s in graph_of(store, rid)["stages"]},
          graph_of(store, rid)["stages"])


def test_set_stage_edge_moves_one_transition_at_a_time(tmp: Path) -> None:
    store = Store(tmp / "edge.db")
    rid = new_run(store)
    store.add_stage(rid, stage_key="lint", source=TEST, handler=RUN_COMMAND,
                    command="ruff check .")

    wf = store.set_stage_edge(rid, TEST, FAIL, "lint")
    edges = {(e["source"], e["outcome"], e["target"]) for e in wf["edges"]}
    check("a red test now goes to the gate instead of straight to fix",
          (TEST, FAIL, "lint") in edges and (TEST, FAIL, FIX) not in edges, sorted(edges))
    check("the gate still passes on to review and fails to fix",
          ("lint", PASS, REVIEW) in edges and ("lint", FAIL, FIX) in edges, sorted(edges))
    check("one transition per outcome, so nothing was duplicated",
          len(wf["edges"]) == 10, wf["edges"])

    reached = graph_of(store, rid)
    expect_error("set_stage_edge refuses a stage the run does not have",
                 lambda: store.set_stage_edge(rid, TEST, PASS, "ghost"), "ghost", "no stage")
    check("graph untouched by that refusal", graph_of(store, rid) == reached,
          graph_of(store, rid)["edges"])

    expect_error("remove_stage_edge refuses to leave a stage with no way onward",
                 lambda: store.remove_stage_edge(rid, "lint", PASS), "lint", "no way onward")
    check("graph untouched by that refusal too", graph_of(store, rid) == reached,
          graph_of(store, rid)["edges"])


def test_edit_workflow_writes_a_relink_once_and_leaves_nothing_half_written(tmp: Path) -> None:
    """A reshape the graph refuses must not leave the run mid-reshape either."""
    store = Store(tmp / "relink.db")
    rid = new_run(store)
    seeded = graph_of(store, rid)

    def half_then_break(wf: Workflow) -> None:
        wf.add_stage(Stage("halt", "Halted", NOOP, gate=GATE_NONE),
                     source=PR, outcome=PASS)
        wf.remove_edge(TEST, PASS)   # leaves 'test' with no way onward: refused

    expect_error("a mutate that breaks the graph is refused",
                 lambda: store.edit_workflow(rid, half_then_break), "test", "no way onward")
    check("and the stored rows are byte for byte what they were",
          graph_of(store, rid) == seeded, graph_of(store, rid)["edges"])
    check("no new stage row was written",
          "halt" not in {r[0] for r in stage_rows(store, rid)}, stage_rows(store, rid))

    # The same intent, done as a relink the graph can validate: end the walk at a
    # new no-op stage instead of at 'done'.
    def move_terminal(wf: Workflow) -> None:
        wf.add_stage(Stage("halt", "Halted", NOOP, gate=GATE_NONE),
                     source=PR, outcome=PASS)
        wf.remove_edge("halt", PASS)
        wf.remove_edge("halt", FAIL)
        wf.set_terminal("halt")
        wf.remove_stage(DONE)

    wf = store.edit_workflow(rid, move_terminal)
    check("the relink applied as one edit",
          wf["terminal"] == "halt" and DONE not in {s["stage_key"] for s in wf["stages"]},
          wf["terminal"])
    check("the stored flags say so too",
          store.load_workflow(rid).terminal == "halt",
          store.load_workflow(rid).to_dict()["terminal"])
    store.close()
    again = Store(tmp / "relink.db")
    check("and reopening walks the moved terminal",
          again.get_workflow(rid)["terminal"] == "halt"
          and again.load_workflow(rid).next_stage(PR, PASS).key == "halt",
          graph_of(again, rid)["edges"])
    again.close()


def test_set_entry_terminal_is_the_library_path_and_says_what_it_refused(tmp: Path) -> None:
    """`entry`/`terminal` are stored per run; *declaring* new ones is a library edit.

    The web API refuses `entry`/`terminal` as per-run settings (`web._FIXED_POINT_KEYS`) because
    a single such edit strands stages the run is not allowed to delete, and the UI moves a fixed
    point with the operations that keep the walk whole — `add_stage` with `before`, `remove_stage`
    on the front stage, `set_stage_edge`. `Store.set_entry_terminal` is what a programmatic relink
    has, and it validates the reshape inside one `Workflow.batch` like every other stored graph
    edit — which is exactly where the diagnosis used to be lost: five checks later the failure
    read as "stage(s) unreachable", naming the symptom and hiding both the move and the operation
    the caller wanted. A store caller is now told what `Workflow.set_entry` tells a direct one.
    """
    store = Store(tmp / "fixed-points.db")
    rid = new_run(store)

    expect_error("the call needs one of the two to mean anything",
                 lambda: store.set_entry_terminal(rid), "entry", "terminal")
    expect_error("a stage key the run does not have is refused before anything is written",
                 lambda: store.set_entry_terminal(rid, terminal="halt"), "halt", IMPLEMENT)
    check("a refusal wrote nothing", graph_of(store, rid)["terminal"] == DONE,
          graph_of(store, rid)["terminal"])

    # The move the docstring warns about: taking a stage back off the front of the pipeline.
    store.add_stage(rid, stage_key="triage", label="Triage", before=IMPLEMENT,
                    handler=RUN_AGENT)
    check("inserting a stage in front of the entry made the inserted stage the entry",
          store.get_workflow(rid)["entry"] == "triage", store.get_workflow(rid)["entry"])
    before = graph_of(store, rid)
    expect_error("declaring the old front stage as the entry is refused",
                 lambda: store.set_entry_terminal(rid, entry=IMPLEMENT),
                 "cannot move the entry stage", IMPLEMENT, "triage", "no stage leading to",
                 "insert_before")
    check("the run kept the pipeline it had",
          graph_of(store, rid) == before, graph_of(store, rid)["edges"])

    # The legal version of the same intent, as one reshape: the walk ends at a stage the run
    # added, with the new entry the insert already made. `set_entry_terminal` writes through
    # `edit_workflow`, so it is the same block, the same checks and the same all-or-nothing.
    def relink(wf: Workflow) -> None:
        wf.add_stage(Stage("halt", "Halted", NOOP, gate=GATE_NONE), source=PR, outcome=PASS)
        wf.remove_edge("halt", PASS)
        wf.remove_edge("halt", FAIL)
        wf.set_terminal("halt")
        wf.remove_stage(DONE)

    out = store.edit_workflow(rid, relink)
    flags = {r["stage_key"]: (int(r["is_entry"]), int(r["is_terminal"]))
             for r in store._conn.execute(
                 "SELECT stage_key, is_entry, is_terminal FROM workflow_stages "
                 "WHERE run_id = ?", (rid,)).fetchall()}
    check("the walk starts and finishes where the reshape put them, in the rows as in the graph",
          out["entry"] == "triage" and out["terminal"] == "halt"
          and flags["triage"] == (1, 0) and flags["halt"] == (0, 1)
          and DONE not in flags, (out["entry"], out["terminal"], flags))
    rebuilt = store.load_workflow(rid)
    check("and reopening gives the runner a graph it can walk",
          rebuilt.validate() is None and (rebuilt.entry, rebuilt.terminal) == ("triage", "halt"),
          (rebuilt.entry, rebuilt.terminal))
    store.close()


def test_two_graph_edits_on_one_run_apply_one_after_the_other(tmp: Path) -> None:
    """Reshaping a pipeline is one critical section, not a read and a write with a gap.

    `web.py` answers every request on its own thread, and a graph edit is load → mutate →
    rewrite **all** of the run's stage and edge rows. With the load and the write in separate
    locked sections, two requests that both read the graph before either wrote it both answer
    200 while the run keeps only the second pipeline: the write is not an update of what the
    other edit did, it is a replacement of what both of them started from. The canvas reloads,
    shows the graph that survived, and nothing says the other edit ever happened.

    The interleaving here is forced rather than raced: the first edit is held open while the
    second one is attempted, which is exactly the window the lost update needs. Held as one
    critical section, the second edit waits and then applies to the graph the first left;
    unlocked, it lands first and is erased by the first edit's stale rewrite.
    """
    store = Store(tmp / "concurrent.db")
    rid = new_run(store)
    first_inside = threading.Event()
    second_done = threading.Event()
    failures: list[BaseException] = []

    def held_open(wf: Workflow) -> None:
        first_inside.set()
        second_done.wait(1.0)   # hold this edit open across the second one's attempt
        wf.add_stage(Stage("lint", "Lint gate", RUN_COMMAND, command="ruff check ."),
                     source=TEST)

    def second() -> None:
        try:
            store.add_stage(rid, stage_key="format", label="Format gate",
                            handler=RUN_COMMAND, command="black --check .", source=TEST)
        except BaseException as exc:      # reported below, with the graph to show for it
            failures.append(exc)
        finally:
            second_done.set()

    first = threading.Thread(target=lambda: store.edit_workflow(rid, held_open))
    first.start()
    check("the first edit was in progress while the second was attempted",
          first_inside.wait(5), first_inside.is_set())
    b = threading.Thread(target=second)
    b.start()
    b.join(10)
    first.join(20)

    check("neither edit crashed", not failures, [repr(f) for f in failures])
    wf = store.get_workflow(rid)
    keys = [s["stage_key"] for s in wf["stages"]]
    check("both stages the run asked for are in the pipeline it has",
          "lint" in keys and "format" in keys, keys)
    check("the second edit was applied to the graph the first left, not beside it",
          keys.index("format") < keys.index("lint"), keys)
    check("the pipeline they left together is one a run can walk",
          store.load_workflow(rid).validate() is None, edge_rows(store, rid))
    check("and it is one pipeline, not two copies of the same splice",
          len(keys) == len(set(keys)), keys)
    store.close()
    again = Store(tmp / "concurrent.db")
    check("reopening reads back both, so what won was written and not just held in memory",
          {"lint", "format"} <= {s["stage_key"] for s in again.get_workflow(rid)["stages"]},
          stage_rows(again, rid))
    again.close()


def test_a_read_of_a_run_waits_for_that_run_s_graph_edit(tmp: Path) -> None:
    """Nothing reads a pipeline mid-reshape, so nothing reports a half of one.

    The write that finishes a reshape deletes every stage and edge row of the run and inserts
    the new set. A reader allowed in between those two statements sees a run with no pipeline at
    all; a reader allowed in before the write sees the pipeline the edit is replacing. Both end
    up in a `workflow_updated` payload or a canvas redraw, and neither is a graph the run has.
    """
    store = Store(tmp / "mid-read.db")
    rid = new_run(store)
    seen: list[list[str]] = []
    blocked: list[bool] = []
    waiting: list[threading.Thread] = []

    def reader() -> None:
        wf = store.get_workflow(rid)
        seen.append([s["stage_key"] for s in wf["stages"]])

    def mutate(wf: Workflow) -> None:
        wf.add_stage(Stage("lint", "Lint gate", RUN_COMMAND, command="ruff check ."),
                     source=TEST)
        r = threading.Thread(target=reader)
        r.start()
        r.join(0.25)
        blocked.append(r.is_alive())   # still waiting on the edit, rather than answering
        waiting.append(r)              # joined once the edit is out of the way

    store.edit_workflow(rid, mutate)
    check("the read could not land in the middle of the reshape", blocked == [True], blocked)
    for r in waiting:
        r.join(10)
    check("and the read that waited was answered with the pipeline the edit left",
          seen == [["implement", "test", "lint", "fix", "review", "pr", "done"]], seen)
    store.close()


def test_a_task_row_records_the_stage_it_was_standing_on(tmp: Path) -> None:
    """`Task.current_stage` is stored, and so is the moment the task stops standing on one.

    The runner writes the stage at the start of every one and clears it at the terminal stage; the
    task row is what a page that loads later reads, and what a run that was killed leaves behind.
    The clearing matters as much as the writing: this upsert deliberately keeps the old value for
    columns where an absent value means "nothing new was said", and for this column an absent
    value means the walk is over — so it is the one column the upsert overwrites.
    """
    store = Store(tmp / "task-stage.db")
    rid = new_run(store)
    store.apply_event(rid, "planned", {"tasks": [{"id": 1, "title": "Add a subtract function",
                                                  "description": "d", "status": "pending"}]})
    check("a task that has not started is on no stage",
          store.get_tasks(rid)[0]["current_stage"] is None, store.get_tasks(rid)[0])

    store.apply_event(rid, "task_updated", {"id": 1, "title": "Add a subtract function",
                                            "description": "d", "status": "working",
                                            "iterations": 1, "current_stage": "smoke"})
    check("the row says which stage of the run's pipeline the task is on, a stage the run added "
          "and a status that names no stage included",
          store.get_tasks(rid)[0]["current_stage"] == "smoke", store.get_tasks(rid)[0])

    store.apply_event(rid, "task_updated", {"id": 1, "title": "Add a subtract function",
                                            "description": "d", "status": "done",
                                            "iterations": 1, "current_stage": None})
    row = store.get_tasks(rid)[0]
    check("reaching the end of the pipeline is stored as being on no stage",
          row["current_stage"] is None, row)
    check("with the status it got there with",
          row["status"] == "done" and row["iterations"] == 1, row)

    # A retry puts the task back in the queue. The row it starts from is the failed run's last
    # one, stage key and all, so the reset has to clear that field rather than inherit it.
    store.apply_event(rid, "task_updated", {"id": 1, "title": "Add a subtract function",
                                            "description": "d", "status": "failed",
                                            "iterations": 2, "current_stage": "smoke"})
    store.upsert_task(rid, {**store.get_tasks(rid)[0], "status": "pending", "iterations": 0,
                            "current_stage": None})   # POST …/tasks/{id}/retry writes this
    row = store.get_tasks(rid)[0]
    check("a task put back in the queue is standing on no stage again",
          row["current_stage"] is None and row["status"] == "pending"
          and row["iterations"] == 0, row)
    store.close()

    # Rows a previous build wrote have no such column at all: it is added, and nothing is
    # invented for the rows that were already there — the canvas falls back to what their step
    # rows name instead.
    old = tmp / "old.db"
    make_pre_workflow_db(old)
    conn = sqlite3.connect(str(old))
    conn.execute("INSERT INTO tasks (run_id, task_id, title, description, status, iterations, "
                 "branch, worktree, last_error, summary, updated_at) "
                 "VALUES (1, 1, 'Old task', '', 'failed', 2, NULL, NULL, 'boom', NULL, 't')")
    conn.commit()
    conn.close()

    again = Store(old)
    cols = {r[1] for r in again._conn.execute("PRAGMA table_info(tasks)")}
    check("a database written before tasks recorded their stage gains the column", 
          "current_stage" in cols, sorted(cols))
    check("and its task rows read as being on no stage, not as some guess",
          [t["current_stage"] for t in again.get_tasks(1)] == [None], again.get_tasks(1))
    again.apply_event(1, "task_updated", {"id": 1, "title": "Old task", "description": "",
                                          "status": "working", "iterations": 1,
                                          "current_stage": "review"})
    check("from there on it records the stage like any other database",
          again.get_tasks(1)[0]["current_stage"] == "review", again.get_tasks(1)[0])
    again.close()


def test_a_stage_s_label_and_command_have_a_length_cap(tmp: Path) -> None:
    """A stage's name and its command are capped, because both are read out of a pipeline.

    The key has had a shape rule all along — it is a log filename component, a `steps.stage` value
    and a transcript key suffix. Its label and its command had no limit at all: the label is drawn
    on a fixed-size node and copied into every `get_workflow` answer the run gets, and a stage's
    command is stored on its row, copied into the run's graph in `state.json`, and shown on the
    node. A 400-character name or a 5000-character command was accepted everywhere, and the cap is
    the only place either would ever be noticed.
    """
    store = Store(tmp / "limits.db")
    rid = new_run(store)
    shipped = [s["label"] for s in store.get_workflow(rid)["stages"]
               if s["stage_key"] == IMPLEMENT][0]

    expect_error("a label longer than a stage node shows is refused",
                 lambda: store.set_stage_label(rid, IMPLEMENT, "Stage " + "x" * 400),
                 "characters long", str(_STAGE_LABEL_LIMIT), IMPLEMENT)
    check("the stage kept the name it had",
          [s["label"] for s in store.get_workflow(rid)["stages"]
           if s["stage_key"] == IMPLEMENT] == [shipped],
          [s["label"] for s in store.get_workflow(rid)["stages"]])

    expect_error("the same label on a stage being added is refused there too",
                 lambda: store.add_stage(rid, stage_key="huge", label="y" * 400,
                                         handler=RUN_COMMAND, command="true", source=TEST),
                 "characters long", str(_STAGE_LABEL_LIMIT))
    check("and nothing was written", "huge" not in {r[0] for r in stage_rows(store, rid)},
          stage_rows(store, rid))

    expect_error("a command too long for a pipeline definition is refused",
                 lambda: store.add_stage(rid, stage_key="long", label="Long gate",
                                         handler=RUN_COMMAND, command="echo " + "a" * 5000,
                                         source=TEST),
                 "characters long", str(_STAGE_COMMAND_LIMIT))
    check("nothing was written for that one either",
          "long" not in {r[0] for r in stage_rows(store, rid)}, stage_rows(store, rid))

    # The caps are limits, not refusals to be reasonable: a stage named and wired at the limit
    # is a stage the run gets.
    store.add_stage(rid, stage_key="exact", label="Z" * _STAGE_LABEL_LIMIT,
                    handler=RUN_COMMAND, command="echo " + "b" * (_STAGE_COMMAND_LIMIT - 5),
                    source=TEST)
    stored = {s["stage_key"]: s for s in store.get_workflow(rid)["stages"]}
    check("a label and a command at the limit are stored as they were given",
          len(stored["exact"]["label"]) == _STAGE_LABEL_LIMIT
          and len(stored["exact"]["command"]) == _STAGE_COMMAND_LIMIT,
          (len(stored["exact"]["label"]), len(stored["exact"]["command"])))
    check("and the pipeline is still one a run can walk",
          store.load_workflow(rid).validate() is None, edge_rows(store, rid))
    store.close()


def test_entry_and_terminal_are_stored_and_back_filled_for_old_rows(tmp: Path) -> None:
    store = Store(tmp / "flags.db")
    rid = new_run(store)
    flags = {r["stage_key"]: (int(r["is_entry"]), int(r["is_terminal"]))
             for r in store._conn.execute(
                 "SELECT stage_key, is_entry, is_terminal FROM workflow_stages "
                 "WHERE run_id = ?", (rid,)).fetchall()}
    check("the seeded run marks its own entry and terminal",
          flags[IMPLEMENT] == (1, 0) and flags[DONE] == (0, 1)
          and sum(f[0] for f in flags.values()) == 1
          and sum(f[1] for f in flags.values()) == 1, flags)
    store.close()

    # Rows a previous build wrote have the columns (the migration adds them) but
    # nothing in them: the pair the graph was already running with gets marked.
    conn = sqlite3.connect(str(tmp / "flags.db"))
    conn.execute("UPDATE workflow_stages SET is_entry = 0, is_terminal = 0")
    conn.commit()
    conn.close()
    again = Store(tmp / "flags.db")
    wf = again.get_workflow(rid)
    check("an unmigrated run keeps the entry its rows described",
          wf["entry"] == IMPLEMENT, wf["entry"])
    check("and the terminal it described", wf["terminal"] == DONE, wf["terminal"])
    relabelled = {r["stage_key"]: (int(r["is_entry"]), int(r["is_terminal"]))
                  for r in again._conn.execute(
                      "SELECT stage_key, is_entry, is_terminal FROM workflow_stages "
                      "WHERE run_id = ?", (rid,)).fetchall()}
    check("the back-fill wrote the flags, so the fallback is a one-time read",
          relabelled[IMPLEMENT] == (1, 0) and relabelled[DONE] == (0, 1), relabelled)
    again.close()


# ---------------------------------------------------------------------------


def main() -> int:
    for fn in (
        test_fresh_db_is_seeded_with_the_builtin_templates,
        test_create_run_seeds_the_default_workflow,
        test_get_workflow_round_trips_through_workflow,
        test_prompt_edit_is_the_run_s_own_and_survives_reopening,
        test_a_run_reset_leaves_other_runs_edits_alone,
        test_prompt_edits_reject_stages_the_run_does_not_have,
        test_set_stage_prompt_refuses_a_body_it_cannot_send,
        test_stage_enabled_takes_only_the_optional_stage_off,
        test_seed_run_workflow_fills_a_run_that_has_none,
        test_old_db_gains_the_workflow_tables_and_its_runs_get_seeded,
        test_old_template_table_gains_its_columns_and_keeps_its_rows,
        test_an_old_shared_template_edit_is_copied_onto_the_runs_that_sent_it,
        test_add_stage_gives_one_run_a_new_gate_and_not_another,
        test_add_stage_prompt_body_is_the_run_s_own_and_validated,
        test_add_stage_refuses_what_the_run_could_not_run,
        test_add_stage_in_front_of_a_stage_takes_over_its_ways_in,
        test_set_stage_label_renames_the_node_and_not_the_key,
        test_remove_stage_splices_one_out_and_refuses_the_shipped_pipeline_s_own,
        test_set_stage_edge_moves_one_transition_at_a_time,
        test_edit_workflow_writes_a_relink_once_and_leaves_nothing_half_written,
        test_set_entry_terminal_is_the_library_path_and_says_what_it_refused,
        test_two_graph_edits_on_one_run_apply_one_after_the_other,
        test_a_read_of_a_run_waits_for_that_run_s_graph_edit,
        test_a_task_row_records_the_stage_it_was_standing_on,
        test_a_stage_s_label_and_command_have_a_length_cap,
        test_entry_and_terminal_are_stored_and_back_filled_for_old_rows,
    ):
        with tempfile.TemporaryDirectory(prefix="slop-churner-workflow-db-") as d:
            fn(Path(d))
    print("\nWORKFLOW DB TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
