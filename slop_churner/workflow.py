"""The per-task pipeline as a validated stage graph.

``runner.run_task`` walks a task through implement → test → self-review → PR as
hardcoded control flow, and every gate that fails hands the task back to the fix
agent by ``continue``-ing to the next iteration. That loop works, but the
pipeline exists only as code: adding a stage, dropping the optional review, or
reordering two gates means rewriting the runner. This module writes the same
pipeline down as data — a directed graph of ``Stage`` nodes joined by
outcome-labelled ``Edge`` transitions — so the loop can be driven from the graph
and reshuffled later without a rewrite. ``default_workflow`` is today's loop,
stage for stage and edge for edge.

The graph
---------
* A ``Stage`` is one step of the pipeline. ``key`` is its stable id
  (``implement``, ``test``, ``review``, ``pr``, ``fix``, ``done``) — the same
  string the steps DB records in its ``stage`` column and the per-stage log files
  are named after. ``label`` is the human name for a UI/console.
* ``handler`` names the runner handler that executes the stage: ``run_agent``
  for the three agent stages, ``run_tests``, ``open_pr``, and ``''`` for
  ``done`` (which ends the task and runs nothing). Three stages share
  ``run_agent`` on purpose — they differ in *which prompt* they send, which is
  what ``template_key`` carries (the key into ``slop_churner/prompts.py``:
  ``implement`` / ``review`` / ``fix``), and in how their result is judged.
* An ``Edge`` is a transition ``(source, outcome, target)`` where ``outcome`` is
  the runner's verdict for the stage: ``'pass'`` or ``'fail'``. One edge per
  outcome makes ``next_stage(key, outcome)`` the single place the "what happens
  next?" question is answered, which is exactly the question the runner currently
  answers with an ``if`` ladder.
* ``entry`` is where the task starts and ``terminal`` (``done``) is where it
  succeeds. The terminal is the only stage allowed to have no outgoing edge.

Disabling a stage
-----------------
``optional`` says a user may legitimately turn a stage off (only ``self-review``
qualifies today, via ``Config.self_review``); ``enabled`` is the run-time switch
that keeps the node but skips running its handler, following its ``'pass'`` edge
instead. ``default_workflow(self_review=False)`` expresses a disabled review by
leaving it out of the graph *entirely* — ``test --pass--> pr`` instead of
``test --pass--> review --pass--> pr`` — rather than keeping it with
``enabled=False``. Absent is the chosen representation because the graph is meant
to state what the loop will actually do: a node the loop never runs would let
``validate()`` certify edges the runner ignores, and a stage the runner never
runs would still show up in step history. ``enabled`` stays ``True`` for every
stage this factory builds; it is there for callers that turn an optional stage
off on a graph they loaded (from ``state.json`` or the DB) instead of rebuilding
it.

Validation
----------
``validate()`` is what makes a data-driven pipeline safe to load: it refuses a
graph that could not be run. It raises ``SlopChurnerError`` when the entry or
terminal stage is missing, when an edge names a stage the graph does not have or
carries an outcome that is neither pass nor fail, when a non-terminal stage has
no way onward for one of its two outcomes (a gate that cannot fail, or a stage
that can never finish), when a stage is unreachable from the entry, and when a
cycle exists that does not pass through ``fix``. That last rule is the one that
keeps today's semantics while the graph is still free to be reshuffled: repeating
a stage is the fix loop's job, so any cycle without ``fix`` in it is a stage
re-running itself forever.

Pure graph handling: imports nothing but ``collections``/``dataclasses`` and
``.errors`` — no ``runner``/``engine``, no git, no I/O.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator

from .errors import SlopChurnerError

#: The two verdicts a stage can hand back, and therefore the two outcomes every
#: non-terminal stage must have an edge for.
PASS = "pass"
FAIL = "fail"
OUTCOMES: tuple[str, ...] = (PASS, FAIL)

#: Stage keys. ``DONE`` ends the task; ``FIX`` is the repair stage every failed
#: gate routes back to, and the only stage a cycle is allowed to repeat.
IMPLEMENT = "implement"
TEST = "test"
REVIEW = "review"
PR = "pr"
FIX = "fix"
DONE = "done"


@dataclass
class Stage:
    """One node of the pipeline: a step the runner knows how to execute."""

    key: str
    label: str
    handler: str
    template_key: str | None = None
    optional: bool = False
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Stage":
        return cls(
            key=str(d["key"]),
            label=str(d.get("label", "")),
            handler=str(d.get("handler", "")),
            template_key=d.get("template_key"),
            optional=bool(d.get("optional", False)),
            enabled=bool(d.get("enabled", True)),
        )


@dataclass
class Edge:
    """One transition: how ``source`` ended, and the stage to run next."""

    source: str
    outcome: str
    target: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Edge":
        return cls(
            source=str(d["source"]),
            outcome=str(d["outcome"]),
            target=str(d["target"]),
        )


@dataclass
class Workflow:
    """The pipeline as data: stages, the transitions between them, entry, exit."""

    stages: dict[str, Stage] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    entry: str = IMPLEMENT
    terminal: str = DONE

    # Accessors ---------------------------------------------------------------

    def stage(self, key: str) -> Stage:
        """The stage named ``key``; ``SlopChurnerError`` when the graph has none.

        A missing stage is a broken graph, not a "nothing to do here": silently
        returning None would let the loop skip a stage it never meant to skip.
        """
        found = self.stages.get(key)
        if found is None:
            known = ", ".join(self.stages) or "(no stages)"
            raise SlopChurnerError(f"unknown stage '{key}' (known stages: {known})")
        return found

    def next_stage(self, key: str, outcome: str) -> Stage | None:
        """Where ``key`` leads after finishing with ``outcome``.

        ``None`` only when the graph genuinely has no edge for that outcome — the
        terminal stage, or a stage whose other outcome cannot occur. A stage or
        outcome the graph does not know is an error, not a None: the caller asked
        a question this graph cannot answer.
        """
        self.stage(key)
        if outcome not in OUTCOMES:
            raise SlopChurnerError(
                f"unknown outcome '{outcome}' (expected {OUTCOMES[0]} or {OUTCOMES[1]})"
            )
        for edge in self.edges:
            if edge.source == key and edge.outcome == outcome:
                return self.stage(edge.target)
        return None

    def successors(self, key: str) -> list[Stage]:
        """Stages ``key`` can lead to, in edge-declaration order, de-duplicated."""
        self.stage(key)
        return self._neighbours(key, outgoing=True)

    def predecessors(self, key: str) -> list[Stage]:
        """Stages that can lead to ``key``, in edge-declaration order."""
        self.stage(key)
        return self._neighbours(key, outgoing=False)

    def stages_in_order(self) -> list[Stage]:
        """Every reachable stage, breadth-first from ``entry``, deterministic.

        Edges are walked in declaration order, so the same graph always yields
        the same order: today's default is implement, test, fix, review, pr,
        done (``fix`` comes early because implement's own failure reaches it, not
        because it runs second). It is a traversal order for display and
        validation, not the running order — that is decided one outcome at a time
        by ``next_stage``.
        """
        return [self.stages[key] for key in self._reachable()]

    # Serialisation -----------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe form (stage keys kept, edge order kept) for state.json/DB."""
        return {
            "entry": self.entry,
            "terminal": self.terminal,
            "stages": {key: stage.to_dict() for key, stage in self.stages.items()},
            "edges": [edge.to_dict() for edge in self.edges],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Workflow":
        """Rebuild a workflow from :meth:`to_dict` output.

        Does not validate: a graph loaded from disk is only as trustworthy as the
        caller wants it to be, and ``validate()`` is cheap enough to run at the
        call site that decides.
        """
        stages = {
            key: Stage.from_dict(raw)
            for key, raw in dict(d.get("stages") or {}).items()
        }
        edges = [Edge.from_dict(raw) for raw in list(d.get("edges") or [])]
        return cls(
            stages=stages,
            edges=edges,
            entry=str(d.get("entry") or IMPLEMENT),
            terminal=str(d.get("terminal") or DONE),
        )

    # Validation --------------------------------------------------------------

    def validate(self) -> None:
        """Refuse a graph this loop could not run. Raises ``SlopChurnerError``.

        Checked, in order:
        1. the graph has stages, and its ``entry`` and ``terminal`` are among
           them (and every stage reports the key it is filed under);
        2. every edge names two stages that exist, with an outcome the loop can
           actually produce;
        3. every non-terminal stage has a way onward for *both* outcomes — a
           gate with no ``fail`` edge silently passes everything, a stage with no
           ``pass`` edge can never finish;
        4. every stage is reachable from ``entry``;
        5. every cycle passes through ``fix``: only the fix loop may repeat a
           stage.
        """
        self._validate_endpoints()
        self._validate_edges()
        self._validate_outcomes()
        self._validate_reachable()
        self._validate_cycles()

    def _validate_endpoints(self) -> None:
        if not self.stages:
            raise SlopChurnerError("workflow has no stages")
        for name, key in (("entry", self.entry), ("terminal", self.terminal)):
            if key not in self.stages:
                known = ", ".join(self.stages)
                raise SlopChurnerError(
                    f"{name} stage '{key}' is not in the workflow (stages: {known})"
                )
        for key, stage in self.stages.items():
            if stage.key != key:
                raise SlopChurnerError(
                    f"stage filed under '{key}' calls itself '{stage.key}'"
                )

    def _validate_edges(self) -> None:
        for edge in self.edges:
            for role in ("source", "target"):
                key = getattr(edge, role)
                if key not in self.stages:
                    raise SlopChurnerError(
                        f"edge '{edge.source}' --{edge.outcome}--> '{edge.target}' "
                        f"names an unknown {role} stage '{key}'"
                    )
            if edge.outcome not in OUTCOMES:
                raise SlopChurnerError(
                    f"edge '{edge.source}' --{edge.outcome}--> '{edge.target}' has an "
                    f"unknown outcome '{edge.outcome}' "
                    f"(expected {OUTCOMES[0]} or {OUTCOMES[1]})"
                )

    def _validate_outcomes(self) -> None:
        for key in self.stages:
            if key == self.terminal:
                continue
            produced = {edge.outcome for edge in self.edges if edge.source == key}
            for outcome in OUTCOMES:
                if outcome not in produced:
                    raise SlopChurnerError(
                        f"stage '{key}' has no '{outcome}' edge: "
                        + ("a gate with no failure path passes everything"
                           if outcome == FAIL else
                           "a stage with no pass path can never reach the terminal")
                    )

    def _validate_reachable(self) -> None:
        reachable = set(self._reachable())
        orphans = [key for key in self.stages if key not in reachable]
        if orphans:
            raise SlopChurnerError(
                f"stage(s) unreachable from entry '{self.entry}': {', '.join(orphans)}"
            )

    def _validate_cycles(self) -> None:
        cycle = self._cycle_bypassing_fix()
        if cycle:
            raise SlopChurnerError(
                f"cycle that does not pass through '{FIX}': {' -> '.join(cycle)} "
                f"(only the fix loop may repeat a stage)"
            )

    # Internals ---------------------------------------------------------------

    def _neighbours(self, key: str, *, outgoing: bool) -> list[Stage]:
        """Stages linked to ``key`` by outgoing (or incoming) edges, in order."""
        found: list[Stage] = []
        seen: set[str] = set()
        for edge in self.edges:
            if (edge.source if outgoing else edge.target) != key:
                continue
            other = edge.target if outgoing else edge.source
            if other not in self.stages or other in seen:
                continue
            seen.add(other)
            found.append(self.stages[other])
        return found

    def _reachable(self) -> list[str]:
        """Stage keys reachable from ``entry``, breadth-first, no duplicates.

        Empty when the entry stage does not exist: callers validate first.
        """
        if self.entry not in self.stages:
            return []
        order = [self.entry]
        seen = {self.entry}
        queue = deque([self.entry])
        while queue:
            key = queue.popleft()
            for edge in self.edges:
                if edge.source != key:
                    continue
                target = edge.target
                if target in seen or target not in self.stages:
                    continue
                seen.add(target)
                order.append(target)
                queue.append(target)
        return order

    def _cycle_bypassing_fix(self) -> list[str] | None:
        """One cycle that never runs through ``fix``, as its stage keys.

        Dropping ``fix`` (and every edge touching it) collapses exactly the
        cycles the fix loop is allowed to form: whatever cycle survives is one
        that repeats a stage with no repair step in it. Returns ``None`` when no
        such cycle exists.
        """
        adjacency: dict[str, list[str]] = {
            key: [] for key in self.stages if key != FIX
        }
        for edge in self.edges:
            if edge.source == FIX or edge.target == FIX:
                continue
            if edge.source in adjacency and edge.target in adjacency:
                adjacency[edge.source].append(edge.target)
        return _find_cycle(adjacency, list(adjacency))


def _find_cycle(adjacency: dict[str, list[str]], nodes: list[str]) -> list[str] | None:
    """First cycle in ``adjacency`` as ``[a, b, a]``, or ``None`` if acyclic.

    Iterative depth-first search with a colour per node (unvisited / on the
    stack / finished) so a back edge to an on-stack node is reported as that
    node's cycle. Nodes and neighbours are visited in the order given, which
    makes the reported cycle deterministic.
    """
    UNSEEN, ON_STACK, FINISHED = 0, 1, 2
    colour = {node: UNSEEN for node in nodes}

    for root in nodes:
        if colour.get(root) != UNSEEN:
            continue
        colour[root] = ON_STACK
        path = [root]
        stack: list[tuple[str, Iterator[str]]] = [(root, iter(adjacency.get(root, ())))]
        while stack:
            node, neighbours = stack[-1]
            descended = False
            for nxt in neighbours:
                state = colour.get(nxt, UNSEEN)
                if state == ON_STACK:
                    start = path.index(nxt)
                    return path[start:] + [nxt]
                if state == UNSEEN:
                    colour[nxt] = ON_STACK
                    path.append(nxt)
                    stack.append((nxt, iter(adjacency.get(nxt, ()))))
                    descended = True
                    break
            if not descended:
                colour[node] = FINISHED
                stack.pop()
                path.pop()
    return None


def default_workflow(*, self_review: bool = True) -> Workflow:
    """Today's per-task loop as a graph.

    With ``self_review=True`` this is the runner's pipeline verbatim::

        implement --pass--> test        test   --pass--> review
        implement --fail--> fix         test   --fail--> fix
        fix       --pass--> test        review --pass--> pr
        fix       --fail--> fix         review --fail--> fix
                                        pr     --pass--> done
                                        pr     --fail--> fix

    With ``self_review=False`` the optional review stage is *absent* and test
    passes straight to the PR stage — see the module docstring's "Disabling a
    stage" for why absent rather than ``enabled=False``.

    The two ``fail`` edges a reader may expect the runner to lack —
    ``implement --fail--> fix`` and ``fix --fail--> fix`` — are there because the
    runner really does them: an implement or fix agent that hard-fails (missing
    binary, timeout) leaves ``last_error`` set, and the next iteration runs the
    fix stage again. Keeping them in the graph is what lets a data-driven loop
    answer ``next_stage(stage, 'fail')`` for *every* stage instead of
    special-casing the agent stages, and it is what ``validate()`` requires.

    The returned workflow is validated before it is handed back.
    """
    stages = {
        IMPLEMENT: Stage(IMPLEMENT, "Implement", "run_agent", IMPLEMENT),
        TEST: Stage(TEST, "Tests", "run_tests", None),
        REVIEW: Stage(REVIEW, "Self-review", "run_agent", REVIEW, optional=True),
        PR: Stage(PR, "PR merge", "open_pr", None),
        FIX: Stage(FIX, "Fix", "run_agent", FIX),
        DONE: Stage(DONE, "Done", "", None),
    }
    if not self_review:
        stages.pop(REVIEW)

    edges = [
        Edge(IMPLEMENT, PASS, TEST),
        Edge(IMPLEMENT, FAIL, FIX),
        Edge(TEST, PASS, REVIEW if self_review else PR),
        Edge(TEST, FAIL, FIX),
        Edge(FIX, PASS, TEST),
        Edge(FIX, FAIL, FIX),
    ]
    if self_review:
        edges += [
            Edge(REVIEW, PASS, PR),
            Edge(REVIEW, FAIL, FIX),
        ]
    edges += [
        Edge(PR, PASS, DONE),
        Edge(PR, FAIL, FIX),
    ]

    workflow = Workflow(stages=stages, edges=edges, entry=IMPLEMENT, terminal=DONE)
    workflow.validate()
    return workflow
