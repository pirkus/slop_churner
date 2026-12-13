"""Offline tests for slop_churner.workflow: the validated per-task stage graph.

Everything here is hermetic — plain dataclasses in, ``SlopChurnerError`` out. No
agent binary, no git, no network, no I/O (beyond reading the module's own source
for the purity/import checks).

What is covered:

* the default graph's shape: stages, labels, handlers, prompt templates and the
  exact eight-edge set that reproduces today's implement → test → review → PR
  loop (with ``implement``/``fix`` failure owned by the runner's iteration loop
  rather than by an edge, which is what the loop actually looks like);
* ``next_stage`` for every pass/fail case, including the ``None`` answers that
  mean "no transition": at the terminal, and at the two stages an iteration
  starts from (whose failure the runner retries through its own loop);
* the review-disabled variant: no ``review`` stage at all, ``test --pass--> pr``;
* ``successors`` / ``predecessors`` / ``stages_in_order`` (BFS, deterministic), and
  the ``gates()`` / ``iteration_starts()`` split that says which stages have to be
  able to fail;
* the per-stage thinking level: ``THINKING_LEVELS`` is the vocabulary ``pi
  --thinking`` accepts, ``DEFAULT_THINKING`` (``low``) is what every stage of
  ``default_workflow`` carries, ``normalize_thinking`` reads a level (``None`` or
  blank → default, unknown → ``SlopChurnerError`` naming the allowed ones),
  ``default_workflow(thinking=…)`` seeds it everywhere, and a stage dict that
  predates the field loads at the default;
* ``to_dict`` / ``from_dict`` round-trip equality through real JSON, which is
  what a persisted workflow in state.json or the DB depends on;
* ``validate()`` accepting both default graphs and rejecting: an unknown edge
  target, a missing ``fail`` edge at *every* gate of both graphs, a missing
  ``pass`` edge, a stage with no way onward, an unreachable stage, a missing entry
  or terminal, an unknown outcome, a cycle that bypasses ``fix``, and a stage
  whose thinking level is outside ``THINKING_LEVELS`` — while accepting the cycles
  the fix loop is allowed to form and every level in the vocabulary;
* the prose that lists the graph agreeing with the graph itself — the edges
  ``default_workflow`` spells out and the order ``stages_in_order`` names;
* the graph's plumbing stays pure and its handler/template names are the ones
  ``runner`` and ``prompts`` really expose.

Run:  python3 -m pytest -q tests/workflow_test.py
      python3 tests/workflow_test.py
"""
from __future__ import annotations

import inspect
import json
import re
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.workflow import (  # noqa: E402
    DEFAULT_THINKING,
    DONE,
    FAIL,
    FIX,
    IMPLEMENT,
    OUTCOMES,
    PASS,
    PR,
    REVIEW,
    TEST,
    THINKING_LEVELS,
    Edge,
    Stage,
    Workflow,
    default_workflow,
    normalize_thinking,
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


def _doc_edges(doc: str) -> list[tuple[str, str, str]]:
    """``source --outcome--> target`` transitions a docstring spells out."""
    return [
        (source, outcome, target)
        for source, outcome, target in re.findall(
            r"(\w+)\s+--(pass|fail)-->\s*(\w+)", doc
        )
    ]


def _levels(wf: Workflow) -> dict[str, str]:
    """``stage_key -> thinking level``, for comparing a whole graph's levels."""
    return {key: stage.thinking for key, stage in wf.stages.items()}


def _raised(action: Callable[[], object]) -> str:
    """The message ``action()`` raises as ``SlopChurnerError``, or '' if it raises nothing."""
    try:
        action()
    except SlopChurnerError as exc:
        return str(exc)
    return ""


def _bad_level_graph(*, self_review: bool = True) -> Workflow:
    """A default graph with one stage whose thinking level is nonsense."""
    wf = _graph(self_review=self_review)
    wf.stage(PR).thinking = "whenever"
    return wf


def _error_message(wf: Workflow) -> str:
    """The message validate() raises for ``wf``, or '' when it accepts it."""
    try:
        wf.validate()
    except SlopChurnerError as exc:
        return str(exc)
    return ""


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
    check("every stage the default graph builds asks for the default thinking level",
          _levels(wf) == dict.fromkeys(wf.stages, DEFAULT_THINKING), _levels(wf))


def test_default_graph_edges() -> None:
    wf = default_workflow()
    check("default edges are the pipeline's own eight transitions",
          _edges(wf) == [
              (IMPLEMENT, PASS, TEST),
              (TEST, PASS, REVIEW),
              (TEST, FAIL, FIX),
              (REVIEW, PASS, PR),
              (REVIEW, FAIL, FIX),
              (PR, FAIL, FIX),
              (PR, PASS, DONE),
              (FIX, PASS, TEST),
          ], _edges(wf))
    check("the default loop is 6 stages / 8 edges",
          (len(wf.stages), len(wf.edges)) == (6, 8),
          (len(wf.stages), len(wf.edges)))
    check("every gate has both outcomes",
          all({e.outcome for e in wf.edges if e.source == key} == {PASS, FAIL}
              for key in (TEST, REVIEW, PR)),
          {key: sorted(e.outcome for e in wf.edges if e.source == key)
           for key in wf.stages})
    check("the two stages an iteration starts from have a pass edge only",
          [key for key in wf.stages
           if key != DONE
           and {e.outcome for e in wf.edges if e.source == key} == {PASS}]
          == [IMPLEMENT, FIX],
          {key: sorted(e.outcome for e in wf.edges if e.source == key)
           for key in wf.stages})
    check("only the terminal has no outgoing edge",
          [key for key in wf.stages if not any(e.source == key for e in wf.edges)]
          == [DONE])
    check("every failed gate routes to fix",
          sorted({e.source for e in wf.edges if e.outcome == FAIL})
          == sorted([TEST, REVIEW, PR]),
          [e.source for e in wf.edges if e.outcome == FAIL])
    check("every failure leads to fix and nowhere else",
          {e.target for e in wf.edges if e.outcome == FAIL} == {FIX},
          [str(e) for e in wf.edges if e.outcome == FAIL])


def test_gates_and_iteration_starts_split_the_stages() -> None:
    """validate()'s outcome rule reads the graph through gates()/iteration_starts()."""
    for self_review in (True, False):
        wf = default_workflow(self_review=self_review)
        expected_gates = [TEST, REVIEW, PR] if self_review else [TEST, PR]
        check(f"iteration_starts is entry then fix (self_review={self_review})",
              wf.iteration_starts() == [IMPLEMENT, FIX], wf.iteration_starts())
        check(f"gates are the stages that decide inside an iteration "
              f"(self_review={self_review})",
              _keys(wf.gates()) == expected_gates, _keys(wf.gates()))
        check(f"the two sets plus the terminal cover every stage "
              f"(self_review={self_review})",
              sorted(wf.iteration_starts() + _keys(wf.gates()) + [DONE])
              == sorted(wf.stages),
              (wf.iteration_starts(), _keys(wf.gates())))
        check(f"no gate is a start stage or the terminal (self_review={self_review})",
              not (set(_keys(wf.gates())) & set(wf.iteration_starts() + [DONE])),
              _keys(wf.gates()))
        check(f"every gate has both outcomes in the graph it is validated against "
              f"(self_review={self_review})",
              all({e.outcome for e in wf.edges if e.source == key} == {PASS, FAIL}
                  for key in _keys(wf.gates())),
              {key: sorted(e.outcome for e in wf.edges if e.source == key)
               for key in wf.stages})

    # A graph with no fix stage at all: only the entry owns its retry.
    no_fix = Workflow(
        stages={
            IMPLEMENT: Stage(IMPLEMENT, "Implement", "run_agent", IMPLEMENT),
            TEST: Stage(TEST, "Tests", "run_tests", None),
            PR: Stage(PR, "PR merge", "open_pr", None),
            DONE: Stage(DONE, "Done", "", None),
        },
        edges=[
            Edge(IMPLEMENT, PASS, TEST),
            Edge(TEST, PASS, PR),
            Edge(TEST, FAIL, DONE),
            Edge(PR, PASS, DONE),
            Edge(PR, FAIL, DONE),
        ],
        entry=IMPLEMENT,
        terminal=DONE,
    )
    check("a fix-less graph validates", no_fix.validate() is None, _edges(no_fix))
    check("iteration_starts omits a fix the graph does not have",
          no_fix.iteration_starts() == [IMPLEMENT], no_fix.iteration_starts())
    check("a fix-less graph still holds its gates to both outcomes",
          _keys(no_fix.gates()) == [TEST, PR], _keys(no_fix.gates()))


def test_docs_describe_the_graph_they_build() -> None:
    """A docstring describing an earlier draft of the graph is a bug, not cosmetics.

    ``validate()``'s outcome rule and ``next_stage``'s ``None`` answers are the
    kind of thing a reader learns from the prose, so the two lists the module
    states outright — ``default_workflow``'s edges and ``stages_in_order``'s
    traversal order — are checked against the graph they claim to describe.
    """
    default = default_workflow()
    disabled = default_workflow(self_review=False)
    default_edges, disabled_edges = _edges(default), _edges(disabled)

    doc = inspect.getdoc(default_workflow) or ""
    documented = _doc_edges(doc)
    check("default_workflow() documents every edge of the default graph",
          all(edge in documented for edge in default_edges),
          (documented, default_edges))
    check("default_workflow() documents the review-disabled substitute edge",
          (TEST, PASS, PR) in documented, documented)
    check("default_workflow() documents no edge neither graph has",
          all(edge in default_edges or edge in disabled_edges for edge in documented),
          (documented, default_edges, disabled_edges))

    orders = [
        tuple(_keys(default.stages_in_order())),
        tuple(_keys(disabled.stages_in_order())),
    ]
    order_doc = inspect.getdoc(Workflow.stages_in_order) or ""
    keys = set(default.stages)
    listed = [
        tuple(run.split(", "))
        for run in re.findall(r"\w+(?:,\s*\w+)+", " ".join(order_doc.split()))
        if all(word in keys for word in run.split(", "))
    ]
    check("stages_in_order() names the order the default graph produces",
          orders[0] in listed, (listed, orders))
    check("stages_in_order() names no order a graph does not produce",
          all(order in orders for order in listed), (listed, orders))

    from slop_churner import workflow as workflow_module

    module_doc = inspect.getdoc(workflow_module) or ""
    check("module docstring spells out only edges the two graphs actually have",
          all(edge in default_edges or edge in disabled_edges
              for edge in _doc_edges(module_doc)),
          (_doc_edges(module_doc), default_edges, disabled_edges))
    check("module docstring gives the start stages no fail edge",
          not any(edge[0] in (IMPLEMENT, FIX) and edge[1] == FAIL
                  for edge in _doc_edges(module_doc)),
          _doc_edges(module_doc))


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
        (IMPLEMENT, FAIL): None,
        (TEST, PASS): REVIEW,
        (TEST, FAIL): FIX,
        (REVIEW, PASS): PR,
        (REVIEW, FAIL): FIX,
        (PR, PASS): DONE,
        (PR, FAIL): FIX,
        (FIX, PASS): TEST,
        (FIX, FAIL): None,
        (DONE, PASS): None,
        (DONE, FAIL): None,
    }
    for (key, outcome), target in expected.items():
        got = wf.next_stage(key, outcome)
        if target is None:
            check(f"{key} {outcome} has no edge", got is None, got)
        else:
            check(f"{key} {outcome} goes to {target}",
                  got is not None and got.key == target, got)
    check("a green pr ends the task", wf.next_stage(PR, PASS).key == DONE)
    check("done answers no outcome with a stage",
          all(wf.next_stage(DONE, outcome) is None for outcome in OUTCOMES))


def test_the_two_start_stages_fail_through_the_loop_not_an_edge() -> None:
    """``implement`` and ``fix`` need no fail edge, and validate() accepts that.

    An iteration in ``runner.run_task`` begins at implement, or at fix when the
    previous iteration failed; a hard failure (missing agent binary, timeout) at
    either one ends the iteration and re-opens it at fix, bounded by
    ``max_iterations``. That retry is the runner's, not a transition, so the
    default graph carries no edge for it and ``next_stage`` answers ``None`` —
    which is why the pipeline's own eight edges are eight.
    """
    wf = default_workflow()
    check("implement failure is the loop's retry (no edge)",
          wf.next_stage(IMPLEMENT, FAIL) is None, wf.next_stage(IMPLEMENT, FAIL))
    check("fix failure is the loop's retry (no edge)",
          wf.next_stage(FIX, FAIL) is None, wf.next_stage(FIX, FAIL))
    check("the graph that leaves them out still validates", wf.validate() is None,
          _edges(wf))
    for self_review in (True, False):
        graph = default_workflow(self_review=self_review)
        for key in graph.iteration_starts():
            check(f"{key} is not a gate, so a fail edge is not required "
                  f"(self_review={self_review})",
                  key not in _keys(graph.gates())
                  and graph.validate() is None
                  and graph.next_stage(key, FAIL) is None,
                  (key, _keys(graph.gates())))
    # The rule is a floor, not a cap: a graph that routes them does validate.
    wf2 = _graph()
    wf2.edges += [Edge(IMPLEMENT, FAIL, FIX), Edge(FIX, FAIL, FIX)]
    check("routing implement/fix failures through edges is accepted",
          wf2.validate() is None, _edges(wf2))
    check("a graph that routes them answers them too",
          (wf2.next_stage(IMPLEMENT, FAIL).key, wf2.next_stage(FIX, FAIL).key)
          == (FIX, FIX), _edges(wf2))
    # Gates are held to the stricter half of the rule.
    broken = _graph()
    broken.edges = [e for e in broken.edges if (e.source, e.outcome) != (PR, FAIL)]
    expect_error("gate 'pr' without a failure path rejected", broken, PR, FAIL)
    check("the rejection names the exception, so a caller can read the rule off it",
          IMPLEMENT in str(_error_message(broken))
          and FIX in str(_error_message(broken)), _error_message(broken))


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
    check("review-disabled edges",
          _edges(wf) == [
              (IMPLEMENT, PASS, TEST),
              (TEST, PASS, PR),
              (TEST, FAIL, FIX),
              (PR, FAIL, FIX),
              (PR, PASS, DONE),
              (FIX, PASS, TEST),
          ], _edges(wf))
    check("review-disabled graph is 5 stages / 6 edges",
          (len(wf.stages), len(wf.edges)) == (5, 6),
          (len(wf.stages), len(wf.edges)))
    check("test still fails to fix", wf.next_stage(TEST, FAIL).key == FIX)
    check("review-disabled traversal",
          _keys(wf.stages_in_order()) == [IMPLEMENT, TEST, PR, FIX, DONE],
          _keys(wf.stages_in_order()))
    check("review is optional in the enabled variant",
          default_workflow().stage(REVIEW).optional is True)


# ---------------------------------------------------------------------------
# Traversal
# ---------------------------------------------------------------------------

def test_successors_and_predecessors() -> None:
    wf = default_workflow()
    check("implement leads to test", _keys(wf.successors(IMPLEMENT)) == [TEST],
          _keys(wf.successors(IMPLEMENT)))
    check("test leads to review then fix",
          _keys(wf.successors(TEST)) == [REVIEW, FIX], _keys(wf.successors(TEST)))
    check("review leads to pr then fix",
          _keys(wf.successors(REVIEW)) == [PR, FIX], _keys(wf.successors(REVIEW)))
    check("pr leads to fix then done",
          _keys(wf.successors(PR)) == [FIX, DONE], _keys(wf.successors(PR)))
    check("fix leads back to test", _keys(wf.successors(FIX)) == [TEST],
          _keys(wf.successors(FIX)))
    check("done leads nowhere", wf.successors(DONE) == [])
    check("test is led to by implement and fix",
          _keys(wf.predecessors(TEST)) == [IMPLEMENT, FIX],
          _keys(wf.predecessors(TEST)))
    check("every failure leads to fix",
          _keys(wf.predecessors(FIX)) == [TEST, REVIEW, PR],
          _keys(wf.predecessors(FIX)))
    check("pr is led to by review", _keys(wf.predecessors(PR)) == [REVIEW],
          _keys(wf.predecessors(PR)))
    check("done is led to by pr", _keys(wf.predecessors(DONE)) == [PR])
    check("implement starts alone", wf.predecessors(IMPLEMENT) == [])
    check("successors and predecessors are stages",
          all(isinstance(s, Stage) for s in wf.successors(TEST) + wf.predecessors(FIX)))


def test_stages_in_order_is_bfs_and_deterministic() -> None:
    wf = default_workflow()
    order = _keys(wf.stages_in_order())
    # BFS from implement: test (its only successor), then test's own successors
    # (review, fix), then what those reach. Deterministic because edges are
    # walked in declaration order.
    check("traversal is BFS from entry",
          order == [IMPLEMENT, TEST, REVIEW, FIX, PR, DONE], order)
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
                   back.enabled, back.thinking)
                  == (stage.label, stage.handler, stage.template_key,
                      stage.optional, stage.enabled, stage.thinking), back)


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
                         "enabled", "thinking"} for s in payload["stages"].values()),
          list(payload["stages"].values()))
    check("a stage serialises its fields in the order it declares them",
          [list(s) for s in payload["stages"].values()]
          == [["key", "label", "handler", "template_key", "optional", "enabled",
               "thinking"]] * len(payload["stages"]),
          [list(s) for s in payload["stages"].values()])
    stage = Stage("lint", "Lint", "run_cmd", None, optional=True, enabled=False,
                  thinking="medium")
    check("Stage round-trips on its own", Stage.from_dict(stage.to_dict()) == stage)
    check("to_dict carries the level as written",
          stage.to_dict()["thinking"] == "medium", stage.to_dict())
    check("from_dict reads that level back",
          Stage.from_dict(stage.to_dict()).thinking == "medium",
          Stage.from_dict(stage.to_dict()))
    edge = Edge(TEST, FAIL, FIX)
    check("Edge round-trips on its own", Edge.from_dict(edge.to_dict()) == edge)
    check("Stage defaults are enabled and template-less",
          Stage("x", "X", "h") == Stage("x", "X", "h", None, False, True))
    check("Stage defaults to the default thinking level too",
          Stage("x", "X", "h").thinking == DEFAULT_THINKING
          and Stage("x", "X", "h") == Stage("x", "X", "h", None, False, True,
                                            DEFAULT_THINKING),
          Stage("x", "X", "h"))


# ---------------------------------------------------------------------------
# How hard each stage thinks
# ---------------------------------------------------------------------------

def test_thinking_levels_are_the_ones_pi_accepts() -> None:
    check("THINKING_LEVELS is pi's own vocabulary",
          THINKING_LEVELS == ("off", "minimal", "low", "medium", "high",
                              "xhigh", "max"), THINKING_LEVELS)
    check("THINKING_LEVELS is a tuple of strings",
          isinstance(THINKING_LEVELS, tuple)
          and all(isinstance(level, str) for level in THINKING_LEVELS),
          THINKING_LEVELS)
    check("no level is listed twice",
          len(set(THINKING_LEVELS)) == len(THINKING_LEVELS), THINKING_LEVELS)
    check("the default is one of the levels",
          DEFAULT_THINKING in THINKING_LEVELS, DEFAULT_THINKING)
    check("the default is 'low'", DEFAULT_THINKING == "low", DEFAULT_THINKING)
    check("every level reads back as itself",
          [normalize_thinking(level) for level in THINKING_LEVELS]
          == list(THINKING_LEVELS),
          [normalize_thinking(level) for level in THINKING_LEVELS])


def test_normalize_thinking_is_the_one_place_a_level_is_read() -> None:
    for blank, name in ((None, "None"), ("", "an empty string"), ("   ", "blanks"),
                        ("\n\t ", "whitespace only")):
        check(f"{name} means the default",
              normalize_thinking(blank) == DEFAULT_THINKING, blank)
    for written, wanted in (("low", "low"), ("HIGH", "high"), ("  high  ", "high"),
                            ("Off", "off"), ("XHigh", "xhigh"), (" MAX ", "max"),
                            ("Minimal", "minimal"), ("medium", "medium")):
        check(f"'{written}' reads as '{wanted}'",
              normalize_thinking(written) == wanted, written)
    for bad in ("turbo", "ultra", "nothink", "maximum", "auto"):
        try:
            normalize_thinking(bad)
        except SlopChurnerError as exc:
            message = str(exc)
            check(f"'{bad}' is refused by name", f"'{bad}'" in message, message)
            check(f"the refusal of '{bad}' names every allowed level",
                  all(level in message for level in THINKING_LEVELS), message)
        else:
            raise AssertionError(f"normalize_thinking accepted '{bad}'")
    check("a level that is not even a string is refused the same way",
          "3" in _raised(lambda: normalize_thinking(3)),
          _raised(lambda: normalize_thinking(3)))


def test_default_workflow_thinks_at_the_run_default_everywhere() -> None:
    for self_review in (True, False):
        wf = default_workflow(self_review=self_review)
        check(f"every stage of the default graph is at the default level "
              f"(self_review={self_review})",
              _levels(wf) == dict.fromkeys(wf.stages, DEFAULT_THINKING)
              and len(wf.stages) == (6 if self_review else 5), _levels(wf))
    for level in THINKING_LEVELS:
        wf = default_workflow(thinking=level)
        check(f"thinking='{level}' seeds every stage of the default graph",
              _levels(wf) == dict.fromkeys(wf.stages, level), _levels(wf))
        check(f"thinking='{level}' is a graph that validates", wf.validate() is None,
              _levels(wf))
        check(f"thinking='{level}' survives the JSON round trip",
              Workflow.from_dict(json.loads(json.dumps(wf.to_dict()))) == wf,
              _levels(Workflow.from_dict(wf.to_dict())))
    check("the review-disabled graph gets it too",
          _levels(default_workflow(self_review=False, thinking="max"))
          == dict.fromkeys(default_workflow(self_review=False).stages, "max"),
          _levels(default_workflow(self_review=False, thinking="max")))
    check("the level is read through normalize_thinking",
          _levels(default_workflow(thinking="  High "))
          == dict.fromkeys(default_workflow().stages, "high"),
          _levels(default_workflow(thinking="  High ")))
    check("a blank level means the default too",
          _levels(default_workflow(thinking="")) == _levels(default_workflow())
          and _levels(default_workflow(thinking="   ")) == _levels(default_workflow()),
          (_levels(default_workflow(thinking="")), _levels(default_workflow())))
    refused = _raised(lambda: default_workflow(thinking="turbo"))
    check("an unusable run default is refused before a graph is built",
          refused != "" and all(level in refused for level in THINKING_LEVELS),
          refused)


def test_from_dict_reads_a_graph_that_predates_the_field_as_the_default() -> None:
    """A graph saved before stages carried a level has no level to report.

    The persisted form this covers is the one ``Stage.from_dict`` /
    ``Workflow.from_dict`` read: an old ``state.json``, or a stage dict a caller
    built without the field. A stage row is the same "no opinion" — no stored
    stage row names a level yet — which is why a graph loaded out of the DB
    rebuilds at ``DEFAULT_THINKING`` too (see ``tests/workflow_db_test.py``).
    """
    legacy = Stage.from_dict({"key": REVIEW, "label": "Self-review",
                              "handler": "run_agent", "template_key": REVIEW,
                              "optional": True, "enabled": True})
    check("a stage dict with no thinking loads at the default",
          legacy.thinking == DEFAULT_THINKING, legacy)
    for value in (None, "", "   "):
        check(f"a stored thinking of {value!r} loads at the default",
              Stage.from_dict({"key": REVIEW, "thinking": value}).thinking
              == DEFAULT_THINKING, value)
    check("a stored level that only differs in case still round-trips",
          Stage.from_dict({"key": REVIEW, "thinking": " High "}).thinking == "high",
          Stage.from_dict({"key": REVIEW, "thinking": " High "}))
    check("a stored level the vocabulary does not have is refused, not guessed",
          _raised(lambda: Stage.from_dict({"key": REVIEW, "thinking": "turbo"})) != "",
          _raised(lambda: Stage.from_dict({"key": REVIEW, "thinking": "turbo"})))

    aged = default_workflow().to_dict()
    for stage in aged["stages"].values():
        stage.pop("thinking")
    restored = Workflow.from_dict(json.loads(json.dumps(aged)))
    check("a whole graph saved before the field existed loads as the default graph",
          restored == default_workflow() and restored.validate() is None,
          _levels(restored))
    check("and it is the default level everywhere it restored one",
          _levels(restored) == dict.fromkeys(restored.stages, DEFAULT_THINKING),
          _levels(restored))


def test_thinking_survives_to_dict_and_from_dict() -> None:
    for level in ("high", "off", "max"):
        wf = _graph()
        for stage in wf.stages.values():
            stage.thinking = level
        payload = wf.to_dict()
        restored = Workflow.from_dict(json.loads(json.dumps(payload)))
        check(f"to_dict carries '{level}' for every stage",
              all(entry["thinking"] == level for entry in payload["stages"].values()),
              payload["stages"])
        check(f"'{level}' round-trips through JSON",
              restored == wf and _levels(restored) == _levels(wf),
              (_levels(restored), _levels(wf)))
        check(f"'{level}' is still a level validate() accepts",
              wf.validate() is None and restored.validate() is None, _levels(restored))

    mixed = {IMPLEMENT: "high", TEST: "off", REVIEW: "max", PR: "low",
             FIX: "xhigh", DONE: "minimal"}
    wf = _graph()
    for key, level in mixed.items():
        wf.stage(key).thinking = level
    restored = Workflow.from_dict(json.loads(json.dumps(wf.to_dict())))
    check("stages can disagree about their level and keep the disagreement",
          _levels(restored) == mixed and restored.validate() is None,
          _levels(restored))
    check("a per-stage edit of one graph does not touch another",
          _levels(default_workflow())
          == dict.fromkeys(default_workflow().stages, DEFAULT_THINKING),
          _levels(default_workflow()))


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
    """Every gate of both default graphs needs its failure path.

    Dropping a gate's ``fail`` edge is the case the rule exists for: the stage
    would pass everything it can reach. The two stages an iteration starts from
    (``iteration_starts()``) are the documented exception, and
    ``test_the_two_start_stages_fail_through_the_loop_not_an_edge`` pins that half.
    """
    for self_review in (True, False):
        wf = default_workflow(self_review=self_review)
        for gate in _keys(wf.gates()):
            broken = _graph(self_review=self_review)
            broken.edges = [e for e in broken.edges
                            if (e.source, e.outcome) != (gate, FAIL)]
            expect_error(
                f"gate '{gate}' without a failure path rejected "
                f"(self_review={self_review})",
                broken,
                gate,
                FAIL,
            )


def test_validate_rejects_a_stage_with_no_way_onward() -> None:
    """A non-terminal stage with no outgoing edge at all cannot be run."""
    wf = _graph()
    wf.edges = [e for e in wf.edges if (e.source, e.outcome) != (TEST, PASS)]
    expect_error("missing pass edge rejected", wf, TEST, PASS)

    wf2 = _graph()
    wf2.edges = [e for e in wf2.edges if e.source != IMPLEMENT]
    expect_error("entry that goes nowhere rejected", wf2, IMPLEMENT, PASS)

    wf3 = _graph()
    wf3.edges = [e for e in wf3.edges if (e.source, e.outcome) != (PR, PASS)]
    expect_error("pr with no success path rejected", wf3, PR, PASS)

    wf4 = _graph()
    wf4.edges = [e for e in wf4.edges if e.source != FIX]
    expect_error("fix that never returns to the gates rejected", wf4, FIX, PASS)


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
    # test -> fix -> test, review -> fix -> test and a fix that re-runs itself all
    # pass through fix, which is the one stage the pipeline is allowed to repeat.
    wf = default_workflow()
    check("default graph validates with its fix loop", wf.validate() is None,
          _edges(wf))
    check("fix returns to test", wf.next_stage(FIX, PASS).key == TEST)
    check("the fix loop is a real cycle",
          FIX in {e.target for e in wf.edges
                  if (e.source, e.outcome) == (TEST, FAIL)})

    wf2 = _graph()
    wf2.edges += [Edge(FIX, FAIL, FIX)]
    check("fix self-loop is accepted", wf2.validate() is None, _edges(wf2))

    wf3 = _graph()
    wf3.edges = [e for e in wf3.edges if e.source != FIX] + [
        Edge(FIX, PASS, IMPLEMENT), Edge(FIX, FAIL, IMPLEMENT)]
    check("implement -> test -> fix -> implement is accepted", wf3.validate() is None,
          _edges(wf3))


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


def test_validate_rejects_a_stage_outside_the_thinking_levels() -> None:
    """A level ``pi --thinking`` would not take is a graph that cannot be run.

    ``thinking`` is a raw ``Stage`` constructor argument like every other field,
    so a graph someone built or edited by hand is where the vocabulary is
    enforced: ``normalize_thinking`` guards the levels that arrive as data, and
    this guards the ones that arrive as objects.
    """
    for bad in ("turbo", "ultra", "maximum", "medium-high", ""):
        wf = _graph()
        wf.stage(FIX).thinking = bad
        expect_error(f"thinking level {bad!r} rejected", wf, FIX, "thinking",
                     *THINKING_LEVELS)

    wf = _graph()
    wf.stages[REVIEW].thinking = "always_on"
    expect_error("the refusal names the stage whose level it found", wf,
                 REVIEW, "always_on")

    wf_two = _graph()
    wf_two.stages[TEST].thinking = "turbo"
    wf_two.stages[PR].thinking = "whenever"
    expect_error("one bad level is enough to refuse the graph", wf_two, "turbo")

    wf2 = _graph()
    wf2.stage(PR).thinking = "HIGH"
    expect_error("validate() does not fold a level normalize_thinking would",
                 wf2, PR, "HIGH", *THINKING_LEVELS)

    for level in THINKING_LEVELS:
        wf3 = _graph()
        for stage in wf3.stages.values():
            stage.thinking = level
        check(f"a graph whose stages all ask for '{level}' validates",
              wf3.validate() is None, _levels(wf3))
    mixed = _graph()
    mixed.stage(IMPLEMENT).thinking = "max"
    mixed.stage(TEST).thinking = "off"
    mixed.stage(FIX).thinking = "xhigh"
    check("stages disagreeing about their level is not a broken graph",
          mixed.validate() is None, _levels(mixed))

    for self_review in (True, False):
        expect_error(f"both default graphs are held to the rule "
                     f"(self_review={self_review})",
                     _bad_level_graph(self_review=self_review),
                     PR, "whenever", *THINKING_LEVELS)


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
    check("a hand-built graph defaults to the default level everywhere",
          _levels(Workflow(stages=stages))
          == dict.fromkeys(stages, DEFAULT_THINKING), _levels(Workflow(stages=stages)))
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
    """workflow.py imports nothing from runner/engine and touches no git/IO.

    Read out of the module's own syntax tree rather than its text, so a line of
    prose that happens to open with "from" is not mistaken for an import.
    """
    import ast

    from slop_churner import workflow

    tree = ast.parse(Path(workflow.__file__).read_text())
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(("." * node.level) + (node.module or ""))
    check("workflow imports only graph plumbing",
          set(imported) <= {"__future__", "collections", "dataclasses", "typing",
                            ".errors"}, imported)
    check("workflow imports no runner/engine/git/IO module",
          not any(name.lstrip(".").split(".")[0] in
                  {"runner", "engine", "subprocess", "os", "sys", "json",
                   "sqlite3", "pathlib", "gitutil"}
                  for name in imported), imported)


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
        test_the_two_start_stages_fail_through_the_loop_not_an_edge,
        test_next_stage_rejects_what_the_graph_cannot_answer,
        test_stage_accessor_returns_the_same_object,
        test_review_disabled_leaves_review_out_entirely,
        test_successors_and_predecessors,
        test_stages_in_order_is_bfs_and_deterministic,
        test_gates_and_iteration_starts_split_the_stages,
        test_docs_describe_the_graph_they_build,
        test_to_dict_from_dict_round_trip,
        test_to_dict_is_json_safe_and_shape_is_stable,
        test_thinking_levels_are_the_ones_pi_accepts,
        test_normalize_thinking_is_the_one_place_a_level_is_read,
        test_default_workflow_thinks_at_the_run_default_everywhere,
        test_from_dict_reads_a_graph_that_predates_the_field_as_the_default,
        test_thinking_survives_to_dict_and_from_dict,
        test_validate_rejects_an_unknown_target,
        test_validate_rejects_a_missing_fail_edge,
        test_validate_rejects_a_stage_with_no_way_onward,
        test_validate_rejects_an_unreachable_stage,
        test_validate_rejects_a_cycle_that_bypasses_fix,
        test_validate_allows_the_cycles_the_fix_loop_forms,
        test_validate_rejects_a_missing_entry_or_terminal,
        test_validate_rejects_an_unusable_edge_or_stage_key,
        test_validate_rejects_a_stage_outside_the_thinking_levels,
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
