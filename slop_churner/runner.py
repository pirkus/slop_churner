from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from . import events, gitutil, isolation, prompts, review
from .agent import run_agent
from .config import Config
from .errors import SlopChurnerError
from .state import State, Status, Task


@dataclass
class StageResult:
    ok: bool
    output: str
    returncode: int


#: A failed task's `last_error` is capped at this many characters.
LAST_ERROR_LIMIT = 4000

#: Marks where the reviewer's raw output starts inside a review rejection block.
REVIEW_OUTPUT_SEP = "--- reviewer output ---"


def _log(cfg: Config, task: Task, stage: str, text: str) -> Path:
    safe = gitutil.slugify(task.title)
    path = cfg.log_dir / f"task{task.id:02d}-{safe}" / f"{task.iterations:02d}-{stage}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + ("\n" if text and not text.endswith("\n") else ""))
    return path


def _save(state: State, cfg: Config) -> None:
    state.save(cfg.state_path)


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
    emit = sink or events.noop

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

    committed_any = False
    last_error = ""
    last_stage = "implement"
    # The reviewer's own words from the last review that ran: the exhausted-loop
    # report parses the verdict out of them instead of quoting prose.
    last_review_output = ""

    for attempt in range(1, cfg.max_iterations + 1):
        task.iterations = attempt
        is_fix = attempt > 1 and last_error != ""

        # 1) IMPLEMENT / FIX ------------------------------------------------
        if is_fix:
            task.mark(Status.FIXING)
            prompt = prompts.fix_prompt(task, last_stage, last_error)
            stage = f"fix (after {last_stage} failure)"
            step_stage = "fix"
        else:
            task.mark(Status.IMPLEMENTING)
            prompt = prompts.implement_prompt(task)
            stage = "implement"
            step_stage = "implement"
        _save(state, cfg)
        emit_task()

        if dry_run:
            print(f"    [dry-run] would run agent ({'fix' if is_fix else 'implement'}) for task {task.id}")
            return

        print(f"    [{attempt}/{cfg.max_iterations}] {stage}…", flush=True)
        agent = run_agent(cfg, prompt, cwd=wt,
                          label=f"task {task.id}: {stage}",
                          on_output=lambda line: emit("agent_output", {
                              "task_id": task.id, "stage": step_stage, "line": line}))
        _log(cfg, task, step_stage,
             f"$ agent rc={agent.returncode}\n{agent.output}")
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": step_stage,
            "ok": agent.ok, "output": agent.output,
            "duration": agent.duration,
        })
        if not agent.ok and agent.returncode in (127, -1):
            # Hard infra failure (missing binary / timeout) - not fixable in loop.
            last_error = agent.output
            last_stage = "implement"
            if attempt >= cfg.max_iterations:
                break
            continue

        committed_any = committed_any or gitutil.commit_all(
            wt, f"{task.title} (slop-churner task {task.id}, attempt {attempt})"
        )
        implement_output = agent.output

        # 2) TEST ------------------------------------------------------------
        task.mark(Status.TESTING)
        _save(state, cfg)
        emit_task()
        print(f"    tests: {state.test_cmd or '(none)'}…", flush=True)
        t0 = time.time()
        tests = run_tests(cfg, wt, state.test_cmd)
        _log(cfg, task, "test", tests.output)
        print(f"    tests: {'PASS' if tests.ok else 'FAIL'}", flush=True)
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": "test",
            "ok": tests.ok, "output": tests.output,
            "duration": time.time() - t0,
        })
        if not tests.ok:
            last_error = tests.output
            last_stage = "test"
            if attempt >= cfg.max_iterations:
                break
            continue

        # 2b) SELF-REVIEW (advisory gate) ------------------------------------
        if cfg.self_review:
            task.mark(Status.REVIEW)
            _save(state, cfg)
            emit_task()
            if dry_run:
                print(f"    [dry-run] would run self-review")
                return
            print(f"    review: self-review…", flush=True)
            agent = run_agent(cfg, prompts.review_prompt(task, task.base_commit,
                                                          tests.output), cwd=wt,
                              label=f"task {task.id}: self-review",
                              on_output=lambda line: emit("agent_output", {
                                  "task_id": task.id, "stage": "review", "line": line}))
            _log(cfg, task, "review",
                 f"$ agent rc={agent.returncode}\n{agent.output}")

            def emit_review_step(ok: bool, verdict: str, reason: str,
                                 issues: list[str]) -> None:
                # What this stage *decided*, not merely whether the reviewer
                # process ran: `ok` is the gate verdict and `verdict` names it,
                # so a rejected review is distinguishable from an approved one
                # in history (steps.verdict, see slop_churner/store.py).
                emit("step", {
                    "task_id": task.id, "iteration": attempt, "stage": "review",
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
            elif not agent.output.strip():
                # The agent ran but produced nothing to read: that is the same
                # advisory category as an unavailable reviewer — there is no
                # review to gate on, as opposed to a review that declined to
                # state a verdict (handled below).
                print("    review: reviewer produced no output; skipping self-review",
                      flush=True)
                emit_review_step(True, "skipped", "reviewer produced no output", [])
            else:
                # The gate is a parsed verdict, not a first-line string match:
                # real reviewers bury APPROVE/REJECT under prose, bullets and
                # markdown wrappers (slop_churner/review.py).
                last_review_output = agent.output
                verdict = review.parse_verdict(agent.output)
                if not verdict.verdict_found:
                    # Fail closed: a review that states no verdict is not an
                    # approval, so it re-runs like any other failed gate. The
                    # recorded reason is the same one the fix log gets.
                    print("    review: NO VERDICT — reviewer emitted no "
                          "APPROVE/REJECT line; re-running", flush=True)
                    emit_review_step(False, "reject",
                                     "reviewer emitted no APPROVE/REJECT verdict line",
                                     verdict.issues)
                    last_error = ("review rejected: reviewer emitted no "
                                  "APPROVE/REJECT verdict line\n\n"
                                  f"{agent.output}")
                    last_stage = "review"
                    if attempt >= cfg.max_iterations:
                        break
                    continue
                if not verdict.approved:
                    print(f"    review: REJECTED — {verdict.reason}", flush=True)
                    emit_review_step(False, "reject", verdict.reason,
                                     verdict.issues)
                    last_error = agent.output
                    last_stage = "review"
                    if attempt >= cfg.max_iterations:
                        break
                    continue
                noted = (f" ({len(verdict.issues)} issue(s) noted)"
                         if verdict.issues else "")
                print(f"    review: APPROVE{noted} → proceeding", flush=True)
                emit_review_step(True, "approve", verdict.reason, verdict.issues)

        # 3) PR (local merge) ------------------------------------------------
        task.mark(Status.PR)
        _save(state, cfg)
        emit_task()
        print(f"    pr: commit + merge {task.branch} → "
              f"{cfg.run_branch or state.base_branch}…", flush=True)
        t0 = time.time()
        pr = open_pr(cfg, state, task, wt)
        _log(cfg, task, "pr", pr.output)
        print(f"    pr: {'MERGED' if pr.ok else 'FAILED'} "
          f"(staged on {cfg.run_branch or state.base_branch})", flush=True)
        emit("step", {
            "task_id": task.id, "iteration": attempt, "stage": "pr",
            "ok": pr.ok, "output": pr.output,
            "duration": time.time() - t0,
        })
        if not pr.ok:
            last_error = pr.output
            last_stage = "pr"
            if attempt >= cfg.max_iterations:
                break
            continue

        # 4) DONE ------------------------------------------------------------
        task.status = Status.DONE
        task.last_error = None
        # Keep the implement/fix summary (the review agent may have clobbered
        # `agent` with its APPROVE/REJECT verdict).
        task.summary = (implement_output[-800:] if implement_output else None)
        _cleanup(cfg, state, task, wt)
        _save(state, cfg)
        emit_task()
        return

    # Exhausted iterations.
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
    reviewer's bulleted findings — the same ones `parse_verdict` hands to the fix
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
