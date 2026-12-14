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
  answers with an ``if`` ladder. Only the two stages an iteration *starts* from —
  the entry stage and ``fix`` — carry a ``'pass'`` edge alone, for the reason
  spelled out under "Where a failure goes".
* ``entry`` is where the task starts and ``terminal`` (``done``) is where it
  succeeds. The terminal is the only stage allowed to have no outgoing edge.
* ``thinking`` is how hard that step thinks: one of ``THINKING_LEVELS``, the
  levels ``pi --thinking`` accepts. See "How hard a stage thinks".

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

Where a failure goes
--------------------
Every stage that decides *inside* an iteration — ``test``, ``review``, ``pr``, and
any gate a reshuffled graph adds — has both a ``'pass'`` and a ``'fail'`` edge,
because the runner's next move depends on which verdict it produced. Those stages
are what :meth:`Workflow.gates` returns. The two stages an iteration begins with
do not have a ``'fail'`` edge: ``implement`` (the entry) and ``fix``, the stages
:meth:`Workflow.iteration_starts` names. In ``runner.run_task`` a hard failure at
either one (missing agent binary, timeout — returncode 127/-1) ends the iteration
with ``last_error`` set, and the loop's ``continue`` opens the next iteration at
``fix``; whether that happens once more is decided by ``cfg.max_iterations``, not
by a transition. Their failure path is the runner's retry mechanism rather than
an edge, so ``default_workflow`` gives them a ``'pass'`` edge only — the same
eight edges the pipeline is usually written down as — and
``next_stage(IMPLEMENT, 'fail')`` answers ``None`` to mean "no transition: this
iteration ended". A *gate* with no ``'fail'`` edge is the opposite case: it
cannot fail, so it passes everything, and ``validate()`` refuses that graph.

How hard a stage thinks
-----------------------
``Stage.thinking`` carries the reasoning level for one step, and
``THINKING_LEVELS`` is the vocabulary: ``off``, ``minimal``, ``low``, ``medium``,
``high``, ``xhigh``, ``max`` — the levels ``pi --thinking`` accepts. ``xhigh`` and
``max`` are opt-in on the pi side: they are offered only by models that map them
(``thinkingLevelMap`` in a model record), so a graph asking for one is honoured by
the models that support it and clamped by the ones that do not; this module keeps
the level the run asked for rather than guessing what the selected model can do.
``DEFAULT_THINKING`` (``low``) is the level a stage gets when nothing says
otherwise — the ``thinking=`` argument of ``default_workflow``, the field default,
and the answer ``Stage.from_dict`` gives to a graph saved before stages had a
level at all (an old ``state.json``, or the stage rows of a database written
before ``workflow_stages.thinking`` existed), which is what keeps a
pre-``thinking`` graph loadable instead of broken.
``normalize_thinking`` is the one place a level is read: blank or ``None`` means
the default, anything else is stripped and casefolded, and a level outside the
vocabulary is a ``SlopChurnerError`` that names the levels that are allowed.

The level belongs on the stage rather than on the run so a pipeline can ask its
steps for different effort — a fixer thinking at ``high`` behind a tester that
needs none. Whether such a graph survives being saved is then a question about
each place a graph is saved, answered outright rather than assumed:

* ``Workflow.to_dict`` writes it into every stage, ``State.workflow`` stores that
  dict in ``state.json``, and ``runner`` rebuilds the graph from it with
  ``from_dict``, so a run's persisted graph keeps the levels it was built at;
* a run's stored stage rows name a level of their own: ``workflow_stages`` has a
  ``thinking`` column per stage, written by ``Store._seed_run_workflow`` from the
  stage the graph built, so ``Store.load_workflow`` rebuilds every stage of a
  stored graph at the level its own row names (read through ``normalize_thinking``,
  which is what answers ``DEFAULT_THINKING`` for the rows of a database written
  before the column existed), ``Store.get_workflow`` reports it, and
  ``Store.set_stage_thinking`` edits one stage's level for one run. That column
  is what the web API both reports and edits: ``GET /api/runs/{id}/workflow``
  answers every stage with its own ``thinking`` plus a top-level
  ``thinking_levels`` (the levels *that run's* model supports, from
  ``agent.model_thinking_levels`` on the run's stored ``agent``/``model`` —
  ``agent.DEFAULT_THINKING_LEVELS`` for a provider-backed run or a model the
  catalog does not list), and ``PUT /api/runs/{id}/workflow`` accepts a
  ``thinking`` on any one stage entry, validated through ``normalize_thinking``
  and written with ``set_stage_thinking``; ``web._workflow_graph`` carries the
  level into the graph it hands ``engine.run``, so the stage a run edited is the
  stage the run executes at;
* a level reaches an agent through the call its own stage makes: ``runner`` hands
  each agent stage's ``Stage.thinking`` to ``run_agent(thinking=…)``, and
  ``agent.py`` appends ``--thinking <level>`` to the ``pi`` command it builds —
  the level the call was handed, otherwise the run's ``cfg.thinking``, and no flag
  at all for a blank level or an agent command that is not ``pi``. So the level a
  stage names is the level that stage's agent call asks for, and ``cfg.thinking``
  is only the level a graph is seeded with (``default_workflow(thinking=…)``, from
  ``planner.build_state`` / ``engine._apply_workflow``). Only a stage whose handler
  runs an agent (``run_agent``) has a use for one; a stage that runs no agent
  carries one so the graph stays uniform, and sends nothing.

So a level is kept wherever the graph is kept — as a graph in ``state.json``, and
as one column per stage in a run's ``workflow_stages`` rows — and every read of a
graph that names none — an old ``state.json``, a stage row from before the column,
a stage dict built by hand — answers ``DEFAULT_THINKING``.

Validation
----------
``validate()`` is what makes a data-driven pipeline safe to load: it refuses a
graph that could not be run. It raises ``SlopChurnerError`` when the entry or
terminal stage is missing, when an edge names a stage the graph does not have or
carries an outcome that is neither pass nor fail, when a non-terminal stage has
no way onward (no ``'pass'`` edge: a stage that can never finish), when a
``gates()`` stage has no ``'fail'`` edge either (a gate that cannot fail passes
everything), when a stage is unreachable from the entry, when a cycle exists
that does not pass through ``fix``, and when a stage reports a thinking level
outside ``THINKING_LEVELS``. The cycle rule is the one that keeps today's
semantics while the graph is still free to be reshuffled: repeating a stage is
the fix loop's job, so any cycle without ``fix`` in it is a stage re-running
itself forever. The thinking-level rule is what keeps a graph loaded from disk
runnable as written: every level its stages name is a level pi's ``--thinking``
accepts, so no stage ends up asking for an effort no agent call could be given.

"Non-terminal" and "gate" are not the same set, and the gap is a deliberate part
of this contract rather than a loophole: ``entry`` and ``fix`` are non-terminal
but not gates, because the failure of the two stages an iteration starts from is
retried by ``runner.run_task``'s loop instead of being routed by a transition —
see "Where a failure goes". That is also why the eight edges ``default_workflow``
builds are eight: giving ``implement`` and ``fix`` a ``'fail'`` edge would
invent transitions the pipeline does not have. ``validate()`` accepts those edges
when a hand-built graph supplies them; it never accepts their absence at a gate.

Pure graph handling: imports nothing but ``collections``/``dataclasses`` and
``.errors`` — no ``runner``/``engine``, no git, no I/O.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator

from .errors import SlopChurnerError

#: The two verdicts a stage can hand back, hence the two outcomes an edge can be
#: labelled with. ``PASS`` is the outcome every non-terminal stage needs an edge
#: for (a stage with no way onward can never finish); ``FAIL`` is the outcome
#: every *gate* — :meth:`Workflow.gates`, i.e. every stage that is neither the
#: terminal nor one of :meth:`Workflow.iteration_starts` — needs one too, while
#: the two stages an iteration starts from leave their failure to the runner's
#: retry loop. See "Where a failure goes" in the module docstring.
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

#: The reasoning levels a stage can ask for: exactly what ``pi --thinking``
#: accepts. ``xhigh`` and ``max`` are pi's opt-in levels — offered only by models
#: that map them (``thinkingLevelMap``) — so a graph may name them and the model
#: pi picks decides whether they are offered or clamped down. See "How hard a
#: stage thinks" in the module docstring.
THINKING_LEVELS: tuple[str, ...] = (
    "off", "minimal", "low", "medium", "high", "xhigh", "max",
)

#: The level a stage gets when nothing says otherwise: ``default_workflow``'s own
#: default, ``Stage``'s field default, and what a graph saved before stages
#: carried a level at all loads as.
DEFAULT_THINKING = "low"


def normalize_thinking(value: object) -> str:
    """Read one thinking level: ``None``/blank means ``DEFAULT_THINKING``.

    The only place a level is interpreted, so a level written by hand or read
    back out of a persisted graph is understood the same way: surrounding
    whitespace is dropped, case does not matter, and a level pi would not accept
    is refused here rather than surfacing later as an agent call that cannot run
    it. ``None`` and blank mean "no opinion", which is why a stage the level
    predates (an old ``state.json``, the rows of a database written before the
    ``thinking`` column, or a stage dict a caller built without the field) reads
    as the default instead of erroring.
    """
    if value is None:
        return DEFAULT_THINKING
    level = str(value).strip().casefold()
    if not level:
        return DEFAULT_THINKING
    if level not in THINKING_LEVELS:
        allowed = ", ".join(THINKING_LEVELS)
        raise SlopChurnerError(
            f"unknown thinking level '{level}' "
            f"(expected one of {allowed}, or blank for '{DEFAULT_THINKING}')"
        )
    return level


@dataclass
class Stage:
    """One node of the pipeline: a step the runner knows how to execute.

    ``thinking`` is the reasoning level this step asks for, one of
    ``THINKING_LEVELS`` and ``DEFAULT_THINKING`` when unset — and the level
    ``runner`` hands this stage's ``run_agent`` call, so it is the ``--thinking``
    flag that stage's agent call carries (see "How hard a stage thinks" in the
    module docstring). Only a stage whose handler runs an agent has a use for one:
    a stage whose handler runs no agent carries one so the graph stays uniform,
    and sends nothing. A raw constructor argument (as every other field here is)
    — ``normalize_thinking`` interprets a level that comes from data, and
    ``Workflow.validate()`` is the guard that no stage of a graph ends up outside
    the vocabulary.
    """

    key: str
    label: str
    handler: str
    template_key: str | None = None
    optional: bool = False
    enabled: bool = True
    thinking: str = DEFAULT_THINKING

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
            thinking=normalize_thinking(d.get("thinking")),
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
        terminal stage, or one of the two stages whose failure the runner's
        iteration loop owns (``entry`` and ``fix``, see "Where a failure goes"
        above): ``None`` there means "this iteration ended", not "the graph is
        broken". A stage or outcome the graph does not know is an error, not a
        None: the caller asked a question this graph cannot answer.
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

    def iteration_starts(self) -> list[str]:
        """Keys of the stages an iteration starts from: ``entry``, then ``fix``.

        ``runner.run_task`` opens every iteration at the entry stage, or at
        ``fix`` when the previous iteration ended in a failure. A stage that
        fails *there* (missing agent binary, timeout — returncode 127/-1) hands
        over to no other stage: the loop's ``continue`` re-enters at ``fix`` and
        ``cfg.max_iterations`` decides when that stops. That retry is the
        runner's mechanism, not a transition, which is why ``default_workflow``
        carries no ``'fail'`` edge for these two stages and why ``validate()``
        does not ask a gate's question of them. ``fix`` is left out when the
        graph has no ``fix`` stage at all.
        """
        starts = [self.entry]
        if FIX in self.stages and FIX != self.entry:
            starts.append(FIX)
        return starts

    def gates(self) -> list[Stage]:
        """Stages that decide *inside* an iteration, so they must be able to fail.

        Every stage except the terminal and the two in :meth:`iteration_starts`
        — today's ``test``, ``review`` and ``pr``. This is the set
        ``validate()`` holds to both outcomes: a gate with no ``'fail'`` edge
        cannot fail, so it silently passes everything and runs a different
        pipeline than the loop does.
        """
        starts = set(self.iteration_starts())
        return [
            stage
            for key, stage in self.stages.items()
            if key != self.terminal and key not in starts
        ]

    def stages_in_order(self) -> list[Stage]:
        """Every reachable stage, breadth-first from ``entry``, deterministic.

        Edges are walked in declaration order, so the same graph always yields
        the same order. ``default_workflow()`` gives implement, test, review, fix,
        pr, done: ``test`` is implement's only successor, ``review`` and ``fix``
        are test's two successors — review first because test declares its
        ``'pass'`` edge before its ``'fail'`` edge — and only then what those
        reach. ``default_workflow(self_review=False)`` gives implement, test, pr,
        fix, done. It is a traversal order for display and validation, not the
        running order — that is decided one outcome at a time by ``next_stage``.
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
        3. every non-terminal stage has a ``pass`` way onward, and every
           ``gates()`` stage — every stage that is neither the terminal nor one
           of ``iteration_starts()`` — has a ``fail`` edge too: a gate with no
           ``fail`` edge silently passes everything, a stage with no ``pass``
           edge can never finish. The two stages an iteration starts from
           (``entry`` and ``fix``) are non-terminal but own their retry through
           the runner's loop, so they need only a ``pass`` edge;
        4. every stage is reachable from ``entry``;
        5. every cycle passes through ``fix``: only the fix loop may repeat a
           stage;
        6. every stage's ``thinking`` is one of ``THINKING_LEVELS``: a level pi
           would not accept is a graph that cannot be run as written.
        """
        self._validate_endpoints()
        self._validate_edges()
        self._validate_outcomes()
        self._validate_reachable()
        self._validate_cycles()
        self._validate_thinking()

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

    def _validate_thinking(self) -> None:
        allowed = ", ".join(THINKING_LEVELS)
        for key, stage in self.stages.items():
            if stage.thinking not in THINKING_LEVELS:
                raise SlopChurnerError(
                    f"stage '{key}' has thinking level '{stage.thinking}' "
                    f"(expected one of {allowed}; '{DEFAULT_THINKING}' is the "
                    f"level a stage that asks for nothing gets)"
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
        starts = set(self.iteration_starts())
        for key in self.stages:
            if key == self.terminal:
                continue
            produced = {edge.outcome for edge in self.edges if edge.source == key}
            if PASS not in produced:
                raise SlopChurnerError(
                    f"stage '{key}' has no '{PASS}' edge: a stage with no way onward "
                    f"can never reach the terminal '{self.terminal}'"
                )
            if FAIL not in produced and key not in starts:
                raise SlopChurnerError(
                    f"stage '{key}' has no '{FAIL}' edge: a gate with no failure "
                    f"path passes everything ('{self.entry}' and '{FIX}' are the "
                    f"two stages whose failure the runner's iteration loop "
                    f"retries instead of routing)"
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


def default_workflow(
    *,
    self_review: bool = True,
    thinking: str = DEFAULT_THINKING,
) -> Workflow:
    """Today's per-task loop as a graph: 6 stages, 8 edges.

    Every stage it builds asks for ``thinking`` — the run-wide default a caller
    hands in, ``DEFAULT_THINKING`` when it has no opinion — read through
    ``normalize_thinking`` so a level given as ``' HIGH '`` or ``'High'`` is the
    same level as ``'high'``. Per-stage levels are what the field is for, so a
    caller that wants a different effort at one stage edits the stage on the graph
    this returns rather than calling this with another default; ``to_dict`` carries
    whatever levels the graph ends up with.

    Written down in the order the pipeline is usually written down in::

        implement --pass--> test
        test      --pass--> review
        test      --fail--> fix
        review    --pass--> pr
        review    --fail--> fix
        pr        --fail--> fix
        pr        --pass--> done
        fix       --pass--> test

    With ``self_review=False`` the optional review stage is *absent* (5 stages,
    6 edges) and a green test passes straight to the PR stage::

        test      --pass--> pr

    See the module docstring's "Disabling a stage" for why absent rather than
    ``enabled=False``.

    ``implement`` and ``fix`` are the only stages without a ``fail`` edge, and
    that is today's behaviour rather than an omission: they are the two stages an
    iteration starts from (``iteration_starts()``), and a hard failure in one of
    them (missing binary, timeout) ends the iteration and re-opens it at ``fix``,
    bounded by ``cfg.max_iterations`` — the runner's retry, not a transition. See
    "Where a failure goes" in the module docstring for why the gates
    (``gates()``: ``test``, ``review``, ``pr``) all do need both outcomes and
    what ``next_stage(IMPLEMENT, 'fail') == None`` means to a graph-driven caller.

    The returned workflow is validated before it is handed back.
    """
    level = normalize_thinking(thinking)
    stages = {
        IMPLEMENT: Stage(IMPLEMENT, "Implement", "run_agent", IMPLEMENT,
                         thinking=level),
        TEST: Stage(TEST, "Tests", "run_tests", None, thinking=level),
        REVIEW: Stage(REVIEW, "Self-review", "run_agent", REVIEW, optional=True,
                      thinking=level),
        PR: Stage(PR, "PR merge", "open_pr", None, thinking=level),
        FIX: Stage(FIX, "Fix", "run_agent", FIX, thinking=level),
        DONE: Stage(DONE, "Done", "", None, thinking=level),
    }
    if not self_review:
        stages.pop(REVIEW)

    edges = [
        Edge(IMPLEMENT, PASS, TEST),
        Edge(TEST, PASS, REVIEW if self_review else PR),
        Edge(TEST, FAIL, FIX),
    ]
    if self_review:
        edges += [
            Edge(REVIEW, PASS, PR),
            Edge(REVIEW, FAIL, FIX),
        ]
    edges += [
        Edge(PR, FAIL, FIX),
        Edge(PR, PASS, DONE),
        Edge(FIX, PASS, TEST),
    ]

    workflow = Workflow(stages=stages, edges=edges, entry=IMPLEMENT, terminal=DONE)
    workflow.validate()
    return workflow
