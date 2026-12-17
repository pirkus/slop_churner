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
* ``to_dict`` / ``from_dict`` round-trip equality through real JSON, which is
  what a persisted workflow in state.json or the DB depends on;
* ``validate()`` accepting both default graphs and rejecting: an unknown edge
  target, a missing ``fail`` edge at *every* gate of both graphs, a missing
  ``pass`` edge, a stage with no way onward, an unreachable stage, a missing entry
  or terminal, an unknown outcome, a terminal that runs a handler or still leads on,
  and a cycle that bypasses ``fix`` — while accepting the cycles the fix loop is
  allowed to form;
* reshaping a graph: ``add_stage`` splicing a gate onto a transition and
  ``insert_before`` landing a stage in front of one — taking over every transition that
  led to it, becoming the entry when it lands in front of the entry, and giving the
  stage it preceded the ``fail`` edge its retry used to be — ``remove_stage`` joining
  what led to it to what it led on to — which is exactly the ``self_review=False``
  pipeline, edge for edge — the terminal/``fix`` stages it refuses and the way removing
  the stage at the front hands the start to the stage that stage led to, ``set_edge``
  re-aiming the one transition a stage has per outcome, ``remove_edge``, ``set_entry``
  moving which stages open an iteration (naming the stages such a move strands, rather
  than leaving that to ``validate()`` five checks later), and ``batch`` validating a
  two-step relink that no intermediate graph validates;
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.workflow import (  # noqa: E402
    DONE,
    FAIL,
    FIX,
    GATE_NONE,
    GATE_VERDICT,
    HANDLER_KINDS,
    IMPLEMENT,
    NOOP,
    OPEN_PR,
    OUTCOMES,
    PASS,
    PR,
    REVIEW,
    RUN_AGENT,
    RUN_COMMAND,
    RUN_TESTS,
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


def _doc_edges(doc: str) -> list[tuple[str, str, str]]:
    """``source --outcome--> target`` transitions a docstring spells out."""
    return [
        (source, outcome, target)
        for source, outcome, target in re.findall(
            r"(\w+)\s+--(pass|fail)-->\s*(\w+)", doc
        )
    ]


def _error_message(wf: Workflow) -> str:
    """The message validate() raises for ``wf``, or '' when it accepts it."""
    try:
        wf.validate()
    except SlopChurnerError as exc:
        return str(exc)
    return ""


def expect_error(name: str, wf_or_call, *needles: str) -> None:
    """A graph check must raise `SlopChurnerError` naming each of ``needles``.

    Pass the ``Workflow`` (its ``validate()`` is what is called) or the call itself
    — the reshaping checks need the latter, because refusing an edit is the edit
    method's own decision, made before it hands the graph to ``validate()``.
    """
    call = wf_or_call.validate if isinstance(wf_or_call, Workflow) else wf_or_call
    try:
        call()
    except SlopChurnerError as exc:
        message = str(exc)
        for needle in needles:
            check(name, needle in message, message)
        return
    raise AssertionError(f"{name}: the graph was accepted when it must be refused")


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
                         "enabled", "gate", "command", "prompt"}
              for s in payload["stages"].values()),
          list(payload["stages"].values()))
    stage = Stage("lint", "Lint", "run_command", None, optional=True, enabled=False,
                  command="ruff check .")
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
    # A stage the graph has but no transition reaches: the handler it names is one
    # the runner does implement, so the refusal is about the graph's shape rather
    # than the stage's kind (see `test_validate_rejects_a_handler_no_runner_runs`).
    wf.stages["lint"] = Stage("lint", "Lint", "run_command", command="ruff check .")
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

    wf2 = Workflow(
        stages=_graph().stages,
        # A passing review re-runs the tests, and the fix stage hands off to the PR
        # stage instead: test -> review -> test repeats with no repair stage in it,
        # while every stage stays reachable and the terminal still ends the walk.
        edges=[Edge(IMPLEMENT, PASS, TEST), Edge(TEST, PASS, REVIEW),
               Edge(TEST, FAIL, FIX), Edge(REVIEW, PASS, TEST),
               Edge(REVIEW, FAIL, FIX), Edge(FIX, PASS, PR),
               Edge(PR, FAIL, FIX), Edge(PR, PASS, DONE)],
        entry=IMPLEMENT,
        terminal=DONE,
    )
    expect_error("cycle between two gates rejected", wf2, FIX, "cycle")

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
          set(imported) <= {"__future__", "collections", "contextlib", "dataclasses",
                            "typing", ".errors"}, imported)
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
# Reshaping a graph: adding a stage, taking one out, re-aiming a transition
# ---------------------------------------------------------------------------

def _lint_stage(**over) -> Stage:
    """A stage a run would add: its own shell gate, `test --pass--> lint --> …"""
    return Stage("lint", "Lint gate", RUN_COMMAND, command="ruff check .", **over)


def test_add_stage_splices_a_gate_onto_a_transition() -> None:
    wf = _graph()
    before = wf.to_dict()
    wf.add_stage(_lint_stage(), source=TEST, outcome=PASS)

    check("the new stage is in the graph", "lint" in wf.stages, sorted(wf.stages))
    check("the test stage now leads to it", wf.next_stage(TEST, PASS).key == "lint")
    check("it passes on to what the test stage used to reach",
          wf.next_stage("lint", PASS).key == REVIEW)
    check("and fails back to fix", wf.next_stage("lint", FAIL).key == FIX)
    check("the transition it spliced is gone", (TEST, PASS, REVIEW) not in _edges(wf),
          _edges(wf))
    check("its edges are declared where the spliced one was",
          _edges(wf) == [(IMPLEMENT, PASS, TEST), (TEST, PASS, "lint"),
                         ("lint", PASS, REVIEW), ("lint", FAIL, FIX),
                         (TEST, FAIL, FIX), (REVIEW, PASS, PR), (REVIEW, FAIL, FIX),
                         (PR, FAIL, FIX), (PR, PASS, DONE), (FIX, PASS, TEST)],
          _edges(wf))
    check("the reshaped graph validates", wf.validate() is None, _edges(wf))
    check("it is a gate, so it has to be able to fail", "lint" in _keys(wf.gates()),
          _keys(wf.gates()))
    check("it does not open an iteration", "lint" not in wf.iteration_starts(),
          wf.iteration_starts())
    check("entry and terminal are untouched", (wf.entry, wf.terminal) == (IMPLEMENT, DONE))
    check("traversal reaches it where the splice put it",
          _keys(wf.stages_in_order())
          == [IMPLEMENT, TEST, "lint", FIX, REVIEW, PR, DONE],
          _keys(wf.stages_in_order()))
    check("a reshaped graph round-trips through JSON",
          Workflow.from_dict(wf.to_dict()) == wf, wf.to_dict())
    check("splicing out what was spliced in gives the original graph",
          (wf.remove_stage("lint"), wf.to_dict())[1] == before, _edges(wf))


def test_insert_before_takes_over_every_way_into_a_stage() -> None:
    """``insert_before`` names the stage to land in front of, not a transition."""
    wf = _graph()
    before = wf.to_dict()
    wf.insert_before(Stage("sec", "Security check", RUN_COMMAND, command="bandit -q -r ."),
                     before=PR)

    check("every transition into the stage now leads to the new one",
          wf.next_stage(REVIEW, PASS).key == "sec", _edges(wf))
    check("and the new stage leads on to the stage it preceded",
          wf.next_stage("sec", PASS).key == PR, _edges(wf))
    check("with its own failure back to the repair stage",
          wf.next_stage("sec", FAIL).key == FIX, _edges(wf))
    check("a transition into the same stage that this call was not told about stays",
          wf.next_stage(REVIEW, FAIL).key == FIX, _edges(wf))
    check("and the stage it precedes keeps its own transitions",
          wf.next_stage(PR, PASS).key == DONE and wf.next_stage(PR, FAIL).key == FIX,
          _edges(wf))
    check("the graph validates", wf.validate() is None, _edges(wf))
    check("the new stage is a gate", "sec" in _keys(wf.gates()), _keys(wf.gates()))
    check("traversal reaches it where the stage it preceded was",
          _keys(wf.stages_in_order())
          == [IMPLEMENT, TEST, REVIEW, FIX, "sec", PR, DONE],
          _keys(wf.stages_in_order()))
    check("taking it back out gives the original graph",
          (wf.remove_stage("sec"), wf.to_dict())[1] == before, _edges(wf))


def test_insert_before_the_entry_moves_the_front_of_the_pipeline() -> None:
    """The only way to add a stage before everything else, stated as one call."""
    wf = _graph()
    wf.insert_before(Stage("triage", "Triage", RUN_AGENT, template_key=REVIEW),
                     before=IMPLEMENT)

    check("the new stage is the stage an iteration starts from",
          (wf.entry, wf.iteration_starts()) == ("triage", ["triage", FIX]),
          _edges(wf))
    check("it leads on to the stage it preceded",
          wf.next_stage("triage", PASS).key == IMPLEMENT, _edges(wf))
    check("implement is now a stage inside an iteration, so its failure is a "
          "transition rather than the loop's retry",
          wf.next_stage(IMPLEMENT, FAIL).key == FIX, _edges(wf))
    check("and it is a gate now", IMPLEMENT in _keys(wf.gates()), _keys(wf.gates()))
    check("the graph validates", wf.validate() is None, _edges(wf))
    check("traversal starts at the new stage",
          _keys(wf.stages_in_order())[0] == "triage", _keys(wf.stages_in_order()))

    wf.remove_stage("triage")
    check("removing the front stage hands the start back to the stage it led to",
          (wf.entry, wf.iteration_starts()) == (IMPLEMENT, [IMPLEMENT, FIX]),
          _edges(wf))
    check("with nothing left pointing at the stage that went",
          not [e for e in wf.edges if "triage" in (e.source, e.target)], _edges(wf))
    check("and the failure edge the insertion stated, which is the routing the "
          "runner already performed",
          wf.next_stage(IMPLEMENT, FAIL).key == FIX and wf.validate() is None,
          _edges(wf))


def test_insert_before_refuses_the_places_it_cannot_stand() -> None:
    wf = _graph()
    before = wf.to_dict()
    cases = (
        ("in front of the terminal stage",
         lambda: wf.insert_before(_lint_stage(), before=DONE),
         (DONE, "terminal", "add_stage")),
        ("at a key the graph already has",
         lambda: wf.insert_before(Stage(TEST, "Dupe", RUN_TESTS, gate=GATE_NONE),
                                  before=PR),
         (TEST, "already has")),
        ("in front of a stage this graph does not have",
         lambda: wf.insert_before(_lint_stage(), before="nope"), ("nope",)),
    )
    for name, call, needles in cases:
        expect_error(f"insert_before refuses to stand {name}", call, *needles)
        check(f"and the graph is untouched after {name}", wf.to_dict() == before,
              _edges(wf))


def test_add_stage_onto_the_failure_path_leaves_both_outcomes_at_fix() -> None:
    """A gate on the failure path still has to be able to fail, so both go to fix."""
    wf = _graph()
    wf.add_stage(Stage("triage", "Triage", RUN_AGENT, template_key=REVIEW),
                 source=TEST, outcome=FAIL)
    check("the failing test routes through the new stage",
          wf.next_stage(TEST, FAIL).key == "triage", _edges(wf))
    check("and triage sends either outcome to the repair stage",
          [wf.next_stage("triage", outcome).key for outcome in OUTCOMES] == [FIX, FIX],
          _edges(wf))
    check("the cycle it forms passes through fix, so it validates",
          wf.validate() is None, _edges(wf))


def test_add_stage_refuses_what_could_not_run() -> None:
    """Every refusal leaves the graph byte for byte what it was."""
    wf = _graph()
    before = wf.to_dict()
    for name, call, needles in (
        ("a key the graph already has",
         lambda: wf.add_stage(Stage(TEST, "Tests", RUN_TESTS), source=IMPLEMENT),
         (TEST, "already has")),
        ("a stage with no edges at all",
         lambda: wf.add_stage(_lint_stage(), source=DONE), (DONE, "no outgoing edges")),
        ("an outcome the loop cannot produce",
         lambda: wf.add_stage(_lint_stage(), source=TEST, outcome="maybe"),
         ("maybe", "pass", "fail")),
        ("a handler no runner implements",
         lambda: wf.add_stage(Stage("x", "X", "teleport"), source=TEST),
         ("teleport", "does not implement")),
        ("a gate value the runner cannot parse",
         lambda: wf.add_stage(Stage("x", "X", RUN_AGENT, gate="vibes"), source=TEST),
         ("vibes", GATE_NONE, GATE_VERDICT)),
        ("a command stage with no command",
         lambda: wf.add_stage(Stage("x", "X", RUN_COMMAND), source=TEST),
         ("command", "carries none")),
    ):
        expect_error(f"add_stage refuses {name}", call, *needles)
        check(f"and the graph is untouched by the refusal: {name}",
              wf.to_dict() == before, _edges(wf))

    # A graph with no `fix` stage has nothing for a spliced gate to fail back to.
    # (Which is why such a graph is already unusual: every gate it has must fail
    # somewhere, and with no repair stage the only places left are further stages.)
    no_fix = Workflow(
        stages={IMPLEMENT: Stage(IMPLEMENT, "Implement", RUN_AGENT, IMPLEMENT,
                                 gate=GATE_NONE),
                TEST: Stage(TEST, "Tests", RUN_TESTS, gate=GATE_NONE),
                PR: Stage(PR, "PR merge", OPEN_PR, gate=GATE_NONE),
                DONE: Stage(DONE, "Done", NOOP, gate=GATE_NONE)},
        edges=[Edge(IMPLEMENT, PASS, TEST), Edge(TEST, PASS, PR),
               Edge(TEST, FAIL, PR), Edge(PR, PASS, DONE), Edge(PR, FAIL, DONE)],
        entry=IMPLEMENT,
        terminal=DONE,
    )
    no_fix.validate()
    check("a fix-less graph validates when every gate still fails somewhere",
          no_fix.validate() is None, _edges(no_fix))
    expect_error("add_stage refuses a graph with no fix stage",
                 lambda: no_fix.add_stage(_lint_stage(), source=TEST), FIX, "fail back to")


def test_remove_stage_joins_what_led_to_it_to_what_it_led_on_to() -> None:
    """Removing the optional review stage is today's `self_review=False` pipeline."""
    wf = _graph()
    wf.remove_stage(REVIEW)
    check("removing review gives the review-disabled graph, edge for edge",
          wf.to_dict() == default_workflow(self_review=False).to_dict(),
          (_edges(wf), _edges(default_workflow(self_review=False))))
    check("a green test passes straight to the PR stage",
          wf.next_stage(TEST, PASS).key == PR)
    check("a red test still routes to fix", wf.next_stage(TEST, FAIL).key == FIX)
    check("the removed stage is gone from the stage set", REVIEW not in wf.stages,
          sorted(wf.stages))
    check("no edge still names it",
          not any(REVIEW in (e.source, e.target) for e in wf.edges), _edges(wf))

    # Same-outcome routing: the edge that led to a removed gate follows that gate's
    # own failure edge, not its success one.
    wf2 = _graph()
    wf2.add_stage(Stage("triage", "Triage", RUN_AGENT, template_key=REVIEW),
                  source=REVIEW, outcome=FAIL)
    wf2.remove_stage("triage")
    check("a removed stage's failure target is what its failure edge keeps",
          (REVIEW, FAIL, FIX) in _edges(wf2), _edges(wf2))
    check("and the graph is the one before it was added", wf2.to_dict() == _graph().to_dict(),
          _edges(wf2))


def test_remove_stage_refuses_the_stages_a_pipeline_needs() -> None:
    for key, needles in ((DONE, (DONE, "terminal stage", "set_terminal")),
                         (FIX, (FIX, "cycle", "routes back"))):
        wf = _graph()
        before = wf.to_dict()
        expect_error(f"remove_stage refuses to remove {key}",
                     lambda key=key: wf.remove_stage(key), *needles)
        check(f"and the graph is untouched: {key}", wf.to_dict() == before, _edges(wf))

    # The entry stage is the one removal can be defined for: nothing leads into it,
    # so removing it hands the start of the iteration to the stage it led to. That is
    # how a stage inserted in front of the pipeline is taken back out. The store is
    # what refuses to do it to a stage a run did not add (workflow_db_test).
    wf = _graph()
    wf.remove_stage(IMPLEMENT)
    check("removing the first stage hands the start to the next one",
          wf.entry == TEST and IMPLEMENT not in wf.stages, _edges(wf))
    check("and the pipeline still walks", wf.validate() is None, _edges(wf))
    check("with nothing left pointing at the stage that went",
          not [e for e in wf.edges if IMPLEMENT in (e.source, e.target)], _edges(wf))


def test_set_edge_reaims_one_transition() -> None:
    wf = _graph()
    wf.set_edge(TEST, FAIL, PR)
    check("the failing test now goes to the PR stage",
          wf.next_stage(TEST, FAIL).key == PR, _edges(wf))
    check("re-aiming replaced the edge rather than adding a second one",
          len(wf.edges) == 8 and sum(1 for e in wf.edges
                                     if (e.source, e.outcome) == (TEST, FAIL)) == 1,
          _edges(wf))

    # An outcome a stage did not have: `implement` is one of the two stages an
    # iteration starts from, so its failure used to be the loop's retry; giving it
    # an edge means the graph routes it instead, which the module documents as
    # accepted.
    wf2 = _graph()
    wf2.set_edge(IMPLEMENT, FAIL, FIX)
    check("a stage an iteration starts from may be given a failure edge",
          wf2.next_stage(IMPLEMENT, FAIL).key == FIX, _edges(wf2))
    check("and the graph still validates", wf2.validate() is None, _edges(wf2))

    # Refused, graph untouched: a target the graph does not have, and a re-aim that
    # orphans a stage.
    before = _graph().to_dict()
    wf3 = _graph()
    expect_error("set_edge refuses a stage the graph does not have",
                 lambda: wf3.set_edge(TEST, PASS, "nope"), "nope", "unknown stage")
    check("graph untouched", wf3.to_dict() == before, _edges(wf3))
    wf4 = _graph()
    expect_error("set_edge refuses to orphan a stage",
                 lambda: wf4.set_edge(TEST, PASS, PR), REVIEW, "unreachable")
    check("graph untouched", wf4.to_dict() == before, _edges(wf4))


def test_remove_edge_refuses_a_graph_left_unrunnable() -> None:
    wf = _graph()
    before = wf.to_dict()
    expect_error("removing a stage's only way onward is refused",
                 lambda: wf.remove_edge(TEST, PASS), TEST, "no way onward")
    expect_error("removing a gate's failure path is refused",
                 lambda: wf.remove_edge(REVIEW, FAIL), REVIEW, "no failure path")
    check("neither refusal changed the graph", wf.to_dict() == before, _edges(wf))

    # The one edge whose removal is a legal unlink: an outcome a stage an iteration
    # starts from does not need.
    wf.set_edge(IMPLEMENT, FAIL, FIX)
    wf.remove_edge(IMPLEMENT, FAIL)
    check("unlinking then relinking returns the original graph",
          wf.to_dict() == before, _edges(wf))


def test_validate_rejects_a_terminal_that_runs_or_leads_on() -> None:
    """The stage a task is finished at ends the walk; it does not run or route."""
    # 'halt' is a no-op junction: it runs nothing and passes on to the terminal.
    # Making it the terminal instead means it must stop leading on.
    wf = _graph()
    wf.add_stage(Stage("halt", "Halted", NOOP, gate=GATE_NONE), source=PR, outcome=PASS)
    wf.terminal = "halt"
    expect_error("a terminal that still leads on is refused", wf.validate,
                 "halt", "leads on", DONE)

    wf2 = _graph()
    wf2.terminal = TEST
    expect_error("a terminal that runs a handler is refused", wf2.validate,
                 TEST, "ends the walk", RUN_TESTS)


def test_batch_validates_a_relink_once_and_reverts_the_whole_block() -> None:
    """Moving the terminal is a two-step reshape: only the pair validates.

    'End the walk at a new no-op stage' needs the new stage to stop leading on and
    the old terminal to leave the graph, and no graph between those two steps is
    runnable — so per-call validation refuses it and `batch` accepts it.
    """
    wf = _graph()
    wf.add_stage(Stage("halt", "Halted", NOOP, gate=GATE_NONE), source=PR, outcome=PASS)
    with wf.batch():
        wf.remove_edge("halt", PASS)
        wf.remove_edge("halt", FAIL)
        wf.set_terminal("halt")
        wf.remove_stage(DONE)
    check("the block produced a graph that validates", wf.validate() is None, _edges(wf))
    check("the walk now ends at the new stage", wf.terminal == "halt", wf.terminal)
    check("the old terminal is gone", DONE not in wf.stages, sorted(wf.stages))
    check("no stage leads out of the terminal",
          not any(e.source == "halt" for e in wf.edges), _edges(wf))
    check("the stage that led to it leads to the new terminal instead",
          wf.next_stage(PR, PASS).key == "halt", _edges(wf))
    check("every remaining stage is still reachable", wf.validate() is None, _edges(wf))

    # A block whose result cannot run is reverted whole, not half-applied.
    wf2 = _graph()
    before = wf2.to_dict()
    try:
        with wf2.batch():
            wf2.remove_edge(TEST, PASS)
            wf2.set_edge(REVIEW, PASS, REVIEW)   # a gate leading only to itself
    except SlopChurnerError:
        pass
    check("a refused batch changed nothing", wf2.to_dict() == before, _edges(wf2))


def test_set_entry_moves_which_stages_open_an_iteration() -> None:
    """The entry stage is a choice, and moving it moves the gate rules with it."""
    wf = _graph()
    before = wf.to_dict()
    expect_error("moving the entry to the terminal is refused",
                 lambda: wf.set_entry(DONE), "move the entry stage", DONE,
                 "no stage leading to them")
    check("the refusal left the graph alone", wf.to_dict() == before, _edges(wf))
    check("because the entry has no way in, so the move strands the stages only it "
          "reached — named here rather than five checks later as 'unreachable'",
          (IMPLEMENT, FAIL) not in {(e.source, e.outcome) for e in _graph().edges})

    # `implement` stops being the stage an iteration starts at, so it becomes an
    # ordinary gate — which is why it needs a failure edge first, and why the fix
    # stage has to lead back to it: an entry is only an entry if everything is
    # still reachable from it.
    wf.set_edge(FIX, PASS, IMPLEMENT)
    wf.set_edge(IMPLEMENT, FAIL, FIX)
    wf.set_entry(TEST)
    check("the walk starts at the test stage", wf.entry == TEST, wf.entry)
    check("the stages an iteration starts from moved with it",
          wf.iteration_starts() == [TEST, FIX], wf.iteration_starts())
    check("the stage it replaced is now held to both outcomes",
          IMPLEMENT in _keys(wf.gates()), _keys(wf.gates()))
    check("and the graph validates", wf.validate() is None, _edges(wf))


def test_a_batch_that_strands_a_stage_names_the_move_that_did_it() -> None:
    """Deferring the check does not defer the diagnosis.

    `set_entry` names what its move strands when it is called on its own. Inside a
    `batch` — which is what `Store.edit_workflow` wraps every stored graph edit in —
    an intermediate relink is allowed to strand something on its way to a new shape,
    so the report lands at the end of the block instead. It has to say the same thing
    there, because that is where a caller editing a run's stored pipeline hears it, and
    "stage(s) unreachable" on its own hides that a fixed point moved: the operation the
    caller actually wanted was `insert_before`.
    """
    def with_front_stage() -> Workflow:
        wf = _graph()
        wf.insert_before(Stage("triage", "Triage", RUN_AGENT, template_key=REVIEW),
                         before=IMPLEMENT)
        return wf

    wf = with_front_stage()
    check("the stage put in front of the first one is where an iteration starts",
          wf.entry == "triage", wf.entry)
    before = wf.to_dict()

    batch_message = None
    try:
        with wf.batch():
            wf.set_entry(IMPLEMENT)          # leaves 'triage' with nothing leading to it
    except SlopChurnerError as exc:
        batch_message = str(exc)
    check("the end of the block reports the move, not just the orphaned stages",
          batch_message is not None
          and "cannot move the entry stage" in batch_message
          and "triage" in batch_message and "insert_before" in batch_message,
          batch_message)
    check("the refused block put back every call in it",
          wf.to_dict() == before, _edges(wf))

    # One call at a time is the same fault, so it gets the same answer.
    wf2 = with_front_stage()
    try:
        wf2.set_entry(IMPLEMENT)
    except SlopChurnerError as exc:
        check("a single reshaping call is refused in the same words",
              str(exc) == batch_message, str(exc)[:130])
    else:
        raise AssertionError("moving the entry off the front stage must be refused")

    # Only the moves made inside the block being validated are on record: a move that
    # reported itself at the call, or that a finished block accepted, is not left behind
    # to blame the next unrelated failure.
    wf3 = _graph()
    wf3.set_edge(FIX, PASS, IMPLEMENT)
    wf3.set_edge(IMPLEMENT, FAIL, FIX)
    wf3.set_entry(TEST)
    check("a legal entry move, one call at a time, records nothing to blame later",
          wf3.fixed_moves == [], wf3.fixed_moves)

    wf4 = _graph()
    wf4.add_stage(Stage("halt", "Halted", NOOP, gate=GATE_NONE), source=PR, outcome=PASS)
    with wf4.batch():
        wf4.remove_edge("halt", PASS)
        wf4.remove_edge("halt", FAIL)
        wf4.set_terminal("halt")
        wf4.remove_stage(DONE)
    check("a block that moved a fixed point and ended valid records nothing either",
          wf4.fixed_moves == [], wf4.fixed_moves)
    check("and the move it made is in the graph it left",
          wf4.terminal == "halt" and DONE not in wf4.stages,
          (wf4.terminal, list(wf4.stages)))


def test_a_refused_reshape_puts_a_changed_stage_back() -> None:
    """The rollback copies the stages, which is what lets it restore a changed one.

    ``_reshaping`` holds a copy of the graph to put back when ``validate()`` refuses what a
    reshaping call produced. Copying the stage *mapping* would be enough for the reshaping calls
    themselves — none of them edit a stage that already exists — but ``Stage`` is an ordinary
    mutable dataclass and a `batch` is a place a caller can edit one on the way to an edit that
    gets refused. A rollback that shared the objects would restore the graph's shape with the
    edited nodes still in it, and the caller would be holding a graph that is neither the one it
    started with nor the one it asked for.
    """
    wf = _graph()
    before = wf.to_dict()
    implement = wf.stage(IMPLEMENT)
    check("the graph hands out its own stage objects, which is the hazard",
          wf.stage(IMPLEMENT) is implement, implement)

    try:
        with wf.batch():
            wf.stage(IMPLEMENT).label = "Renamed on the way to a broken graph"
            wf.stage(IMPLEMENT).gate = GATE_NONE
            wf.stage(TEST).command = "rm -rf ."
            wf.remove_stage(DONE)          # the terminal: this block is refused
    except SlopChurnerError:
        pass
    else:
        raise AssertionError("taking out the terminal stage must be refused")

    check("every edit the refused block made was put back, the ones to stages included",
          wf.to_dict() == before, wf.to_dict())
    check("by copying, not by holding on to the objects the block edited",
          wf.stage(IMPLEMENT) is not implement, wf.stage(IMPLEMENT))


def test_handler_kinds_are_the_ones_the_runner_dispatches_on() -> None:
    from slop_churner import runner

    check("runner dispatches on the same kind names validate() accepts",
          runner.HANDLER_KINDS is HANDLER_KINDS, HANDLER_KINDS)
    check("the shipped graph's stages all name a kind",
          all(stage.handler in HANDLER_KINDS
              for stage in default_workflow().stages.values()),
          {stage.key: stage.handler for stage in default_workflow().stages.values()})
    check("only the shipped terminal names no handler",
          [stage.key for stage in default_workflow().stages.values()
           if stage.handler == NOOP] == [DONE],
          [stage.key for stage in default_workflow().stages.values()])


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
        test_validate_rejects_an_unknown_target,
        test_validate_rejects_a_missing_fail_edge,
        test_validate_rejects_a_stage_with_no_way_onward,
        test_validate_rejects_an_unreachable_stage,
        test_validate_rejects_a_cycle_that_bypasses_fix,
        test_validate_allows_the_cycles_the_fix_loop_forms,
        test_validate_rejects_a_missing_entry_or_terminal,
        test_validate_rejects_an_unusable_edge_or_stage_key,
        test_a_valid_custom_graph_is_accepted,
        test_add_stage_splices_a_gate_onto_a_transition,
        test_insert_before_takes_over_every_way_into_a_stage,
        test_insert_before_the_entry_moves_the_front_of_the_pipeline,
        test_insert_before_refuses_the_places_it_cannot_stand,
        test_add_stage_onto_the_failure_path_leaves_both_outcomes_at_fix,
        test_add_stage_refuses_what_could_not_run,
        test_remove_stage_joins_what_led_to_it_to_what_it_led_on_to,
        test_remove_stage_refuses_the_stages_a_pipeline_needs,
        test_set_edge_reaims_one_transition,
        test_remove_edge_refuses_a_graph_left_unrunnable,
        test_validate_rejects_a_terminal_that_runs_or_leads_on,
        test_batch_validates_a_relink_once_and_reverts_the_whole_block,
        test_set_entry_moves_which_stages_open_an_iteration,
        test_a_batch_that_strands_a_stage_names_the_move_that_did_it,
        test_a_refused_reshape_puts_a_changed_stage_back,
        test_handler_kinds_are_the_ones_the_runner_dispatches_on,
        test_module_is_pure,
        test_default_handlers_are_the_ones_runner_exposes,
        test_default_templates_are_the_ones_prompts_exposes,
    ):
        fn()
    print("\nWORKFLOW TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
