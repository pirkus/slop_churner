"""Offline tests for slop_churner.review: the APPROVE/REJECT verdict parser.

Everything here is hermetic — plain strings in, ``ReviewVerdict`` out. No agent
binary, no network, no git. The parser is pure; the only non-string test below
imports ``slop_churner.runner`` to check that the self-review gate really calls
``parse_verdict`` (no agent is run). The gate's behaviour with real scripted
reviewer output is covered end to end by ``tests/smoke.py::main_review``.

The rules under test are the spec's rules: the FIRST line containing an
explicit verdict token decides, matched on word boundaries, with markdown
decoration stripped. Deliberately *not* implemented — and therefore not tested
for — is guessing at wording (negations, recitations of the reply format): a
line that carries a token decides, and a review with no token anywhere yields
``verdict_found=False``, which the gate treats as a failure rather than a pass.

Run:  python3 -m pytest -q tests/review_test.py
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner.review import NO_REASON, ReviewVerdict, parse_verdict  # noqa: E402

parse = parse_verdict


# ---------------------------------------------------------------------------
# The verdict line itself
# ---------------------------------------------------------------------------

def test_plain_approve() -> None:
    v = parse("APPROVE")
    assert isinstance(v, ReviewVerdict)
    assert v.approved is True
    assert v.verdict_found is True
    assert v.reason == ""
    assert v.issues == []


def test_approve_with_reason() -> None:
    v = parse("APPROVE: looks good")
    assert v.approved is True
    assert v.verdict_found is True
    assert "looks good" in v.reason
    assert v.issues == []


def test_reject_with_reason_and_issues() -> None:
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


def test_reject_markdown_wrapped_without_reason() -> None:
    v = parse("**REJECT**")
    assert v.approved is False
    assert v.verdict_found is True
    assert v.reason == NO_REASON


def test_reject_without_reason_borrows_first_issue() -> None:
    v = parse("REJECT\n- stub left in place\n- no tests")
    assert v.approved is False
    assert v.reason == "stub left in place"
    assert len(v.issues) == 2


# ---------------------------------------------------------------------------
# Verdicts buried under prose (the case a first-line match rubber-stamps)
# ---------------------------------------------------------------------------

def test_verdict_after_prose() -> None:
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


def test_reject_after_prose() -> None:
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
# Prose is not a verdict: only the bare verbs are tokens
# ---------------------------------------------------------------------------

def test_prose_only_output_has_no_verdict() -> None:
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
def test_inflected_words_in_prose_are_not_verdicts(line: str) -> None:
    v = parse(line)
    assert v.verdict_found is False, line
    assert v.approved is False, line


# ---------------------------------------------------------------------------
# A token decides: the first verdict line wins, leftmost token on it decides
#
# The parser states what the reviewer wrote, not what they might have meant.
# When a line carries two tokens the leftmost one is the verdict, and the first
# line carrying any token ends the scan.
# ---------------------------------------------------------------------------

def test_first_verdict_line_ends_the_scan() -> None:
    v = parse("APPROVE: ship it\nREJECT: a later line cannot undo the verdict")
    assert v.verdict_found is True
    assert v.approved is True
    assert v.reason == "ship it"


def test_leftmost_token_decides_a_two_keyword_line() -> None:
    v = parse("REJECT: APPROVE would be wrong here")
    assert v.verdict_found is True
    assert v.approved is False
    assert "APPROVE would be wrong here" in v.reason

    v = parse("I approve, not reject")
    assert v.verdict_found is True
    assert v.approved is True


# ---------------------------------------------------------------------------
# No line is exempt: the spec is "the FIRST line that contains a verdict token"
#
# A fenced block is not a verdict container in the spec, and a fence that is
# never closed must not swallow the rest of the review.
# ---------------------------------------------------------------------------

def test_verdict_inside_a_code_fence_is_the_verdict() -> None:
    out = (
        "Reviewing the change:\n"
        "```python\n"
        "REJECT: no tests were added\n"
        "```\n"
    )
    v = parse(out)
    assert v.verdict_found is True
    assert v.approved is False
    assert "no tests were added" in v.reason


def test_first_fenced_token_wins_over_a_later_one() -> None:
    out = (
        "```diff\n"
        "REJECT: quoted diff header\n"
        "```\n"
        "APPROVE: the diff is fine\n"
    )
    v = parse(out)
    assert v.verdict_found is True
    assert v.approved is False
    assert v.reason == "quoted diff header"


def test_unclosed_fence_does_not_hide_a_verdict() -> None:
    out = (
        "```diff\n"
        "+def subtract(a, b):\n"
        "+    return a - b\n"
        "APPROVE: diff matches the spec\n"
        "- none\n"
    )
    v = parse(out)
    assert v.verdict_found is True
    assert v.approved is True
    assert "diff matches the spec" in v.reason


def test_real_verdict_after_a_closed_code_fence() -> None:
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
# Empty / unreadable output
# ---------------------------------------------------------------------------

def test_empty_output_has_no_verdict() -> None:
    for text in ("", "\n", "   \n\n  \t \n"):
        v = parse(text)
        assert v.verdict_found is False, repr(text)
        assert v.approved is False, repr(text)


# ---------------------------------------------------------------------------
# Issues collection
# ---------------------------------------------------------------------------

def test_issues_are_the_bullet_lines_after_the_verdict() -> None:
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
        "```\n- sixth issue, quoted but still a bullet after the verdict\n```\n"
    )
    v = parse(out)
    assert v.issues == [
        "first issue",
        "nested issue",
        "second issue",
        "third issue",
        "fourth issue",
        "fifth issue",
        "sixth issue, quoted but still a bullet after the verdict",
    ]


def test_only_the_spec_listed_bullet_markers_count() -> None:
    """`- `, `* ` and `• ` are issues; `+` lines (diff context, "+ one more
    thing" prose) are not."""
    v = parse(
        "REJECT: incomplete\n"
        "+ one more thing\n"
        "+++ b/app.py\n"
        "++ b/app.py\n"
        "- real issue\n"
    )
    assert v.approved is False
    assert v.issues == ["real issue"]


def test_approval_with_no_bullets_has_no_issues() -> None:
    v = parse("APPROVE\n")
    assert v.approved is True
    assert v.issues == []


def test_only_the_first_verdict_line_counts() -> None:
    # The reviewer's own bullet text mentioning the other keyword must not flip
    # the verdict: parsing stops at the first verdict line.
    v = parse("APPROVE: ship it\n- REJECT: would only be right if tests were red")
    assert v.approved is True
    assert v.reason == "ship it"
    assert v.issues == ["REJECT: would only be right if tests were red"]


# ---------------------------------------------------------------------------
# The gate actually uses this parser
#
# A parser nobody calls is not a gate: runner's self-review block used to be
# `first_line.lower().startswith("reject")`, which rubber-stamped every review
# that opened with prose. Guard against that regression (end-to-end behaviour
# with scripted reviewer output lives in tests/smoke.py::main_review).
# ---------------------------------------------------------------------------

def test_module_is_pure() -> None:
    """review.py imports nothing from runner/engine and touches no git/IO."""
    from slop_churner import review

    src = Path(review.__file__).read_text()
    imported = [
        line.split()[1]
        for line in src.splitlines()
        if line.startswith("import ") or line.startswith("from ")
    ]
    assert set(imported) <= {"__future__", "re", "dataclasses"}, imported


def test_runner_gate_calls_parse_verdict() -> None:
    from slop_churner import runner

    src = inspect.getsource(runner.run_task)
    assert "review.parse_verdict(agent.output)" in src
    assert 'first_line.lower().startswith("reject")' not in src
    # A review with no verdict token must not fall through to the PR stage.
    assert "NO VERDICT" in src
    # ... and its failure log must tell the fix agent why the stage re-ran, naming
    # whichever stage re-ran: the reviewer is a kind of stage now, not one fixed key.
    assert 'f"{stage.key} rejected: reviewer emitted no ' in src
    assert "APPROVE/REJECT verdict line" in src
    # The rejection the user sees carries the parsed reason, not the raw first
    # line of the review.
    assert 'review: REJECTED — {verdict.reason}' in src
    # Both failed-gate paths (rejected / no verdict) hand the task to the fix loop with
    # the stage that refused named — by key, not by the shipped stage's own name, since a
    # verdict gate can be a stage the run added (tests/workflow_runner_test.py).
    assert 'last_stage = "review"' not in src, src
    assert src.count("last_stage = stage.key") >= 2, src
    # A review still rejecting on the last iteration reports its findings instead
    # of `stage=review` plus the tail of the raw output (review_report_test.py), and says
    # which gate's verdict it was.
    assert "_review_rejection_error(cfg, task, last_review_output," in src, src
    assert "stage=last_review_stage" in src, src
    assert 'REVIEW_OUTPUT_SEP' in inspect.getsource(runner), src


def test_review_prompt_still_demands_a_verdict_line() -> None:
    """The parser relies on the reviewer emitting a bare verdict line."""
    from slop_churner import prompts

    prompt = prompts.REVIEW
    assert "APPROVE" in prompt and "REJECT" in prompt


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
