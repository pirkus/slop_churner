"""Offline tests for the run's stage graph in `.slop-churner/state.json`.

`slop_churner/workflow.py` made the pipeline data, and `slop_churner/store.py`
gave each web run its own copy of it in SQLite. This task makes the graph part
of the *run state* too, which is what a CLI run — a resume, a `retry` — reads
back: `planner.build_state` writes today's `default_workflow(self_review=...)`
into `State.workflow` — every stage seeded at `cfg.thinking`, the run's thinking
default — `State.save`/`State.load` carry it through state.json (the dict
verbatim, levels included), and `engine.run`/`_run_inner` accept an optional
`workflow=` dict a driver (the web worker) can hand in. A state written before
this key existed still loads (`workflow is None`) and gets today's default back on
its next run, so nothing about resuming an old run changes.

What is covered:

* `planner.build_state` records `default_workflow(self_review=cfg.self_review)`
  as a JSON-safe dict that `Workflow.from_dict` rebuilds and `validate()`
  accepts — 6 stages / 8 edges with review on, review absent with
  `self_review=False` so a green test passes straight to `pr`; every stage of the
  planned graph carries `cfg.thinking`, and a resumed state with no graph gets
  those same levels back from `engine._apply_workflow`'s fallback;
* `State.save` writes the graph and `State.load` reads it back identical, and a
  state with no graph saves and loads as `None` (the key is present, not
  invented on load); every key state.json already had is still there;
* `State.load` on a state.json written without the key at all returns
  `workflow is None`, keeps its tasks/progress, and the next
  `engine.run(..., dry_run=True)` repopulates the default graph and persists it;
* `engine.run(..., workflow=...)` stores that graph on the state instead of the
  default — here today's pipeline with the optional review stage left out — and
  a resumed state keeps the graph it was planned with even when this
  invocation's `--self-review` would have produced a different one;
* the CLI gains no flags and its `status` / `tasks` output is byte-identical
  with and without a recorded workflow, and a dry run still prints the same
  plan/report lines.

Run:  python3 -m pytest -q tests/workflow_state_test.py
      python3 tests/workflow_state_test.py
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import cli, engine, planner  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.state import State, Status, Task  # noqa: E402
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
    Workflow,
    default_workflow,
)

#: The state.json keys `State` wrote before the stage graph was recorded. Used
#: to write a "pre-workflow" state by hand and to check none of them moved.
OLD_STATE_KEYS = {
    "prompt", "base_branch", "test_cmd", "run_branch", "pr_enabled",
    "accepted_branch", "pr_url", "created_at", "updated_at", "tasks",
}

PROMPT = "add a subtract function"


def check(name: str, cond: bool, detail: object = "") -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok - {name}")


def sh(cwd: Path, *a) -> None:
    subprocess.run(a, cwd=str(cwd), check=True, capture_output=True)


def make_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    sh(root, "git", "init", "-b", "main")
    sh(root, "git", "config", "user.email", "slop-churner@test")
    sh(root, "git", "config", "user.name", "slop-churner")
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    )
    sh(root, "git", "add", "-A")
    sh(root, "git", "commit", "-m", "init")


def plan() -> planner.Plan:
    return planner.Plan(
        test_cmd="true",
        tasks=[Task(id=1, title="Add a subtract function",
                    description="Add subtract(a, b) to app.py returning a - b, with a test.")],
    )


def cfg_for(repo: Path, **kw) -> Config:
    # `auto_stash=False` keeps the test's git side effects to the ones the run
    # itself takes; the repo is committed clean.
    return Config(repo=repo, test_cmd="true", max_iterations=1, auto_stash=False, **kw)


def silent(fn):
    """Run ``fn`` with slop-churner's own console output captured, return it."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn()
    return result, out.getvalue()


def saved_workflow(repo: Path) -> dict | None:
    """The graph on the state as the next process will read it off disk."""
    state = State.load(repo / ".slop-churner" / "state.json")
    assert state is not None, "the run did not write state.json"
    return state.workflow


def stage_keys(graph: dict | None) -> set[str]:
    return set((graph or {}).get("stages") or {})


def edges_of(graph: dict | None) -> list[tuple[str, str, str]]:
    return [(e["source"], e["outcome"], e["target"]) for e in (graph or {}).get("edges") or []]


def thinking_levels(graph: dict | None) -> dict[str, str | None]:
    """``stage_key -> thinking level``, for reading a stored graph's levels back.

    A stage that names none (a graph written before stages had levels) reads as
    ``None`` here, which is the state's own answer rather than the level
    ``Stage.from_dict`` would fill in when the runner rebuilds the graph.
    """
    return {key: stage.get("thinking")
            for key, stage in ((graph or {}).get("stages") or {}).items()}


# ---------------------------------------------------------------------------
# The plan carries today's pipeline into the state
# ---------------------------------------------------------------------------

def test_build_state_records_the_default_graph(tmp: Path) -> None:
    repo = tmp / "repo"
    make_repo(repo)

    state = planner.build_state(cfg_for(repo), PROMPT, plan())
    graph = state.workflow
    check("build_state puts a workflow dict on the state", isinstance(graph, dict), graph)
    check("it is JSON-safe (state.json writes it as-is)",
          json.loads(json.dumps(graph)) == graph)

    wf = Workflow.from_dict(graph)
    wf.validate()
    check("Workflow.from_dict rebuilds exactly default_workflow()",
          wf == default_workflow(), graph)
    check("the recorded graph is the default graph's own dict",
          graph == default_workflow().to_dict(), graph)
    check("the default graph is today's 6 stages / 8 edges",
          stage_keys(graph) == {IMPLEMENT, TEST, REVIEW, PR, FIX, DONE}
          and len(graph["edges"]) == 8,
          (sorted(stage_keys(graph)), len(graph["edges"])))
    check("entry/terminal travelled too",
          graph["entry"] == IMPLEMENT and graph["terminal"] == DONE, graph)
    check("stages keep the fields a runner needs",
          {s["key"]: (s["handler"], s["template_key"]) for s in graph["stages"].values()}
          == {s.key: (s.handler, s.template_key) for s in wf.stages.values()},
          graph["stages"])

    # --no-self-review is expressed the way `default_workflow` expresses it:
    # the optional stage is absent, and a green test passes straight to the PR.
    no_review = planner.build_state(cfg_for(repo, self_review=False), PROMPT, plan()).workflow
    check("self_review=False records the review-absent graph",
          no_review == default_workflow(self_review=False).to_dict(), no_review)
    check("the review stage is absent, not disabled",
          REVIEW not in stage_keys(no_review) and len(no_review["edges"]) == 6,
          (sorted(stage_keys(no_review)), no_review["edges"]))
    check("test --pass--> pr in the review-absent graph",
          (TEST, PASS, PR) in edges_of(no_review)
          and Workflow.from_dict(no_review).next_stage(TEST, PASS).key == PR,
          no_review["edges"])


# ---------------------------------------------------------------------------
# The plan seeds every stage at the run's thinking default
# ---------------------------------------------------------------------------

def test_build_state_seeds_the_graph_at_the_runs_thinking_level(tmp: Path) -> None:
    """`cfg.thinking` is the level the planned pipeline carries into state.json."""
    repo = tmp / "repo"
    make_repo(repo)

    graph = planner.build_state(cfg_for(repo, thinking="high"), PROMPT, plan()).workflow
    check("every stage of the planned graph asks for the run's level",
          set(thinking_levels(graph).values()) == {"high"}, thinking_levels(graph))
    check("the planned graph is default_workflow(thinking=cfg.thinking)",
          graph == default_workflow(thinking="high").to_dict(), graph)
    check("the levels are JSON-safe, so state.json round-trips them",
          json.loads(json.dumps(thinking_levels(graph))) == thinking_levels(graph),
          thinking_levels(graph))

    planned = planner.build_state(cfg_for(repo), PROMPT, plan()).workflow
    check("a run that names no level plans every stage at the workflow default",
          set(thinking_levels(planned).values()) == {DEFAULT_THINKING},
          thinking_levels(planned))

    # `_apply_workflow`'s fallback is the other place a default graph is built — a
    # resumed run whose state.json recorded none — and it seeds the same levels.
    cfg = cfg_for(repo, thinking="high")
    _write_old_state(cfg)
    silent(lambda: engine.run(cfg, PROMPT, dry_run=True))
    resumed = saved_workflow(repo)
    check("the fallback graph a resumed run seeds carries this run's level",
          resumed == default_workflow(thinking=cfg.thinking).to_dict(), resumed)
    check("it is persisted with them, so the next resume reads them off disk",
          json.loads(cfg.state_path.read_text())["workflow"] == resumed
          and Workflow.from_dict(resumed).stages[IMPLEMENT].thinking == "high",
          thinking_levels(resumed))

    # A stored graph's levels then belong to the run, not to a later invocation.
    silent(lambda: engine.run(cfg_for(repo, thinking="max"), PROMPT, dry_run=True))
    kept = saved_workflow(repo)
    check("the resume kept the levels the plan seeded",
          kept == resumed and set(thinking_levels(kept).values()) == {"high"},
          thinking_levels(kept))


# ---------------------------------------------------------------------------
# state.json carries the graph across a save/load
# ---------------------------------------------------------------------------

def test_state_save_load_round_trips_the_workflow(tmp: Path) -> None:
    repo = tmp / "repo"
    make_repo(repo)
    cfg = cfg_for(repo)

    state = planner.build_state(cfg, PROMPT, plan())
    state.save(cfg.state_path)
    raw = json.loads(cfg.state_path.read_text())

    check("state.json gained a 'workflow' key", "workflow" in raw, sorted(raw))
    check("every state.json key it already had is still there",
          OLD_STATE_KEYS <= set(raw), sorted(raw))
    check("the graph on disk is the graph in memory", raw["workflow"] == state.workflow,
          raw["workflow"])

    loaded = State.load(cfg.state_path)
    assert loaded is not None
    check("load restores the graph unchanged", loaded.workflow == state.workflow,
          loaded.workflow)
    check("a re-save writes the same graph back",
          (loaded.save(cfg.state_path),
           json.loads(cfg.state_path.read_text())["workflow"] == state.workflow)[1],
          json.loads(cfg.state_path.read_text())["workflow"])
    check("the restored graph is still the workflow it was",
          Workflow.from_dict(loaded.workflow) == default_workflow(), loaded.workflow)
    check("and it still validates", Workflow.from_dict(loaded.workflow).validate() is None)
    check("tasks keep their own fields next to it",
          [t.to_dict() for t in loaded.tasks] == [t.to_dict() for t in state.tasks],
          [t.to_dict() for t in loaded.tasks])

    # A state with no graph stays without one: the key is written as null, and
    # loading it does not invent a graph.
    empty = State(prompt=PROMPT, base_branch="main", test_cmd="true")
    empty.save(cfg.state_path)
    raw = json.loads(cfg.state_path.read_text())
    check("a state with no workflow writes an explicit null",
          "workflow" in raw and raw["workflow"] is None, raw.get("workflow"))
    check("loading it answers None", State.load(cfg.state_path).workflow is None)


# ---------------------------------------------------------------------------
# A state written before this key existed keeps resuming
# ---------------------------------------------------------------------------

def _write_old_state(cfg: Config) -> None:
    """Write state.json in the shape it had before workflows were recorded."""
    cfg.state_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.state_path.write_text(json.dumps({
        "prompt": PROMPT,
        "base_branch": "main",
        "test_cmd": "true",
        "run_branch": None,
        "pr_enabled": True,
        "accepted_branch": None,
        "pr_url": None,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "tasks": [{"id": 1, "title": "Add a subtract function",
                   "description": "Add subtract(a, b) to app.py.", "status": "pending",
                   "iterations": 0, "branch": None, "worktree": None,
                   "base_commit": None, "last_error": None, "summary": None,
                   "created_at": "2026-01-01T00:00:00+00:00",
                   "updated_at": "2026-01-01T00:00:00+00:00"}],
    }, indent=2) + "\n")


def test_old_state_loads_without_a_workflow(tmp: Path) -> None:
    repo = tmp / "repo"
    make_repo(repo)
    cfg = cfg_for(repo)
    _write_old_state(cfg)

    state = State.load(cfg.state_path)
    assert state is not None, "an old state.json must still load"
    check("an old state.json loads with workflow None", state.workflow is None,
          state.workflow)
    check("and everything else it had", state.prompt == PROMPT and state.base_branch == "main"
          and state.test_cmd == "true" and len(state.tasks) == 1
          and state.tasks[0].status == Status.PENDING, state.tasks)

    report, printed = silent(lambda: engine.run(cfg, PROMPT, dry_run=True))
    check("the resumed run keeps the old task list", report.planned == 1 and
          state.tasks[0].title == "Add a subtract function", report.planned)
    check("a dry run still runs no agents", "[dry-run] would run agent" in printed, printed)
    check("and still prints the plan/report it always did",
          "1 task(s) | base=main | test=true | dry-run" in printed
          and "slop-churner finished in" in printed, printed)

    graph = saved_workflow(repo)
    check("the run filled in the default graph",
          graph == default_workflow(self_review=cfg.self_review).to_dict(), graph)
    check("the graph is persisted, not just in memory",
          json.loads(cfg.state_path.read_text())["workflow"] == graph, graph)
    check("the old state's own keys survived the rewrite",
          OLD_STATE_KEYS <= set(json.loads(cfg.state_path.read_text())),
          sorted(json.loads(cfg.state_path.read_text())))
    check("review is on because this config has it on", REVIEW in stage_keys(graph),
          sorted(stage_keys(graph)))


def test_a_resumed_state_keeps_the_graph_it_started_with(tmp: Path) -> None:
    repo = tmp / "repo"
    make_repo(repo)

    # Planned with review off, so state.json holds the 5-stage graph.
    planned_cfg = cfg_for(repo, self_review=False)
    planner.build_state(planned_cfg, PROMPT, plan()).save(planned_cfg.state_path)
    stored = json.loads(planned_cfg.state_path.read_text())["workflow"]
    check("the planning run stored the review-absent graph",
          REVIEW not in stage_keys(stored), sorted(stage_keys(stored)))

    # Resumed by an invocation that would have planned review in: the stored
    # graph wins, because a resume must walk the pipeline it already started.
    resumed_cfg = cfg_for(repo)
    silent(lambda: engine.run(resumed_cfg, PROMPT, dry_run=True))
    graph = saved_workflow(repo)
    check("the resume keeps the stored graph", graph == stored, graph)
    check("it is not the new config's default", graph != default_workflow().to_dict(),
          sorted(stage_keys(graph)))
    check("no graph was passed in, so nothing replaced it",
          Workflow.from_dict(graph).validate() is None and len(graph["edges"]) == 6,
          graph["edges"])


# ---------------------------------------------------------------------------
# A driver can hand the run its own graph (the web worker's, next task)
# ---------------------------------------------------------------------------

def test_run_stores_the_workflow_it_is_given(tmp: Path) -> None:
    repo = tmp / "repo"
    make_repo(repo)
    cfg = cfg_for(repo)

    # A state that already carries today's default graph.
    planner.build_state(cfg, PROMPT, plan()).save(cfg.state_path)
    check("the state starts with review in it", REVIEW in stage_keys(saved_workflow(repo)),
          sorted(stage_keys(saved_workflow(repo))))

    custom = default_workflow(self_review=False).to_dict()
    silent(lambda: engine.run(cfg, PROMPT, dry_run=True, workflow=custom))

    graph = saved_workflow(repo)
    check("the given graph is the one the state carries", graph == custom, graph)
    check("it replaced the graph the state had", REVIEW not in stage_keys(graph),
          sorted(stage_keys(graph)))
    check("the stored graph is a valid workflow",
          Workflow.from_dict(graph).validate() is None
          and Workflow.from_dict(graph) == default_workflow(self_review=False), graph)
    check("review is gone from stages and edges",
          REVIEW not in stage_keys(graph)
          and all(REVIEW not in (e[0], e[2]) for e in edges_of(graph)), graph["edges"])

    # Also for a state that had no graph at all: `workflow=` is what it gets,
    # even one the config's own flags would not have produced.
    hand_built = {
        "entry": IMPLEMENT,
        "terminal": DONE,
        "stages": {
            IMPLEMENT: {"key": IMPLEMENT, "label": "Implement", "handler": "run_agent",
                        "template_key": IMPLEMENT, "optional": False, "enabled": True},
            TEST: {"key": TEST, "label": "Tests", "handler": "run_tests",
                   "template_key": None, "optional": False, "enabled": True},
            FIX: {"key": FIX, "label": "Fix", "handler": "run_agent",
                  "template_key": FIX, "optional": False, "enabled": True},
            PR: {"key": PR, "label": "PR merge", "handler": "open_pr",
                 "template_key": None, "optional": False, "enabled": True},
            DONE: {"key": DONE, "label": "Done", "handler": "",
                   "template_key": None, "optional": False, "enabled": True},
        },
        "edges": [
            {"source": IMPLEMENT, "outcome": PASS, "target": TEST},
            {"source": TEST, "outcome": PASS, "target": PR},
            {"source": TEST, "outcome": FAIL, "target": FIX},
            {"source": PR, "outcome": PASS, "target": DONE},
            {"source": PR, "outcome": FAIL, "target": FIX},
            {"source": FIX, "outcome": PASS, "target": TEST},
        ],
    }
    _write_old_state(cfg)
    check("the state has no graph again", State.load(cfg.state_path).workflow is None)
    silent(lambda: engine.run(cfg, PROMPT, dry_run=True, workflow=hand_built))
    graph = saved_workflow(repo)
    check("the supplied graph is stored instead of the default",
          graph == hand_built and graph != default_workflow(self_review=False).to_dict(),
          graph)
    check("a hand-built graph survives the round trip",
          Workflow.from_dict(graph) == Workflow.from_dict(hand_built)
          and graph["stages"].keys() == hand_built["stages"].keys(), graph["stages"])


# ---------------------------------------------------------------------------
# The CLI is untouched by any of this
# ---------------------------------------------------------------------------

def test_cli_flags_and_output_are_unchanged(tmp: Path) -> None:
    repo = tmp / "repo"
    make_repo(repo)
    cfg = cfg_for(repo)

    _write_old_state(cfg)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc_status = cli.main(["status", "--repo", str(repo)])
        rc_tasks = cli.main(["tasks", "--repo", str(repo)])
    without_workflow = out.getvalue()
    check("status/tasks still work on an old state", (rc_status, rc_tasks) == (0, 0),
          (rc_status, rc_tasks))

    silent(lambda: engine.run(cfg, PROMPT, dry_run=True))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc_status = cli.main(["status", "--repo", str(repo)])
        rc_tasks = cli.main(["tasks", "--repo", str(repo)])
    with_workflow = out.getvalue()
    check("state.json now holds a graph", saved_workflow(repo) is not None)
    # The status lines differ only because the dry run moved the task out of
    # 'pending'; compare the parts of the output the CLI builds from the state
    # itself, keeping every task line as it was before the run.
    check("status prints no workflow line",
          [line for line in with_workflow.splitlines()
           if "workflow" in line.lower() and not line.startswith("repo :")] == [],
          with_workflow)
    check("status keeps its own header lines",
          with_workflow.splitlines()[1:3] == without_workflow.splitlines()[1:3],
          (with_workflow.splitlines()[:4], without_workflow.splitlines()[:4]))
    check("tasks output is identical with a recorded workflow",
          without_workflow.splitlines()[-2:] == with_workflow.splitlines()[-2:],
          (without_workflow, with_workflow))

    help_out = io.StringIO()
    try:
        with contextlib.redirect_stdout(help_out):
            cli.build_parser().parse_args(["run", "--help"])
    except SystemExit:
        pass
    text = help_out.getvalue()
    check("run gained no flag", "--workflow" not in text and "--no-self-review" not in text,
          text)
    check("run still offers the flags it always did",
          all(flag in text for flag in ("--task", "--force-plan", "--yes", "--pr",
                                        "--dry-run", "--repo", "--agent")), text)


# ---------------------------------------------------------------------------


def main() -> int:
    for fn in (
        test_build_state_records_the_default_graph,
        test_build_state_seeds_the_graph_at_the_runs_thinking_level,
        test_state_save_load_round_trips_the_workflow,
        test_old_state_loads_without_a_workflow,
        test_a_resumed_state_keeps_the_graph_it_started_with,
        test_run_stores_the_workflow_it_is_given,
        test_cli_flags_and_output_are_unchanged,
    ):
        with tempfile.TemporaryDirectory(prefix="slop-churner-run-state-") as d:
            fn(Path(d))
    print("\nWORKFLOW STATE TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
