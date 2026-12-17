"""Run the suites `pytest tests/` would otherwise never look at.

This test tree has two shapes. Most files are pytest-native — `test_*` functions (and fixtures),
which `pytest tests/` collects. The rest are self-contained scripts that check themselves in
`main()`, print a final `… TEST PASSED`, and exit non-zero on failure: `python3 tests/smoke.py`.
Those have no `test_*` function for pytest to collect, so `pytest tests/` reports success without
ever running them — which is how a canvas rewrite left `tests/web_smoke.py` asserting a string
`ui.html` no longer contained, green for the whole branch. The five `node` UI suites were not run
by anything at all.

So each script here is run the way a developer runs it — a subprocess from the repo root — and its
exit code is the test, with the tail of its output in the failure message. Two completeness checks
keep the list honest: a new suite cannot arrive in `tests/` without being either collected by
pytest or named here, and a script that became collectable has to be taken back out (so nothing
runs for no reason).

`node` is optional: the JS suites skip when it is not installed rather than failing, so the Python
suite is still meaningful on a machine without it.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent

# Self-checking scripts: nothing here for pytest to collect as one of its own, so each is run as a
# subprocess — exactly `python3 tests/<name>` from the repo root. (`tests/forge_smoke.py` is a
# compatibility wrapper whose collected names are `tests/forge_test.py`'s functions, so what pytest
# never runs is its `main()` — which is what the old invocation means, so it belongs here too.)
# `test_no_suite_goes_unnoticed` is what keeps this list honest.
STANDALONE_PY = (
    "forge_smoke.py",
    "http2_smoke.py",
    "md_test.py",
    "prompts_test.py",
    "smoke.py",
    "store_test.py",
    "web_smoke.py",
)

# The UI suites, which drive `slop_churner/ui.html` through a fake DOM in `node`.
NODE_SUITES = (
    "forge_form_test.js",
    "isolation_form_test.js",
    "model_form_test.js",
    "review_verdict_step_test.js",
    "workflow_canvas_test.js",
)

TIMEOUT = 900   # seconds per suite: git init, an HTTP server and a fake forge CLI are involved


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(argv, cwd=REPO, capture_output=True, text=True, timeout=TIMEOUT)
    tail = "\n".join(f"{proc.stdout}\n{proc.stderr}".strip().splitlines()[-12:])
    assert proc.returncode == 0, (
        f"{' '.join(argv[1:])} exited {proc.returncode}\n{tail}"
    )
    return proc


@pytest.mark.parametrize("script", STANDALONE_PY)
def test_standalone_python_suite_passes(script: str) -> None:
    proc = _run([sys.executable, str(TESTS / script)])
    # The convention these scripts have: a final line saying it passed. A script that runs nothing
    # and exits 0 would otherwise look like a suite that passed.
    last = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert last and re.search(r"passed", last[-1], re.IGNORECASE), (
        f"{script} exited 0 without saying it passed; its last line was {last[-1:]!r}"
    )


@pytest.mark.parametrize("suite", NODE_SUITES)
def test_node_suite_passes(suite: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed, so the UI suites cannot run")
    _run([node, str(TESTS / suite)])


def test_no_suite_goes_unnoticed() -> None:
    """Nothing in `tests/` is allowed to be invisible: pytest collects it, or this file runs it.

    Asked of pytest itself (`--collect-only`), so the rule follows the files: rename a script to
    `test_*.py`, give it real `test_*` functions, or add a new suite, and this names the file that
    needs adding to (or taking out of) STANDALONE_PY. `tests/web_smoke.py` is the cautionary case:
    it was collected by nothing, and its stale assertion sat green through a branch of canvas work.
    """
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(TESTS), "-q", "--collect-only",
         "--ignore", str(Path(__file__).resolve()), "-p", "no:cacheprovider"],
        cwd=REPO, capture_output=True, text=True, timeout=TIMEOUT)
    assert proc.returncode == 0, proc.stdout[-2000:]
    collected = {Path(line.split("::")[0]).name for line in proc.stdout.splitlines() if "::" in line}
    on_disk = {p.name for p in TESTS.glob("*.py")
               if p.name not in {"conftest.py", Path(__file__).name}}
    invisible = on_disk - collected
    assert invisible == set(STANDALONE_PY), (
        f"collected by pytest: {sorted(collected)}\n"
        f"on disk but collected by nothing, so it must be run here: {sorted(invisible - set(STANDALONE_PY))}\n"
        f"run here but no longer invisible (pytest collects it now): "
        f"{sorted(set(STANDALONE_PY) - invisible)}"
    )


def test_no_js_suite_goes_unnoticed() -> None:
    """Every `tests/*.js` is named in NODE_SUITES (they are not collected by anything else)."""
    assert {p.name for p in TESTS.glob("*.js")} == set(NODE_SUITES), (
        f"node suites on disk: {sorted(p.name for p in TESTS.glob('*.js'))}"
    )
