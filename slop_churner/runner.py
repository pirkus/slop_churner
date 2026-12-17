"""Runs one task: the per-task loop, driven by the run's stage graph.

``slop_churner/workflow.py`` writes the pipeline down as data — stage nodes
joined by ``'pass'``/``'fail'`` edges — and this module *walks* it instead of
re-enacting it as a ladder of ``if`` statements. ``run_task`` starts at the
graph's entry stage, runs the handler that stage names, and asks
``Workflow.next_stage(key, 'pass'|'fail')`` what to run next. The graph comes
from ``state.workflow`` — the pipeline the run was planned with, so a resume or
a retry walks the same one — falling back to
``workflow.default_workflow(self_review=cfg.self_review)``, which *is* the loop
this file used to hardcode: implement → test → self-review → PR, every failed
gate routed back to ``fix``.

What a walk is made of:

* ``handler_for`` — which block runs one stage, chosen from what the stage *says*
  rather than from what it is called: its ``handler`` kind (``workflow.HANDLER_KINDS``
  — ``run_agent``, ``run_tests``, ``run_command``, ``open_pr``, ``''``) and, for an
  agent stage, its prompt contract (``Stage.template_key``, falling back to its key).
  The contracts that open an iteration — ``implement`` and ``fix`` — keep the blocks
  that own the retry (they commit what they produced and let the test stage judge
  it), the shipped ``review`` stage keeps its advisory block (a reviewer that cannot
  run must not block a run), and every other agent stage is one generic gate judged
  by its own ``gate`` field. That is what lets a stage a run added — ``lint``,
  ``security``, whatever — run without this file knowing it exists: a stage is data.
  A stage naming a kind this runner does not implement is a broken graph, and the
  task fails naming it rather than crashing the run — the same question
  ``Workflow.validate()`` already asks before a graph is ever stored.
  The blocks live with the run (built inside ``run_task``) because every one of them
  works on *this* task's context: its worktree, its event sink, the iteration it is
  on, and what earlier stages left behind (the last failed stage and its log for
  ``fix``, the test output for every gate that judges the change).
* Every agent block sends the *stage's own* instruction body: ``Stage.prompt`` —
  what ``workflow_stages.prompt_body`` holds for this run, which is what the web
  API edits — when the run saved one, and the shipped body of the stage's prompt
  contract otherwise (``prompts.stage_body``). One rule for a shipped stage and for
  a gate a run spliced in, so editing a stage's prompt changes what that stage tells
  its agent whichever block ends up running it.
* An *attempt* is one implement-or-fix run — the stages an iteration starts from
  (``Workflow.iteration_starts``). ``cfg.max_iterations`` caps attempts exactly
  as before, and it is the number the engine's budget adds up.
* Outcomes route the walk. A gate that fails hands its own log to the next
  stage's prompt; a stage whose failure the graph has no edge for — today only
  the two stages an iteration starts from, whose hard failure (missing agent
  binary, timeout: returncode 127/-1) is the runner's retry rather than a
  transition (see workflow.py's "Where a failure goes") — re-opens the next
  attempt at ``fix``, and a stage with genuinely nowhere to go fails the task.
* ``STAGE_STATUS`` maps a stage key to the status the task is marked with when
  that stage starts, so the statuses, the ``step``/``agent_output`` events (same
  ``stage`` names, same payloads), the per-stage logs and the console lines are
  the ones the UI, the transcripts and the existing tests already read. A stage the
  map does not name — one a run added to its own graph — is marked
  ``Status.WORKING``, which is not a terminal status, so the task is still resumable
  and its history still says which stage it was on by the ``stage`` on each step.

The optional self-review stage is skipped when the graph leaves it out or marks
it ``enabled=False``; ``cfg.self_review`` stays the single CLI-side switch that
seeds the default graph (see ``planner.build_state``/``engine._apply_workflow``),
and the runner adds no second flag.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import events, gitutil, isolation, prompts, review
from .agent import AgentResult, run_agent
from .config import Config
from .errors import SlopChurnerError
from .state import State, Status, Task
from .workflow import (FAIL, FIX, GATE_NONE, HANDLER_KINDS, IMPLEMENT, NOOP,
                       OPEN_PR, PASS, PR, REVIEW, RUN_AGENT, RUN_COMMAND, RUN_TESTS,
                       TEST, Stage, Workflow, default_workflow)


@dataclass
class StageResult:
    ok: bool
    output: str
    returncode: int


#: A failed task's `last_error` is capped at this many characters.
LAST_ERROR_LIMIT = 4000

#: Marks where the reviewer's raw output starts inside a review rejection block.
REVIEW_OUTPUT_SEP = "--- reviewer output ---"

#: The status a task carries while a stage runs, keyed by stage key. A stage the
#: workflow names (`slop_churner/workflow.py`) is a status the UI can draw; a stage
#: a run added has no entry here and is marked ``Status.WORKING` instead (see
#: `run_task`'s walk).
STAGE_STATUS: dict[str, Status] = {
    "implement": Status.IMPLEMENTING,
    "fix": Status.FIXING,
    "test": Status.TESTING,
    "review": Status.REVIEW,
    "pr": Status.PR,
    "done": Status.DONE,
}


def _log(cfg: Config, task: Task, stage: str, text: str) -> Path:
    safe = gitutil.slugify(task.title)
    path = cfg.log_dir / f"task{task.id:02d}-{safe}" / f"{task.iterations:02d}-{stage}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + ("\n" if text and not text.endswith("\n") else ""))
    return path


def _save(state: State, cfg: Config) -> None:
    state.save(cfg.state_path)


def _workflow_for(cfg: Config, state: State) -> Workflow:
    """The stage graph this task walks: the run's own, else today's default.

    ``planner.build_state``/``engine._apply_workflow`` put the run's graph on the
    state (and persist it), which is what makes a resumed or retried task walk
    the pipeline it started with. A state that has none — one written before
    ``state.json`` recorded a graph, or one a caller built by hand — gets today's
    default for this config. Validated here because this is the code that has to
    run it: a graph that cannot be walked is a broken run, and the error says so
    rather than leaving the walk half-done.
    """
    if state.workflow is None:
        return default_workflow(self_review=cfg.self_review)
    workflow = Workflow.from_dict(state.workflow)
    workflow.validate()
    return workflow


def run_tests(cfg: Config, wt: Path, test_cmd: str | None) -> StageResult:
    """Run the task's test command in its worktree, through the isolation layer.

    ``isolation=none`` runs it in a local shell exactly as before; ``bubblewrap``
    runs the same command inside a bubblewrap sandbox (see ``slop_churner/isolation.py``).
    Either way the stage reports the command's exit status, its output, and the
    same timeout wording.
    """
    cmd = test_cmd
    if not cmd:
        return StageResult(True, "(no test command configured; skipping tests)", 0)
    try:
        res = isolation.run(cfg, cmd, wt, timeout=cfg.test_timeout, shell=True)
    except SlopChurnerError as exc:
        # The sandbox itself refused (e.g. its prerequisites vanished mid-run):
        # a failed stage, not a crash in the middle of the fix loop.
        return StageResult(False, f"tests could not run in isolation: {exc}", -1)
    if res.returncode == -1 and "timed out after" in ((res.error or "") + res.output):
        # The isolation layer words its own timeout; keep this stage's message
        # and the partial output the command managed to produce.
        partial = res.output.split("\n", 1)[1] if "\n" in res.output else ""
        return StageResult(False, f"tests timed out after {cfg.test_timeout}s\n{partial}".strip(), -1)
    return StageResult(res.returncode == 0, res.output.strip(), res.returncode)


def open_pr(cfg: Config, state: State, task: Task, wt: Path) -> StageResult:
    """Local PR: commit and merge into the run's staging branch.

    Acceptance publishes the staging branch for PR review; base stays unchanged.
    """
    try:
        if not gitutil.commit_all(wt, f"{task.title} (slop-churner task {task.id})"):
            # Nothing new this iteration; the branch may already hold earlier work.
            pass
        target = cfg.run_branch or state.base_branch
        # Merge into the staging branch in the main repo.
        gitutil.merge_into(cfg.repo, task.branch or "", target,
                           f"slop-churner: {task.title}")
        return StageResult(True, f"merged {task.branch} into {target}", 0)
    except gitutil.GitError as exc:
        # Abort a half-finished merge so the staging branch is clean for the
        # next fix attempt.
        _abort_merge(cfg.repo, cfg.run_branch or state.base_branch)
        return StageResult(False, f"PR/merge failed: {exc}", 1)


def _abort_merge(repo: Path, target: str) -> None:
    import subprocess
    subprocess.run(["git", "merge", "--abort"], cwd=str(repo),
                   capture_output=True, text=True)
    # Make sure we are back on the target branch and clean.
    subprocess.run(["git", "checkout", target], cwd=str(repo),
                   capture_output=True, text=True)


def _worktree_path(cfg: Config, task: Task) -> Path:
    return cfg.worktrees_dir / f"task{task.id:02d}-{gitutil.slugify(task.title)}"


def run_task(
    cfg: Config,
    state: State,
    task: Task,
    *,
    dry_run: bool = False,
    sink: events.Sink | None = None,
) -> None:
    """Walk one task through ``state.workflow``'s stages to the terminal stage.

    Every stage the walk reaches is run by its handler from ``HANDLERS`` (below),
    which reports the same ``step``/``agent_output`` events, writes the same
    per-stage logs and prints the same console lines as the hardcoded loop this
    replaced. What follows a stage is the graph's answer to
    ``next_stage(stage, outcome)``, so reordering, adding or dropping a stage is
    a change to the data, not to this function.
    """
    emit = sink or events.noop
    workflow = _workflow_for(cfg, state)

    def emit_task() -> None:
        emit("task_updated", task.to_dict())

    task.branch = gitutil.branch_name(task.id, task.title)
    wt = _worktree_path(cfg, task)
    task.worktree = str(wt)

    # Ensure base branch is checked out and clean before we branch off it.
    # Base-prep errors are per-task, not fatal: mark the task failed with a
    # remediation hint and let the engine move on to the next task.
    try:
        _prepare_base(cfg.repo, state.base_branch, auto_stash=cfg.auto_stash)
        # Create (or reuse) a dedicated worktree + branch for this task,
        # branching off the staging tip so later tasks see earlier work.
        gitutil.worktree_add(cfg.repo, wt, task.branch, cfg.run_branch or state.base_branch)
        # Record the pre-task baseline: the self-review stage diffs against it.
        task.base_commit = gitutil.head_commit(wt)
        _save(state, cfg)
    except (SlopChurnerError, gitutil.GitError) as exc:
        task.status = Status.FAILED
        task.last_error = _base_prep_error(cfg, exc)
        _save(state, cfg)
        emit_task()
        return

    # What the walk remembers between stages: the last failed stage and its log
    # (what the fix stage is told to repair), the reviewer's own words from the
    # last review that ran (the exhausted-loop report parses the verdict out of
    # them instead of quoting prose), the newest test output (the reviewer's
    # evidence), and the newest implement/fix summary (the task's summary).
    #
    # The stage names here are the graph's, never the shipped pipeline's: these
    # handler blocks are selected by *kind*, so a run that keyed its own gate
    # `smoke` or `triage` must not have the fix prompt told `PROBLEM: test` or the
    # final report told `stage=implement`. `last_review_stage` is the key of whichever
    # stage last wrote review prose, which is what lets the report at the end ask
    # whether the failure it is reporting is that stage's own.
    committed_any = False
    last_error = ""
    last_stage = workflow.entry
    last_review_output = ""
    last_review_stage = ""
    test_output = ""
    implement_output = ""
    attempt = 0
    # Set when a handler ended the walk itself: the terminal stage, or a dry run
    # that stopped it at a stage it only previewed.
    stopped = False

    def agent_stage(step_stage: str, label: str, prompt: str) -> AgentResult:
        """Run one agent stage: fresh-context call, streamed output, logged transcript."""
        agent = run_agent(cfg, prompt, cwd=wt,
                          label=f"task {task.id}: {label}",
                          on_output=lambda line: emit("agent_output", {
                              "task_id": task.id, "stage": step_stage, "line": line}))
        _log(cfg, task, step_stage,
             f"$ agent rc={agent.returncode}\n{agent.output}")
        return agent

    # --- The stage handlers -------------------------------------------------
    # Each one is the block the hardcoded loop used to inline, keyed by the stage
    # key `workflow.Stage` carries (and the steps DB and log files are named
    # after). `StageResult.ok` is the *outcome the graph routes on*; a stage that
    # failed decides its own `last_error`/`last_stage`, because only it knows what
    # the next stage has to be told.
    #
    # What every agent block *sends* is the stage's own instruction body: the
    # `Stage.prompt` this run saved (`workflow_stages.prompt_body`, edited through the
    # web API) when it saved one, the shipped body of the stage's prompt contract
    # otherwise — `prompts.stage_body`, the same choice `prompt_for` makes for a gate
    # the run added. Editing a shipped stage's prompt therefore changes what that
    # stage tells its agent, exactly as editing a stage the run spliced in does.

    def implement_stage(stage: Stage) -> StageResult:
        nonlocal committed_any, implement_output, last_error, last_stage
        print(f"    [{attempt}/{cfg.max_iterations}] implement…", flush=True)
        agent = agent_stage(stage.key, "implement",
                            prompts.implement_prompt(task, stage.prompt))
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": stage.key,
            "ok": agent.ok, "output": agent.output,
            "duration": agent.duration,
        })
        if not agent.ok and agent.returncode in (127, -1):
            # Hard infra failure (missing binary / timeout) - not fixable in loop.
            last_error = agent.output
            last_stage = stage.key
            return StageResult(False, agent.output, agent.returncode)
        implement_output = agent.output
        # A stage that merely ran badly is still a stage that ran: the graph hands
        # it to the test stage, which is the gate that judges the work.
        committed_any = committed_any or gitutil.commit_all(
            wt, f"{task.title} (slop-churner task {task.id}, attempt {attempt})"
        )
        return StageResult(True, agent.output, agent.returncode)

    def fix_stage(stage: Stage) -> StageResult:
        nonlocal committed_any, implement_output, last_error, last_stage
        label = f"fix (after {last_stage} failure)"
        print(f"    [{attempt}/{cfg.max_iterations}] {label}…", flush=True)
        agent = agent_stage(stage.key, label,
                            prompts.fix_prompt(task, last_stage, last_error,
                                               stage.prompt))
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": stage.key,
            "ok": agent.ok, "output": agent.output,
            "duration": agent.duration,
        })
        if not agent.ok and agent.returncode in (127, -1):
            last_error = agent.output
            last_stage = stage.key
            return StageResult(False, agent.output, agent.returncode)
        implement_output = agent.output
        committed_any = committed_any or gitutil.commit_all(
            wt, f"{task.title} (slop-churner task {task.id}, attempt {attempt})"
        )
        return StageResult(True, agent.output, agent.returncode)

    def test_stage(stage: Stage) -> StageResult:
        nonlocal last_error, last_stage, test_output
        print(f"    tests: {state.test_cmd or '(none)'}…", flush=True)
        t0 = time.time()
        tests = run_tests(cfg, wt, state.test_cmd)
        _log(cfg, task, stage.key, tests.output)
        print(f"    tests: {'PASS' if tests.ok else 'FAIL'}", flush=True)
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": stage.key,
            "ok": tests.ok, "output": tests.output,
            "duration": time.time() - t0,
        })
        test_output = tests.output
        if not tests.ok:
            last_error = tests.output
            last_stage = stage.key
        return tests

    def review_stage(stage: Stage) -> StageResult:
        nonlocal stopped, last_error, last_stage, last_review_output, last_review_stage
        if dry_run:
            print(f"    [dry-run] would run self-review")
            stopped = True
            return StageResult(True, "", 0)
        print(f"    review: self-review…", flush=True)
        agent = agent_stage(stage.key, "self-review",
                            prompts.review_prompt(task, task.base_commit, test_output,
                                                  stage.prompt))

        def emit_review_step(ok: bool, verdict: str, reason: str,
                             issues: list[str]) -> None:
            # What this stage *decided*, not merely whether the reviewer process
            # ran: `ok` is the gate verdict and `verdict` names it, so a rejected
            # review is distinguishable from an approved one in history (steps.verdict,
            # see slop_churner/store.py).
            emit("step", {
                "task_id": task.id, "iteration": attempt, "stage": stage.key,
                "ok": ok, "output": agent.output, "duration": agent.duration,
                "verdict": verdict, "reason": reason, "issues": list(issues),
            })

        if not agent.ok and agent.returncode in (127, -1):
            # Hard infra failure (missing binary / timeout): review is
            # advisory, so a broken agent must not block the run.
            note = (agent.output.splitlines()[0] if agent.output
                    else "infra failure")
            print(f"    review: agent unavailable ({note}); skipping self-review", flush=True)
            emit_review_step(True, "skipped", f"reviewer unavailable: {note}", [])
            return StageResult(True, agent.output, agent.returncode)
        if not agent.output.strip():
            # The agent ran but produced nothing to read: that is the same
            # advisory category as an unavailable reviewer — there is no
            # review to gate on, as opposed to a review that declined to
            # state a verdict (handled below).
            print("    review: reviewer produced no output; skipping self-review",
                  flush=True)
            emit_review_step(True, "skipped", "reviewer produced no output", [])
            return StageResult(True, agent.output, agent.returncode)
        # The gate is a parsed verdict, not a first-line string match: real
        # reviewers bury APPROVE/REJECT under prose, bullets and markdown wrappers
        # (slop_churner/review.py).
        last_review_output = agent.output
        last_review_stage = stage.key
        verdict = review.parse_verdict(agent.output)
        if not verdict.verdict_found:
            # Fail closed: a review that states no verdict is not an approval, so
            # it re-runs like any other failed gate. The recorded reason is the
            # same one the fix log gets.
            print("    review: NO VERDICT — reviewer emitted no "
                  "APPROVE/REJECT line; re-running", flush=True)
            emit_review_step(False, "reject",
                             "reviewer emitted no APPROVE/REJECT verdict line",
                             verdict.issues)
            last_error = (f"{stage.key} rejected: reviewer emitted no "
                          "APPROVE/REJECT verdict line\n\n"
                          f"{agent.output}")
            last_stage = stage.key
            return StageResult(False, last_error, agent.returncode)
        if not verdict.approved:
            print(f"    review: REJECTED — {verdict.reason}", flush=True)
            emit_review_step(False, "reject", verdict.reason, verdict.issues)
            last_error = agent.output
            last_stage = stage.key
            return StageResult(False, last_error, agent.returncode)
        noted = (f" ({len(verdict.issues)} issue(s) noted)"
                 if verdict.issues else "")
        print(f"    review: APPROVE{noted} → proceeding", flush=True)
        emit_review_step(True, "approve", verdict.reason, verdict.issues)
        return StageResult(True, agent.output, agent.returncode)

    def pr_stage(stage: Stage) -> StageResult:
        nonlocal last_error, last_stage
        target = cfg.run_branch or state.base_branch
        print(f"    pr: commit + merge {task.branch} → {target}…", flush=True)
        t0 = time.time()
        pr = open_pr(cfg, state, task, wt)
        _log(cfg, task, stage.key, pr.output)
        print(f"    pr: {'MERGED' if pr.ok else 'FAILED'} "
              f"(staged on {target})", flush=True)
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": stage.key,
            "ok": pr.ok, "output": pr.output,
            "duration": time.time() - t0,
        })
        if not pr.ok:
            last_error = pr.output
            last_stage = stage.key
        return pr

    def prompt_for(stage: Stage) -> str | None:
        """The instruction one gate stage sends its agent, or ``None`` if it has none.

        ``prompts.stage_body`` picks the body — the stage's own when its run saved
        one (`Stage.prompt`, i.e. ``workflow_stages.prompt_body``), the shipped body
        of its contract otherwise — which is the same choice the shipped
        ``implement``/``fix``/``review`` blocks make, so a gate a run spliced into its
        pipeline and a stage every pipeline ships are told what to do by one rule.
        ``contract`` is the key ``prompts.render_template`` checks that body against,
        so a stage borrows a contract's placeholder rules along with its shipped text.

        ``None`` is the answer for the one case a graph can describe but cannot
        run: a stage that runs an agent with a contract nothing ships a body for.
        `Store.add_stage` refuses that when the stage is created; a graph hand-built
        into ``state.json`` can still say it, and the caller turns the ``None`` into
        a failed stage rather than an exception — a stage with nothing to send is a
        stage that failed, not a run that crashed.
        """
        contract = stage.template_key or stage.key
        body = prompts.stage_body(contract, stage.prompt)
        if body is None:
            return None
        return prompts.render_template(
            contract, body, prompts.gate_values(task, task.base_commit, test_output))

    def no_prompt_error(stage: Stage) -> str:
        """Why a stage that runs an agent had nothing to send it."""
        contract = stage.template_key or stage.key
        return (f"stage '{stage.key}' runs an agent but has no prompt body: neither "
                f"this run saved one for it nor does template '{contract}' ship one "
                f"(shipped prompts: "
                f"{', '.join(sorted(k for k, v in prompts.DEFAULT_TEMPLATES.items() if v))})")

    def command_stage(stage: Stage) -> StageResult:
        """A gate that runs a command of its own: its exit code is the outcome.

        The same block the test stage uses — same isolation layer, same timeout
        wording, same captured output — on ``Stage.command`` instead of the run's
        test command, because a stage a run added is judged by the check it carries
        ('ruff check .', 'npm audit'), not by the plan's test_cmd.
        """
        nonlocal last_error, last_stage
        cmd = (stage.command or "").strip()
        print(f"    {stage.key}: {cmd}\u2026", flush=True)
        t0 = time.time()
        res = run_tests(cfg, wt, cmd)
        _log(cfg, task, stage.key, res.output)
        print(f"    {stage.key}: {'PASS' if res.ok else 'FAIL'}", flush=True)
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": stage.key,
            "ok": res.ok, "output": res.output,
            "duration": time.time() - t0,
        })
        if not res.ok:
            last_error = res.output
            last_stage = stage.key
        return res

    def agent_gate_stage(stage: Stage) -> StageResult:
        """A gate that is an agent call, judged by the stage's own ``gate`` field.

        The block a stage a run added runs (``lint``, ``security``, a docs check):
        its prompt is its own (`prompt_for`), and what makes it pass is
        ``Stage.gate`` — ``none`` meaning "the agent ran, so it passed", for a stage
        that adds information without deciding anything, and ``verdict`` meaning an
        ``APPROVE`` line, parsed the same way ``review.parse_verdict`` parses a
        reviewer's (a gate whose agent named no verdict is not an approval).

        Unlike the shipped self-review stage this one is not advisory: a gate whose
        agent could not run has not checked anything, so it fails and the graph
        routes the failure like any other failed gate. Being advisory is the
        reviewer's property, not a property of every agent stage.
        """
        nonlocal last_error, last_stage, last_review_output, last_review_stage
        label = stage.label or stage.key
        prompt = prompt_for(stage)
        if prompt is None:
            # Nothing to send the agent: this gate checked nothing, which is a
            # failed gate rather than a crash, so the graph routes it like any other
            # failure and the fix stage is told why.
            message = no_prompt_error(stage)
            print(f"    {stage.key}: FAILED - no prompt to send", flush=True)
            emit("step", {
                "task_id": task.id, "iteration": attempt, "stage": stage.key,
                "ok": False, "output": message, "duration": 0.0,
                "verdict": "unavailable", "reason": "no prompt body", "issues": [],
            })
            _log(cfg, task, stage.key, message)
            last_error = message
            last_stage = stage.key
            return StageResult(False, message, -1)
        print(f"    {stage.key}: {label}\u2026", flush=True)
        agent = agent_stage(stage.key, label, prompt)

        def emit_gate(ok: bool, verdict: str, reason: str, issues: list[str]) -> None:
            emit("step", {
                "task_id": task.id, "iteration": attempt, "stage": stage.key,
                "ok": ok, "output": agent.output, "duration": agent.duration,
                "verdict": verdict, "reason": reason, "issues": list(issues),
            })

        if not agent.ok and agent.returncode in (127, -1):
            note = (agent.output.splitlines()[0] if agent.output
                    else "agent unavailable")
            print(f"    {stage.key}: FAILED — agent could not run ({note})", flush=True)
            emit_gate(False, "unavailable", f"agent could not run: {note}", [])
            last_error = agent.output or f"stage '{stage.key}' could not run its agent"
            last_stage = stage.key
            return StageResult(False, last_error, agent.returncode)

        if stage.gate == GATE_NONE:
            print(f"    {stage.key}: ran (gate '{GATE_NONE}') \u2192 proceeding", flush=True)
            emit_gate(True, "ran", "stage ran", [])
            return StageResult(True, agent.output, agent.returncode)

        verdict = review.parse_verdict(agent.output)
        if not verdict.verdict_found:
            reason = ("agent emitted no APPROVE/REJECT verdict line"
                      if agent.output.strip() else "agent produced no output")
            print(f"    {stage.key}: NO VERDICT — {reason}; failing the gate", flush=True)
            emit_gate(False, "reject", reason, verdict.issues)
            last_error = f"{stage.key} rejected: {reason}\n\n{agent.output}"
            last_stage = stage.key
            return StageResult(False, last_error, agent.returncode)
        if not verdict.approved:
            print(f"    {stage.key}: REJECTED — {verdict.reason}", flush=True)
            emit_gate(False, "reject", verdict.reason, verdict.issues)
            last_error = agent.output
            last_stage = stage.key
            # So the exhausted-loop report can quote the findings, as it does for
            # a review gate that never relented — whoever wrote them, whatever this
            # stage is called.
            last_review_output = agent.output
            last_review_stage = stage.key
            return StageResult(False, last_error, agent.returncode)
        noted = (f" ({len(verdict.issues)} issue(s) noted)"
                 if verdict.issues else "")
        print(f"    {stage.key}: APPROVE{noted} \u2192 proceeding", flush=True)
        emit_gate(True, "approve", verdict.reason, verdict.issues)
        return StageResult(True, agent.output, agent.returncode)

    def noop_stage(stage: Stage) -> StageResult:
        """A junction: a stage that runs nothing and passes on whatever reaches it."""
        return StageResult(True, f"(stage '{stage.key}' runs nothing)", 0)

    def terminal_stage(stage: Stage) -> StageResult:
        """The terminal stage: the task is done, so its worktree is cleaned up."""
        nonlocal stopped
        task.status = Status.DONE
        task.current_stage = None    # the walk is over: the task is standing on no stage
        task.last_error = None
        # Keep the implement/fix summary (the review agent may have answered with
        # an APPROVE/REJECT verdict instead).
        task.summary = (implement_output[-800:] if implement_output else None)
        _cleanup(cfg, state, task, wt)
        _save(state, cfg)
        emit_task()
        stopped = True
        return StageResult(True, "", 0)

    # --- Which block runs one stage -----------------------------------------
    # Chosen from the stage's own `handler` kind and, for an agent stage, its prompt
    # contract: what a stage *is*, not what it is called. A stage a run added to its
    # graph is therefore runnable without a change to this function — see the module
    # docstring — and the one thing that cannot be run is a stage naming a kind no
    # handler implements (below, as a failed task).
    def handler_for(stage: Stage) -> Callable[[Stage], StageResult] | None:
        if stage.key == workflow.terminal:
            # The terminal ends the walk rather than doing a job, whatever its row
            # says about handlers: `Workflow.set_terminal` refuses a terminal that
            # still leads on, and the shipped one names no handler at all.
            return terminal_stage
        if stage.handler == RUN_TESTS:
            return test_stage
        if stage.handler == RUN_COMMAND:
            return command_stage
        if stage.handler == OPEN_PR:
            return pr_stage
        if stage.handler == RUN_AGENT:
            contract = stage.template_key or stage.key
            if contract == IMPLEMENT or stage.key == IMPLEMENT:
                return implement_stage
            if contract == FIX or stage.key == FIX:
                return fix_stage
            if stage.key == REVIEW and contract == REVIEW:
                return review_stage  # the shipped, advisory self-review block
            return agent_gate_stage
        if stage.handler == NOOP:
            return noop_stage
        return None

    # --- The walk -----------------------------------------------------------
    starts = workflow.iteration_starts()
    stage = workflow.stage(workflow.entry)
    while True:
        if stage.key in starts:
            # One implement-or-fix run is one attempt: the same count
            # `cfg.max_iterations` capped before, and the same one the engine's
            # budget sums over the run's tasks.
            attempt += 1
            if attempt > cfg.max_iterations:
                break  # out of attempts: the exhausted-loop report follows
            task.iterations = attempt

        handler = handler_for(stage)
        if handler is None:
            last_error = (f"the workflow's stage '{stage.key}' names handler "
                          f"'{stage.handler}', which this runner does not implement "
                          f"(handlers: "
                          f"{', '.join(kind or '(no-op)' for kind in HANDLER_KINDS)})")
            last_stage = stage.key
            break

        if stage.enabled:
            # Where the task is, alongside what it is doing. `status` can only say a task is
            # mid-run (`WORKING`) or name one of the stages the shipped pipeline had; this names
            # the stage of *this run's* pipeline the walk is standing on, at the moment it starts
            # it — which is what the canvas flags a live task with, and what `state.json` says
            # about a run that was killed part-way.
            task.current_stage = stage.key
            task.mark(STAGE_STATUS.get(stage.key, Status.WORKING))
            _save(state, cfg)
            emit_task()
            if dry_run and stage.key in starts:
                # The preview names the stage as this graph describes it. The shipped pipeline's
                # iteration starts at an agent stage, and its dry run has always said "would run
                # agent (implement)"; a run that put a command gate, or a stage that runs nothing,
                # at the front of its pipeline is not about to run an agent named implement.
                preview = (f"agent ({'fix' if stage.key == FIX else 'implement'})"
                           if stage.handler == RUN_AGENT and stage.key in (IMPLEMENT, FIX)
                           else f"stage '{stage.key}' ({stage.handler or 'no-op'})")
                print(f"    [dry-run] would run {preview} for task {task.id}")
                return
            result = handler(stage)
            if stopped:
                return
        else:
            # An optional stage the run turned off (a graph that kept the review
            # node and disabled it) runs nothing at all: no status, no step, no
            # log. Its 'pass' edge is the whole story.
            result = StageResult(True, f"(stage '{stage.key}' disabled)", 0)

        outcome = PASS if result.ok else FAIL
        nxt = workflow.next_stage(stage.key, outcome)
        if nxt is None and outcome is FAIL and stage.key in starts:
            # Today's retry, and the runner's rather than a transition: a hard
            # failure in a stage that *opens* an iteration re-opens the next one
            # at the fix stage, bounded by `cfg.max_iterations`. A graph that
            # routes these failures itself answers them with an edge instead.
            nxt = workflow.stages.get(FIX)
        if nxt is None:
            if result.ok:
                # Nothing to report but the dead end itself; a failed stage has
                # already left its own log in `last_error`.
                last_error = (f"no '{outcome}' transition out of stage "
                              f"'{stage.key}': the workflow has no edge for the "
                              f"outcome that stage produced")
                last_stage = stage.key
            break
        stage = nxt

    # Out of attempts (or out of graph).
    task.status = Status.FAILED
    if last_stage == last_review_stage and last_review_output.strip():
        # A review gate that never relented: `stage=review` plus the tail of a
        # 4000-char review output left the run report quoting an arbitrary final
        # line of prose, so nothing told the user *what the reviewer found
        # missing*. Lead with the verdict and the reviewer's own bullets. The two
        # names have to match for that to be true: review prose counts as the
        # failure's own only if the stage that wrote it is the stage that failed
        # last, which is what `last_review_stage` is for now that a verdict gate can
        # be a stage a run added under its own key.
        task.last_error = _review_rejection_error(cfg, task, last_review_output,
                                                  stage=last_review_stage)
    else:
        task.last_error = f"stage={last_stage}\n{last_error}"[-LAST_ERROR_LIMIT:]
    if not committed_any:
        task.last_error = "(no changes were ever committed)\n" + (task.last_error or "")
    # Leave the worktree in place for inspection on failure.
    _save(state, cfg)
    emit_task()


def _review_rejection_error(cfg: Config, task: Task, review_output: str,
                            *, stage: str = REVIEW) -> str:
    """Failed-task report for a review gate that rejected on the last iteration.

    Header first (`review rejected (iteration i/N): <reason>`), then the
    reviewer's own bulleted findings — the same ones `parse_verdict` hands to the fix
    loop — then the full review output under ``REVIEW_OUTPUT_SEP``. The cap keeps
    the header and findings and trims the quoted output, so a rejection is
    readable in `state.json`, the run report and `slop-churner tasks`.

    ``stage`` is the key of the gate that wrote the prose. The header keeps the
    words "review rejected" in front (that prefix is what `engine`/`cli` spot a
    review rejection by, in the run report and in `state.json`) and says whose
    verdict it was after them, so a run whose verdict gate is called `triage` is
    still recognisable as one gate's decision rather than the shipped reviewer's.
    """
    verdict = review.parse_verdict(review_output)
    reason = (verdict.reason if verdict.verdict_found
              else "reviewer emitted no APPROVE/REJECT verdict line")
    whose = "" if stage == REVIEW else f" by stage '{stage}'"
    header = (f"review rejected{whose} (iteration {task.iterations}/{cfg.max_iterations}): "
              f"{reason}")
    head = "\n".join([header, *[f"- {issue}" for issue in verdict.issues],
                      REVIEW_OUTPUT_SEP])
    if len(head) >= LAST_ERROR_LIMIT:
        # The findings alone fill the report; the full transcript is in the log.
        return head[:LAST_ERROR_LIMIT]

    quoted = review_output.strip()
    room = LAST_ERROR_LIMIT - len(head) - 1
    if len(quoted) > room:
        # Newest part kept, findings untouched.
        marker = "...[truncated]...\n"
        keep = max(room - len(marker), 0)
        quoted = marker + (quoted[-keep:] if keep else "")
    return f"{head}\n{quoted}"[:LAST_ERROR_LIMIT]


def _base_prep_error(cfg: Config, exc: Exception) -> str:
    """Human-readable, recoverable error text for a failed base preparation."""
    return (
        f"base preparation failed: {exc}\n"
        f"remediation: commit or stash the changes in {cfg.repo} "
        f"(or rerun with --auto-stash), then retry with "
        f"`slop-churner retry <task-id>`"
    )


def _prepare_base(repo: Path, base: str, *, auto_stash: bool = True) -> None:
    """Ensure repo is on the base branch and clean."""
    if not gitutil.is_clean(repo):
        if not auto_stash:
            raise SlopChurnerError(
                f"base repo {repo} is not clean; commit or stash before running "
                f"slop-churner (or rerun with --auto-stash)"
            )
        # When auto_stash is True, engine.run() already stashed; the tree should
        # be clean by now. If it still isn't (e.g. worktree creation added files),
        # stash again as a safety net.
        gitutil.stash_push(repo)
    cur = gitutil.current_branch(repo)
    if cur != base:
        gitutil.checkout_branch(repo, base)


def _cleanup(cfg: Config, state: State, task: Task, wt: Path) -> None:
    gitutil.worktree_remove(cfg.repo, wt)
    # Keep the merged branch history; delete the now-redundant task branch.
    gitutil.delete_branch(cfg.repo, task.branch or "")
    task.worktree = None
