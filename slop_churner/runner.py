"""Runs one task: the per-task loop, driven by the run's stage graph.

``slop_churner/workflow.py`` writes the pipeline down as data — stage nodes
joined by ``'pass'``/``'fail'`` edges — and this module *walks* it instead of
re-enacting it as a ladder of ``if`` statements. ``run_task`` starts at the
graph's entry stage, runs the handler that stage names, and asks
``Workflow.next_stage(key, 'pass'|'fail')`` what to run next. The graph comes
from ``state.workflow`` — the pipeline the run was planned with, so a resume or
a retry walks the same one — falling back to
``workflow.default_workflow(self_review=cfg.self_review, thinking=cfg.thinking)``,
which *is* the loop this file used to hardcode: implement → test → self-review →
PR, every failed gate routed back to ``fix``.

What a walk is made of:

* ``HANDLERS`` — the registry from stage key to the block that runs it. It lives
  with the run (built inside ``run_task``) because every handler works on *this*
  task's context: its worktree, its event sink, the iteration it is on, and what
  earlier stages left behind (the last failed stage and its log for ``fix``, the
  test output for ``review``). A stage the registry does not know is a broken
  graph, and the task fails naming it rather than crashing the run.
* An *attempt* is one implement-or-fix run — the stages an iteration starts from
  (``Workflow.iteration_starts``). ``cfg.max_iterations`` caps attempts exactly
  as before, and it is the number the engine's budget adds up.
* A stage's ``thinking`` level is the level that stage's agent call is asked for:
  the agent handlers hand ``Stage.thinking`` to ``run_agent(thinking=…)``, so an
  implement call carries ``implement``'s level, a fixer carries ``fix``'s and a
  reviewer carries ``review``'s — which is the point of the level living on the
  stage (see ``workflow.py``, "How hard a stage thinks"). ``cfg.thinking`` is the
  run-wide default those stage levels were seeded with (``planner.build_state`` /
  ``engine._apply_workflow``), not a level a stage is run at; a graph whose stages
  name no level at all — an old ``state.json``, a graph restated from stage rows
  without their ``thinking`` column — runs all of them at ``DEFAULT_THINKING``,
  and a stage that runs no agent carries a level it never sends.
* Outcomes route the walk. A gate that fails hands its own log to the next
  stage's prompt; a stage whose failure the graph has no edge for — today only
  the two stages an iteration starts from, whose hard failure (missing agent
  binary, timeout: returncode 127/-1) is the runner's retry rather than a
  transition (see workflow.py's "Where a failure goes") — re-opens the next
  attempt at ``fix``, and a stage with genuinely nowhere to go fails the task.
* ``STAGE_STATUS`` maps a stage key to the status the task is marked with when
  that stage starts, so the statuses, the ``step``/``agent_output`` events (same
  ``stage`` names, same payloads), the per-stage logs and the console lines are
  the ones the UI, the transcripts and the existing tests already read.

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
from .workflow import FAIL, FIX, PASS, Stage, Workflow, default_workflow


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
#: workflow names (`slop_churner/workflow.py`) is a status the UI can draw.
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
    default for this config, its stages seeded at ``cfg.thinking`` like every
    other default graph. Validated here because this is the code that has to
    run it: a graph that cannot be walked is a broken run, and the error says so
    rather than leaving the walk half-done.
    """
    if state.workflow is None:
        return default_workflow(self_review=cfg.self_review,
                                thinking=cfg.thinking)
    workflow = Workflow.from_dict(state.workflow)
    workflow.validate()
    return workflow


def run_tests(cfg: Config, wt: Path, test_cmd: str | None) -> StageResult:
    """Run the task's test command in its worktree, through the isolation layer.

    ``isolation=none`` runs it in a local shell exactly as before; ``firecracker``
    runs the same command inside the microVM (see ``slop_churner/isolation.py``).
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
    committed_any = False
    last_error = ""
    last_stage = "implement"
    last_review_output = ""
    test_output = ""
    implement_output = ""
    attempt = 0
    # Set when a handler ended the walk itself: the terminal stage, or a dry run
    # that stopped it at a stage it only previewed.
    stopped = False

    def agent_stage(step_stage: str, label: str, prompt: str,
                    thinking: str) -> AgentResult:
        """Run one agent stage: fresh-context call, streamed output, logged transcript.

        ``thinking`` is the level the *stage* asks for (``Stage.thinking``), handed
        to ``run_agent`` so the agent call is built at that level: it is what makes
        the same handler run three stages at three different efforts.
        """
        agent = run_agent(cfg, prompt, cwd=wt, thinking=thinking,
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

    def implement_stage(stage: Stage) -> StageResult:
        nonlocal committed_any, implement_output, last_error, last_stage
        print(f"    [{attempt}/{cfg.max_iterations}] implement…", flush=True)
        agent = agent_stage(stage.key, "implement", prompts.implement_prompt(task),
                            stage.thinking)
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": stage.key,
            "ok": agent.ok, "output": agent.output,
            "duration": agent.duration,
        })
        if not agent.ok and agent.returncode in (127, -1):
            # Hard infra failure (missing binary / timeout) - not fixable in loop.
            last_error = agent.output
            last_stage = "implement"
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
                            prompts.fix_prompt(task, last_stage, last_error),
                            stage.thinking)
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": stage.key,
            "ok": agent.ok, "output": agent.output,
            "duration": agent.duration,
        })
        if not agent.ok and agent.returncode in (127, -1):
            last_error = agent.output
            last_stage = "fix"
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
            last_stage = "test"
        return tests

    def review_stage(stage: Stage) -> StageResult:
        nonlocal stopped, last_error, last_stage, last_review_output
        if dry_run:
            print(f"    [dry-run] would run self-review")
            stopped = True
            return StageResult(True, "", 0)
        print(f"    review: self-review…", flush=True)
        agent = agent_stage(stage.key, "self-review",
                            prompts.review_prompt(task, task.base_commit, test_output),
                            stage.thinking)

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
            last_error = ("review rejected: reviewer emitted no "
                          "APPROVE/REJECT verdict line\n\n"
                          f"{agent.output}")
            last_stage = "review"
            return StageResult(False, last_error, agent.returncode)
        if not verdict.approved:
            print(f"    review: REJECTED — {verdict.reason}", flush=True)
            emit_review_step(False, "reject", verdict.reason, verdict.issues)
            last_error = agent.output
            last_stage = "review"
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
            last_stage = "pr"
        return pr

    def done_stage(stage: Stage) -> StageResult:
        """The terminal stage: the task is done, so its worktree is cleaned up."""
        nonlocal stopped
        task.status = Status.DONE
        task.last_error = None
        # Keep the implement/fix summary (the review agent may have answered with
        # an APPROVE/REJECT verdict instead).
        task.summary = (implement_output[-800:] if implement_output else None)
        _cleanup(cfg, state, task, wt)
        _save(state, cfg)
        emit_task()
        stopped = True
        return StageResult(True, "", 0)

    # Stage key -> handler. A stage the graph names that this registry does not
    # know is a graph this runner cannot execute (below, as a failed task).
    HANDLERS: dict[str, Callable] = {
        "implement": implement_stage,
        "fix": fix_stage,
        "test": test_stage,
        "review": review_stage,
        "pr": pr_stage,
        "done": done_stage,
    }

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

        handler = HANDLERS.get(stage.key)
        if handler is None:
            last_error = (f"the workflow's stage '{stage.key}' has no runner "
                          f"handler (this runner implements: {', '.join(HANDLERS)})")
            last_stage = stage.key
            break

        if stage.enabled:
            task.mark(STAGE_STATUS[stage.key])
            _save(state, cfg)
            emit_task()
            if dry_run and stage.key in starts:
                kind = 'fix' if stage.key == 'fix' else 'implement'
                print(f"    [dry-run] would run agent ({kind}) for task {task.id}")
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
    if last_stage == "review" and last_review_output.strip():
        # A review gate that never relented: `stage=review` plus the tail of a
        # 4000-char review output left the run report quoting an arbitrary final
        # line of prose, so nothing told the user *what the reviewer found
        # missing*. Lead with the verdict and the reviewer's own bullets.
        task.last_error = _review_rejection_error(cfg, task, last_review_output)
    else:
        task.last_error = f"stage={last_stage}\n{last_error}"[-LAST_ERROR_LIMIT:]
    if not committed_any:
        task.last_error = "(no changes were ever committed)\n" + (task.last_error or "")
    # Leave the worktree in place for inspection on failure.
    _save(state, cfg)
    emit_task()


def _review_rejection_error(cfg: Config, task: Task, review_output: str) -> str:
    """Failed-task report for a review gate that rejected on the last iteration.

    Header first (`review rejected (iteration i/N): <reason>`), then the
    reviewer's own bulleted findings — the same ones `parse_verdict` hands to the fix
    loop — then the full review output under ``REVIEW_OUTPUT_SEP``. The cap keeps
    the header and findings and trims the quoted output, so a rejection is
    readable in `state.json`, the run report and `slop-churner tasks`.
    """
    verdict = review.parse_verdict(review_output)
    reason = (verdict.reason if verdict.verdict_found
              else "reviewer emitted no APPROVE/REJECT verdict line")
    header = (f"review rejected (iteration {task.iterations}/{cfg.max_iterations}): "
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
