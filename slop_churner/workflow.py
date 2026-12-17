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
  are named after. ``label`` is the human name for a UI/console. A stage a run
  added has a key of its own, and nothing here cares: the only key with meaning
  beyond its own row is ``FIX``, the stage a cycle may repeat.
* ``handler`` names the kind of step that runs it: ``run_agent`` for the three
  agent stages, ``run_tests``, ``run_command`` (a stage's own shell gate),
  ``open_pr``, and ``''`` for ``done`` (which ends the task and runs nothing).
  Three stages share ``run_agent`` on purpose — they differ in *which prompt* they
  send, which is what ``template_key`` carries (the key into
  ``slop_churner/prompts.py``: ``implement`` / ``review`` / ``fix``), in *how their
  result is judged*, which is what ``gate`` states outright (``none`` for the agent
  stages another stage judges, ``verdict`` for the ones that pass only on an
  ``APPROVE`` line), and a ``run_command`` stage carries the ``command`` its exit
  code judges. ``prompt`` is the instruction body *this run* saved for the stage:
  ``None`` while it saved none, i.e. the stage sends the shipped body its template
  names.
* An ``Edge`` is a transition ``(source, outcome, target)`` where ``outcome`` is
  the runner's verdict for the stage: ``'pass'`` or ``'fail'``. One edge per
  outcome makes ``next_stage(key, outcome)`` the single place the "what happens
  next?" question is answered, which is exactly the question the runner currently
  answers with an ``if`` ladder. Only the two stages an iteration *starts* from —
  the entry stage and ``fix`` — carry a ``'pass'`` edge alone, for the reason
  spelled out under "Where a failure goes".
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

Validation
----------
``validate()`` is what makes a data-driven pipeline safe to load: it refuses a
graph that could not be run. It raises ``SlopChurnerError`` when the entry or
terminal stage is missing, when an edge names a stage the graph does not have or
carries an outcome that is neither pass nor fail, when a non-terminal stage has
no way onward (no ``'pass'`` edge: a stage that can never finish), when a
``gates()`` stage has no ``'fail'`` edge either (a gate that cannot fail passes
everything), when a stage is unreachable from the entry, and when a cycle exists
that does not pass through ``fix``. That last rule is the one that keeps today's
semantics while the graph is still free to be reshuffled: repeating a stage is
the fix loop's job, so any cycle without ``fix`` in it is a stage re-running
itself forever.

"Non-terminal" and "gate" are not the same set, and the gap is a deliberate part
of this contract rather than a loophole: ``entry`` and ``fix`` are non-terminal
but not gates, because the failure of the two stages an iteration starts from is
retried by ``runner.run_task``'s loop instead of being routed by a transition —
see "Where a failure goes". That is also why the eight edges ``default_workflow``
builds are eight: giving ``implement`` and ``fix`` a ``'fail'`` edge would
invent transitions the pipeline does not have. ``validate()`` accepts those edges
when a hand-built graph supplies them; it never accepts their absence at a gate.

Reshaping the graph
-------------------
``add_stage``/``remove_stage``/``set_edge``/``remove_edge``/``set_entry``/
``set_terminal`` are how a graph stops being a fixed pipeline: each one mutates
``self`` in place, runs ``validate()`` before it returns, and leaves the graph
untouched when the result would not run (they raise, so a caller that caught the
error is holding the graph it started with). ``add_stage`` is the one a UI
actually wants: it *splices* a stage into an existing transition —
``add_stage(Stage("lint", …), source=TEST, outcome=PASS)`` leaves the test stage
passing on to ``lint``, ``lint`` passing on to whatever the test stage used to
reach, and gives the new node its own ``'fail'`` edge to ``fix``, so a caller
never has to hand wire edges into the shape ``validate()`` rejects: a node with
only a ``'pass'`` edge is a gate that cannot fail, and the splice is what produces
a node that can.

What the splice rule needs is a ``fix`` stage to fail back to and a target that
decides what the new stage passes on to; what ``remove_stage`` refuses is the
entry stage, the terminal, and ``fix`` itself — removing any of those is a
different pipeline, not a smaller one, and ``set_entry``/``set_terminal`` exist
to say that change out loud instead of leaving it implicit.

Each of those calls validates what it produced, which is what makes one refused
edit change nothing. It also makes some *sequences* impossible — moving the
terminal means one stage gains a way onward exactly as another stops leading on,
and no intermediate graph validates — so ``batch`` opens a block in which the
reshaping calls skip their own check and the block as a whole is validated once,
putting every one of them back if the result cannot be run.

Pure graph handling: imports nothing but ``collections``/``contextlib``/
``dataclasses`` and ``.errors`` — no ``runner``/``engine``, no git, no I/O.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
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

#: The stage keys ``default_workflow()`` ships. A stage key outside this set is one
#: a run added, which is the question to answer before offering to delete a stage:
#: ``optional`` (the store's rule for what may be removed) is true of ``review``
#: too, so "can this go?" and "did somebody add this?" are different questions.
SHIPPED_STAGE_KEYS: frozenset[str] = frozenset({IMPLEMENT, TEST, REVIEW, FIX, PR, DONE})

#: The handler kinds ``runner.run_task`` knows how to execute, i.e. what
#: ``Stage.handler`` names. A stage is runnable because of its *kind*, not its
#: key: a stage a user added called ``lint`` runs the same block a pipeline has
#: always run for a shell gate. ``RUN_AGENT`` is a fresh-context agent call,
#: ``RUN_TESTS`` the run's own test command, ``RUN_COMMAND`` a command the stage
#: carries itself, ``OPEN_PR`` the commit-and-merge step, and ``NOOP`` the
#: terminal stage, which ends the walk rather than doing anything.
RUN_AGENT = "run_agent"
RUN_TESTS = "run_tests"
RUN_COMMAND = "run_command"
OPEN_PR = "open_pr"
NOOP = ""
HANDLER_KINDS: tuple[str, ...] = (RUN_AGENT, RUN_TESTS, RUN_COMMAND, OPEN_PR, NOOP)

#: How a ``RUN_AGENT`` stage turns an agent's answer into an outcome.
#: ``GATE_NONE``: the agent ran, so the stage passed (what ``implement`` and
#: ``fix`` do — the gate that judges their work is the test stage's job).
#: ``GATE_VERDICT``: the stage passes only on an ``APPROVE`` line, the way
#: ``review`` does (``slop_churner/review.py`` parses it). The kinds that decide
#: by exit code (``RUN_TESTS``, ``RUN_COMMAND``) or not at all (``NOOP``) ignore
#: this field; it is what makes two stages with the same handler behave
#: differently, in the same way ``template_key`` does for the prompt they send.
GATE_NONE = "none"
GATE_VERDICT = "verdict"
GATES: tuple[str, ...] = (GATE_NONE, GATE_VERDICT)


@dataclass
class Stage:
    """One node of the pipeline: a step the runner knows how to execute.

    ``handler`` is the kind of step (see ``HANDLER_KINDS``); the three fields
    after it are what makes one kind behave like several stages:
    ``template_key`` picks the prompt body an agent stage sends,
    ``gate`` picks how that agent's answer becomes an outcome, and
    ``command`` is the shell command a ``RUN_COMMAND`` stage runs. ``prompt`` is
    *this run's* body for the stage — what ``workflow_stages.prompt_body``
    holds — so a graph carried through ``state.json`` or ``Workflow.to_dict()``
    still says what its stages say, without its caller going back to the DB.
    """

    key: str
    label: str
    handler: str
    template_key: str | None = None
    optional: bool = False
    enabled: bool = True
    gate: str = GATE_VERDICT
    command: str | None = None
    prompt: str | None = None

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
            gate=str(d.get("gate") or GATE_VERDICT),
            command=d.get("command"),
            prompt=d.get("prompt"),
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
    # How many `batch` blocks are currently deferring this graph's validation.
    # Not part of what a graph *is*, so it is excluded from equality and repr.
    deferred: int = field(default=0, init=False, repr=False, compare=False)
    # The entry/terminal moves made inside the current `batch` block, as (role, key).
    # Moving a fixed point is what usually strands a stage, and a `batch` defers reporting
    # that to the end of the block — where `validate()` needs to know the *move* was the
    # fault, not the stages it left unreachable. A move made one call at a time names itself
    # at the call instead, so it is not recorded. Not part of what a graph *is*, so it is
    # excluded from equality and repr.
    fixed_moves: list[tuple[str, str]] = field(default_factory=list, init=False,
                                               repr=False, compare=False)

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

    # Reshaping ---------------------------------------------------------------

    def add_stage(self, stage: Stage, *, source: str, outcome: str = PASS) -> Stage:
        """Splice ``stage`` into the ``source --outcome--> target`` transition.

        ``test --pass--> review`` becomes ``test --pass--> lint --pass--> review``,
        with ``lint --fail--> fix`` alongside it, so the new stage is a gate like
        every other stage inside an iteration rather than a node a failing run can
        fall through. Splicing rather than hand-wiring is the point: the shape this
        produces is the shape ``validate()`` accepts, whereas a caller that added a
        node and one edge would most likely be refused for a missing ``'fail'``
        edge, a missing ``'pass'`` edge or an unreachable node.

        Refused, all before anything is kept: a key the graph already has (re-aim
        it with ``set_edge`` instead), a transition the graph does not have, an
        outcome it cannot produce, no ``fix`` stage for the new gate to fail back
        to, and a resulting graph ``validate()`` rejects — in which case the graph
        is left exactly as it was, the spliced transition included (see
        :meth:`_reshaping`).
        """
        if stage.key in self.stages:
            raise SlopChurnerError(
                f"the workflow already has a stage '{stage.key}' "
                f"(stages: {', '.join(self.stages)})"
            )
        self.stage(source)
        if outcome not in OUTCOMES:
            raise SlopChurnerError(
                f"unknown outcome '{outcome}' (expected {OUTCOMES[0]} or {OUTCOMES[1]})"
            )
        at = self._edge_index(source, outcome)
        target = self.edges[at].target
        if FIX not in self.stages:
            raise SlopChurnerError(
                f"cannot insert '{stage.key}' into a graph with no '{FIX}' stage: "
                f"every stage spliced into an iteration is a gate, so it needs "
                f"somewhere to fail back to"
            )

        with self._reshaping():
            self.stages[stage.key] = stage
            # Replace the spliced edge in place: edge order is what `successors()`
            # and `stages_in_order()` report, so a node spliced onto an edge is
            # traversed where that edge was rather than last.
            self.edges[at:at + 1] = [Edge(source, outcome, stage.key),
                                     Edge(stage.key, PASS, target),
                                     Edge(stage.key, FAIL, FIX)]
            # The failure edge goes to `fix` even when the transition being spliced
            # already led there (a gate spliced onto `test --fail--> fix`): two
            # outcomes may share a target — a gate that cannot rescue the run hands
            # it to the repair stage either way.
            self._validate_now()
        return stage

    def insert_before(self, stage: Stage, before: str) -> Stage:
        """Insert ``stage`` ahead of ``before``, taking over every way into it.

        The other half of ``add_stage``: that one splits a transition the caller can
        name, this one names the *stage* to land in front of. Every transition that
        led to ``before`` — however many gates declared one, ``pass`` and ``fail``
        alike — now leads to the new stage, which then leads on to ``before`` and,
        when it fails, to ``fix``. ``review --pass--> pr`` and ``review --fail--> fix``
        with a gate inserted before ``pr`` become ``review --pass--> gate``,
        ``review --fail--> fix`` unchanged, plus ``gate --pass--> pr``,
        ``gate --fail--> fix``.

        In front of the entry stage it is how a run adds a stage *before anything
        else*: the entry has no way in (a valid graph cannot point at it — such an
        edge would be a cycle that never passes through ``fix``), so the new stage
        becomes the entry and leads on to the stage it preceded. That is what
        "add a triage stage to this pipeline" means, and it is the reason
        ``set_entry`` is rarely what a caller wants: the entry moves by the stage
        being inserted, not by being declared. The stage pushed off the front stops
        being one of the two stages an iteration starts from, so it is given the
        ``fail`` edge its retry used to be: ``implement --fail--> fix`` is where the
        runner already sent a hard failure, now stated as a transition. Taking the
        inserted stage back out with ``remove_stage`` hands the entry back but keeps
        that edge, which is the same routing either way.

        Refused, like ``add_stage``: a key the graph already has, a stage to land in
        front of that this graph does not have, no ``fix`` stage for the new gate to
        fail back to, and a resulting graph ``validate()`` rejects — with the graph
        put back exactly as it was.
        """
        if stage.key in self.stages:
            raise SlopChurnerError(
                f"the workflow already has a stage '{stage.key}' "
                f"(stages: {', '.join(self.stages)})"
            )
        ahead = self.stage(before)
        if ahead.key == self.terminal:
            raise SlopChurnerError(
                f"cannot insert '{stage.key}' in front of the terminal stage "
                f"'{before}': the terminal is where the walk ends, so a stage in "
                f"front of it belongs on the transition that reaches it "
                f"(use 'add_stage' with that stage as the source)"
            )
        if FIX not in self.stages:
            raise SlopChurnerError(
                f"cannot insert '{stage.key}' into a graph with no '{FIX}' stage: "
                f"every stage inserted into an iteration is a gate, so it needs "
                f"somewhere to fail back to"
            )

        with self._reshaping():
            self.stages[stage.key] = stage
            # Retarget in place: the transitions into `before` keep their slots in
            # the declaration order, which is what traversal order is read from, so
            # the new stage is reached exactly where its predecessor used to reach
            # the stage it now precedes.
            self.edges = [Edge(e.source, e.outcome, stage.key) if e.target == before else e
                          for e in self.edges]
            self.edges += [Edge(stage.key, PASS, before), Edge(stage.key, FAIL, FIX)]
            if before == self.entry:
                # Nothing led to the entry, so the only way the new stage is reachable
                # at all is as the stage the iteration starts from — and the stage it
                # interrupts is now an ordinary stage inside an iteration, which has
                # to say where its failure goes.
                self.entry = stage.key
                if self.next_stage(before, FAIL) is None:
                    self.edges.append(Edge(before, FAIL, FIX))
            self._validate_now()
        return stage

    def remove_stage(self, key: str) -> Stage:
        """Take ``key`` out of the graph, joining what led to it to where it led.

        Each edge arriving at ``key`` is retargeted to the stage ``key`` would have
        gone to *for that same outcome* — a red test that routed into a removed
        review stage routes to review's failure target, not to its success one —
        falling back to the ``'pass'`` target when ``key`` carried no edge for that
        outcome. Then every edge touching ``key`` goes with it.

        Refused: the terminal, ``fix`` (the stage every failed gate routes back to,
        and the only stage a cycle may repeat — which ``iteration_starts`` and
        ``_cycle_bypassing_fix`` both name outright), and the entry stage *when there
        is nothing to start at instead*: removing the first stage of a pipeline hands
        the entry to the stage it led to, which is how a stage inserted in front of
        the entry (``insert_before``) is taken back out. A caller that wants a
        different entry or terminal says so with ``set_entry``/``set_terminal``
        first. Whether a stage may be removed at all is policy, not graph shape: the
        store refuses to remove a stage the graph does not mark ``optional``, which
        is what keeps a shipped pipeline whole.
        """
        stage = self.stage(key)
        if key == self.terminal:
            raise SlopChurnerError(
                f"cannot remove the terminal stage '{key}': the graph would have no "
                f"stage a task is finished at (move the terminal first with "
                f"'set_terminal')"
            )
        if key == FIX:
            raise SlopChurnerError(
                f"cannot remove '{FIX}': every failed gate routes back to it, and "
                f"it is the only stage a cycle is allowed to repeat"
            )
        promoted: Stage | None = None
        if key == self.entry:
            # The entry has no way in, so the graph does not need relinking — it needs
            # a new starting point, and the only candidate is the stage the entry
            # itself led to.
            promoted = self.next_stage(key, PASS)
            if promoted is None:
                raise SlopChurnerError(
                    f"cannot remove the entry stage '{key}': it has no '{PASS}' stage "
                    f"to hand the start of the iteration on to"
                )

        with self._reshaping():
            # Retarget before dropping: the retargeting is defined by the edges
            # `key` still has, and they are what the drop below removes. New Edge
            # objects throughout, so a caller holding one of this graph's edges is
            # not watching it change under them.
            linked: list[Edge] = []
            for edge in self.edges:
                if edge.target != key:
                    linked.append(edge)
                    continue
                nxt = self.next_stage(key, edge.outcome) or self.next_stage(key, PASS)
                if nxt is None:  # validate() keeps this from happening; belt and braces
                    raise SlopChurnerError(
                        f"cannot remove '{key}': it has no stage to hand "
                        f"'{edge.source}' on to"
                    )
                linked.append(Edge(edge.source, edge.outcome, nxt.key))
            self.edges = [e for e in linked if e.source != key and e.target != key]
            self.stages.pop(key)
            if promoted is not None:
                self.entry = promoted.key
            self._validate_now()
        return stage

    def set_edge(self, source: str, outcome: str, target: str) -> Edge:
        """Point ``source --outcome-->`` at ``target``, adding it when it has none.

        One transition per outcome per stage — the same rule ``workflow_edges``'
        ``(run_id, source, outcome)`` key enforces in the DB — so this is a
        re-aim: ``test --fail--> lint`` instead of ``test --fail--> fix`` sends
        every red test to a new gate instead of straight to the fix agent.
        """
        self.stage(source)
        self.stage(target)
        if outcome not in OUTCOMES:
            raise SlopChurnerError(
                f"unknown outcome '{outcome}' (expected {OUTCOMES[0]} or {OUTCOMES[1]})"
            )
        edge = Edge(source, outcome, target)
        existed = any(e.source == source and e.outcome == outcome for e in self.edges)
        with self._reshaping():
            if existed:
                # Replace the stage's own transition for that outcome rather than
                # appending a second one: `next_stage` answers with the first edge
                # it finds, so an added duplicate would hide the re-aim instead of
                # being it.
                self.edges[self._edge_index(source, outcome)] = edge
            else:
                self.edges.append(edge)
            self._validate_now()
        return edge

    def remove_edge(self, source: str, outcome: str) -> Edge:
        """Drop the ``source --outcome-->`` transition.

        Usually a refusal rather than an edit: a stage with no ``'pass'`` edge can
        never reach the terminal and a gate with no ``'fail'`` edge passes
        everything, and ``validate()`` rejects both. It is here because a caller
        reshaping a graph has to be able to unlink two stages before relinking
        them, and "no: that leaves a stage with no way onward" is the answer that
        says so instead of storing a graph nothing can run.
        """
        at = self._edge_index(source, outcome)
        with self._reshaping():
            edge = self.edges.pop(at)
            self._validate_now()
        return edge

    def set_entry(self, key: str) -> Stage:
        """Make ``key`` the stage an iteration starts from.

        This moves which stages ``iteration_starts()`` names, and with them which
        stages ``gates()`` holds to both outcomes: the new entry joins ``fix`` as
        the pair whose failure the runner's retry loop owns rather than a
        transition, so the stage it replaces now needs its own ``'fail'`` edge.

        It also usually strands something, which is why the stranded stages are
        named here rather than left to ``validate()`` five checks later: the entry
        has no way in, so moving it leaves the stage it moved off — and everything
        only that stage reached — with no stage leading to them. The way to make a
        pipeline start later is ``insert_before`` (a stage in front of the entry
        becomes the entry) or ``remove_stage`` on the front stage (which hands the
        start to the stage it led to), not a declared entry.
        """
        self.stage(key)
        with self._reshaping():
            self.entry = key
            # Outside a block the move reports itself (`_refuse_stranded`); inside one the
            # report is owed to the end of the block, so the move is left there to be named.
            if self.deferred:
                self.fixed_moves.append(("entry", key))
            self._refuse_stranded(key, "entry")
            self._validate_now()
        return self.stages[key]

    def set_terminal(self, key: str) -> Stage:
        """Make ``key`` the stage a task is finished at.

        What the graph must look like for that to be a pipeline is ``validate()``'s
        rule, not this call's — the terminal may not lead on to anything (it ends
        the walk) and may not name a handler either (a terminal *runs* nothing:
        `runner.run_task`'s terminal handler marks the task done and cleans up the
        worktree). Kept there rather than here because moving a terminal is a
        two-step reshape — the stage that stops being it gains a way onward as this
        one stops leading on — and only a :meth:`batch` can hold the pair. The
        refusal is worded the same either way (see :meth:`_stranded_message`);
        inside a block it arrives at the end of it instead of the middle.

        What this call does say up front is which stages the move stranded, because
        that is what it usually strands: the stage that *was* the terminal has no
        way in once the transition that reached it is re-aimed, and a shipped
        pipeline's terminal is not a stage the store will delete.
        """
        self.stage(key)
        with self._reshaping():
            self.terminal = key
            if self.deferred:
                self.fixed_moves.append(("terminal", key))
            self._refuse_stranded(key, "terminal")
            self._validate_now()
        return self.stages[key]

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
           them (and every stage reports the key it is filed under); the terminal
           leads on to nothing and runs nothing, because it is where the walk ends;
        2. every edge names two stages that exist, with an outcome the loop can
           actually produce;
        3. every non-terminal stage has a ``pass`` way onward, and every
           ``gates()`` stage — every stage that is neither the terminal nor one
           of ``iteration_starts()`` — has a ``fail`` edge too: a gate with no
           ``fail`` edge silently passes everything, a stage with no ``pass``
           edge can never finish. The two stages an iteration starts from
           (``entry`` and ``fix``) are non-terminal but own their retry through
           the runner's loop, so they need only a ``pass`` edge;
        4. every stage names a handler this runner implements, a gate it can
           answer, and (for a command stage) the command it runs;
        5. every stage is reachable from ``entry``: a stage nothing leads to is a
           stage no run ever runs;
        6. every cycle passes through ``fix``: only the fix loop may repeat a
           stage.

        Outcomes are checked before reachability because that is the causal order
        for a graph with an edge missing: the missing edge is the fault, the
        stages it no longer reaches are the symptom. A graph whose *entry* or
        *terminal* was moved reports the move rather than the orphaned stages —
        from the reshaping call itself when the graph was reshaped one call at a
        time, and from here when the move happened inside a :meth:`batch`, where
        ``fixed_moves`` says which move it was.
        """
        self._validate_endpoints()
        self._validate_edges()
        self._validate_outcomes()
        self._validate_handlers()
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

        # ...and what the terminal *is*: the stage a task is finished at, which is
        # the one stage allowed to have no way onward, and the one that runs nothing
        # to get there (`runner.run_task`'s terminal handler ends the walk).
        terminal = self.stages[self.terminal]
        if terminal.handler != NOOP:
            raise SlopChurnerError(
                f"terminal stage '{self.terminal}' runs handler '{terminal.handler}', "
                f"but the terminal ends the walk rather than doing a job (point a "
                f"stage's '{PASS}' edge at one that runs nothing to end the walk at)"
            )
        outgoing = [edge for edge in self.edges if edge.source == self.terminal]
        if outgoing:
            where = ", ".join(f"--{e.outcome}--> {e.target}" for e in outgoing)
            raise SlopChurnerError(
                f"terminal stage '{self.terminal}' still leads on {where}: the "
                f"terminal is the stage a task is finished at, so no walk leaves it "
                f"(give it no outgoing edges, or make another stage the terminal)"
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

    def _validate_handlers(self) -> None:
        """Every stage names a handler this runner implements, and can answer.

        Checked here rather than left to the walk: ``runner.run_task`` fails the
        task when a stage has no handler, but a *stored* graph with a handler
        nobody implements is a broken record, and refusing it where it is written
        is what keeps ``validate()`` the single place "can this graph be run?" is
        answered. A stage whose handler needs a command is also asked for one, a
        stage whose handler is an agent for a gate it could answer: a
        ``run_command`` stage with no command passes everything for no reason, and
        a gate value that is neither of the two the runner parses is a stage whose
        agent's answer is thrown away.
        """
        for key, stage in self.stages.items():
            if stage.handler not in HANDLER_KINDS:
                raise SlopChurnerError(
                    f"stage '{key}' names handler '{stage.handler}', which this "
                    f"runner does not implement (handlers: "
                    f"{', '.join(kind or '(no-op)' for kind in HANDLER_KINDS)})"
                )
            if stage.gate not in GATES:
                raise SlopChurnerError(
                    f"stage '{key}' has gate '{stage.gate}', which is neither "
                    f"'{GATE_NONE}' (pass when the agent ran) nor '{GATE_VERDICT}' "
                    f"(pass only on an APPROVE line)"
                )
            if stage.handler == RUN_COMMAND and not (stage.command or "").strip():
                raise SlopChurnerError(
                    f"stage '{key}' runs a command but carries none "
                    f"(a '{RUN_COMMAND}' stage needs its own command, otherwise it "
                    f"passes everything for no reason)"
                )

    def _validate_reachable(self) -> None:
        reachable = set(self._reachable())
        orphans = [key for key in self.stages if key not in reachable]
        if not orphans:
            return
        if self.fixed_moves:
            # A fixed point moved in the block being validated: the move is the fault and the
            # unreachable stages are the symptom, so the caller is told about the move — which is
            # also the only way they can see that `insert_before` was the operation they wanted.
            # An entry move is the one that leaves stages with no way in, so it is named in
            # preference to a terminal move made in the same block.
            role, moved = next((mv for mv in reversed(self.fixed_moves) if mv[0] == "entry"),
                               self.fixed_moves[-1])
            raise SlopChurnerError(self._stranded_message(role, moved, orphans))
        raise SlopChurnerError(
            f"stage(s) unreachable from entry '{self.entry}': {', '.join(orphans)} "
            f"(a stage nothing leads to is a stage no run ever runs)"
        )

    def _validate_cycles(self) -> None:
        cycle = self._cycle_bypassing_fix()
        if cycle:
            raise SlopChurnerError(
                f"cycle that does not pass through '{FIX}': {' -> '.join(cycle)} "
                f"(only the fix loop may repeat a stage)"
            )

    # Internals ---------------------------------------------------------------

    def _edge_index(self, source: str, outcome: str) -> int:
        """Where ``source --outcome-->`` is declared; error when the graph has none.

        The index rather than the edge, because a splice *replaces* that slot (and
        edge order is what traversal order is read from) rather than appending a
        transition at the end of the list.
        """
        for i, edge in enumerate(self.edges):
            if edge.source == source and edge.outcome == outcome:
                return i
        known = [f"{e.source} --{e.outcome}--> {e.target}"
                 for e in self.edges if e.source == source]
        nowhere = f"'{source}' has no outgoing edges at all"
        raise SlopChurnerError(
            f"stage '{source}' has no '{outcome}' transition to reshape ("
            f"{', '.join(known) or nowhere})"
        )

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Reshape several times, validating once at the end of the block.

        Per-call validation is the default because one refused edit should change
        nothing. It also makes some *sequences* impossible, and moving the terminal
        is the example: the stage that stops being the terminal needs a ``'pass'``
        edge to lead on to, and the stage becoming it must stop leading on, and
        neither of those intermediate graphs validates. A caller relinking a
        pipeline (a UI dragging a stage from one link to another, a store applying
        ``set_entry`` and ``set_terminal`` together) needs the block to be the thing
        that is checked, not each step inside it.

        Inside the block every reshaping call skips its own ``validate()``; at the
        end of the block the graph is validated once, and a refusal puts the whole
        block back — the same all-or-nothing rule :meth:`_reshaping` applies to one
        call, applied to the set of calls.
        """
        with self._reshaping():
            self.deferred += 1
            mark = len(self.fixed_moves)   # the moves belong to this block, not to its caller
            try:
                yield
                self.validate()
            finally:
                self.deferred -= 1
                del self.fixed_moves[mark:]

    @contextmanager
    def _reshaping(self) -> Iterator[None]:
        """Put the graph back as it was if the reshaping inside ``with`` is refused.

        Every reshaping method runs the mutation, then ``validate()``, and
        ``validate()`` is the one that knows whether the result can be run — which
        means a refusal arrives *after* the mutation has already replaced an edge
        or dropped a stage. A splice is the worst case: ``add_stage`` overwrites
        ``test --pass--> review`` with two edges and its own node, so a splice
        refused for, say, a handler the runner does not implement would otherwise
        leave behind a graph with no review stage and no error to show for it.
        Holding a copy of the three things a graph *is* (its stages, its edges in
        declaration order, its entry and terminal) and restoring them on any raise
        is what makes every one of these methods all-or-nothing, so a caller
        holding a ``SlopChurnerError`` is still holding the graph it started with.

        The copies are of the stages themselves, not just of the mapping: ``Stage`` is
        an ordinary mutable dataclass, so a snapshot that shared them would restore a
        graph whose *nodes* had been edited — which is what a reshape that tweaks a
        stage and then breaks the graph around it does.
        """
        stages = {key: replace(stage) for key, stage in self.stages.items()}
        edges = [Edge(e.source, e.outcome, e.target) for e in self.edges]
        entry, terminal = self.entry, self.terminal
        try:
            yield
        except Exception:
            self.stages, self.edges = stages, edges
            self.entry, self.terminal = entry, terminal
            raise

    def _validate_now(self) -> None:
        """Validate, unless a :meth:`batch` block is deferring the check to its end.

        The one place the "did this edit leave a runnable graph?" question is asked,
        so a reshaping method cannot skip it by accident: with no batch open this
        behaves exactly like calling ``validate()`` itself.
        """
        if not self.deferred:
            self.validate()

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

    def _refuse_stranded(self, moved: str, role: str) -> None:
        """Name the stages a moved entry or terminal leaves with no way in.

        ``validate()`` catches this too, five checks later, as "stage(s)
        unreachable" — true, but it reads like the *stages* are the problem when
        the problem is that the fixed point they hung off moved. Saying it here, at
        the move, is what lets a caller see the operation they should have used:
        `insert_before` to put a stage at the front of a pipeline, `remove_stage` on
        the front stage to make the next one the start.

        Skipped inside a :meth:`batch`, where an intermediate graph is expected to
        strand a stage on purpose — the relink that ends the walk at a new stage
        removes the old terminal as its next step, and `batch` validates the pair. The
        move is recorded all the same, so the check at the end of the block says the
        same thing (`_validate_reachable`), and a graph whose fixed point moved reports
        the move whether or not it was reshaped one call at a time.
        """
        if self.deferred:
            return
        stranded = [key for key in self.stages if key not in set(self._reachable())]
        if not stranded:
            return
        raise SlopChurnerError(self._stranded_message(role, moved, stranded))

    def _stranded_message(self, role: str, moved: str, stranded: list[str]) -> str:
        """The refusal for a fixed-point move, written once and used at both reporting points.

        The move itself (`_refuse_stranded`) and the reachability check that closes a `batch`
        say the same thing, so a caller who moved a fixed point through `Store.edit_workflow`
        is told what one who called `Workflow.set_entry` directly is told — including which
        operation they should have used, which depends on which fixed point moved.
        """
        named = ", ".join(sorted(stranded))
        them = "them" if len(stranded) > 1 else "it"
        way = ("a pipeline gets its first stage by inserting one in front with 'insert_before', "
               "or by removing the stage at the front, which hands the start to the stage it "
               "led to" if role == "entry" else
               "a pipeline ends the walk by pointing a stage's 'pass' edge at one that runs "
               "nothing, which is what a terminal stage does")
        return (f"cannot move the {role} stage to '{moved}': {named} would be left with no "
                f"stage leading to {them}, so no run would ever run {them} ({way})")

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
    """Today's per-task loop as a graph: 6 stages, 8 edges.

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

    The returned workflow is validated before it is handed back. Every stage names
    its ``gate`` outright — ``GATE_NONE`` for the two agent stages whose work the
    test stage judges and for the stages that run no agent, ``GATE_VERDICT`` for
    the reviewer — so a graph built here and a graph a caller reshapes with
    ``add_stage`` (whose stages default to ``GATE_VERDICT``, the gate a caller
    adding a check wants) say the same thing either way.
    """
    stages = {
        IMPLEMENT: Stage(IMPLEMENT, "Implement", RUN_AGENT, IMPLEMENT,
                         gate=GATE_NONE),
        TEST: Stage(TEST, "Tests", RUN_TESTS, None, gate=GATE_NONE),
        REVIEW: Stage(REVIEW, "Self-review", RUN_AGENT, REVIEW, optional=True,
                      gate=GATE_VERDICT),
        PR: Stage(PR, "PR merge", OPEN_PR, None, gate=GATE_NONE),
        FIX: Stage(FIX, "Fix", RUN_AGENT, FIX, gate=GATE_NONE),
        DONE: Stage(DONE, "Done", NOOP, None, gate=GATE_NONE),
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
