"""Dependency-free markdown -> HTML renderer.

Safe by construction: all raw HTML in the input is escaped before any
markdown syntax is applied, so there is no HTML passthrough. Supported
syntax: fenced code blocks (```), inline code, bold (**/__), italic (*/_),
headings (#..######), unordered and ordered lists, links [text](url)
(http/https/mailto schemes only), paragraphs, and line breaks.
"""
from __future__ import annotations

import html as _html
import re

_SAFE_SCHEMES = ("http://", "https://", "mailto:")
_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]*)\)")
_CODE_SPAN_RE = re.compile(r"`([^`]+)`")
_BOLD_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_BOLD_UND_RE = re.compile(r"__(?=\S)(.+?)(?<=\S)__")
_ITAL_STAR_RE = re.compile(r"\*(?=\S)([^*]+?)(?<=\S)\*")
_ITAL_UND_RE = re.compile(r"(?<!_)_(?=\S)([^_]+?)(?<=\S)_(?!_)")


def _escape(text: str) -> str:
    return _html.escape(text, quote=False)


def _safe_href(url: str) -> str:
    """Return an escaped href only for allowed schemes; otherwise ''.

    An empty href means the link is rendered as plain escaped text, so
    disallowed schemes like javascript: can never reach an <a href>.
    """
    url = url.strip()
    if url.lower().startswith(_SAFE_SCHEMES):
        return url  # text is already escaped globally
    return ""


def _inline(text: str) -> str:
    """Apply inline markdown to already-escaped text."""
    # Links: allowed schemes become <a href>, others become plain text.
    def link_sub(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        href = _safe_href(url)
        if href:
            return f'<a href="{href}">{label}</a>'
        return f"{label} ({_escape(url)})"

    text = _LINK_RE.sub(link_sub, text)

    # Inline code: escape contents and protect from further emphasis rules.
    placeholders: list[str] = []

    def code_sub(m: re.Match) -> str:
        # Text is already escaped globally, so use the content verbatim.
        placeholders.append(f"<code>{m.group(1)}</code>")
        return f"\x00{len(placeholders) - 1}\x00"

    text = _CODE_SPAN_RE.sub(code_sub, text)

    text = _BOLD_STAR_RE.sub(r"<strong>\1</strong>", text)
    text = _BOLD_UND_RE.sub(r"<strong>\1</strong>", text)
    text = _ITAL_STAR_RE.sub(r"<em>\1</em>", text)
    text = _ITAL_UND_RE.sub(r"<em>\1</em>", text)

    # Restore inline code placeholders.
    for i, repl in enumerate(placeholders):
        text = text.replace(f"\x00{i}\x00", repl)
    return text


def _render_list(items: list[str], ordered: bool) -> str:
    tag = "ol" if ordered else "ul"
    body = "\n".join(f"<li>{_inline(item)}</li>" for item in items)
    return f"<{tag}>\n{body}\n</{tag}>"


def render(text: str) -> str:
    """Render markdown text to HTML. Returns '' for empty/None input."""
    if text is None:
        return ""
    text = _escape(str(text))
    lines = text.split("\n")

    out: list[str] = []
    para: list[str] = []
    list_items: list[str] = []
    list_ordered = False
    in_code = False
    code_lines: list[str] = []
    fence_marker = ""

    def flush_para() -> None:
        nonlocal para
        if para:
            out.append("<p>" + "<br />\n".join(_inline(line) for line in para) + "</p>")
            para = []

    def flush_list() -> None:
        nonlocal list_items, list_ordered
        if list_items:
            out.append(_render_list(list_items, list_ordered))
            list_items = []
            list_ordered = False

    heading_re = re.compile(r"^(#{1,6})\s*(.*)$")
    bullet_re = re.compile(r"^\s*[-*+]\s+(.*)$")
    ordered_re = re.compile(r"^\s*\d+[.)]\s+(.*)$")

    for line in lines:
        stripped = line.strip()

        if in_code:
            if stripped.startswith(fence_marker):
                out.append("<pre><code>" + "\n".join(code_lines) + "</code></pre>")
                code_lines = []
                in_code = False
                fence_marker = ""
            else:
                code_lines.append(line)
            continue

        fence = re.match(r"^```(\w*)\s*$", stripped)
        if fence is not None:
            flush_para()
            flush_list()
            in_code = True
            fence_marker = "```"
            code_lines = []
            continue

        if not stripped:
            flush_para()
            flush_list()
            continue

        m = heading_re.match(stripped)
        if m is not None:
            flush_para()
            flush_list()
            level = len(m.group(1))
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
            continue

        m = bullet_re.match(line)
        if m is not None:
            flush_para()
            if list_items and not list_ordered:
                list_items.append(m.group(1))
            else:
                flush_list()
                list_ordered = False
                list_items = [m.group(1)]
            continue

        m = ordered_re.match(line)
        if m is not None:
            flush_para()
            if list_items and list_ordered:
                list_items.append(m.group(1))
            else:
                flush_list()
                list_ordered = True
                list_items = [m.group(1)]
            continue

        flush_list()
        para.append(stripped)

    flush_para()
    flush_list()
    if in_code:  # unterminated fence: render what we have
        out.append("<pre><code>" + "\n".join(code_lines) + "</code></pre>")

    return "\n".join(out)
