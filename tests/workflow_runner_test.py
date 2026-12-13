"""Offline tests for the graph-driven per-task loop in slop_churner/runner.py.

`runner.run_task` no longer hardcodes implement → test → review → PR: it walks the
stage graph on `state.workflow` (`slop_churner/workflow.py`), running whichever
handler its `HANDLERS` registry maps a stage key to and asking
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
* every agent call is built at *its own stage's* `thinking` level: the stub agent
  records the argv `agent._build_cmd` would have run from the level the runner
  handed the call, so a graph naming `implement=high`, `review=off`, `fix=medium`
  is seen to send `--thinking high`, `--thinking off` and `--thinking medium` on
  those three calls (`cfg.thinking` is only the level the stages were seeded
  with); a stage the graph disabled is skipped whatever its level; a graph whose
  stages name no level — an old `state.json`, stored stage rows — runs every
  stage at `DEFAULT_THINKING`; and the no-graph fallback is seeded from
  `cfg.thinking`;
* `cfg.max_iterations` bounds *attempts* (one implement-or-fix run each) exactly as
  before, and a task that runs out fails with `last_error` still leading with
  `stage=<the stage that last failed>`;
* a hard infra failure (rc 127) at a stage an iteration starts from re-opens the
  next attempt at `fix`, as the loop's retry rather than as a transition;
* a graph the runner cannot walk — a stage with no handler, or a gate with no
  failure edge — fails or raises, naming the stage, instead of half-running it.

Agent, test and PR stages are stubbed the way tests/retry_test.py stubs them: the
runner looks `run_agent`, `run_tests` and `open_pr` up on its own module, so
swapping those three names drives every stage without an agent, a test command or
a merge, and every call is recorded so a test can see which prompt a stage sent and
what `--thinking` level the argv it was handed asked for.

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

from slop_churner import agent, runner  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.state import State, Status, Task  # noqa: E402
from slop_churner.store import Store  # noqa: E402
from slop_churner.web import _build_cfg, _workflow_graph  # noqa: E402
from slop_churner.workflow import (  # noqa: E402
    DEFAULT_THINKING,
    DONE,
    FIX,
    IMPLEMENT,
    PR,
    REVIEW,
    TEST,
    Edge,
    Stage,
    Workflow,
    default_workflow,
)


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
#: sent without trusting the stage name the runner reports about itself.
PROMPT_MARKERS = (
    ("implement", "You are the implementation stage"),
    ("fix", "You are the fix stage"),
    ("review", "You are the self-review stage"),
)


def stage_of_prompt(prompt: str) -> str:
    for stage, marker in PROMPT_MARKERS:
        if marker in prompt:
            return stage
    raise AssertionError(f"stub agent was sent a prompt for no known stage: {prompt[:60]!r}")


def thinking_of(argv: list[str]) -> str | None:
    """The level `argv` asks pi for, or None when it asks for none.

    The `tests/thinking_test.py` reader, applied to the argv a stubbed walk
    recorded instead of the argv a stub binary reported being invoked with.
    """
    return argv[argv.index("--thinking") + 1] if "--thinking" in argv else None


def graph_with_levels(**levels: str) -> dict:
    """Today's graph with the named stages' thinking levels restated.

    The shape per-stage levels arrive in: one stage of the graph a run stores
    edited at a time, rather than the whole run set through `cfg.thinking`.
    """
    graph = default_workflow().to_dict()
    for key, level in levels.items():
        graph["stages"][key]["thinking"] = level
    return graph


# ---------------------------------------------------------------------------
# Stage stand-ins (the tests/retry_test.py stubbing pattern)
# ---------------------------------------------------------------------------

class StubAgent:
    """Stand-in `runner.run_agent`: scripted reviewer verdicts, trivial implement/fix.

    `infra=True` answers like a missing agent binary (returncode 127, the hard
    failure the runner treats as unfixable) instead of running anything.
    """

    def __init__(self, reviews: list[str] | None = None, infra: bool = False) -> None:
        self.reviews = list(reviews or [])
        self.infra = infra
        #: (stage key, prompt) for every agent stage the walk ran, in order.
        self.calls: list[tuple[str, str]] = []
        #: (stage key, argv) for the same calls: the argv `agent._build_cmd` builds
        #: from the level the runner handed that call, which is where a stage's
        #: `thinking` level becomes a `--thinking` flag. The runner calls every agent
        #: stage with a live `on_output`, so the argv is built in pi JSON mode and
        #: with no `--tools`, exactly as `_run_agent` would build it.
        self.argv: list[tuple[str, list[str]]] = []

    def __call__(self, cfg: Config, prompt: str, **kw) -> AgentResult:
        stage = stage_of_prompt(prompt)
        self.calls.append((stage, prompt))
        self.argv.append((stage, agent._build_cmd(cfg, prompt, json_mode=True,
                                                  thinking=kw.get("thinking"))))
        on_output = kw.get("on_output")
        if on_output is not None:
            on_output(f"[{stage}] stub output\n")
        if self.infra:
            return AgentResult(False, "agent command not found: pi", 127, 0.1)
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

    def __call__(self, cfg: Config, wt: Path, test_cmd: str | None) -> runner.StageResult:
        self.calls += 1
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
                 pr_ok: bool = True, infra: bool = False, max_iterations: int = 3,
                 self_review: bool = True, dry_run: bool = False,
                 saved: bool = False, thinking: str = DEFAULT_THINKING) -> None:
        repo = tmp / "proj"
        repo.mkdir(parents=True, exist_ok=True)
        make_repo(repo)
        self.cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                          max_iterations=max_iterations, test_cmd="true",
                          self_review=self_review, thinking=thinking, auto_stash=False)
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

        self.agent = StubAgent(reviews, infra=infra)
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

    def argv_for(self, stage: str, index: int = 0) -> list[str]:
        """The argv the ``index``th agent call of stage ``stage`` was built with."""
        argvs = [a for s, a in self.agent.argv if s == stage]
        if len(argvs) <= index:
            raise AssertionError(f"stage '{stage}' ran {len(argvs)} agent call(s), "
                                 f"asked for #{index}")
        return argvs[index]

    @property
    def agent_levels(self) -> list[tuple[str, str | None]]:
        """(stage key, `--thinking` level) for every agent call the walk made."""
        return [(s, thinking_of(a)) for s, a in self.agent.argv]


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
# Every agent stage thinks at its own level
# ---------------------------------------------------------------------------

def test_each_agent_stage_runs_at_its_own_thinking_level(tmp: Path) -> None:
    """`implement=high`, `review=off`, `fix=medium` reach the three calls separately."""
    graph = graph_with_levels(implement="high", review="off", fix="medium")
    w = Walk(tmp, workflow=graph, tests=[False], thinking="low", saved=True)
    check("the graph states one level per stage",
          {w.state.workflow["stages"][k]["thinking"]
           for k in (IMPLEMENT, REVIEW, FIX)} == {"high", "off", "medium"},
          w.state.workflow["stages"])
    check("the levels survived state.json",
          all(w.state.workflow["stages"][k]["thinking"] == v
              for k, v in ((IMPLEMENT, "high"), (REVIEW, "off"), (FIX, "medium"))),
          w.state.workflow["stages"])
    check("a red test brought the fix stage in, so all three agent stages ran",
          w.stages == [IMPLEMENT, TEST, FIX, TEST, REVIEW, PR], w.stages)
    check("implement's call asks for implement's level",
          thinking_of(w.argv_for(IMPLEMENT)) == "high", w.argv_for(IMPLEMENT))
    check("the fixer asks for fix's level",
          thinking_of(w.argv_for(FIX)) == "medium", w.argv_for(FIX))
    check("the reviewer asks for review's level: 'off' is a level, not an omission",
          thinking_of(w.argv_for(REVIEW)) == "off", w.argv_for(REVIEW))
    check("the three calls carry the three levels, each its own",
          w.agent_levels == [(IMPLEMENT, "high"), (FIX, "medium"), (REVIEW, "off")],
          w.agent_levels)
    check("nothing fell back to the run's default level",
          all(level is not None and level != w.cfg.thinking
              for _, level in w.agent_levels), (w.cfg.thinking, w.agent_levels))
    check("task is done", w.task.status == Status.DONE, w.task.status)


def test_a_disabled_stage_is_skipped_at_any_level(tmp: Path) -> None:
    """`enabled=False` outranks a level: a disabled stage asks no agent for anything."""
    graph = graph_with_levels(review="max")
    graph["stages"][REVIEW]["enabled"] = False
    w = Walk(tmp, workflow=graph)
    check("the disabled stage still names a level on the graph",
          w.state.workflow["stages"][REVIEW]["thinking"] == "max"
          and w.state.workflow["stages"][REVIEW]["enabled"] is False,
          w.state.workflow["stages"][REVIEW])
    check("the disabled stage still ran nothing",
          w.stages == [IMPLEMENT, TEST, PR], w.stages)
    check("the disabled stage asked no agent for any level",
          w.agent_levels == [(IMPLEMENT, DEFAULT_THINKING)], w.agent_levels)
    check("task is done", w.task.status == Status.DONE, w.task.status)


def test_a_graph_whose_stages_name_no_level_runs_at_the_default(tmp: Path) -> None:
    """A graph saved before stages had levels (an old state.json, stored stage rows).

    `Stage.from_dict` answers `DEFAULT_THINKING` for a stage dict that names no
    level, so such a graph is runnable rather than broken — and it is runnable at
    the default level even when this invocation's `cfg.thinking` names another
    one: the graph the run was planned with decides its stages' effort, while
    `cfg.thinking` is only the level a graph gets seeded at.
    """
    graph = default_workflow().to_dict()
    for stage in graph["stages"].values():
        stage.pop("thinking")
    check("the stored graph names no level for any stage",
          all("thinking" not in s for s in graph["stages"].values()), graph["stages"])

    w = Walk(tmp, workflow=graph, thinking="max", saved=True)
    check("the run's own default is a level no stage of that graph was seeded at",
          w.cfg.thinking == "max", w.cfg.thinking)
    check("rebuilding it gives every stage the default level",
          all(s.thinking == DEFAULT_THINKING
              for s in Workflow.from_dict(w.state.workflow).stages.values()),
          w.state.workflow["stages"])
    check("state.json keeps the level-less stages verbatim (they are stored as given)",
          all("thinking" not in s for s in w.state.workflow["stages"].values()),
          w.state.workflow["stages"])
    check("every agent call ran at the default level",
          w.agent_levels == [(IMPLEMENT, DEFAULT_THINKING), (REVIEW, DEFAULT_THINKING)],
          w.agent_levels)
    check("the pipeline itself is untouched", w.stages == [IMPLEMENT, TEST, REVIEW, PR],
          w.stages)
    check("task is done", w.task.status == Status.DONE, w.task.status)


def test_the_fallback_graph_is_seeded_at_the_run_default(tmp: Path) -> None:
    """No graph on the state: the fallback default carries `cfg.thinking` too.

    ``planner.build_state`` and ``engine._apply_workflow`` are not the only places
    today's default graph gets built: ``runner._workflow_for`` builds one for a
    state that has none, and seeds its stages at ``cfg.thinking`` the same way.
    """
    level = "xhigh"
    w = Walk(tmp, thinking=level)
    check("the state has no graph, so the fallback built one",
          w.state.workflow is None)
    check("the graph the walk walked is default_workflow(thinking=cfg.thinking)",
          runner._workflow_for(w.cfg, w.state) == default_workflow(thinking=level))
    check("every agent call asks for the run's level",
          w.agent_levels == [(IMPLEMENT, level), (REVIEW, level)], w.agent_levels)
    check("task is done", w.task.status == Status.DONE, w.task.status)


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

def test_stage_without_a_handler_fails_the_task(tmp: Path) -> None:
    """A stage the handler registry does not know is reported, not crashed on."""
    graph = Workflow(
        stages={
            IMPLEMENT: Stage(IMPLEMENT, "Implement", "run_agent", IMPLEMENT),
            "lint": Stage("lint", "Lint", "run_lint"),
            TEST: Stage(TEST, "Tests", "run_tests"),
            FIX: Stage(FIX, "Fix", "run_agent", FIX),
            PR: Stage(PR, "PR merge", "open_pr"),
            DONE: Stage(DONE, "Done", ""),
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
    graph.validate()
    w = Walk(tmp, workflow=graph.to_dict())
    check("the stages before it ran", w.stages == ["implement"], w.stages)
    check("the task failed instead of the run crashing", w.task.status == Status.FAILED)
    check("the report names the unrunnable stage",
          "stage=lint" in (w.task.last_error or ""), w.task.last_error)
    check("the report says why", "no runner handler" in (w.task.last_error or ""),
          w.task.last_error)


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
        ("each agent stage runs at its own thinking level",
         test_each_agent_stage_runs_at_its_own_thinking_level),
        ("disabled stage is skipped at any level",
         test_a_disabled_stage_is_skipped_at_any_level),
        ("graph whose stages name no level runs at the default",
         test_a_graph_whose_stages_name_no_level_runs_at_the_default),
        ("fallback graph is seeded at the run default",
         test_the_fallback_graph_is_seeded_at_the_run_default),
        ("exhausting max_iterations names the last stage",
         test_exhausting_max_iterations_names_the_last_stage),
        ("pr failure walks back to fix", test_pr_failure_walks_back_to_fix),
        ("infra failure at an iteration start reopens at fix",
         test_infra_failure_at_an_iteration_start_reopens_at_fix),
        ("stage without a handler fails the task",
         test_stage_without_a_handler_fails_the_task),
        ("unwalkable graph is refused",
         test_unwalkable_graph_is_refused_before_any_stage_runs),
        ("dry run stops at the entry stage", test_dry_run_stops_at_the_entry_stage),
    ]
    for name, fn in tests:
        with tempfile.TemporaryDirectory(prefix="slop-churner-workflow-") as d:
            fn(Path(d))
    print("\nWORKFLOW RUNNER TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
