"""Offline tests for the graph-driven per-task loop in slop_churner/runner.py.

`runner.run_task` no longer hardcodes implement → test → review → PR: it walks the
stage graph on `state.workflow` (`slop_churner/workflow.py`), running whichever
block the stage's own `handler` kind and prompt contract select
(`runner.handler_for`) and asking
`Workflow.next_stage(key, 'pass'|'fail')` what to run next. What is under test
here is that the walk produces today's pipeline from today's graph, and that the
routing *is* the graph's:

* no graph on the state → `default_workflow(self_review=cfg.self_review)`, and the
  stages come out `implement, test, review, pr`;
* a graph that is on the state (saved, reloaded) drives the walk instead;
* a red test stage routes through `fix` and back: `implement, test, fix, test,
  review, pr`, with the fix prompt carrying the stage that failed and its log;
* a rejecting reviewer routes to `fix` the same way, and the reviewer is told the
  test stage's own output;
* a graph with the review stage left out — or present but `enabled=False` — runs
  `implement, test, pr` and sends no review prompt at all;
* and the two ways of getting there are the same pipeline: a `state.workflow`
  restated from a `Store`-seeded run whose review stage was switched off (what a
  web run hands the engine) walks `implement, test, pr` just as a config with
  `self_review=False` and no stored graph does — and the stored graph wins over a
  `cfg.self_review` that still says yes;
* `cfg.max_iterations` bounds *attempts* (one implement-or-fix run each) exactly as
  before, and a task that runs out fails with `last_error` still leading with
  `stage=<the stage that last failed>`;
* a hard infra failure (rc 127) at a stage an iteration starts from re-opens the
  next attempt at `fix`, as the loop's retry rather than as a transition;
* a graph the runner cannot walk — a stage whose handler no runner implements, or a
  gate with no failure edge — is refused before any stage runs, naming the stage;
* what each agent stage *sends* is the body its run saved: a stored edit to
  `implement`, `fix` or `review` is what that stage's agent is given (with this run's
  task, failure and test evidence still filled into it), an untouched run sends the
  wording its contract ships, and a stage a run added that borrows a shipped contract
  keeps its own instructions instead of quietly sending the shipped ones.

Agent, test and PR stages are stubbed the way tests/retry_test.py stubs them: the
runner looks `run_agent`, `run_tests` and `open_pr` up on its own module, so
swapping those three names drives every stage without an agent, a test command or
a merge, and every call is recorded so a test can see which prompt a stage sent.

Run:  python3 -m pytest -q tests/workflow_runner_test.py
      python3 tests/workflow_runner_test.py
"""
from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import prompts, runner  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.state import State, Status, Task  # noqa: E402
from slop_churner.store import Store  # noqa: E402
from slop_churner.web import _build_cfg, _workflow_graph  # noqa: E402
from slop_churner.workflow import (  # noqa: E402
    DONE,
    FAIL,
    FIX,
    GATE_NONE,
    IMPLEMENT,
    NOOP,
    OPEN_PR,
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


def expect_error(name: str, fn, *needles: str) -> None:
    """``fn()`` must raise SlopChurnerError naming each of ``needles``."""
    try:
        fn()
    except SlopChurnerError as exc:
        message = str(exc)
        for needle in needles:
            check(name, needle in message, message)
        return
    raise AssertionError(f"{name}: the graph was accepted when it must be refused")


def _repo_walk(tmp: Path, workflow: dict) -> tuple[Config, State, Task]:
    """A repo, state and task wired for one walked graph, without running any of it.

    The same setup `Walk` builds, for the tests that have to drive `runner.run_task`
    themselves — because the thing under test is the walk refusing its graph, which
    `Walk` could only ever report by exception.
    """
    repo = tmp / "proj"
    repo.mkdir(parents=True, exist_ok=True)
    make_repo(repo)
    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi", max_iterations=3,
                 test_cmd="true", auto_stash=False)
    state = State(prompt="add a subtract function", base_branch="main", test_cmd="true",
                  tasks=[Task(id=1, title="Add a subtract function",
                              description="Add subtract(a, b) to app.py, with a test.")],
                  workflow=workflow)
    return cfg, state, state.tasks[0]


def sh(cwd: Path, *a: str) -> None:
    subprocess.run(a, cwd=str(cwd), check=True, capture_output=True)


def make_repo(root: Path) -> None:
    sh(root, "git", "init", "-b", "main")
    sh(root, "git", "config", "user.email", "slop-churner@test")
    sh(root, "git", "config", "user.name", "slop-churner")
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    )
    sh(root, "git", "add", "-A")
    sh(root, "git", "commit", "-m", "init")


def check(name: str, cond: bool, detail: object = "") -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok - {name}")


REJECT_REVIEW = (
    "REJECT: subtract is missing from app.py\n"
    "- acceptance criterion 'subtract(a, b)' is not implemented\n"
    "- no test for subtract"
)
APPROVE_REVIEW = "APPROVE\n- subtract implemented and tested"

#: Which prompt body belongs to which stage: how a test can tell what a handler
#: sent without trusting the stage name the runner reports about itself. ``gate`` is
#: the marker the prompt body these tests hand a *stage the run added* carries — the
#: runner has no shipped body for such a stage, so the body is the test's own.
PROMPT_MARKERS = (
    ("implement", "You are the implementation stage"),
    ("fix", "You are the fix stage"),
    ("review", "You are the self-review stage"),
    ("gate", "GATE CHECK"),
)

#: A prompt body for a stage a run added, carrying the placeholder contract its
#: `template_key` names (review's: the shipped contract that asks an agent to check
#: a change and answer APPROVE / REJECT).
GATE_PROMPT = (
    "GATE CHECK for task {task_id}: {title}\n\n{description}\n\n{base}\n\n"
    "TEST RESULTS:\n{test_output}\n\nReply APPROVE or REJECT: <reason>.\n"
)

#: What such a gate may answer with.
GATE_APPROVE = "APPROVE\n- no findings"
GATE_REJECT = (
    "REJECT: the dependency audit found an unresolved advisory\n"
    "- `npm audit` reports a high-severity finding in a dependency the task added"
)


def stage_of_prompt(prompt: str) -> str:
    for stage, marker in PROMPT_MARKERS:
        if marker in prompt:
            return stage
    raise AssertionError(f"stub agent was sent a prompt for no known stage: {prompt[:60]!r}")


# ---------------------------------------------------------------------------
# Stage stand-ins (the tests/retry_test.py stubbing pattern)
# ---------------------------------------------------------------------------

class StubAgent:
    """Stand-in `runner.run_agent`: scripted reviewer verdicts, trivial implement/fix.

    `infra=True` answers like a missing agent binary (returncode 127, the hard
    failure the runner treats as unfixable) instead of running anything.
    """

    def __init__(self, reviews: list[str] | None = None, infra: bool = False,
                 gates: list[str] | None = None, gate_infra: bool = False) -> None:
        self.reviews = list(reviews or [])
        self.gates = list(gates or [])
        self.infra = infra
        #: True answers an added gate like a missing agent binary (rc 127) while
        #: every other agent stage still runs.
        self.gate_infra = gate_infra
        #: (stage key, prompt) for every agent stage the walk ran, in order.
        self.calls: list[tuple[str, str]] = []

    def __call__(self, cfg: Config, prompt: str, **kw) -> AgentResult:
        stage = stage_of_prompt(prompt)
        self.calls.append((stage, prompt))
        on_output = kw.get("on_output")
        if on_output is not None:
            on_output(f"[{stage}] stub output\n")
        if self.infra:
            return AgentResult(False, "agent command not found: pi", 127, 0.1)
        if stage == "gate":
            # A stage the run added: it answers the gate's own prompt, and it is not
            # an implement stage, so it edits nothing in the worktree.
            if self.gate_infra:
                return AgentResult(False, "agent command not found: pi", 127, 0.1)
            out = self.gates.pop(0) if self.gates else GATE_APPROVE
            return AgentResult(True, out, 0, 0.1)
        if stage == "review":
            out = self.reviews.pop(0) if self.reviews else APPROVE_REVIEW
            return AgentResult(True, out, 0, 0.1)
        cwd = kw.get("cwd")
        if cwd is not None:
            app = cwd / "app.py"
            if "def subtract" not in app.read_text():
                app.write_text(
                    "def add(a, b):\n    return a + b\n\n"
                    "def subtract(a, b):\n    return a - b\n"
                )
                (cwd / "test_app.py").write_text(
                    "from app import add, subtract\n\n"
                    "def test_add():\n    assert add(1, 2) == 3\n\n"
                    "def test_subtract():\n    assert subtract(5, 2) == 3\n"
                )
        return AgentResult(True, f"implemented {stage}", 0, 0.1)


class StubTests:
    """Stand-in `runner.run_tests`: scripted outcomes, no shell, no test command."""

    def __init__(self, outcomes: list[bool] | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls = 0
        #: The command each command-style stage asked to run, in order: what lets a
        #: test tell the run's own test command apart from a stage's own check.
        self.commands: list[str | None] = []

    def __call__(self, cfg: Config, wt: Path, test_cmd: str | None) -> runner.StageResult:
        self.calls += 1
        self.commands.append(test_cmd)
        ok = self.outcomes.pop(0) if self.outcomes else True
        if ok:
            return runner.StageResult(True, "1 passed", 0)
        return runner.StageResult(False, "1 failed: assert subtract(2, 3) == -1", 1)


class StubPr:
    """Stand-in `runner.open_pr`: scripted merge verdicts, no git."""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls = 0

    def __call__(self, cfg: Config, state: State, task: Task, wt: Path) -> runner.StageResult:
        self.calls += 1
        if self.ok:
            target = cfg.run_branch or state.base_branch
            return runner.StageResult(True, f"merged {task.branch} into {target}", 0)
        return runner.StageResult(False, "PR/merge failed: conflict in app.py", 1)


# ---------------------------------------------------------------------------
# One walk of the loop
# ---------------------------------------------------------------------------

class Walk:
    """The record of one `runner.run_task` call: the stages it reached and decided."""

    def __init__(self, tmp: Path, *, workflow: dict | None = None,
                 reviews: list[str] | None = None, tests: list[bool] | None = None,
                 gates: list[str] | None = None, gate_infra: bool = False,
                 pr_ok: bool = True, infra: bool = False, max_iterations: int = 3,
                 self_review: bool = True, dry_run: bool = False,
                 saved: bool = False) -> None:
        repo = tmp / "proj"
        repo.mkdir(parents=True, exist_ok=True)
        make_repo(repo)
        self.cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                          max_iterations=max_iterations, test_cmd="true",
                          self_review=self_review, auto_stash=False)
        state = State(prompt="add a subtract function", base_branch="main",
                      test_cmd="true", tasks=[
                          Task(id=1, title="Add a subtract function",
                               description="Add subtract(a, b) to app.py, with a test.")],
                      workflow=workflow)
        # `saved` walks the graph a run actually reads: the one round-tripped
        # through state.json, not the object this test built.
        if saved:
            state.save(self.cfg.state_path)
            reloaded = State.load(self.cfg.state_path)
            assert reloaded is not None
            state = reloaded
        self.state = state
        self.task = state.tasks[0]

        self.agent = StubAgent(reviews, infra=infra, gates=gates, gate_infra=gate_infra)
        self.tests = StubTests(tests)
        self.pr = StubPr(pr_ok)
        self.events: list[tuple[str, dict]] = []

        out = io.StringIO()

        def sink(name: str, data: dict) -> None:
            self.events.append((name, dict(data)))

        with _patched(runner, run_agent=self.agent, run_tests=self.tests,
                      open_pr=self.pr):
            with contextlib.redirect_stdout(out):
                runner.run_task(self.cfg, self.state, self.task,
                                dry_run=dry_run, sink=sink)
        self.stdout = out.getvalue()

    # What the walk reported -------------------------------------------------

    def steps(self, stage: str | None = None) -> list[dict]:
        return [d for name, d in self.events
                if name == "step" and (stage is None or d["stage"] == stage)]

    @property
    def stages(self) -> list[str]:
        return [d["stage"] for d in self.steps()]

    @property
    def agent_stages(self) -> list[str]:
        return [d["stage"] for name, d in self.events if name == "agent_output"]

    @property
    def verdicts(self) -> list[str]:
        return [d["verdict"] for d in self.steps("review")]

    def prompt_for(self, stage: str, index: int = 0) -> str:
        """The prompt the ``index``th run of agent stage ``stage`` was sent."""
        prompts = [p for s, p in self.agent.calls if s == stage]
        if len(prompts) <= index:
            raise AssertionError(f"stage '{stage}' ran {len(prompts)} time(s), "
                                 f"asked for #{index}")
        return prompts[index]


@contextlib.contextmanager
def _patched(target, **attrs):
    """Swap a module's attributes for the duration of a walk.

    The runner calls its stages through the module's own names, so this is the
    same handle tests/retry_test.py uses (`runner.run_agent = stub`) — except that
    it puts the real ones back, so a stubbed walk cannot leak into the next test.
    """
    originals = {name: getattr(target, name) for name in attrs}
    try:
        for name, value in attrs.items():
            setattr(target, name, value)
        yield
    finally:
        for name, value in originals.items():
            setattr(target, name, value)


# ---------------------------------------------------------------------------
# The default graph is today's loop
# ---------------------------------------------------------------------------

def test_default_graph_walks_today_pipeline(tmp: Path) -> None:
    """No graph on the state: the fallback default runs implement, test, review, pr."""
    w = Walk(tmp)
    check("a state with no graph falls back to the default",
          w.state.workflow is None)
    check("default graph stage order is today's pipeline",
          w.stages == ["implement", "test", "review", "pr"], w.stages)
    check("task is done", w.task.status == Status.DONE, w.task.status)
    check("one attempt was used", w.task.iterations == 1)
    check("the review stage approved", w.verdicts == ["approve"], w.verdicts)
    check("the merge ran", w.pr.calls == 1)
    check("the terminal stage ends the task without reporting a step of its own",
          "done" not in w.stages, w.stages)
    check("implement reported its summary", "implemented" in (w.task.summary or ""),
          w.task.summary)

    # Same events, same stage names, same payloads as the hardcoded loop had.
    check("every step keeps its payload", all(
        {"task_id", "iteration", "stage", "ok", "output", "duration"} <= set(d)
        for d in w.steps()), w.steps())
    check("streamed agent output keeps the stage names",
          w.agent_stages == ["implement", "review"], w.agent_stages)
    check("the two agent stages of the pipeline ran",
          [s for s, _ in w.agent.calls] == ["implement", "review"], w.agent.calls)
    lines = [line.strip() for line in w.stdout.splitlines()]
    check("the console lines are the pipeline's own",
          any(line.startswith("[1/3] implement\u2026") for line in lines)
          and "tests: PASS" in lines
          and any(line.startswith("review: APPROVE") for line in lines)
          and any(line.startswith("pr: MERGED") for line in lines), w.stdout)


def test_graph_on_the_state_drives_the_walk(tmp: Path) -> None:
    """The graph a run saved (and reloaded) is the one the loop walks."""
    w = Walk(tmp, workflow=default_workflow().to_dict(), saved=True)
    check("the saved graph round-tripped", w.state.workflow == default_workflow().to_dict())
    check("the loaded graph drove the walk",
          w.stages == ["implement", "test", "review", "pr"], w.stages)
    check("task is done", w.task.status == Status.DONE)


# ---------------------------------------------------------------------------
# Failures are the graph's routing
# ---------------------------------------------------------------------------

def test_failing_test_stage_walks_through_fix(tmp: Path) -> None:
    """A red test stage goes test --fail--> fix --pass--> test, then on to the end."""
    w = Walk(tmp, tests=[False])
    check("a failing test stage routes through fix",
          w.stages == ["implement", "test", "fix", "test", "review", "pr"], w.stages)
    check("the repair was a second attempt", w.task.iterations == 2)
    check("task is done after the repair", w.task.status == Status.DONE)

    fix_prompt = w.prompt_for("fix")
    check("the fix stage is told which stage failed", "PROBLEM: test" in fix_prompt,
          fix_prompt)
    check("the fix stage is told what that stage reported",
          "assert subtract(2, 3) == -1" in fix_prompt, fix_prompt)
    check("the fix prompt names the attempt it is on", "ITERATION: 2" in fix_prompt)
    check("the fix stage's own step is a fix step",
          [d["stage"] for d in w.steps() if d["iteration"] == 2]
          == ["fix", "test", "review", "pr"])


def test_review_rejection_routes_to_fix(tmp: Path) -> None:
    """A rejecting reviewer goes review --fail--> fix, and the fix is told why."""
    w = Walk(tmp, reviews=[REJECT_REVIEW])
    check("a rejected review routes to fix",
          w.stages == ["implement", "test", "review", "fix", "test", "review", "pr"],
          w.stages)
    check("the review gate reported both verdicts",
          w.verdicts == ["reject", "approve"], w.verdicts)
    check("the rejected review step is the failing one",
          [d["ok"] for d in w.steps("review")] == [False, True])
    check("the second attempt repaired it", w.task.iterations == 2)
    check("task is done", w.task.status == Status.DONE)

    check("the fix stage is told the review stage failed",
          "PROBLEM: review" in w.prompt_for("fix"), w.prompt_for("fix"))
    check("the fix stage is told what the reviewer found",
          "subtract is missing from app.py" in w.prompt_for("fix"), w.prompt_for("fix"))
    check("the reviewer was shown the test stage's output",
          "1 passed" in w.prompt_for("review"), w.prompt_for("review"))


# ---------------------------------------------------------------------------
# A graph with no review stage runs no review
# ---------------------------------------------------------------------------

def test_graph_without_review_stage_skips_review(tmp: Path) -> None:
    """`--no-self-review` graph: a green test passes straight to the PR stage."""
    w = Walk(tmp, workflow=default_workflow(self_review=False).to_dict(),
             self_review=True)
    check("the graph, not cfg.self_review, decides", REVIEW not in w.state.workflow["stages"])
    check("no review stage ran", w.stages == ["implement", "test", "pr"], w.stages)
    check("no review prompt was sent", not any(s == "review" for s, _ in w.agent.calls))
    check("task is done", w.task.status == Status.DONE)
    check("cfg.self_review is still the flag the graph was built from",
          w.cfg.self_review is True)


def test_disabled_review_stage_runs_nothing(tmp: Path) -> None:
    """A loaded graph may keep the review node and disable it: its edge is all that runs."""
    graph = default_workflow().to_dict()
    graph["stages"][REVIEW]["enabled"] = False
    w = Walk(tmp, workflow=graph)
    check("the disabled stage is still a stage of the graph",
          REVIEW in w.state.workflow["stages"])
    check("the disabled stage ran nothing", w.stages == ["implement", "test", "pr"], w.stages)
    check("the disabled stage sent no prompt", not any(s == "review" for s, _ in w.agent.calls))
    check("the disabled stage moved the task's status to nothing",
          all(d["stage"] != "review" for d in w.steps()))
    check("task is done", w.task.status == Status.DONE)


# ---------------------------------------------------------------------------
# The graph a web run stores is the graph a CLI run derives
# ---------------------------------------------------------------------------

def test_store_seeded_workflow_with_review_off_walks_the_cli_loop(tmp: Path) -> None:
    """A run whose review stage was switched off in the store walks the no-review loop.

    Two runs, one pipeline. The web one has a graph in the database: `Store` seeds
    a run with today's stage graph, `PUT /api/runs/{id}/workflow` flips the
    optional stage's `enabled`, and `_worker` hands the engine those rows restated
    as `state.workflow` (`web._workflow_graph`). The CLI one has no stored graph at
    all: `cfg.self_review=False` seeds `default_workflow(self_review=False)`, which
    says the same thing by leaving the review stage out. The runner must answer
    both with `implement, test, pr` — and a stored graph must not be second-guessed
    by a `cfg.self_review` that still says yes.
    """
    store = Store(tmp / "runs.db")
    try:
        run_id = store.create_run(str(tmp / "proj"), "add a subtract function", {})
        stored = store.set_stage_enabled(run_id, REVIEW, False)
    finally:
        store.close()

    graph = _workflow_graph(stored)          # exactly what `_worker` passes to the engine
    check("the store's rows restate as a graph the runner can walk",
          Workflow.from_dict(graph).validate() is None)
    check("the review stage is still a stage of the graph, switched off",
          REVIEW in graph["stages"]
          and graph["stages"][REVIEW]["enabled"] is False,
          graph["stages"].get(REVIEW))

    w = Walk(tmp, workflow=graph, self_review=True)   # the config flag still says yes
    check("the Config a web run gets from those stored rows answers the same 'no'",
          _build_cfg({"repo": str(tmp / "proj")}, stored).self_review is False)
    check("state.workflow is the graph the store seeded", w.state.workflow == graph)
    check("the stored graph decides, not cfg.self_review",
          w.stages == [IMPLEMENT, TEST, PR], w.stages)
    check("the review stage sent no prompt", not any(s == REVIEW for s, _ in w.agent.calls),
          [s for s, _ in w.agent.calls])
    check("the review stage ran no step and the task never carried its status",
          all(d.get("stage") != REVIEW for _, d in w.events)
          and all(d.get("status") != REVIEW for name, d in w.events if name == "task_updated"),
          [d.get("status") for name, d in w.events if name == "task_updated"])
    check("a green test stage hands over to the PR stage directly",
          [d["stage"] for d in w.steps()] == [IMPLEMENT, TEST, PR]
          and w.pr.calls == 1, w.pr.calls)
    check("task is done", w.task.status == Status.DONE, w.task.status)

    cli = Walk(tmp / "cli", self_review=False)   # no stored graph: the flag alone
    check("a CLI run with self_review off walks the same stages",
          cli.stages == w.stages, cli.stages)
    check("...because the graph its config seeds has no review stage to skip",
          REVIEW not in default_workflow(self_review=False).stages,
          sorted(default_workflow(self_review=False).stages))
    check("and it sent no review prompt either",
          not any(s == REVIEW for s, _ in cli.agent.calls), [s for s, _ in cli.agent.calls])


# ---------------------------------------------------------------------------
# Attempts, and running out of them
# ---------------------------------------------------------------------------

def test_exhausting_max_iterations_names_the_last_stage(tmp: Path) -> None:
    """max_iterations counts attempts, and the failure still reports stage=<last stage>."""
    w = Walk(tmp, tests=[False, False], max_iterations=2)
    check("the fix loop ran out of attempts",
          w.stages == ["implement", "test", "fix", "test"], w.stages)
    check("the task failed", w.task.status == Status.FAILED)
    check("every attempt was counted", w.task.iterations == 2)
    check("last_error leads with the stage that last failed",
          (w.task.last_error or "").startswith("stage=test"), w.task.last_error)
    check("the failing stage's own log is kept in last_error",
          "assert subtract(2, 3) == -1" in (w.task.last_error or ""), w.task.last_error)
    check("no more than max_iterations agent stages ran",
          [s for s, _ in w.agent.calls] == ["implement", "fix"], w.agent.calls)


def test_pr_failure_walks_back_to_fix(tmp: Path) -> None:
    """A gate the graph routes on failure routes the PR stage too."""
    w = Walk(tmp, pr_ok=False, max_iterations=2)
    check("a failed PR stage routes to fix",
          w.stages == ["implement", "test", "review", "pr", "fix", "test", "review", "pr"],
          w.stages)
    check("the task failed with the PR stage named",
          "stage=pr" in (w.task.last_error or ""), w.task.last_error)
    check("the task ran out of attempts", w.task.status == Status.FAILED
          and w.task.iterations == 2)
    check("the merge was attempted twice", w.pr.calls == 2)


def test_infra_failure_at_an_iteration_start_reopens_at_fix(tmp: Path) -> None:
    """rc 127 at implement/fix is the loop's retry, bounded by max_iterations."""
    w = Walk(tmp, infra=True, max_iterations=2)
    check("only the two stages an iteration starts from ran",
          w.stages == ["implement", "fix"], w.stages)
    check("no gate was reached", not any(s in ("test", "review", "pr") for s in w.stages))
    check("the task failed out of attempts", w.task.status == Status.FAILED
          and w.task.iterations == 2)
    check("the stage that last failed is named",
          "stage=fix" in (w.task.last_error or ""), w.task.last_error)
    check("the no-changes warning still leads",
          (w.task.last_error or "").startswith("(no changes were ever committed)"),
          w.task.last_error)


# ---------------------------------------------------------------------------
# Graphs this runner cannot walk
# ---------------------------------------------------------------------------

def test_stage_with_an_unimplemented_handler_is_refused_before_any_stage_runs(tmp: Path) -> None:
    """A stage naming a handler no runner implements is refused, not half-run.

    Two places ask this question and both answer it before a stage runs:
    `Workflow.validate()` (which lists the handler kinds `runner` implements, so a
    graph stored with a handler nobody runs is refused where it was written) and
    `runner.run_task`'s own dispatch, the belt-and-braces for a ``state.json``
    written by a build that knows kinds this one does not. Either way the refusal
    names the stage and its handler rather than crashing on a stage it cannot run,
    and no earlier stage has already run.
    """
    graph = Workflow(
        stages={
            IMPLEMENT: Stage(IMPLEMENT, "Implement", RUN_AGENT, IMPLEMENT, gate=GATE_NONE),
            "lint": Stage("lint", "Lint", "run_lint"),
            TEST: Stage(TEST, "Tests", RUN_TESTS, gate=GATE_NONE),
            FIX: Stage(FIX, "Fix", RUN_AGENT, FIX, gate=GATE_NONE),
            PR: Stage(PR, "PR merge", OPEN_PR, gate=GATE_NONE),
            DONE: Stage(DONE, "Done", NOOP, gate=GATE_NONE),
        },
        edges=[
            Edge(IMPLEMENT, "pass", "lint"),
            Edge("lint", "pass", TEST),
            Edge("lint", "fail", TEST),
            Edge(TEST, "pass", PR),
            Edge(TEST, "fail", FIX),
            Edge(PR, "fail", FIX),
            Edge(PR, "pass", DONE),
            Edge(FIX, "pass", TEST),
        ],
        entry=IMPLEMENT,
        terminal=DONE,
    )

    expect_error("validate() refuses the graph", graph.validate, "lint", "run_lint",
                 "does not implement")

    # ... and the walk refuses it too, with nothing already run.
    prompts_sent: list[str] = []
    cfg, state, task = _repo_walk(tmp, graph.to_dict())

    def stub_agent(cfg_, prompt: str, **kw) -> AgentResult:
        prompts_sent.append(prompt)
        return AgentResult(True, "stub", 0, 0.1)

    with _patched(runner, run_agent=stub_agent,
                  run_tests=lambda cfg_, wt, cmd: runner.StageResult(True, "1 passed", 0),
                  open_pr=lambda cfg_, state_, task_, wt: runner.StageResult(True, "merged", 0)):
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                runner.run_task(cfg, state, task, sink=lambda *a: None)
        except SlopChurnerError as exc:
            message = str(exc)
        else:
            raise AssertionError("a stage with an unimplemented handler was walked")
    check("the refusal names the stage and the handler it cannot run",
          "lint" in message and "run_lint" in message, message)
    check("no agent stage ran first", prompts_sent == [], prompts_sent)
    check("the task was never marked as a stage in progress",
          task.status == Status.PENDING, task.status)


def test_unwalkable_graph_is_refused_before_any_stage_runs(tmp: Path) -> None:
    """A graph with no way back from a failed gate cannot be walked, and says so."""
    graph = default_workflow().to_dict()
    graph["edges"] = [e for e in graph["edges"] if not (e["source"] == TEST
                                                        and e["outcome"] == "fail")]
    try:
        Walk(tmp, workflow=graph)
    except SlopChurnerError as exc:
        check("the graph was refused", True)
        check("the refusal names the gate and the missing outcome",
              "no 'fail' edge" in str(exc), str(exc))
    else:
        raise AssertionError("a graph with a gate that cannot fail was accepted")


def test_dry_run_stops_at_the_entry_stage(tmp: Path) -> None:
    """A dry run still previews the entry stage and runs no stage after it."""
    w = Walk(tmp, dry_run=True)
    check("the task was marked as it was before the agent call",
          w.task.status == Status.IMPLEMENTING, w.task.status)
    check("the dry run previewed the agent stage",
          "[dry-run] would run agent (implement)" in w.stdout, w.stdout)
    check("no stage ran", w.stages == [], w.stages)
    check("no agent was called", w.agent.calls == [])
    check("no tests ran", w.tests.calls == 0)


def test_a_dry_run_previews_the_stage_the_pipeline_starts_with(tmp: Path) -> None:
    """The dry-run line says what would actually run at the front of this pipeline.

    It used to promise `would run agent (implement)` for whatever the iteration starts at, a
    wording written before a run could move its own front stage. A pipeline that starts at a
    command gate was previewed as an agent stage it does not have — the one line a dry run exists
    to get right.
    """
    wf = default_workflow()
    wf.insert_before(Stage("format", "Format gate", RUN_COMMAND,
                           command="black --check ."), before=IMPLEMENT)
    w = Walk(tmp, workflow=wf.to_dict(), dry_run=True)

    check("the preview names the stage at the front and the handler that would run it",
          "[dry-run] would run stage 'format' (run_command)" in w.stdout, w.stdout)
    check("and it still runs nothing", w.stages == [] and w.agent.calls == []
          and w.tests.calls == 0, w.stages)

    shipped = Walk(tmp / "shipped", dry_run=True)
    check("the shipped pipeline is previewed in the words it has always used",
          "[dry-run] would run agent (implement)" in shipped.stdout, shipped.stdout)


# ---------------------------------------------------------------------------
# Stages a run added to its own graph
# ---------------------------------------------------------------------------

def _spliced(workflow: Workflow, stage: Stage, *, source: str,
             outcome: str = PASS) -> dict:
    """A graph with one more stage on one of its transitions, as `state.workflow`."""
    workflow.add_stage(stage, source=source, outcome=outcome)
    return workflow.to_dict()


def test_a_command_gate_a_run_added_runs_its_own_command(tmp: Path) -> None:
    """A stage the pipeline has never heard of runs, gates, and reports like one."""
    graph = _spliced(default_workflow(),
                     Stage("lint", "Lint gate", RUN_COMMAND, command="ruff check ."),
                     source=TEST)
    w = Walk(tmp, workflow=graph)

    check("the walk reaches the new stage where it was spliced in",
          w.stages == [IMPLEMENT, TEST, "lint", REVIEW, PR], w.stages)
    check("the test stage ran the run's test command and the gate ran its own",
          w.tests.commands == ["true", "ruff check ."], w.tests.commands)
    check("the gate reported a step under its own stage key",
          [d["stage"] for d in w.steps("lint")] == ["lint"]
          and w.steps("lint")[0]["ok"] is True, w.steps("lint"))
    check("no agent was called for a stage that runs a command",
          [stage for stage, _ in w.agent.calls] == [IMPLEMENT, REVIEW],
          [stage for stage, _ in w.agent.calls])
    check("its log is named after it, like every other stage's",
          any(p.name == "01-lint.log" for p in w.cfg.log_dir.rglob("*.log")),
          [p.name for p in w.cfg.log_dir.rglob("*.log")])
    check("and the task finished as any other task does", w.task.status == Status.DONE,
          w.task.status)


def test_a_failing_command_gate_routes_back_to_fix_with_its_own_log(tmp: Path) -> None:
    graph = _spliced(default_workflow(),
                     Stage("lint", "Lint gate", RUN_COMMAND, command="ruff check ."),
                     source=TEST)
    # test green, lint red, then (after the fix stage) both green.
    w = Walk(tmp, workflow=graph, tests=[True, False, True, True])

    check("a red gate routes to the repair stage and back through the gate",
          w.stages == [IMPLEMENT, TEST, "lint", FIX, TEST, "lint", REVIEW, PR],
          w.stages)
    check("the gate failed, not the run",
          w.steps("lint")[0]["ok"] is False and w.task.status == Status.DONE,
          [d["ok"] for d in w.steps("lint")])
    check("the fix stage was told which stage failed",
          "PROBLEM: lint" in w.prompt_for("fix"), w.prompt_for("fix")[:80])
    check("and given that stage's own output to fix against",
          "assert subtract(2, 3) == -1" in w.prompt_for("fix"), w.prompt_for("fix")[:120])
    check("the attempts counted as they always have", w.task.iterations == 2,
          w.task.iterations)


def test_a_tests_gate_a_run_added_names_itself_in_the_fix_prompt(tmp: Path) -> None:
    """A stage that reuses a shipped handler is still its own stage.

    The handler blocks are picked by kind, but four of them named *themselves* into
    `last_stage` — `last_stage = "test"` — and `last_stage` is what the fix prompt's
    `PROBLEM:` line and the failed-task report are built from. A run that wired its own
    `run_tests` stage in front of the shipped suite was told `PROBLEM: test` about a stage
    called `smoke`, and a task that ran out was reported as having failed at a stage its
    pipeline does not have.
    """
    graph = _spliced(default_workflow(), Stage("smoke", "Smoke suite", RUN_TESTS),
                     source=TEST)
    # test green, smoke red, then (after the fix stage) both green.
    w = Walk(tmp, workflow=graph, tests=[True, False, True, True])

    check("the added suite ran where it was spliced, and its failure routed to fix",
          w.stages == [IMPLEMENT, TEST, "smoke", FIX, TEST, "smoke", REVIEW, PR], w.stages)
    check("the fix prompt named the stage that failed, not the suite it reuses a handler of",
          "PROBLEM: smoke" in w.prompt_for("fix")
          and "PROBLEM: test" not in w.prompt_for("fix"), w.prompt_for("fix")[:120])
    check("the repair fixed it and the walk finished", w.task.status == Status.DONE,
          w.task.status)


def test_a_verdict_gate_a_run_added_is_the_stage_the_failure_report_names(tmp: Path) -> None:
    """The exhausted-loop report names the gate that refused, wherever that gate is.

    The review-rejection report exists because a rejected review used to leave the run
    report quoting the last line of a 4000-char wall of prose instead of what the reviewer
    found. It reached for `last_stage == "review"` to decide whether the failure it was
    reporting was one of those — which is a shipped stage's name, so a run whose verdict
    gate is its own `triage` stage had review prose attributed to a stage it never ran,
    and the key of the stage that actually refused appeared nowhere. Review prose now
    counts as a failure's own only when the stage that wrote it is the stage that failed
    last, and the header says whose verdict it was.
    """
    graph = _spliced(default_workflow(),
                     Stage("triage", "Triage gate", RUN_AGENT, template_key=REVIEW,
                           prompt=GATE_PROMPT),
                     source=REVIEW, outcome=PASS)
    w = Walk(tmp, workflow=graph, gates=[GATE_REJECT, GATE_REJECT], max_iterations=2)

    check("the gate ran after the review it was spliced onto",
          w.stages[:4] == [IMPLEMENT, TEST, REVIEW, "triage"], w.stages)
    check("it refused twice and the walk ran out there",
          w.task.status == Status.FAILED and w.stages[-1] == "triage", w.stages)
    err = w.task.last_error or ""
    check("the fix stage was told the gate refused it",
          "PROBLEM: triage" in w.prompt_for("fix"), w.prompt_for("fix")[:100])
    check("the report leads with the verdict and says whose gate it was",
          err.startswith("review rejected by stage 'triage' (iteration 2/2): "), err[:140])
    check("with that gate's own findings under it",
          "- `npm audit` reports" in err, err[:220])
    check("and its full output under the same separator the shipped reviewer's gets",
          runner.REVIEW_OUTPUT_SEP in err, err[-60:])

    # The shipped reviewer keeps the header it has always had, prefix included — that
    # prefix is what `engine`/`cli` pick a review rejection out of a report with. Its own
    # repo, because the walk above left its worktree behind (a failed run keeps one for
    # inspection) and two walks of one task share a worktree path.
    shipped = Walk(tmp / "shipped", reviews=[GATE_REJECT], max_iterations=1)
    check("an untouched run reports the shipped reviewer unchanged",
          (shipped.task.last_error or "").startswith(
              "review rejected (iteration 1/1): "), (shipped.task.last_error or "")[:80])


def test_an_added_agent_gate_sends_its_own_prompt_and_its_verdict_routes(tmp: Path) -> None:
    """A stage a run added carries its own instructions; its APPROVE/REJECT decides."""
    graph = _spliced(default_workflow(),
                     Stage("security", "Security gate", RUN_AGENT, template_key=REVIEW,
                           prompt=GATE_PROMPT),
                     source=REVIEW, outcome=PASS)
    w = Walk(tmp, workflow=graph, gates=[GATE_REJECT, GATE_APPROVE], max_iterations=2)

    check("the new stage ran after the review stage passed",
          w.stages[:4] == [IMPLEMENT, TEST, REVIEW, "security"], w.stages)
    check("it was sent the body the run stored for it, not a shipped one",
          "GATE CHECK for task 1: Add a subtract function" in w.prompt_for("gate"),
          w.prompt_for("gate")[:60])
    check("with the same evidence the reviewer gets: the diff baseline and the tests",
          "BASE COMMIT" in w.prompt_for("gate") and "1 passed" in w.prompt_for("gate"),
          w.prompt_for("gate")[-160:])
    check("a REJECT routes to the repair stage like a rejected review",
          w.stages[4] == FIX, w.stages)
    check("the fix stage was told the gate that rejected it",
          "PROBLEM: security" in w.prompt_for("fix"), w.prompt_for("fix")[:80])
    check("the second answer approved, and the walk finished",
          w.stages[-1] == PR and w.task.status == Status.DONE, w.stages)
    check("both verdicts are part of the step history",
          [d["verdict"] for d in w.steps("security")] == ["reject", "approve"],
          [d.get("verdict") for d in w.steps("security")])
    check("the rejection's reason and findings went with the step",
          w.steps("security")[0]["issues"]
          and "unresolved advisory" in w.steps("security")[0]["reason"],
          w.steps("security")[0])
    # The other half of the same record: an agent gate streams, and every line names the stage,
    # so a task sitting in `working` can be flagged on the stage it is really on (see ui.html's
    # wfNoteLiveStage / wfActiveKey).
    check("its streamed lines name the stage they are streaming for",
          "security" in {d.get("stage") for name, d in w.events if name == "agent_output"},
          sorted({d.get("stage") for name, d in w.events if name == "agent_output"}))


def test_an_added_gate_with_gate_none_passes_when_its_agent_ran(tmp: Path) -> None:
    """`gate: none` is a stage that adds something without deciding anything."""
    graph = _spliced(default_workflow(),
                     Stage("notes", "Run notes", RUN_AGENT, template_key=REVIEW,
                           gate=GATE_NONE, prompt=GATE_PROMPT),
                     source=TEST, outcome=PASS)
    w = Walk(tmp, workflow=graph, gates=["wrote down what the audit looked like"])

    check("no APPROVE line was needed to move on",
          w.stages == [IMPLEMENT, TEST, "notes", REVIEW, PR], w.stages)
    check("the stage reported that it ran",
          w.steps("notes")[0]["ok"] is True
          and w.steps("notes")[0]["verdict"] == "ran", w.steps("notes")[0])
    check("the task is done with no fix loop entered", w.task.iterations == 1,
          w.task.iterations)


def test_an_added_gate_whose_agent_cannot_run_fails_rather_than_passing(tmp: Path) -> None:
    """Being advisory is the shipped reviewer's property, not every agent stage's.

    A gate whose agent could not run has checked nothing. The self-review stage has
    always skipped in that case (a broken reviewer must not block a run); a gate a
    run added has no such history, so it fails and the graph routes the failure like
    any other failed gate.
    """
    graph = _spliced(default_workflow(),
                     Stage("security", "Security gate", RUN_AGENT, template_key=REVIEW,
                           prompt=GATE_PROMPT),
                     source=REVIEW, outcome=PASS)
    w = Walk(tmp, workflow=graph, gate_infra=True, max_iterations=2)

    check("the gate failed rather than being skipped",
          w.steps("security")[0]["ok"] is False
          and w.steps("security")[0]["verdict"] == "unavailable",
          w.steps("security")[0])
    check("the failure routed the way a failed gate's does",
          w.stages[:5] == [IMPLEMENT, TEST, REVIEW, "security", FIX], w.stages)
    check("the review stage still ran (and still gates) as before",
          REVIEW in w.stages and w.steps(REVIEW)[0]["ok"] is True, w.stages)
    check("out of attempts, the task names the stage that never passed",
          w.task.status == Status.FAILED and "stage=security" in (w.task.last_error or ""),
          (w.task.status, (w.task.last_error or "")[:80]))


def test_an_added_agent_stage_with_no_prompt_to_send_fails_the_task(tmp: Path) -> None:
    """A graph can name a contract nothing ships a body for; the stage fails, loudly."""
    graph = _spliced(default_workflow(),
                     Stage("audit", "Audit", RUN_AGENT, template_key="made-up"),
                     source=TEST, outcome=PASS)
    check("the graph itself validates (a prompt body is not the graph's business)",
          Workflow.from_dict(graph).validate() is None, graph["stages"].get("audit"))
    w = Walk(tmp, workflow=graph, max_iterations=1)

    check("the stage failed the task rather than crashing the run",
          w.task.status == Status.FAILED, w.task.status)
    check("the report names the stage and why",
          "audit" in (w.task.last_error or "")
          and "no prompt body" in (w.task.last_error or ""),
          (w.task.last_error or "")[:120])
    check("no agent was called for it",
          [stage for stage, _ in w.agent.calls] == [IMPLEMENT],
          [stage for stage, _ in w.agent.calls])


def test_a_stage_a_run_added_is_marked_with_a_status_no_shipped_stage_has(tmp: Path) -> None:
    """A stage the shipped pipeline has no status for is marked `working`, not mislabelled."""
    graph = _spliced(default_workflow(),
                     Stage("lint", "Lint gate", RUN_COMMAND, command="ruff check ."),
                     source=TEST)
    w = Walk(tmp, workflow=graph, tests=[True, False], max_iterations=1)

    statuses = [d.get("status") for name, d in w.events if name == "task_updated"]
    check("the task carried a status while the added stage ran",
          Status.WORKING.value in statuses, statuses)
    check("and no shipped status was borrowed for it", REVIEW not in statuses, statuses)
    check("the task failed with its history intact",
          w.task.status == Status.FAILED and w.stages == [IMPLEMENT, TEST, "lint"],
          (w.task.status, w.stages))
    # `working` names no stage, so the UI can only flag the one the run's own events name:
    # this gate streams nothing, so its `step` is the record that says where it ran.
    check("the step event names the stage, which is what a live `working` task is flagged from",
          ("step", "lint") in [(name, d.get("stage")) for name, d in w.events if name == "step"],
          [(name, d.get("stage")) for name, d in w.events if name == "step"])


def test_a_graph_reshaped_in_the_store_is_the_graph_the_run_walks(tmp: Path) -> None:
    """End to end: `Store.add_stage` → the rows a web run hands the engine → the walk.

    The two halves of one promise: the graph a run reshaped in the database is the
    graph its task walks (`web._workflow_graph` restates the rows as
    `state.workflow`), and the instruction body that reshaping stored on the new
    stage's row is the text the runner sends its agent — not the shipped body the
    contract it borrowed happens to hold.
    """
    store = Store(tmp / "runs.db")
    try:
        run_id = store.create_run(str(tmp / "proj"), "add a subtract function", {})
        store.add_stage(run_id, stage_key="lint", label="Lint gate", source=TEST,
                        handler=RUN_COMMAND, command="ruff check .")
        store.add_stage(run_id, stage_key="security", label="Security gate",
                        source="lint", prompt=GATE_PROMPT)
        stored = store.get_workflow(run_id)
    finally:
        store.close()

    graph = _workflow_graph(stored)
    check("the reshaped rows restate as a graph the runner can walk",
          Workflow.from_dict(graph).validate() is None,
          [s["key"] for s in graph["stages"].values()])
    check("the stored command travels with the graph",
          graph["stages"]["lint"]["command"] == "ruff check ."
          and graph["stages"]["lint"]["gate"] == GATE_NONE,
          graph["stages"]["lint"])
    check("so does the stored prompt body",
          graph["stages"]["security"]["prompt"] == GATE_PROMPT,
          (graph["stages"]["security"]["prompt"] or "")[:40])

    w = Walk(tmp, workflow=graph)
    check("the walk runs the pipeline the database says it runs",
          w.stages == [IMPLEMENT, TEST, "lint", "security", REVIEW, PR], w.stages)
    check("the command gate ran the command the store holds",
          w.tests.commands == ["true", "ruff check ."], w.tests.commands)
    check("the agent gate was sent the body the store holds",
          w.prompt_for("gate").startswith("GATE CHECK for task 1"),
          w.prompt_for("gate")[:40])
    check("the shipped review stage still sent its shipped prompt",
          "You are the self-review stage" in w.prompt_for(REVIEW),
          w.prompt_for(REVIEW)[:40])
    check("and the task ended as any other task does", w.task.status == Status.DONE,
          w.task.status)


def test_a_stage_at_the_front_is_where_the_run_starts(tmp: Path) -> None:
    """A stage inserted in front of the pipeline is the stage the walk starts at.

    `Store.add_stage(before=implement)` is how a run adds a stage before everything
    else, and it changes two things the runner reads: the stored `entry` (so
    `iteration_starts` names the new stage rather than `implement`) and `implement`'s
    hard failure, which the graph now states as `implement --fail--> fix` instead of
    leaving to the loop's retry. The walk it has to produce is the old one with one
    more stage at the front.
    """
    store = Store(tmp / "runs.db")
    try:
        run_id = store.create_run(str(tmp / "proj"), "add a subtract function", {})
        store.add_stage(run_id, stage_key="triage", label="Triage", before=IMPLEMENT,
                        prompt=GATE_PROMPT)
        stored = store.get_workflow(run_id)
    finally:
        store.close()

    graph = _workflow_graph(stored)
    wf = Workflow.from_dict(graph)
    check("the graph the rows restate starts at the stage the run put there",
          wf.entry == "triage" and wf.iteration_starts() == ["triage", FIX], wf.entry)
    check("the stage it preceded states where its failure goes, which is where the "
          "runner already sent it",
          wf.next_stage(IMPLEMENT, FAIL).key == FIX,
          [(e.source, e.outcome, e.target) for e in wf.edges])

    w = Walk(tmp, workflow=graph)
    check("the walk runs the front stage first, then the pipeline it used to run",
          w.stages == ["triage", IMPLEMENT, TEST, REVIEW, PR], w.stages)
    check("the front stage was sent the instruction body the store holds for it",
          w.prompt_for("gate").startswith("GATE CHECK for task 1"),
          w.prompt_for("gate")[:40])
    check("one pass was enough, as it is for every other pipeline — the front stage "
          "did not make the run restart",
          w.task.status == Status.DONE and w.stages.count("triage") == 1,
          (w.task.status, w.stages))


# ---------------------------------------------------------------------------
# Stored prompt bodies: what each stage actually sends its agent
# ---------------------------------------------------------------------------

#: A body to store for one shipped agent stage, and the phrase in the shipped body
#: the test marker is written after — the marker phrase `stage_of_prompt` classifies a
#: prompt by stays intact, so the stub still knows which stage it was sent.
STORED_EDITS: tuple[tuple[str, str, str], ...] = (
    (IMPLEMENT, "implementation stage", "STORED-IMPLEMENT"),
    (FIX, "fix stage", "STORED-FIX"),
    (REVIEW, "self-review stage", "STORED-REVIEW"),
)


def _edit_stored_prompts(store: Store, run_id: int) -> None:
    """Give one run its own body for every shipped agent stage."""
    for stage_key, anchor, token in STORED_EDITS:
        shipped = store.stage_prompt(run_id, stage_key)
        check(f"{stage_key} starts from the body its contract ships",
              anchor in shipped and shipped == prompts.DEFAULT_TEMPLATES[stage_key],
              (shipped or "")[:60])
        store.set_stage_prompt(run_id, stage_key,
                               shipped.replace(anchor, f"{anchor} {token}", 1))
        check(f"{stage_key} now reports a body of this run's own",
              store.stage_prompt(run_id, stage_key)
              != prompts.DEFAULT_TEMPLATES[stage_key], stage_key)


def test_a_task_says_which_stage_it_is_standing_on(tmp: Path) -> None:
    """A status says what a task is doing; the task is what says where it is.

    `WORKING` exists because a stage a run added has a key no status map can name, and the
    shipped statuses name the shipped stages whether or not this run still has them. The runner
    marks the status and the stage key at the same moment — the start of a stage — so every
    `task_updated` carries both: the canvas flags a live task on the node it is actually on
    instead of inferring it from the first line that happens to stream, and `state.json` records
    the stage a run that was killed stopped at.
    """
    graph = _spliced(default_workflow(), Stage("smoke", "Smoke suite", RUN_TESTS),
                     source=TEST)
    w = Walk(tmp, workflow=graph, tests=[True, False, True, True])
    updates = [d for name, d in w.events if name == "task_updated"]

    check("the walk names the stage at the start of every stage, its own stages included",
          [d.get("current_stage") for d in updates]
          == [IMPLEMENT, TEST, "smoke", FIX, TEST, "smoke", REVIEW, PR, DONE, None],
          [d.get("current_stage") for d in updates])
    check("the status it travels with is still the one this stage maps to",
          [d["status"] for d in updates[:2]] == ["implementing", "testing"],
          [d["status"] for d in updates[:4]])
    check("a stage the shipped pipeline has no status for travels with `working`",
          updates[2]["status"] == Status.WORKING.value and updates[2]["current_stage"] == "smoke",
          updates[2])
    check("and the task is on no stage once the walk is over",
          w.task.current_stage is None and updates[-1].get("current_stage") is None,
          updates[-1])

    # The other half of the record: a run that stops says where it stopped.
    stopped = Walk(tmp / "stopped", tests=[False, False], max_iterations=2)
    check("a task that ran out of attempts reports the stage it ran out on",
          stopped.task.current_stage == TEST and stopped.task.status == Status.FAILED,
          stopped.task.to_dict())


def test_a_pipeline_the_runner_cannot_walk_is_reported_as_a_pipeline(tmp: Path) -> None:
    """The engine stops blaming the base branch for a broken pipeline.

    `runner.run_task` answers a failed base preparation itself — task marked failed, the
    commit/stash remediation written into `last_error` — so anything that *raises* past it is
    the walk refusing the run's own graph. `_run_one` prefixed every one of those with "base
    preparation failed", advice to commit or stash changes the user never made, and a `retry`
    that re-walks the same unwalkable pipeline: a graph error read as a dirty working tree.
    """
    from slop_churner import engine, gitutil

    graph = default_workflow().to_dict()
    graph["edges"] = [e for e in graph["edges"]
                      if not (e["source"] == TEST and e["outcome"] == FAIL)]
    cfg, state, task = _repo_walk(tmp, graph)
    with contextlib.redirect_stdout(io.StringIO()):
        engine._run_one(cfg, state, task, dry_run=False, emit=lambda *a: None)

    err = task.last_error or ""
    check("the task failed rather than the run", task.status == Status.FAILED, task.status)
    check("the report names the pipeline as the fault, not the base branch",
          "pipeline could not be walked" in err and "base preparation failed" not in err,
          err[:160])
    check("the rule the graph broke is still what is quoted",
          "no 'fail' edge" in err, err[:220])
    check("and the remediation is the one that applies to a graph",
          "change the run's stages" in err and "--auto-stash" not in err, err[-240:])
    check("the failure is persisted like any other failed task",
          (State.load(cfg.state_path).tasks[0].last_error or "").startswith(
              "this run's pipeline could not be walked"), task.status)

    # The other fault that reaches the same `except`: git going wrong under a stage, where
    # the working tree really is the thing to fix and the task really is worth retrying.
    gcfg, gstate, gtask = _repo_walk(tmp / "git", default_workflow().to_dict())

    def git_breaks(*a, **kw):
        raise gitutil.GitError("worktree add failed")

    with _patched(runner, run_task=git_breaks):
        with contextlib.redirect_stdout(io.StringIO()):
            engine._run_one(gcfg, gstate, gtask, dry_run=False, emit=lambda *a: None)
    check("a git failure keeps the working-tree remediation and the retry hint",
          "git work for task 1 failed" in (gtask.last_error or "")
          and "--auto-stash" in gtask.last_error
          and "slop-churner retry 1" in gtask.last_error, gtask.last_error)


def test_a_stage_whose_contract_ships_no_body_fails_instead_of_raising(tmp: Path) -> None:
    """A stage with nothing to send is a failed stage, not a crashed run.

    `Store.add_stage` refuses an agent stage whose prompt contract has no shipped body,
    but a graph hand-built into `state.json` can still say it — including with a saved
    body attached, which is the case that used to raise `SlopChurnerError` out of
    `prompts.render_template` in the middle of the walk (and out past
    `engine._run_one`, which reports every such error as a base-preparation failure).
    `prompts.stage_body` answers `None` for a contract it has no template for, and the
    gate reports that the way it reports any other failed gate.
    """
    graph = _spliced(default_workflow(),
                     Stage("notes", "Notes", RUN_AGENT, None,
                           prompt="a body with no shipped contract to render it"),
                     source=TEST)
    w = Walk(tmp, workflow=graph, max_iterations=2)

    check("the walk reached the stage before anything went wrong",
          w.stages[:2] == [IMPLEMENT, TEST], w.stages)
    step = next(s for s in w.steps("notes"))
    check("the stage failed with a reason instead of raising",
          step["ok"] is False and "no prompt body" in step["output"], step["output"][:80])
    check("the console says so at the point it happened",
          "no prompt to send" in w.stdout, w.stdout[-200:])
    check("the graph routed the failure like any other failed gate",
          "fix" in w.stages, w.stages)
    check("the task failed with the stage named in its report",
          w.task.status == Status.FAILED and "stage=notes" in w.task.last_error
          and "no prompt body" in w.task.last_error, w.task.last_error[:120])


def test_a_stored_prompt_edit_is_what_the_shipped_stages_send(tmp: Path) -> None:
    """Editing a shipped stage's prompt changes what that stage tells its agent.

    The canvas offers a prompt editor on every agent stage and the API stores the body
    on *this run's* stage row (validated against the contract's placeholders); none of
    that means anything until `runner.run_task` sends it. Here every shipped agent
    stage — implement, the fix stage, and the advisory review — sends the body its run
    saved, with this run's task, failure and evidence filled into it, and the pipeline
    it walks is unchanged.
    """
    store = Store(tmp / "runs.db")
    try:
        run_id = store.create_run(str(tmp / "proj"), "add a subtract function", {})
        other_run = store.create_run(str(tmp / "proj2"), "another run", {})
        _edit_stored_prompts(store, run_id)
        edited = store.get_workflow(run_id)
        untouched = store.get_workflow(other_run)
    finally:
        store.close()

    graph = _workflow_graph(edited)
    for stage_key, _anchor, token in STORED_EDITS:
        check(f"the stored body travels with the graph the run is handed",
              token in (graph["stages"][stage_key]["prompt"] or ""),
              (graph["stages"][stage_key]["prompt"] or "")[:60])

    # `saved=True`: the graph a walk actually reads is the one round-tripped through
    # state.json, so this also proves the body survives a save/reload.
    w = Walk(tmp, workflow=graph, tests=[False], reviews=[APPROVE_REVIEW], saved=True)
    check("the walk is still today's pipeline, red test and one fix pass included",
          w.stages == [IMPLEMENT, TEST, FIX, TEST, REVIEW, PR], w.stages)
    for stage_key, _anchor, token in STORED_EDITS:
        prompt = w.prompt_for(stage_key)
        check(f"the {stage_key} stage sent the body this run saved", token in prompt,
              prompt[:80])
        check(f"and {stage_key}'s body still gets this task filled into it",
              "Add a subtract function" in prompt, prompt[:80])
    check("the fix stage is still told which stage failed and what it printed",
          "PROBLEM: test" in w.prompt_for(FIX)
          and "assert subtract(2, 3) == -1" in w.prompt_for(FIX),
          w.prompt_for(FIX)[:80])
    check("the reviewer is still handed the test stage's own output",
          "1 passed" in w.prompt_for(REVIEW), w.prompt_for(REVIEW)[:80])
    check("and the task ends as any other task does", w.task.status == Status.DONE,
          w.task.status)

    # The edit belongs to the run that made it: an untouched run sends shipped text.
    plain = Walk(tmp, workflow=_workflow_graph(untouched), reviews=[APPROVE_REVIEW])
    tokens = [token for _key, _anchor, token in STORED_EDITS]
    check("another run of the same pipeline sent none of those bodies",
          not any(token in p for _stage, p in plain.agent.calls),
          [p[:50] for _stage, p in plain.agent.calls])
    check("because an untouched stage still sends the wording its contract ships, "
          "with nothing spliced into it",
          all(any(anchor + " of" in p for _key, anchor, _token in STORED_EDITS)
              for _stage, p in plain.agent.calls),
          [p[:60] for _stage, p in plain.agent.calls])


def test_a_stage_that_borrows_a_shipped_contract_sends_its_own_body(tmp: Path) -> None:
    """`template_key` names the contract a stage is checked against, not its words.

    A stage a run adds may borrow `implement`'s contract — the store validates its body
    against that contract's placeholders, and the runner fills in that contract's values
    — while carrying instructions of its own. Borrowing a contract must not mean
    sending the contract's shipped text and quietly discarding the body the store just
    validated and stored.
    """
    store = Store(tmp / "runs.db")
    try:
        run_id = store.create_run(str(tmp / "proj"), "add a subtract function", {})
        store.add_stage(run_id, stage_key="triage", label="Triage", before=IMPLEMENT,
                        template_key=IMPLEMENT,
                        prompt="You are the implementation stage TRIAGE-EDIT for "
                               "{task_id}: {title}. {description} Decide whether this "
                               "task is small enough to implement as planned.")
        stored = store.get_workflow(run_id)
    finally:
        store.close()

    graph = _workflow_graph(stored)
    check("the store kept the body it validated against the borrowed contract",
          "TRIAGE-EDIT" in (graph["stages"]["triage"]["prompt"] or ""),
          (graph["stages"]["triage"]["prompt"] or "")[:60])

    w = Walk(tmp, workflow=graph)
    check("the borrowed-contract stage is the one the walk starts at",
          w.stages[0] == "triage", w.stages)
    sent = [p for _stage, p in w.agent.calls]
    check("it sent its own instructions, with the task filled into them",
          any("TRIAGE-EDIT" in p and "Add a subtract function" in p for p in sent),
          [p[:50] for p in sent])
    check("the implement stage it was put in front of still sends the shipped body",
          sum(1 for p in sent if "TRIAGE-EDIT" not in p
              and "You are the implementation stage" in p) == 1,
          [p[:50] for p in sent])
    check("the rest of the pipeline is untouched", w.stages[1:] == [IMPLEMENT, TEST,
                                                                   REVIEW, PR], w.stages)
    check("and the task ends as any other task does", w.task.status == Status.DONE,
          w.task.status)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    tests = [
        ("default graph walks today's pipeline", test_default_graph_walks_today_pipeline),
        ("graph on the state drives the walk", test_graph_on_the_state_drives_the_walk),
        ("failing test stage walks through fix", test_failing_test_stage_walks_through_fix),
        ("review rejection routes to fix", test_review_rejection_routes_to_fix),
        ("graph without review stage skips review",
         test_graph_without_review_stage_skips_review),
        ("disabled review stage runs nothing", test_disabled_review_stage_runs_nothing),
        ("store-seeded workflow with review off walks the cli loop",
         test_store_seeded_workflow_with_review_off_walks_the_cli_loop),
        ("exhausting max_iterations names the last stage",
         test_exhausting_max_iterations_names_the_last_stage),
        ("pr failure walks back to fix", test_pr_failure_walks_back_to_fix),
        ("infra failure at an iteration start reopens at fix",
         test_infra_failure_at_an_iteration_start_reopens_at_fix),
        ("stage without a handler fails the task",
         test_stage_with_an_unimplemented_handler_is_refused_before_any_stage_runs),
        ("unwalkable graph is refused",
         test_unwalkable_graph_is_refused_before_any_stage_runs),
        ("a command gate a run added runs its own command",
         test_a_command_gate_a_run_added_runs_its_own_command),
        ("a failing command gate routes back to fix",
         test_a_failing_command_gate_routes_back_to_fix_with_its_own_log),
        ("a tests gate a run added names itself in the fix prompt",
         test_a_tests_gate_a_run_added_names_itself_in_the_fix_prompt),
        ("a verdict gate a run added is named by the failure report",
         test_a_verdict_gate_a_run_added_is_the_stage_the_failure_report_names),
        ("a pipeline the runner cannot walk is reported as a pipeline",
         test_a_pipeline_the_runner_cannot_walk_is_reported_as_a_pipeline),
        ("a task says which stage it is standing on",
         test_a_task_says_which_stage_it_is_standing_on),
        ("an added agent gate sends its own prompt",
         test_an_added_agent_gate_sends_its_own_prompt_and_its_verdict_routes),
        ("an added gate with gate none passes when it ran",
         test_an_added_gate_with_gate_none_passes_when_its_agent_ran),
        ("an added gate whose agent cannot run fails",
         test_an_added_gate_whose_agent_cannot_run_fails_rather_than_passing),
        ("an added agent stage with no prompt fails the task",
         test_an_added_agent_stage_with_no_prompt_to_send_fails_the_task),
        ("an added stage is marked working",
         test_a_stage_a_run_added_is_marked_with_a_status_no_shipped_stage_has),
        ("a graph reshaped in the store is the graph the run walks",
         test_a_graph_reshaped_in_the_store_is_the_graph_the_run_walks),
        ("a stage at the front is where the run starts",
         test_a_stage_at_the_front_is_where_the_run_starts),
        ("a stage whose contract ships no body fails instead of raising",
         test_a_stage_whose_contract_ships_no_body_fails_instead_of_raising),
        ("a stored prompt edit is what the shipped stages send",
         test_a_stored_prompt_edit_is_what_the_shipped_stages_send),
        ("a stage borrowing a shipped contract sends its own body",
         test_a_stage_that_borrows_a_shipped_contract_sends_its_own_body),
        ("dry run stops at the entry stage", test_dry_run_stops_at_the_entry_stage),
        ("a dry run previews the stage the pipeline starts with",
         test_a_dry_run_previews_the_stage_the_pipeline_starts_with),
    ]
    for name, fn in tests:
        with tempfile.TemporaryDirectory(prefix="slop-churner-workflow-") as d:
            fn(Path(d))
    print("\nWORKFLOW RUNNER TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
