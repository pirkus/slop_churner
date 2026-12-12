"""Parse the self-review agent's APPROVE / REJECT verdict.

The review stage is a gate: ``runner`` feeds a rejection back into the fix loop
exactly like a failing test. The agent is asked for one line that is either
``APPROVE`` or ``REJECT: <reason>``, but in practice it often writes prose
first ("All tests pass and the diff matches the task spec. Final checks
confirm:") and puts the verdict deeper in the body, wrapped in markdown.

``parse_verdict`` scans the output line by line and decides on the FIRST line
that carries an explicit verdict token:

* the token is the bare word ``approve`` or ``reject``, matched case-insensitively
  on word boundaries, so ``approved``, ``approval`` and ``rejected`` inside
  ordinary sentences ("This looks good and is fully approved.") are *not*
  verdicts;
* markdown decoration is removed before matching — leading bullets (``-``,
  ``*``, ``+``, ``•``), blockquotes (``>``), headings, whole-line ``**emphasis**``
  / backtick wrappers and prefixes such as ``Verdict:`` — so ``- APPROVE``,
  ``**REJECT** — reason`` and ``Verdict: REJECT`` all parse;
* lines inside fenced code blocks (``` / ~~~) are never verdicts: a reviewer
  quoting the prompt or pasting a diff is not pronouncing one.

``reason`` is whatever follows the token on that line, trimmed of leading
punctuation. A rejection that states no reason falls back to the first
following bullet, else ``NO_REASON``. ``issues`` collects the bullet lines that
follow the verdict, de-dented.

When no token appears anywhere the result is ``verdict_found=False`` and
``approved=False``: an unreadable review is not an approval, and callers can
tell it apart from a real one. ``runner`` keeps the stage advisory (it proceeds
and prints ``(no verdict line)``) exactly as it did before this module existed,
while a parsed REJECT — wherever it appears, however wrapped — fails the stage.

Pure string handling: no imports from ``runner``/``engine``, no git, no I/O.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: The two verdict keywords this parser understands.
APPROVE = "approve"
REJECT = "reject"

#: Reason used for a rejection that gives none anywhere.
NO_REASON = "(no reason given)"

# The bare verbs only, on word boundaries: "approved", "approval", "approves",
# "rejected" and friends are prose, not verdicts. The boundary also lets
# `**APPROVE**` and `REJECT:` match without unwrapping them first.
_VERDICT_RE = re.compile(r"\b(approve|reject)\b", re.IGNORECASE)

# ``` / ~~~ fences: their content is quoted text, never the reviewer's verdict.
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")

# A markdown bullet line. The required whitespace after the marker keeps
# "**bold**" and "++ b/file" from looking like a list item.
_BULLET_RE = re.compile(r"^(?:[-*+\u2022])\s+")

# Line decoration stripped before verdict matching.
_QUOTE_RE = re.compile(r"^>+\s?")
_HEADING_RE = re.compile(r"^#{1,6}\s+")
_LIST_MARKER_RE = re.compile(r"^(?:[-*+\u2022]|\d+[.)])\s+")
_EMPHASIS_RE = re.compile(r"^(?:\*\*|__)(.+)(?:\*\*|__)$", re.DOTALL)

# "Verdict:", "Final decision=", "The answer:" and friends in front of a verdict.
_PREFIX_RE = re.compile(
    r"^(?:the\s+|my\s+|our\s+|final\s+|actual\s+|overall\s+)?"
    r"(?:verdict|decision|review|assessment|conclusion|result|answer)\s*[:=]\s*",
    re.IGNORECASE,
)

# Separators between the verdict token and its reason (":", "—", "**", "`", …).
_LEADING_SEP_RE = re.compile(r"^[\s:;,.=~\-–—*/#`\[\]()]+")
_TRAILING_SEP_RE = re.compile(r"[\s*/#`\[\]()]+$")


@dataclass
class ReviewVerdict:
    """One parsed self-review verdict."""

    approved: bool
    reason: str = ""
    issues: list[str] = field(default_factory=list)
    verdict_found: bool = False


def _strip_wrappers(text: str) -> str:
    """Remove markdown bullets, quotes, headings, whole-line emphasis/code wrappers.

    Applied repeatedly so nested decoration ("> - **APPROVE**") collapses to the
    text itself. Stops when a pass changes nothing.
    """
    text = text.strip()
    while True:
        before = text
        text = _QUOTE_RE.sub("", text)
        text = _HEADING_RE.sub("", text)
        text = _LIST_MARKER_RE.sub("", text)
        emphasis = _EMPHASIS_RE.match(text)
        if emphasis is not None:
            text = emphasis.group(1).strip()
        text = text.strip("`").strip()
        if text == before:
            return text


def _verdict_on_line(line: str) -> tuple[str, str] | None:
    """Return ``(keyword, reason)`` if this line carries a verdict token, else None.

    ``reason`` is the rest of the line after the token; the leftmost token wins
    when a line somehow carries both.
    """
    cleaned = _PREFIX_RE.sub("", _strip_wrappers(line), count=1)
    match = _VERDICT_RE.search(cleaned)
    if match is None:
        return None
    keyword = match.group(1).lower()
    reason = _TRAILING_SEP_RE.sub("", _LEADING_SEP_RE.sub("", cleaned[match.end():]))
    return keyword, reason.strip()


def _content_lines(lines: list[str], start: int) -> list[tuple[int, str]]:
    """``(index, text)`` of the non-empty, non-fenced lines in ``lines[start:]``.

    A ``` / ~~~ fence and everything inside it is skipped: quoted code is the
    reviewer quoting something, not the reviewer deciding something.
    """
    out: list[tuple[int, str]] = []
    in_fence = False
    for index in range(start, len(lines)):
        stripped = lines[index].strip()
        if not stripped:
            continue
        if _FENCE_RE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        out.append((index, stripped))
    return out


def _issues_after(lines: list[str], verdict_at: int) -> list[str]:
    """Bullet lines after the verdict line, de-dented and decoration-free."""
    issues: list[str] = []
    for _, stripped in _content_lines(lines, verdict_at + 1):
        marker = _BULLET_RE.match(stripped)
        if marker is None:
            continue
        item = _strip_wrappers(stripped[marker.end():])
        if item:
            issues.append(item)
    return issues


def parse_verdict(text: str) -> ReviewVerdict:
    """Parse a review agent's output into an explicit verdict.

    Returns ``verdict_found=False`` (and ``approved=False``) when no line states
    APPROVE or REJECT, so the caller can tell "approved" from "unreadable".
    """
    if not text:
        return ReviewVerdict(approved=False, reason="", issues=[], verdict_found=False)

    lines = text.splitlines()

    approved = False
    reason = ""
    verdict_at: int | None = None
    for index, stripped in _content_lines(lines, 0):
        found = _verdict_on_line(stripped)
        if found is None:
            continue
        keyword, reason = found
        approved = keyword == APPROVE
        verdict_at = index
        break

    if verdict_at is None:
        return ReviewVerdict(approved=False, reason="", issues=[], verdict_found=False)

    issues = _issues_after(lines, verdict_at)
    if not approved and not reason:
        # "REJECT" alone: borrow the reviewer's own first issue, else say so.
        reason = issues[0] if issues else NO_REASON
    return ReviewVerdict(approved=approved, reason=reason,
                         issues=issues, verdict_found=True)
