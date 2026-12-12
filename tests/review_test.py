"""Offline tests for slop_churner.review: the APPROVE/REJECT verdict parser.

Everything here is hermetic — plain strings, plus three gate tests that drive
``runner``'s self-review stage with a stub agent (no agent binary, no network).

Run:  python3 -m pytest -q tests/review_test.py
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import engine, planner, review  # noqa: E402
from slop_churner import runner as runner_mod  # noqa: E402
from slop_churner.agent import AgentResult  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.review import NO_REASON, ReviewVerdict, parse_verdict  # noqa: E402
from slop_churner.state import Status  # noqa: E402

parse = parse_verdict


# ---------------------------------------------------------------------------
# The verdict line itself
# ---------------------------------------------------------------------------

def test_plain_approve(tmp: Path) -> None:
    v = parse("APPROVE")
    assert isinstance(v, ReviewVerdict)
    assert v.approved is True
    assert v.verdict_found is True
    assert v.reason == ""
    assert v.issues == []


def test_approve_with_reason(tmp: Path) -> None:
    v = parse("APPROVE: looks good")
    assert v.approved is True
    assert v.verdict_found is True
    assert "looks good" in v.reason
    assert v.issues == []


def test_reject_with_reason_and_issues(tmp: Path) -> None:
    v = parse("REJECT: missing subtract\n- missing subtract\n- no test")
    assert v.approved is False
    assert v.verdict_found is True
    assert "missing subtract" in v.reason
    assert len(v.issues) == 2
    assert v.issues == ["missing subtract", "no test"]


@pytest.mark.parametrize("line", [
    "APPROVE",
    "approve",
    "Approve.",
    "**APPROVE**",
    "APPROVE:",
    "APPROVE — looks good",
    "Verdict: APPROVE",
    "verdict = approve",
    "- APPROVE",
    "* APPROVE",
    "• APPROVE",
    "  - APPROVE",
    "> APPROVE",
    "`APPROVE`",
    "### APPROVE",
    "I approve",
])
def test_wrapped_approve_tokens(line: str) -> None:
    v = parse(line)
    assert v.verdict_found is True, line
    assert v.approved is True, line


@pytest.mark.parametrize("line", [
    "REJECT: reason here",
    "reject",
    "**REJECT** — stub left in place",
    "**REJECT**: stub left in place",
    "Verdict: REJECT",
    "- REJECT: stub left in place",
    "* reject: stub left in place",
    "• REJECT — stub left in place",
    "> REJECT: stub left in place",
    "`REJECT`: stub left in place",
    "I reject this",
])
def test_wrapped_reject_tokens(line: str) -> None:
    v = parse(line)
    assert v.verdict_found is True, line
    assert v.approved is False, line


def test_reject_markdown_wrapped_without_reason(tmp: Path) -> None:
    v = parse("**REJECT**")
    assert v.approved is False
    assert v.verdict_found is True
    assert v.reason == NO_REASON


def test_reject_without_reason_borrows_first_issue(tmp: Path) -> None:
    v = parse("REJECT\n- stub left in place\n- no tests")
    assert v.approved is False
    assert v.reason == "stub left in place"
    assert len(v.issues) == 2


# ---------------------------------------------------------------------------
# Verdicts buried under prose (the case the old first-line match rubber-stamped)
# ---------------------------------------------------------------------------

def test_verdict_after_prose(tmp: Path) -> None:
    out = (
        "All tests pass and the diff matches the task spec. Final checks confirm:\n"
        "\n"
        "- completeness: subtract() added\n"
        "- APPROVE\n"
        "\n"
        "Nothing else to change.\n"
    )
    v = parse(out)
    assert v.verdict_found is True
    assert v.approved is True


def test_reject_after_prose(tmp: Path) -> None:
    out = (
        "Let me look over the change.\n"
        "The task asked for a test too.\n"
        "- **REJECT** — no test was added\n"
        "- missing test\n"
    )
    v = parse(out)
    assert v.verdict_found is True
    assert v.approved is False
    assert "no test was added" in v.reason
    assert v.issues == ["missing test"]


# ---------------------------------------------------------------------------
# Prose is not a verdict
# ---------------------------------------------------------------------------

def test_prose_only_output_has_no_verdict(tmp: Path) -> None:
    v = parse("This looks good and is fully approved.")
    assert v.verdict_found is False
    assert v.approved is False
    assert v.reason == ""
    assert v.issues == []


@pytest.mark.parametrize("line", [
    "This looks good and is fully approved.",
    "with approval from the reviewer",
    "the previous change was rejected by CI",
    "approving this would be nice",
    "rejects in the parser are handled",   # 'rejects' is not the verb token
    "no verdict here, just a summary of the diff",
])
def test_approve_and_reject_words_in_prose_are_not_verdicts(line: str) -> None:
    v = parse(line)
    assert v.verdict_found is False, line
    assert v.approved is False, line


def test_empty_output_has_no_verdict(tmp: Path) -> None:
    for text in ("", "\n", "   \n\n  \t \n"):
        v = parse(text)
        assert v.verdict_found is False, repr(text)
        assert v.approved is False, repr(text)


def test_verdict_inside_a_code_fence_is_not_a_verdict(tmp: Path) -> None:
    out = (
        "Reviewing the change:\n"
        "```python\n"
        "REJECT: quoted from the prompt, not my verdict\n"
        "```\n"
    )
    v = parse(out)
    assert v.verdict_found is False
    assert v.approved is False


def test_real_verdict_after_a_code_fence(tmp: Path) -> None:
    out = (
        "```diff\n+def subtract(a, b): return a - b\n```\n"
        "APPROVE: diff matches the spec\n"
        "- none\n"
    )
    v = parse(out)
    assert v.verdict_found is True
    assert v.approved is True
    assert "diff matches the spec" in v.reason


# ---------------------------------------------------------------------------
# Issues collection
# ---------------------------------------------------------------------------

def test_issues_are_the_bullet_lines_after_the_verdict(tmp: Path) -> None:
    out = (
        "REJECT: incomplete\n"
        "- first issue\n"
        "  - nested issue\n"
        "* second issue\n"
        "• third issue\n"
        "   * fourth issue\n"
        "prose between bullets is not an issue\n"
        "- fifth issue\n"
        "\n"
        "```\n- not an issue, it is in a fence\n```\n"
    )
    v = parse(out)
    assert v.issues == [
        "first issue",
        "nested issue",
        "second issue",
        "third issue",
        "fourth issue",
        "fifth issue",
    ]


def test_approval_with_no_bullets_has_no_issues(tmp: Path) -> None:
    v = parse("APPROVE\n")
    assert v.approved is True
    assert v.issues == []


def test_only_the_first_verdict_line_counts(tmp: Path) -> None:
    # The reviewer's own bullet text mentioning the other keyword must not flip
    # the verdict: parsing stops at the first verdict line.
    v = parse("APPROVE: ship it\n- REJECT: would only be right if tests were red")
    assert v.approved is True
    assert v.reason == "ship it"
    assert v.issues == ["REJECT: would only be right if tests were red"]


# ---------------------------------------------------------------------------
# The runner gate uses the parser, not a first-line string match
# ---------------------------------------------------------------------------

PLAN_JSON = """
{
  "test_cmd": "true",
  "tasks": [
    {
      "title": "Add a subtract function",
      "description": "Add subtract(a, b) to app.py returning a - b, with a test."
    }
  ]
}
"""


def make_repo(root: Path) -> None:
    def sh(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True)

    sh("init", "-b", "main")
    sh("config", "user.email", "slop-churner@test")
    sh("config", "user.name", "slop-churner")
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    )
    sh("add", "-A")
    sh("commit", "-m", "init")


class ReviewStub:
    """Stub agent: implements the task, answers self-review with scripted output."""

    def __init__(self, outputs: list[str]) -> None:
        self.outputs = list(outputs)
        self.review_outputs: list[str] = []

    def __call__(self, cfg, prompt, *, cwd, tools=None, timeout=None, **kw):
        if "planning stage" in prompt:
            return AgentResult(True, PLAN_JSON, 0, 0.1)
        if "self-review stage" in prompt:
            out = self.outputs[min(len(self.review_outputs), len(self.outputs) - 1)]
            self.review_outputs.append(out)
            return AgentResult(True, out, 0, 0.1)
        app = cwd / "app.py"
        if "subtract" not in app.read_text():
            app.write_text(
                "def add(a, b):\n    return a + b\n\n"
                "def subtract(a, b):\n    return a - b\n"
            )
        return AgentResult(True, "implemented subtract", 0, 0.1)


def run_gate(tmp: Path, monkeypatch, outputs: list[str]):
    """Run one task end to end with the given self-review outputs."""
    repo = tmp / "proj"
    repo.mkdir()
    make_repo(repo)
    cfg = Config(repo=repo, base_branch="main", agent_cmd="pi",
                 max_iterations=3, test_cmd="true")
    stub = ReviewStub(outputs)
    monkeypatch.setattr(planner, "run_agent", stub)
    monkeypatch.setattr(runner_mod, "run_agent", stub)
    return stub, engine.run(cfg, "add a subtract function")


def test_gate_accepts_a_buried_approve(tmp: Path, monkeypatch) -> None:
    """Prose-first output with `- APPROVE` in the body: parsed, then accepted."""
    stub, report = run_gate(tmp, monkeypatch, [
        "All tests pass and the diff matches the task spec. Final checks confirm:\n"
        "- completeness ok\n"
        "- APPROVE\n"
    ])
    assert report.all_done, report.failed[0].last_error if report.failed else report
    assert report.done[0].status == Status.DONE
    assert report.done[0].iterations == 1, "no fix round for a parsed approval"
    assert len(stub.review_outputs) == 1
    assert review.parse_verdict(stub.review_outputs[0]).approved is True


def test_gate_rejects_a_markdown_wrapped_reject(tmp: Path, monkeypatch) -> None:
    """`**REJECT** — …` is a rejection, so the fix loop runs before the PR."""
    stub, report = run_gate(tmp, monkeypatch, [
        "**REJECT** — stub left in place\n- leftover debug print",
        "APPROVE",
    ])
    assert report.all_done, report.failed[0].last_error if report.failed else report
    assert report.done[0].iterations == 2, "a wrapped REJECT must trigger a fix round"
    assert len(stub.review_outputs) == 2


def test_gate_stays_advisory_when_no_verdict_is_stated(tmp: Path, monkeypatch) -> None:
    """A review that never states a verdict is reported, not treated as approval."""
    stub, report = run_gate(tmp, monkeypatch, [
        "Everything looks fine: the change is fully approved and the tests are green.",
    ])
    # The stage is advisory (unchanged behaviour), but the gate never saw an
    # APPROVE: `verdict_found` is what tells those two apart.
    assert report.all_done, report
    assert report.done[0].status == Status.DONE
    assert report.done[0].iterations == 1
    assert len(stub.review_outputs) == 1
    verdict = review.parse_verdict(stub.review_outputs[0])
    assert verdict.verdict_found is False
    assert verdict.approved is False
