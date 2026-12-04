"""Offline test for slop_churner.md markdown renderer.

Run:  python3 tests/md_test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import slop_churner.md as md  # noqa: E402


def check(name: str, cond: bool) -> None:
    if not cond:
        raise AssertionError(name)
    print(f"ok - {name}")


def main() -> None:
    # Raw HTML in the input is escaped, never passed through.
    out = md.render("<script>alert('x')</script> and <b>bold</b>")
    check("script tag escaped", "&lt;script&gt;" in out)
    check("b tag escaped", "&lt;b&gt;bold&lt;/b&gt;" in out)
    check("no raw script passthrough", "<script>" not in out)

    # Headings.
    check("h1", "<h1>Title</h1>" in md.render("# Title"))
    check("h3", "<h3>Sub</h3>" in md.render("### Sub"))
    check("h6", "<h6>Deep</h6>" in md.render("###### Deep"))

    # Bold and italic.
    check("bold with **", "<strong>bold</strong>" in md.render("**bold**"))
    check("bold with __", "<strong>bold</strong>" in md.render("__bold__"))
    check("italic with *", "<em>it</em>" in md.render("*it*"))
    check("italic with _", "<em>it</em>" in md.render("_it_"))

    # Inline code.
    check("inline code", "<code>x = 1</code>" in md.render("`x = 1`"))
    check("inline code escapes html", "<code>&lt;b&gt;</code>" in md.render("`<b>`"))

    # Fenced code block.
    out = md.render("```python\nif x < 1:\n    print('hi')\n```")
    check("fenced code block", "<pre><code>" in out)
    check("fenced code escapes html", "&lt;" in out and "<b>" not in out.replace("<pre><code>", "").replace("</code></pre>", ""))

    # Bullet list.
    out = md.render("- one\n- two\n- three")
    check("bullet list tag", "<ul>" in out and "</ul>" in out)
    check("bullet list items", out.count("<li>") == 3)

    # Ordered list.
    out = md.render("1. one\n2. two")
    check("ordered list tag", "<ol>" in out and "</ol>" in out)
    check("ordered list items", out.count("<li>") == 2)

    # Links: http allowed, javascript: stripped.
    out = md.render("[site](https://example.com)")
    check("http link allowed", '<a href="https://example.com">site</a>' in out)
    out = md.render("[mail](mailto:a@b.c)")
    check("mailto link allowed", '<a href="mailto:a@b.c">mail</a>' in out)
    out = md.render("[bad](javascript:alert(1))")
    check("javascript link has no anchor", "<a " not in out)
    check("javascript link still escaped text", "javascript:alert(1)" in out)

    # Paragraphs and line breaks.
    out = md.render("line one\nline two")
    check("paragraph line break", "<p>line one<br />\nline two</p>" in out)

    # Empty / None input.
    check("empty input", md.render("") == "")
    check("None input", md.render(None) == "")

    print("All md tests passed.")


if __name__ == "__main__":
    main()
