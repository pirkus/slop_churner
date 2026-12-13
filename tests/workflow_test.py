"""Offline tests for slop_churner.workflow: the validated per-task stage graph.

Everything here is hermetic — plain dataclasses in, ``SlopChurnerError`` out. No
agent binary, no git, no network, no I/O (beyond reading the module's own source
for the purity/import checks).

What is covered:

* the default graph's shape: stages, labels, handlers, prompt templates and the
  exact edge set that reproduces today's implement → test → review → PR loop
  (including the ``fix`` edges a failed agent already takes in ``runner``);
* ``next_stage`` for every pass/fail case, and ``None`` only at the terminal;
* the review-disabled variant: no ``review`` stage at all, ``test --pass--> pr``;
* ``successors`` / ``predecessors`` / ``stages_in_order`` (BFS, deterministic);
* ``to_dict`` / ``from_dict`` round-trip equality through real JSON, which is
  what a persisted workflow in state.json or the DB depends on;
* ``validate()`` accepting both default graphs and rejecting: an unknown edge
  target, a missing ``fail`` edge, a missing ``pass`` edge, an unreachable stage,
  a missing entry or terminal, an unknown outcome, and a cycle that bypasses
  ``fix`` — while accepting the cycles the fix loop is allowed to form;
* the graph's plumbing stays pure and its handler/template names are the ones
  ``runner`` and ``prompts`` really expose.

Run:  python3 -m pytest -q tests/workflow_test.py
      python3 tests/workflow_test.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.workflow import (  # noqa: E402
    DONE,
    FAIL,
    FIX,
    IMPLEMENT,
    PASS,
    PR,
    REVIEW,
    TEST,
    Edge,
    Stage,
    Workflow,
    default_workflow,
)


def check(name: str, cond: bool, detail: object = "") -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok - {name}")


def _graph(*, self_review: bool = True) -> Workflow:
    """A private copy of the default graph, so a test can break it on purpose."""
    return Workflow.from_dict(default_workflow(self_review=self_review).to_dict())


def _keys(stages: list[Stage]) -> list[str]:
    return [stage.key for stage in stages]


def _edges(wf: Workflow) -> list[tuple[str, str, str]]:
    return [(edge.source, edge.outcome, edge.target) for edge in wf.edges]


def expect_error(name: str, wf: Workflow, *needles: str) -> None:
    """validate() must raise SlopChurnerError naming each of ``needles``."""
    try:
        wf.validate()
    except SlopChurnerError as exc:
        message = str(exc)
        for needle in needles:
            check(name, needle in message, message)
        return
    raise AssertionError(f"{name}: validate() accepted a broken graph")


# ---------------------------------------------------------------------------
# The default graph is today's loop
# ---------------------------------------------------------------------------

def test_default_graph_shape() -> None:
    wf = default_workflow()
    check("entry is implement", wf.entry == IMPLEMENT, wf.entry)
    check("terminal is done", wf.terminal == DONE, wf.terminal)
    check("every stage is a Stage",
          all(isinstance(s, Stage) for s in wf.stages.values()))
    check("stage keys are the pipeline's",
          set(wf.stages) == {IMPLEMENT, TEST, REVIEW, PR, FIX, DONE}, set(wf.stages))
    check("stage keys match the dict keys",
          all(key == stage.key for key, stage in wf.stages.items()),
          {key: stage.key for key, stage in wf.stages.items()})
    check("labels are human", all(wf.stage(k).label for k in wf.stages),
          {k: s.label for k, s in wf.stages.items()})
    check("implement runs the agent with the implement template",
          (wf.stage(IMPLEMENT).handler, wf.stage(IMPLEMENT).template_key)
          == ("run_agent", "implement"), wf.stage(IMPLEMENT))
    check("fix runs the agent with the fix template",
          (wf.stage(FIX).handler, wf.stage(FIX).template_key)
          == ("run_agent", "fix"), wf.stage(FIX))
    check("review runs the agent with the review template",
          (wf.stage(REVIEW).handler, wf.stage(REVIEW).template_key)
          == ("run_agent", "review"), wf.stage(REVIEW))
    check("test runs the test handler with no prompt",
          (wf.stage(TEST).handler, wf.stage(TEST).template_key)
          == ("run_tests", None), wf.stage(TEST))
    check("pr runs the merge handler with no prompt",
          (wf.stage(PR).handler, wf.stage(PR).template_key)
          == ("open_pr", None), wf.stage(PR))
    check("done has no handler", wf.stage(DONE).handler == "", wf.stage(DONE))
    check("done has no template", wf.stage(DONE).template_key is None)
    check("self-review is the optional stage", wf.stage(REVIEW).optional is True)
    check("no other stage is optional",
          [k for k, s in wf.stages.items() if s.optional] == [REVIEW],
          [k for k, s in wf.stages.items() if s.optional])
    check("every stage the default graph builds is enabled",
          all(s.enabled for s in wf.stages.values()))


def test_default_graph_edges() -> None:
    wf = default_workflow()
    check("default edges are today's transitions",
          _edges(wf) == [
              (IMPLEMENT, PASS, TEST),
              (IMPLEMENT, FAIL, FIX),
              (TEST, PASS, REVIEW),
              (TEST, FAIL, FIX),
              (FIX, PASS, TEST),
              (FIX, FAIL, FIX),
              (REVIEW, PASS, PR),
              (REVIEW, FAIL, FIX),
              (PR, PASS, DONE),
              (PR, FAIL, FIX),
          ], _edges(wf))
    check("every non-terminal stage has both outcomes",
          all({e.outcome for e in wf.edges if e.source == key} == {PASS, FAIL}
              for key in wf.stages if key != DONE))
    check("only the terminal has no outgoing edge",
          [key for key in wf.stages if not any(e.source == key for e in wf.edges)]
          == [DONE])
    check("every failed gate routes to fix",
          sorted({e.source for e in wf.edges if e.outcome == FAIL})
          == sorted([IMPLEMENT, TEST, REVIEW, PR, FIX]))


def test_default_graph_validates() -> None:
    check("default graph validates", default_workflow().validate() is None)
    check("review-disabled graph validates",
          default_workflow(self_review=False).validate() is None)


# ---------------------------------------------------------------------------
# next_stage answers the runner's "what now?" question for every stage
# ---------------------------------------------------------------------------

def test_next_stage_covers_every_case() -> None:
    wf = default_workflow()
    expected: dict[tuple[str, str], str | None] = {
        (IMPLEMENT, PASS): TEST,
        (IMPLEMENT, FAIL): FIX,
        (TEST, PASS): REVIEW,
        (TEST, FAIL): FIX,
        (REVIEW, PASS): PR,
        (REVIEW, FAIL): FIX,
        (PR, PASS): DONE,
        (PR, FAIL): FIX,
        (FIX, PASS): TEST,
        (FIX, FAIL): FIX,
        (DONE, PASS): None,
        (DONE, FAIL): None,
    }
    for (key, outcome), target in expected.items():
        got = wf.next_stage(key, outcome)
        if target is None:
            check(f"{key} {outcome} ends the task", got is None, got)
        else:
            check(f"{key} {outcome} goes to {target}",
                  got is not None and got.key == target, got)


def test_next_stage_rejects_what_the_graph_cannot_answer() -> None:
    wf = default_workflow()
    for bad_call, needle in (
        (("nope", PASS), "nope"),
        (("nope", FAIL), "nope"),
    ):
        try:
            wf.next_stage(*bad_call)
        except SlopChurnerError as exc:
            check("next_stage rejects an unknown stage", needle in str(exc), exc)
        else:
            raise AssertionError(f"next_stage accepted unknown stage {bad_call}")
    try:
        wf.next_stage(TEST, "maybe")
    except SlopChurnerError as exc:
        check("next_stage rejects an unknown outcome", "maybe" in str(exc), exc)
        check("unknown outcome names the two real ones",
              PASS in str(exc) and FAIL in str(exc), exc)
    else:
        raise AssertionError("next_stage accepted an unknown outcome")

    try:
        wf.stage("nope")
    except SlopChurnerError as exc:
        check("stage() rejects an unknown key", "nope" in str(exc), exc)
    else:
        raise AssertionError("stage() accepted an unknown key")


def test_stage_accessor_returns_the_same_object() -> None:
    wf = default_workflow()
    check("stage() returns the graph's own stage", wf.stage(TEST) is wf.stages[TEST])
    try:
        wf.successors("nope")
    except SlopChurnerError as exc:
        check("successors() names the unknown key", "nope" in str(exc), exc)
    else:
        raise AssertionError("successors() accepted an unknown key")
    try:
        wf.predecessors("nope")
    except SlopChurnerError as exc:
        check("predecessors() names the unknown key", "nope" in str(exc), exc)
    else:
        raise AssertionError("predecessors() accepted an unknown key")


# ---------------------------------------------------------------------------
# Turning the optional self-review off
# ---------------------------------------------------------------------------

def test_review_disabled_leaves_review_out_entirely() -> None:
    wf = default_workflow(self_review=False)
    check("review stage is absent", REVIEW not in wf.stages, set(wf.stages))
    check("review-disabled keys", set(wf.stages)
          == {IMPLEMENT, TEST, PR, FIX, DONE}, set(wf.stages))
    check("test passes straight to the PR stage",
          wf.next_stage(TEST, PASS).key == PR, wf.next_stage(TEST, PASS))
    check("no edge mentions review",
          not any(REVIEW in (e.source, e.target) for e in wf.edges), _edges(wf))
    check("review-disabled edges", _edges(wf) == [
        (IMPLEMENT, PASS, TEST),
        (IMPLEMENT, FAIL, FIX),
        (TEST, PASS, PR),
        (TEST, FAIL, FIX),
        (FIX, PASS, TEST),
        (FIX, FAIL, FIX),
        (PR, PASS, DONE),
        (PR, FAIL, FIX),
    ], _edges(wf))
    check("test still fails to fix", wf.next_stage(TEST, FAIL).key == FIX)
    check("review-disabled traversal",
          _keys(wf.stages_in_order()) == [IMPLEMENT, TEST, FIX, PR, DONE],
          _keys(wf.stages_in_order()))
    check("review is optional in the enabled variant",
          default_workflow().stage(REVIEW).optional is True)


# ---------------------------------------------------------------------------
# Traversal
# ---------------------------------------------------------------------------

def test_successors_and_predecessors() -> None:
    wf = default_workflow()
    check("implement leads to test and fix",
          _keys(wf.successors(IMPLEMENT)) == [TEST, FIX],
          _keys(wf.successors(IMPLEMENT)))
    check("test leads to review then fix",
          _keys(wf.successors(TEST)) == [REVIEW, FIX], _keys(wf.successors(TEST)))
    check("review leads to pr then fix",
          _keys(wf.successors(REVIEW)) == [PR, FIX], _keys(wf.successors(REVIEW)))
    check("pr leads to done then fix",
          _keys(wf.successors(PR)) == [DONE, FIX], _keys(wf.successors(PR)))
    check("fix leads to test then itself",
          _keys(wf.successors(FIX)) == [TEST, FIX], _keys(wf.successors(FIX)))
    check("done leads nowhere", wf.successors(DONE) == [])
    check("test is led to by implement and fix",
          _keys(wf.predecessors(TEST)) == [IMPLEMENT, FIX],
          _keys(wf.predecessors(TEST)))
    check("every failure leads to fix",
          _keys(wf.predecessors(FIX)) == [IMPLEMENT, TEST, FIX, REVIEW, PR],
          _keys(wf.predecessors(FIX)))
    check("pr is led to by review", _keys(wf.predecessors(PR)) == [REVIEW])
    check("done is led to by pr", _keys(wf.predecessors(DONE)) == [PR])
    check("implement starts alone", wf.predecessors(IMPLEMENT) == [])
    check("successors and predecessors are stages",
          all(isinstance(s, Stage) for s in wf.successors(TEST) + wf.predecessors(FIX)))


def test_stages_in_order_is_bfs_and_deterministic() -> None:
    wf = default_workflow()
    order = _keys(wf.stages_in_order())
    # BFS from implement: its two outcomes (test, fix) come first, then what
    # those reach. Deterministic because edges are walked in declaration order.
    check("traversal is BFS from entry",
          order == [IMPLEMENT, TEST, FIX, REVIEW, PR, DONE], order)
    check("traversal covers every stage", set(order) == set(wf.stages), order)
    check("traversal is stable", _keys(wf.stages_in_order()) == order)
    check("traversal of a rebuilt graph matches",
          _keys(_graph().stages_in_order()) == order)
    check("entry leads the traversal", order[0] == wf.entry, order)


# ---------------------------------------------------------------------------
# JSON round-trip (what state.json / the DB will store)
# ---------------------------------------------------------------------------

def test_to_dict_from_dict_round_trip() -> None:
    for self_review in (True, False):
        wf = default_workflow(self_review=self_review)
        payload = wf.to_dict()
        text = json.dumps(payload)
        restored = Workflow.from_dict(json.loads(text))
        check(f"round-trip is equal (self_review={self_review})", restored == wf,
              payload)
        check(f"round-trip keeps stage keys (self_review={self_review})",
              list(restored.stages) == list(wf.stages), list(restored.stages))
        check(f"round-trip keeps edge order (self_review={self_review})",
              _edges(restored) == _edges(wf), _edges(restored))
        check(f"round-trip keeps entry and terminal (self_review={self_review})",
              (restored.entry, restored.terminal) == (wf.entry, wf.terminal))
        check(f"round-tripped graph validates (self_review={self_review})",
              restored.validate() is None)
        check(f"round-trip is stable (self_review={self_review})",
              restored.to_dict() == payload)
        for key, stage in wf.stages.items():
            back = restored.stage(key)
            check(f"round-trip keeps stage fields ({key})",
                  (back.label, back.handler, back.template_key, back.optional,
                   back.enabled) == (stage.label, stage.handler, stage.template_key,
                                     stage.optional, stage.enabled), back)


def test_to_dict_is_json_safe_and_shape_is_stable() -> None:
    payload = default_workflow().to_dict()
    check("payload is JSON-serialisable", isinstance(json.dumps(payload), str))
    check("payload keys", set(payload) == {"entry", "terminal", "stages", "edges"},
          set(payload))
    check("stages serialise as a mapping", isinstance(payload["stages"], dict))
    check("edges serialise as a list", isinstance(payload["edges"], list))
    check("edge entries are source/outcome/target",
          all(set(e) == {"source", "outcome", "target"} for e in payload["edges"]),
          payload["edges"])
    check("stage entries carry every field",
          all(set(s) == {"key", "label", "handler", "template_key", "optional",
                         "enabled"} for s in payload["stages"].values()),
          list(payload["stages"].values()))
    stage = Stage("lint", "Lint", "run_cmd", None, optional=True, enabled=False)
    check("Stage round-trips on its own", Stage.from_dict(stage.to_dict()) == stage)
    edge = Edge(TEST, FAIL, FIX)
    check("Edge round-trips on its own", Edge.from_dict(edge.to_dict()) == edge)
    check("Stage defaults are enabled and template-less",
          Stage("x", "X", "h") == Stage("x", "X", "h", None, False, True))


# ---------------------------------------------------------------------------
# validate(): the guard that keeps the pipeline runnable
# ---------------------------------------------------------------------------

def test_validate_rejects_an_unknown_target() -> None:
    wf = _graph()
    wf.edges = [Edge(e.source, e.outcome, "deploy" if (e.source, e.outcome)
                     == (REVIEW, PASS) else e.target) for e in wf.edges]
    expect_error("unknown target rejected", wf, "deploy", "target")

    wf2 = _graph()
    wf2.edges = [Edge("audit", e.outcome, e.target) if (e.source, e.outcome)
                 == (REVIEW, PASS) else e for e in wf2.edges]
    expect_error("unknown source rejected", wf2, "audit", "source")


def test_validate_rejects_a_missing_fail_edge() -> None:
    wf = _graph()
    wf.edges = [e for e in wf.edges if (e.source, e.outcome) != (TEST, FAIL)]
    expect_error("missing fail edge rejected", wf, TEST, FAIL)

    wf2 = _graph()
    wf2.edges = [e for e in wf2.edges if (e.source, e.outcome) != (REVIEW, FAIL)]
    expect_error("gate without a failure path rejected", wf2, REVIEW, FAIL)


def test_validate_rejects_a_missing_pass_edge() -> None:
    wf = _graph()
    wf.edges = [e for e in wf.edges if (e.source, e.outcome) != (TEST, PASS)]
    expect_error("missing pass edge rejected", wf, TEST, PASS)


def test_validate_rejects_an_unreachable_stage() -> None:
    wf = _graph()
    wf.stages["lint"] = Stage("lint", "Lint", "run_cmd")
    # Reachable-looking edges, but nothing leads to 'lint' — the graph has a
    # stage no run will ever execute.
    wf.edges += [Edge("lint", PASS, TEST), Edge("lint", FAIL, FIX)]
    expect_error("unreachable stage rejected", wf, "lint", "unreachable")


def test_validate_rejects_a_cycle_that_bypasses_fix() -> None:
    wf = _graph()
    # A rejected review re-runs the tests instead of fixing: test -> review ->
    # test spins forever with no repair stage in it.
    wf.edges = [Edge(REVIEW, FAIL, TEST) if (e.source, e.outcome) == (REVIEW, FAIL)
                else e for e in wf.edges]
    expect_error("cycle bypassing fix rejected", wf, FIX, "cycle")

    wf2 = _graph()
    wf2.edges += [Edge(DONE, PASS, TEST)]
    expect_error("terminal cycle rejected", wf2, FIX, "cycle")

    wf3 = _graph()
    wf3.edges += [Edge(TEST, FAIL, TEST)]
    wf3.edges = [e for e in wf3.edges if (e.source, e.outcome) != (TEST, FAIL)] + [
        Edge(TEST, FAIL, TEST)]
    expect_error("self-cycle rejected", wf3, FIX, "cycle")


def test_validate_allows_the_cycles_the_fix_loop_forms() -> None:
    # test -> fix -> test, review -> fix -> test and fix -> fix all pass through
    # fix, which is the one stage the pipeline is allowed to repeat.
    wf = default_workflow()
    check("fix cycle is accepted", wf.validate() is None)
    check("fix self-loop is accepted",
          (wf.next_stage(FIX, FAIL).key, wf.next_stage(FIX, PASS).key) == (FIX, TEST))

    wf2 = _graph()
    wf2.edges = [Edge(FIX, FAIL, IMPLEMENT) if (e.source, e.outcome) == (FIX, FAIL)
                 else e for e in wf2.edges]
    check("implement -> fix -> implement is accepted", wf2.validate() is None,
          _edges(wf2))


def test_validate_rejects_a_missing_entry_or_terminal() -> None:
    wf = _graph()
    wf.entry = "kickoff"
    expect_error("missing entry rejected", wf, "kickoff", "entry")

    wf2 = _graph()
    wf2.terminal = "finished"
    expect_error("missing terminal rejected", wf2, "finished", "terminal")

    wf3 = _graph()
    wf3.stages = {}
    wf3.edges = []
    expect_error("empty graph rejected", wf3, "no stages")


def test_validate_rejects_an_unusable_edge_or_stage_key() -> None:
    wf = _graph()
    wf.edges = [Edge(TEST, "retry", FIX) if (e.source, e.outcome) == (TEST, FAIL)
                else e for e in wf.edges]
    expect_error("unknown outcome rejected", wf, "retry", "outcome")

    wf2 = _graph()
    wf2.stages[REVIEW] = Stage("self-review", "Self-review", "run_agent", REVIEW)
    expect_error("mismatched stage key rejected", wf2, REVIEW, "self-review")


def test_a_valid_custom_graph_is_accepted() -> None:
    """The graph is data: a reshuffled pipeline validates as long as it is sound."""
    stages = {
        IMPLEMENT: Stage(IMPLEMENT, "Implement", "run_agent", IMPLEMENT),
        TEST: Stage(TEST, "Tests", "run_tests", None),
        REVIEW: Stage(REVIEW, "Self-review", "run_agent", REVIEW, optional=True),
        PR: Stage(PR, "PR merge", "open_pr", None),
        FIX: Stage(FIX, "Fix", "run_agent", FIX),
        DONE: Stage(DONE, "Done", "", None),
    }
    # Review before the test gate, and the PR stage fixing straight back to
    # implement: reshuffled, still fix-guarded, so validate() accepts it.
    wf = Workflow(
        stages=stages,
        edges=[
            Edge(IMPLEMENT, PASS, REVIEW),
            Edge(IMPLEMENT, FAIL, FIX),
            Edge(REVIEW, PASS, TEST),
            Edge(REVIEW, FAIL, FIX),
            Edge(TEST, PASS, PR),
            Edge(TEST, FAIL, FIX),
            Edge(PR, PASS, DONE),
            Edge(PR, FAIL, FIX),
            Edge(FIX, PASS, IMPLEMENT),
            Edge(FIX, FAIL, FIX),
        ],
        entry=IMPLEMENT,
        terminal=DONE,
    )
    check("reshuffled graph validates", wf.validate() is None, _edges(wf))
    check("reshuffled traversal", _keys(wf.stages_in_order())
          == [IMPLEMENT, REVIEW, FIX, TEST, PR, DONE], _keys(wf.stages_in_order()))
    check("reshuffled next_stage", wf.next_stage(REVIEW, PASS).key == TEST)


# ---------------------------------------------------------------------------
# The graph stays plumbing: pure, and named after the handlers that exist
# ---------------------------------------------------------------------------

def test_module_is_pure() -> None:
    """workflow.py imports nothing from runner/engine and touches no git/IO."""
    from slop_churner import workflow

    src = Path(workflow.__file__).read_text()
    imported = [
        line.split()[1]
        for line in src.splitlines()
        if line.startswith("import ") or line.startswith("from ")
    ]
    check("workflow imports only graph plumbing",
          set(imported) <= {"__future__", "collections", "dataclasses", "typing",
                            ".errors"}, imported)


def test_default_handlers_are_the_ones_runner_exposes() -> None:
    from slop_churner import runner

    for stage in default_workflow().stages.values():
        if stage.handler:
            check(f"runner exposes {stage.handler}",
                  callable(getattr(runner, stage.handler, None)), stage)
    check("done names no handler", default_workflow().stage(DONE).handler == "")


def test_default_templates_are_the_ones_prompts_exposes() -> None:
    from slop_churner import prompts

    for stage in default_workflow().stages.values():
        if stage.template_key:
            check(f"prompts exposes {stage.template_key}_prompt",
                  callable(getattr(prompts, f"{stage.template_key}_prompt", None)),
                  stage)
        else:
            check(f"{stage.key} sends no prompt template", stage.template_key is None)


# ---------------------------------------------------------------------------


def main() -> int:
    for fn in (
        test_default_graph_shape,
        test_default_graph_edges,
        test_default_graph_validates,
        test_next_stage_covers_every_case,
        test_next_stage_rejects_what_the_graph_cannot_answer,
        test_stage_accessor_returns_the_same_object,
        test_review_disabled_leaves_review_out_entirely,
        test_successors_and_predecessors,
        test_stages_in_order_is_bfs_and_deterministic,
        test_to_dict_from_dict_round_trip,
        test_to_dict_is_json_safe_and_shape_is_stable,
        test_validate_rejects_an_unknown_target,
        test_validate_rejects_a_missing_fail_edge,
        test_validate_rejects_a_missing_pass_edge,
        test_validate_rejects_an_unreachable_stage,
        test_validate_rejects_a_cycle_that_bypasses_fix,
        test_validate_allows_the_cycles_the_fix_loop_forms,
        test_validate_rejects_a_missing_entry_or_terminal,
        test_validate_rejects_an_unusable_edge_or_stage_key,
        test_a_valid_custom_graph_is_accepted,
        test_module_is_pure,
        test_default_handlers_are_the_ones_runner_exposes,
        test_default_templates_are_the_ones_prompts_exposes,
    ):
        fn()
    print("\nWORKFLOW TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
