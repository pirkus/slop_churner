from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import events, forge, gitutil, isolation, planner, runner
from .config import Config
from .errors import SlopChurnerError
from .state import State, Status, Task
from .workflow import default_workflow


@dataclass
class RunReport:
    planned: int
    done: list[Task]
    failed: list[Task]
    skipped: list[Task]
    duration: float

    @property
    def all_done(self) -> bool:
        return not self.failed


def _load_or_plan(cfg: Config, request: str, *, force_plan: bool,
                  sink: events.Sink | None = None) -> State:
    existing = State.load(cfg.state_path)
    if existing is not None and not force_plan:
        # Resume: keep the already-planned task list and any progress,
        # but honor the base branch / test cmd from this invocation.
        existing.base_branch = cfg.base_branch
        if cfg.test_cmd:
            existing.test_cmd = cfg.test_cmd
        return existing
    plan = planner.plan(cfg, request, sink=sink)
    state = planner.build_state(cfg, request, plan)
    state.save(cfg.state_path)
    return state


def _budget_left(state: State, cfg: Config) -> bool:
    if cfg.budget is None:
        return True
    used = sum(t.iterations for t in state.tasks)
    return used < cfg.budget


def _apply_workflow(state: State, cfg: Config, workflow: dict | None) -> None:
    """Give ``state`` the stage graph this run walks, on disk before any task does.

    A caller that drives the run (the web worker) hands in the graph it stored
    for that run, which wins over whatever the state carried. Otherwise the
    state keeps its own graph — that is what makes a resume or a retry walk the
    same pipeline the run started with. A state with no graph at all (written
    before ``state.json`` recorded one) gets today's default for this config,
    so the pipeline is decided once per run instead of re-derived from flags on
    every invocation.
    """
    if workflow is not None:
        state.workflow = workflow
    elif state.workflow is None:
        state.workflow = default_workflow(self_review=cfg.self_review).to_dict()
    state.save(cfg.state_path)


def run(
    cfg: Config,
    request: str,
    *,
    force_plan: bool = False,
    dry_run: bool = False,
    only: int | None = None,
    sink: events.Sink | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    plan: planner.Plan | None = None,
    workflow: dict | None = None,
) -> RunReport:
    emit = sink or events.noop
    cancelled = is_cancelled or (lambda: False)
    t0 = time.time()

    # Fail fast when the host cannot honour `--isolation bubblewrap`: one clear
    # message here beats the same missing-prerequisite error repeating inside the
    # planner and inside every task's fix loop. Nothing is executed on a dry
    # run, so nothing needs validating.
    if cfg.isolation == isolation.BWRAP_MODE and not dry_run:
        isolation.require_bubblewrap(cfg)

    gitutil.ensure_excluded(cfg.repo)

    # Auto-stash dirty base repo before the run; pop in finally to restore.
    _stashed = False
    if cfg.auto_stash and not gitutil.is_clean(cfg.repo):
        ref = gitutil.stash_push(cfg.repo)
        if ref is not None:
            _stashed = True
            print(f"slop-churner: auto-stashed dirty working tree ({ref})")

    try:
        _run_report = _run_inner(cfg, request, force_plan=force_plan, dry_run=dry_run,
                                 only=only, sink=emit, is_cancelled=is_cancelled, plan=plan,
                                 workflow=workflow)
    finally:
        if _stashed:
            try:
                gitutil.stash_pop(cfg.repo)
                print("slop-churner: restored stashed changes")
            except gitutil.GitError as e:
                print(f"slop-churner: WARNING: could not pop stash: {e}", flush=True)
    return _run_report


def _run_inner(
    cfg: Config,
    request: str,
    *,
    force_plan: bool = False,
    dry_run: bool = False,
    only: int | None = None,
    sink: events.Sink | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    plan: planner.Plan | None = None,
    workflow: dict | None = None,
) -> RunReport:
    emit = sink or events.noop
    cancelled = is_cancelled or (lambda: False)
    t0 = time.time()
    if plan is not None:
        # Pre-supplied plan: build the state directly, no planner agent.
        state = planner.build_state(cfg, request, plan)
        state.save(cfg.state_path)
    else:
        needs_plan = force_plan or State.load(cfg.state_path) is None
        if needs_plan:
            print(f"slop-churner: planning tasks with '{cfg.agent_cmd}'… "
                  f"(first line below appears when it returns)", flush=True)
        state = _load_or_plan(cfg, request, force_plan=force_plan, sink=emit)

    state.pr_enabled = cfg.pr_enabled
    _apply_workflow(state, cfg, workflow)

    emit("run_started", {
        "repo": str(cfg.repo),
        "prompt": request,
        "base_branch": state.base_branch,
        "test_cmd": state.test_cmd,
    })
    emit("planned", {
        "tasks": [t.to_dict() for t in state.tasks],
        "test_cmd": state.test_cmd,
    })

    pending = state.pending()
    if only is not None:
        target = state.by_id(only)
        if target is None:
            raise SlopChurnerError(f"no task with id {only}")
        if target.status in (Status.DONE,):
            raise SlopChurnerError(f"task {only} is already done")
        pending = [target]

    # Ensure the run's staging branch exists; tasks merge into it, and only
    # acceptance (see accept_run) publishes it for PR review.
    if not dry_run:
        if not cfg.run_branch:
            cfg.run_branch = state.run_branch or gitutil.run_branch_name()
        state.run_branch = cfg.run_branch
        if not gitutil.branch_exists(cfg.repo, cfg.run_branch):
            gitutil.ensure_run_branch(cfg.repo, cfg.run_branch, state.base_branch)
            print(f"slop-churner: staging branch {cfg.run_branch} created from "
                  f"{state.base_branch} (base stays unchanged)")
        else:
            print(f"slop-churner: continuing existing staging branch {cfg.run_branch}")
        state.save(cfg.state_path)

    _print_plan(state, dry_run)

    for task in pending:
        if cancelled():
            # Resumable for a later run — and off the stage this walk stopped on. A task the
            # canvas follows lights whatever stage its record names, so a cancelled run that
            # left `current_stage` set would keep drawing the task as standing mid-pipeline
            # until some later run started it again (see `Task.queued_again`).
            task.queued_again()
            state.save(cfg.state_path)
            emit("task_updated", task.to_dict())
            break
        if not _budget_left(state, cfg):
            task.status = Status.FAILED
            task.last_error = "global iteration budget exhausted"
            state.save(cfg.state_path)
            emit("task_updated", task.to_dict())
            continue
        _run_one(cfg, state, task, dry_run=dry_run, emit=emit)
        emit("task_updated", task.to_dict())

    done = state.done()
    failed = state.failed()
    skipped = [t for t in state.tasks if t.status not in (Status.DONE, Status.FAILED)]
    # Leave the main checkout on the base branch; the staged work lives on
    # its own branch until the user accepts or rejects the run.
    if not dry_run and cfg.run_branch and gitutil.branch_exists(cfg.repo, cfg.run_branch):
        if gitutil.current_branch(cfg.repo) == cfg.run_branch:
            try:
                gitutil.checkout_branch(cfg.repo, state.base_branch)
            except gitutil.GitError:
                pass  # dirty tree; the staged branch stays checked out
    state.save(cfg.state_path)
    report = RunReport(
        planned=len(state.tasks),
        done=done,
        failed=failed,
        skipped=skipped,
        duration=time.time() - t0,
    )
    _print_report(report)
    if report.done and not dry_run:
        review = gitutil.diff_overview(cfg.repo, state.base_branch, cfg.run_branch or "")
        print(f"\nslop-churner: {len(report.done)} task(s) staged on '{cfg.run_branch}'.")
        print(f"      {review['stat']}")
        for f in review["files"]:
            print(f"        {f['path']}  (+{f['added']} -{f['deleted']})")
        print("      review the diff, then:  slop-churner accept   or   slop-churner reject")
        emit("run_review", {
            "run_branch": cfg.run_branch,
            "base_branch": state.base_branch,
            "stat": review["stat"],
            "files": review["files"],
            "commits": review["commits"],
        })
    emit("run_finished", {
        "status": "done" if report.all_done else ("cancelled" if cancelled() else "failed"),
        "done": len(done),
        "failed": len(failed),
        "skipped": len(skipped),
        "duration": report.duration,
    })
    return report


def accept_run(cfg: Config, state: State, *, sink: events.Sink | None = None) -> str | None:
    """Publish the reviewed branch and open its PR; never merge into base."""
    branch = state.run_branch
    if not branch:
        raise SlopChurnerError("no staged run found in state (nothing to accept)")
    if branch == state.base_branch:
        raise SlopChurnerError("refusing to publish the base branch as a staged run")
    if not gitutil.branch_exists(cfg.repo, branch):
        raise SlopChurnerError(f"staging branch {branch} does not exist")
    try:
        note = gitutil.push(cfg.repo, branch)
    except (gitutil.GitError, OSError) as exc:
        raise SlopChurnerError(f"could not push {branch}: {exc}") from exc
    if note:
        print(f"slop-churner: {note}", flush=True)
        if state.pr_enabled:
            state.pr_url = _open_pr(cfg, state, sink or events.noop)
    else:
        print(f"slop-churner: kept {branch} locally (no remote configured)", flush=True)
    # A failed push or PR leaves run_branch intact, allowing acceptance retry.
    # Keep the branch itself available for PR review and further updates.
    state.accepted_branch = branch
    state.run_branch = None
    state.save(cfg.state_path)
    return state.pr_url


def reject_run(cfg: Config, state: State) -> None:
    """Discard the run's staging branch and worktrees (the 'reject')."""
    if not state.run_branch:
        raise SlopChurnerError("no staged run found in state (nothing to reject)")
    gitutil.reject_run(cfg.repo, state.run_branch, state.base_branch)
    state.run_branch = None
    state.save(cfg.state_path)


def _open_pr(cfg: Config, state: State, emit: events.Sink) -> str:
    """Open a PR for the staged branch; report failures without accepting it."""
    title = "slop-churner: " + state.prompt[:60]
    body = "\n".join(f"{t.id}. {t.title} — {t.status.value}" for t in state.tasks)
    try:
        result = forge.create_pr(
            cfg.repo, base=state.base_branch, head=state.run_branch,
            title=title, body=body,
        )
    except Exception as exc:
        result = forge.PRResult(False, "", "", str(exc))
    emit("pr_created", {"url": result.url, "ok": result.ok, "error": result.error or None})
    if not result.ok:
        raise SlopChurnerError(
            f"PR creation failed: {result.error}; branch {state.run_branch} "
            "is pushed, but the run is still awaiting acceptance. Fix the error and retry."
        )
    print(f"slop-churner: opened {result.url}", flush=True)
    return result.url


def _review_rejection(last_error: str | None) -> tuple[str, list[str]] | None:
    """Read a failed task's review rejection back out of its `last_error`.

    `runner` writes a review-gate failure as a header line plus the reviewer's
    own bullets, followed by the raw transcript under
    `runner.REVIEW_OUTPUT_SEP` (see `runner._review_rejection_error`), with the
    "(no changes were ever committed)" warning kept in front of it when that is
    also true. Returns ``(header, issues)`` for that block and ``None`` for every
    other kind of failure, so those keep their existing reporting.
    """
    lines = (last_error or "").strip().splitlines()
    header_at = None
    for index, line in enumerate(lines):
        if line.strip() == runner.REVIEW_OUTPUT_SEP:
            break
        if line.startswith("review rejected"):
            header_at = index
            break
    if header_at is None:
        return None
    issues: list[str] = []
    for line in lines[header_at + 1:]:
        stripped = line.strip()
        if stripped == runner.REVIEW_OUTPUT_SEP:
            break
        if stripped.startswith("- "):
            issues.append(stripped)
    return lines[header_at], issues


def _run_one(cfg: Config, state: State, task: Task, *, dry_run: bool, emit: events.Sink) -> None:
    print(f"\n  task {task.id}: {task.title}")
    try:
        runner.run_task(cfg, state, task, dry_run=dry_run, sink=emit)
    except (SlopChurnerError, gitutil.GitError) as exc:
        # Base-prep / checkout failures do not reach here: `runner.run_task` prepares the
        # base itself and answers that fault per-task, marking the task failed with the
        # commit/stash hint. What does reach here is the walk failing on its own terms — a
        # pipeline with a stage no runner can walk, or git going wrong inside a stage — and
        # prefixing that with "base preparation failed" sent readers to a dirty working tree
        # they never touched.
        task.status = Status.FAILED
        task.last_error = _walk_failure_error(cfg, task, exc)
        state.save(cfg.state_path)
        emit("task_updated", task.to_dict())
        print(f"    ✗ failed — {task.last_error.splitlines()[-1]}", flush=True)
        return
    icon = {"done": "✓", "failed": "✗"}.get(task.status.value, "·")
    if task.status == Status.FAILED and _review_rejection(task.last_error) is not None:
        # Name the gate that stopped the task instead of the log-location
        # boilerplate: the reviewer's findings follow in the run report.
        print(f"    {icon} {task.status.value} — review rejected", flush=True)
        return
    suffix = "  (see .slop-churner/logs)" if task.status == Status.FAILED else ""
    print(f"    {icon} {task.status.value}{suffix}")


def _walk_failure_error(cfg: Config, task: Task, exc: Exception) -> str:
    """Report for a task the walk itself could not carry out.

    Two faults reach `_run_one` and they need different advice. A `GitError` is git going
    wrong under a stage: the working tree is the thing to put right, and the task is worth
    retrying once it is. A `SlopChurnerError` is the runner refusing the run's own pipeline —
    a stage whose handler no runner implements, a gate with no failure edge, a graph
    `state.json` does not agree with — and `retry` walks that same pipeline, so the advice has
    to be about the stages. Base preparation is not among the faults here at all:
    `runner.run_task` prepares the base and reports that failure itself
    (`runner._base_prep_error`), which is why this message no longer mentions base branches.
    """
    if isinstance(exc, gitutil.GitError):
        return (f"git work for task {task.id} failed: {exc}\n"
                f"remediation: commit or stash the changes in {cfg.repo} "
                f"(or rerun with --auto-stash), then retry with "
                f"`slop-churner retry {task.id}`")
    return (f"this run's pipeline could not be walked: {exc}\n"
            f"remediation: change the run's stages — the pipeline panel of `slop-churner "
            f"web`, or Store.add_stage / remove_stage / set_stage_edge — because retrying "
            f"walks the same pipeline and fails the same way")


def _print_plan(state: State, dry_run: bool) -> None:
    print(f"\nslop-churner: {len(state.tasks)} task(s) | base={state.base_branch} | "
          f"test={state.test_cmd or '(none)'}{' | dry-run' if dry_run else ''}")
    for t in state.tasks:
        marker = "·" if t.status == Status.PENDING else t.status.value[0].upper()
        print(f"   [{marker}] {t.id}. {t.title}")


def _print_report(report: RunReport) -> None:
    print("\n" + "=" * 52)
    print(f"slop-churner finished in {report.duration:.0f}s")
    print(f"  done   : {len(report.done)}")
    for t in report.done:
        print(f"    ✓ {t.id}. {t.title}")
    print(f"  failed : {len(report.failed)}")
    for t in report.failed:
        rejection = _review_rejection(t.last_error)
        if rejection is not None:
            # A rejected review is worth more than its last line: quote the
            # verdict and what the reviewer said was missing.
            print(f"    ✗ {t.id}. {t.title} — review rejected")
            for issue in rejection[1][:3]:
                print(f"        {issue}")
            continue
        tail = (t.last_error or "").strip().splitlines()
        last = tail[-1] if tail else ""
        print(f"    ✗ {t.id}. {t.title}   {('— ' + last) if last else ''}")
    print(f"  skipped: {len(report.skipped)}")
    print("=" * 52)
