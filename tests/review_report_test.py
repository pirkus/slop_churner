"""Offline tests for how a final-iteration review rejection is reported.

When the reviewer is still rejecting on the task's last allowed attempt, the
runner used to store `stage=review\n<raw review output>[-4000:]` and the run
report printed only its final line — so a task that burned its last iteration
on a rejection was reported as a failure with nothing saying *what the reviewer
found missing*.

Now `runner._review_rejection_error` writes a block that leads with
`review rejected (iteration i/N): <reason>` and the reviewer's own bullets, with
the full transcript kept below `--- reviewer output ---`, and `engine` reports
that block as a review rejection instead of quoting its tail:

* the block's shape, its 4000-char cap, and what gets trimmed to fit it;
* the no-verdict variant (the reason says no verdict was emitted);
* `engine._review_rejection` reads the block back and ignores other failures;
* `_print_report` prints the verdict plus up to three findings, and prints
  every other failure the way it always did;
* `_run_one` ends the failed-task line with `review rejected`;
* `slop-churner status` names the gate and its reason;
* the `(no changes were ever committed)` prefix still comes first.

Run:  python3 -m pytest -q tests/review_report_test.py
      python3 tests/review_report_test.py
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import engine, planner, runner  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.engine import RunReport, run  # noqa: E402
from slop_churner.state import Status, Task  # noqa: E402

REVIEW_OUTPUT = ("REJECT: acceptance criterion N not implemented\n"
                 "- criterion N missing\n"
                 "- no test for N")

BLOCK = ("review rejected (iteration 2/2): acceptance criterion N not implemented\n"
         "- criterion N missing\n"
         "- no test for N\n"
         + runner.REVIEW_OUTPUT_SEP + "\n" + REVIEW_OUTPUT)


def check(name: str, cond: bool, detail: object = "") -> None:
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    print(f"ok - {name}")


def _task(iterations: int = 2) -> Task:
    return Task(id=1, title="Add a subtract function", description="d",
                status=Status.FAILED, iterations=iterations)


def _cfg(tmp: Path, max_iterations: int = 2) -> Config:
    """Config for a throwaway repo under `tmp` (Config requires a git repo)."""
    from tests.smoke import make_repo

    repo = tmp / "proj"
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        make_repo(repo)
    return Config(repo=repo, base_branch="main", agent_cmd="pi",
                  max_iterations=max_iterations, test_cmd="true")


# ---------------------------------------------------------------------------
# The runner's failure block
# ---------------------------------------------------------------------------

def test_rejection_block_leads_with_the_findings(tmp: Path) -> None:
    """Header + the reviewer's bullets first, transcript last."""
    cfg = _cfg(tmp)
    task = _task(iterations=2)
    err = runner._review_rejection_error(cfg, task, REVIEW_OUTPUT)

    check("header names the iteration and the cap",
          err.splitlines()[0] == "review rejected (iteration 2/2): "
                                 "acceptance criterion N not implemented")
    check("the reviewer's bullets follow the header",
          err.splitlines()[1:3] == ["- criterion N missing", "- no test for N"])
    check("the transcript is separated from the findings",
          runner.REVIEW_OUTPUT_SEP in err)
    check("the full review output is kept",
          err.split(runner.REVIEW_OUTPUT_SEP, 1)[1].strip() == REVIEW_OUTPUT)
    check("the block fits the cap", len(err) <= runner.LAST_ERROR_LIMIT)
    # The findings the fix loop got are the findings the report shows.
    from slop_churner.review import parse_verdict
    check("bullets are parse_verdict's issues",
          parse_verdict(err).issues == ["criterion N missing", "no test for N"])


def test_no_verdict_variant_names_the_failed_gate(tmp: Path) -> None:
    """A review that never states a verdict is reported as exactly that."""
    cfg = _cfg(tmp, max_iterations=1)
    output = "I inspected the diff; everything seems reasonable and matches the spec."
    err = runner._review_rejection_error(cfg, _task(iterations=1), output)
    check("reason says no verdict was emitted",
          err.startswith("review rejected (iteration 1/1): reviewer emitted no "
                         "APPROVE/REJECT verdict line"), err)
    check("the unreadable review is still quoted",
          output in err.split(runner.REVIEW_OUTPUT_SEP, 1)[1])


def test_long_transcript_is_trimmed_not_the_findings(tmp: Path) -> None:
    """The cap trims the quoted output, never the verdict or its bullets."""
    cfg = _cfg(tmp, max_iterations=1)
    output = REVIEW_OUTPUT + "\n\n" + "reviewer analysis of the diff\n" * 1200
    err = runner._review_rejection_error(cfg, _task(iterations=1), output)

    check("cap honoured", len(err) <= runner.LAST_ERROR_LIMIT)
    check("header survives the cap",
          err.startswith("review rejected (iteration 1/1): acceptance criterion N"),
          err[:120])
    check("bullets survive the cap",
          "- criterion N missing" in err and "- no test for N" in err)
    check("the quoted output says it was trimmed", "...[truncated]..." in err)
    check("what is quoted is the newest part of the review",
          err.endswith("reviewer analysis of the diff"))


def test_findings_only_block_still_fits(tmp: Path) -> None:
    """Even a rejection whose bullets alone fill the cap stays inside it."""
    cfg = _cfg(tmp, max_iterations=1)
    output = "REJECT: too many findings\n" + "\n".join(f"- issue {i}" for i in range(600))
    err = runner._review_rejection_error(cfg, _task(iterations=1), output)
    check("findings-only block fits the cap", len(err) <= runner.LAST_ERROR_LIMIT)
    check("findings-only block keeps its header",
          err.splitlines()[0] == "review rejected (iteration 1/1): too many findings",
          err.splitlines()[0])

    # A reason so long the findings nearly fill the cap on their own still gets
    # a (tiny) quoted tail rather than an oversized report.
    output = "REJECT: " + "c" * 3900 + "\n\n" + "reviewer prose\n" * 500
    err = runner._review_rejection_error(cfg, _task(iterations=1), output)
    check("long-reason block fits the cap", len(err) <= runner.LAST_ERROR_LIMIT,
          len(err))
    check("long-reason block keeps its header",
          err.startswith("review rejected (iteration 1/1): " + "c" * 40), err[:80])
    check("long-reason block still quotes the tail", err.endswith("reviewer prose"),
          err[-60:])


# ---------------------------------------------------------------------------
# engine reads the block back out of task.last_error
# ---------------------------------------------------------------------------

def test_review_rejection_is_recognised(tmp: Path) -> None:
    found = engine._review_rejection(BLOCK)
    check("the header is recovered", found is not None
          and found[0].startswith("review rejected (iteration 2/2)"))
    check("the bullets are recovered without the transcript",
          found is not None and found[1] == ["- criterion N missing", "- no test for N"])

    check("a test failure is not a review rejection",
          engine._review_rejection("stage=test\nFAILED tests: 1 failed") is None)
    check("a base-prep failure is not a review rejection",
          engine._review_rejection("base preparation failed: dirty tree\nremediation: …") is None)
    check("no last_error is not a review rejection", engine._review_rejection(None) is None)

    # The runner's no-commit warning sits in front of the block; the findings are
    # still read out of it instead of the transcript's last line being quoted.
    prefixed = engine._review_rejection("(no changes were ever committed)\n" + BLOCK)
    check("the no-commit prefix does not hide the rejection",
          prefixed is not None and prefixed[1] == ["- criterion N missing",
                                                  "- no test for N"], prefixed)


def _report(last_error: str) -> RunReport:
    t = _task()
    t.last_error = last_error
    return RunReport(planned=1, done=[], failed=[t], skipped=[], duration=1.0)


def _printed(report: RunReport) -> list[str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        engine._print_report(report)
    return out.getvalue().splitlines()


def test_print_report_shows_the_findings(tmp: Path) -> None:
    lines = _printed(_report(BLOCK))
    check("the report says review rejected",
          "    ✗ 1. Add a subtract function — review rejected" in lines, lines)
    at = lines.index("    ✗ 1. Add a subtract function — review rejected")
    check("the findings are indented under it",
          lines[at + 1:at + 3] == ["        - criterion N missing",
                                   "        - no test for N"], lines)
    check("the transcript is not dumped into the report",
          not any("REJECT: acceptance criterion" in l for l in lines), lines)

    # Up to three findings.
    many = runner._review_rejection_error(
        _cfg(tmp, max_iterations=1), _task(iterations=1),
        "REJECT: incomplete\n- a\n- b\n- c\n- d\n- e")
    lines = _printed(_report(many))
    at = lines.index("    ✗ 1. Add a subtract function — review rejected")
    check("at most three findings are printed",
          lines[at + 1:at + 4] == ["        - a", "        - b", "        - c"]
          and not lines[at + 4].lstrip().startswith("- "), lines[at:at + 6])


def test_print_report_keeps_other_failures_unchanged(tmp: Path) -> None:
    """A test-stage failure is still reported as one line quoting its tail."""
    lines = _printed(_report("stage=test\n2 failed\nFAILED test_subtract.py::test_sub"))
    check("other failures keep their single-line report",
          any(l.startswith("    ✗ 1. Add a subtract function   — ") and "test_sub" in l
              for l in lines), lines)
    check("other failures do not claim a review rejection",
          not any("review rejected" in l for l in lines), lines)


def test_run_one_reports_review_rejection(tmp: Path) -> None:
    """The live per-task failure line ends with `review rejected`."""
    from slop_churner.state import State

    cfg = _cfg(tmp)
    state = State(prompt="p", base_branch="main", test_cmd="true", tasks=[_task()])
    task = state.tasks[0]

    def fake_run_task(cfg, state, task, *, dry_run=False, sink=None):
        task.status = Status.FAILED
        task.iterations = 2
        task.last_error = BLOCK

    original = runner.run_task
    runner.run_task = fake_run_task
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            engine._run_one(cfg, state, task, dry_run=True, emit=lambda name, data: None)
    finally:
        runner.run_task = original

    line = out.getvalue().strip().splitlines()[-1]
    check("the failure line names the review gate",
          line == "    ✗ failed — review rejected", line)

    # Any other failure keeps the log-location hint.
    task.last_error = "stage=test\nFAILED test_subtract.py::test_sub"

    def fake_test_failure(cfg, state, task, *, dry_run=False, sink=None):
        task.status = Status.FAILED
        task.last_error = "stage=test\nFAILED test_subtract.py::test_sub"

    runner.run_task = fake_test_failure
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            engine._run_one(cfg, state, task, dry_run=True, emit=lambda name, data: None)
    finally:
        runner.run_task = original
    line = out.getvalue().strip().splitlines()[-1]
    check("other failures keep the logs hint", line.endswith("(see .slop-churner/logs)"), line)


# ---------------------------------------------------------------------------
# End to end: the exhausted loop stores the block, keeping its prefix rule
# ---------------------------------------------------------------------------

class StubbornReviewer:
    """Stubbed agent: the reviewer rejects with the same findings every time."""

    def __init__(self, *, edit: bool = True):
        self.edit = edit
        self.verdicts = [REVIEW_OUTPUT]
        self.review_calls = 0

    def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
        if "planning stage" in prompt:
            return AgentResult(True, ('{"test_cmd": "true", "tasks": [{"title": '
                                      '"Add a subtract function", "description": '
                                      '"Add subtract(a, b) to app.py."}]}'), 0, 0.1)
        if "self-review stage" in prompt:
            self.review_calls += 1
            return AgentResult(True, self.verdicts[0], 0, 0.1)
        if self.edit:
            app = cwd / "app.py"
            if "subtract" not in app.read_text():
                app.write_text("def add(a, b):\n    return a + b\n\n"
                               "def subtract(a, b):\n    return a - b\n")
        return AgentResult(True, "implemented subtract", 0, 0.1)


def green_tests(cfg, wt, test_cmd):
    return runner.StageResult(True, "2 passed", 0)


def _exhausted_review(tmp: Path, *, edit: bool) -> tuple[Config, Task, str]:
    from tests.smoke import make_repo

    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    cfg = _cfg(tmp, max_iterations=2)
    stub = StubbornReviewer(edit=edit)
    planner.run_agent = stub
    runner.run_agent = stub
    runner.run_tests = green_tests

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        report = run(cfg, "add a subtract function")
    assert not report.all_done, report
    assert stub.review_calls == 2, stub.review_calls
    return cfg, report.failed[0], out.getvalue()


def test_exhausted_review_loop_reports_the_findings(tmp: Path) -> None:
    cfg, task, out = _exhausted_review(tmp, edit=True)
    check("the task ran out of iterations", task.iterations == 2 and task.status is Status.FAILED)
    err = task.last_error or ""
    check("last_error leads with the rejection",
          err.startswith("review rejected (iteration 2/2): acceptance criterion N not implemented"),
          err[:120])
    check("last_error carries the reviewer's findings",
          "- criterion N missing" in err and "- no test for N" in err)
    check("last_error keeps the review transcript",
          runner.REVIEW_OUTPUT_SEP in err and "REJECT: acceptance criterion N" in err)
    check("printed output says review rejected", "review rejected" in out, out)
    check("the failed-task line names the review gate",
          "    ✗ failed — review rejected" in out, out)
    check("the worktree is left in place", Path(task.worktree).is_dir(), task.worktree)
    check("the review log is kept",
          bool(list(cfg.log_dir.glob("task*-*/[0-9][0-9]-review.log"))))


def test_exhausted_review_keeps_the_no_commit_prefix(tmp: Path) -> None:
    """Nothing was ever committed: that warning still comes first."""
    _, task, out = _exhausted_review(tmp, edit=False)
    err = task.last_error or ""
    check("the no-commit warning stays the first line",
          err.startswith("(no changes were ever committed)\n"), err[:60])
    check("the review findings follow the warning",
          "\nreview rejected (iteration 2/2): acceptance criterion N not implemented" in err,
          err[:120])
    check("the report still names the review gate",
          "    ✗ 1. Add a subtract function — review rejected" in out, out)
    check("the report shows the findings, not the transcript's last line",
          "        - criterion N missing" in out and " — - no test for N" not in out, out)


def test_cli_status_names_the_review_rejection(tmp: Path) -> None:
    """`slop-churner status` quotes the verdict, not the transcript's last line."""
    from slop_churner.cli import build_parser, cmd_status

    cfg, _task_obj, _out = _exhausted_review(tmp, edit=True)
    args = build_parser().parse_args(["status", "--repo", str(cfg.repo)])
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        rc = cmd_status(args)
    lines = printed.getvalue().splitlines()
    row = [l for l in lines if "Add a subtract function" in l]
    check("status still exits non-zero for a failed run", rc == 1, rc)
    check("status names the review gate", row and "review rejected" in row[0], lines)
    check("status quotes the reviewer's reason",
          row and "acceptance criterion N not implemented" in row[0], row)
    check("status does not print the transcript tail",
          not any(l.rstrip().endswith("- no test for N") for l in lines), lines)


def main() -> int:
    for fn in (test_rejection_block_leads_with_the_findings,
               test_no_verdict_variant_names_the_failed_gate,
               test_long_transcript_is_trimmed_not_the_findings,
               test_findings_only_block_still_fits,
               test_review_rejection_is_recognised,
               test_print_report_shows_the_findings,
               test_print_report_keeps_other_failures_unchanged,
               test_run_one_reports_review_rejection,
               test_exhausted_review_loop_reports_the_findings,
               test_exhausted_review_keeps_the_no_commit_prefix,
               test_cli_status_names_the_review_rejection):
        with tempfile.TemporaryDirectory(prefix="slop-churner-review-report-") as d:
            fn(Path(d))
    print("\nREVIEW REPORT TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
