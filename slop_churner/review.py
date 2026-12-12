"""Parse the self-review agent's APPROVE / REJECT verdict.

The review stage is a gate: ``runner`` feeds a rejection back into the fix loop
exactly like a failing test. The agent is asked for a verdict line first
(``APPROVE`` or ``REJECT: <reason>``), but in practice it often writes prose
first ("All tests pass and the diff matches the task spec. Final checks
confirm:") and puts the verdict deeper in the body, wrapped in markdown. That
is why ``runner.run_task`` runs the whole output through ``parse_verdict``
instead of matching the first line.

Matching rules — deliberately simple, no wording heuristics:

* The scan is line by line, in order, and decides on the FIRST line that
  contains an explicit verdict token. Nothing later in the output changes the
  answer.
* A token is the bare word ``approve`` or ``reject``, matched case-insensitively
  on word boundaries. Inflected words inside ordinary sentences — ``approved``,
  ``approval``, ``approves``, ``rejected``, ``rejects`` — are NOT verdicts, so
  "This looks good and is fully approved." yields no verdict at all.
* A token counts wherever it sits on its line, with markdown decoration
  stripped first: leading bullets (``-``, ``*``, ``•``), ordered-list markers,
  blockquotes (``>``), ``#`` headings, whole-line ``**emphasis**`` / backtick
  wrappers, and prefixes such as ``Verdict:`` / ``Final decision:``. So
  ``APPROVE``, ``approve``, ``**APPROVE**``, ``APPROVE:``, ``Verdict: REJECT``,
  ``I reject this``, ``- APPROVE``, ``> REJECT: reason`` and ``### APPROVE``
  all parse.
* When a line carries more than one token the leftmost one decides. Guessing
  at negations ("I do not approve") or at recitations of the reply format
  ("either APPROVE or REJECT") means deciding what the reviewer *meant*, which
  is guesswork in both directions; the prompt, not the parser, is where that is
  controlled. What the parser guarantees is that a token is matched exactly
  (word boundaries, no inflections) and that a review which speaks without
  stating a verdict yields ``verdict_found=False`` — which ``runner`` treats as
  a failed gate rather than an approval. (A reviewer that produced *no* output
  is not a review at all: ``runner`` skips the stage there, as it does when the
  agent cannot run.)

``reason`` is whatever follows the token on that line, trimmed of leading
punctuation. A rejection that states no reason falls back to the first
following bullet, else ``NO_REASON``. ``issues`` collects the bullet lines
(``- ``, ``* ``, ``• ``) after the verdict line, de-dented.

When no line carries a token the result is ``verdict_found=False`` and
``approved=False``: an unreadable review is not an approval, and the caller can
tell the two apart.

Pure string handling: imports nothing but ``re``/``dataclasses`` — no
``runner``/``engine``, no git, no I/O.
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
# "rejected", "rejects" and friends are prose, not verdicts. The boundary also
# lets `**APPROVE**` and `REJECT:` match without unwrapping them first.
_VERDICT_RE = re.compile(r"\b(approve|reject)\b", re.IGNORECASE)

# Markdown decoration stripped before a line is matched / its reason is read.
# The required whitespace after a list marker keeps "**bold**" and "++ b/file"
# from looking like a list item.
_QUOTE_RE = re.compile(r"^>+\s?")
_HEADING_RE = re.compile(r"^#{1,6}\s+")
_LIST_MARKER_RE = re.compile(r"^(?:[-*\u2022]|\d+[.)])\s+")
_EMPHASIS_RE = re.compile(r"^(?:\*\*|__)(.+)(?:\*\*|__)$", re.DOTALL)

# "Verdict:", "Final decision=", "The answer:" and friends in front of a verdict.
_PREFIX_RE = re.compile(
    r"^(?:the\s+|my\s+|our\s+|final\s+|actual\s+|overall\s+)?"
    r"(?:verdict|decision|review|assessment|conclusion|result|answer)\s*[:=]\s*",
    re.IGNORECASE,
)

# Bullet markers that make an ``issues`` entry: exactly the ones a reviewer is
# asked to use. Keeping `+` out stops diff context and "+ one more thing"
# prose lines from being reported as issues.
_BULLET_RE = re.compile(r"^(?:[-*\u2022])\s+")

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


def _strip_decoration(text: str) -> str:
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
    """Return ``(keyword, reason)`` if this line carries a verdict token.

    ``None`` when it does not. The leftmost token on the line is the verdict and
    the rest of the line is its reason.
    """
    cleaned = _PREFIX_RE.sub("", _strip_decoration(line), count=1)
    match = _VERDICT_RE.search(cleaned)
    if match is None:
        return None
    reason = _TRAILING_SEP_RE.sub("", _LEADING_SEP_RE.sub("", cleaned[match.end():]))
    return match.group(1).lower(), reason.strip()


def _non_empty_lines(lines: list[str], start: int) -> list[tuple[int, str]]:
    """``(index, text)`` of the non-empty lines in ``lines[start:]``, in order."""
    out: list[tuple[int, str]] = []
    for index in range(start, len(lines)):
        stripped = lines[index].strip()
        if stripped:
            out.append((index, stripped))
    return out


def _issues_after(lines: list[str], verdict_at: int) -> list[str]:
    """Bullet lines after the verdict line, de-dented and decoration-free."""
    issues: list[str] = []
    for _, stripped in _non_empty_lines(lines, verdict_at + 1):
        marker = _BULLET_RE.match(stripped)
        if marker is None:
            continue
        item = _strip_decoration(stripped[marker.end():])
        if item:
            issues.append(item)
    return issues


def parse_verdict(text: str) -> ReviewVerdict:
    """Parse a review agent's output into an explicit verdict.

    Returns ``verdict_found=False`` (and ``approved=False``) when no line carries
    an APPROVE/REJECT token, so the caller can tell "approved" from "unreadable"
    rather than silently treating an unreadable review as a pass.
    """
    if not text:
        return ReviewVerdict(approved=False, reason="", issues=[], verdict_found=False)

    lines = text.splitlines()

    approved = False
    reason = ""
    verdict_at: int | None = None
    for index, stripped in _non_empty_lines(lines, 0):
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
