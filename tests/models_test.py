"""Tests for model enumeration: agent.list_models + GET /api/models.

Run:  python3 tests/models_test.py   (or python3 -m pytest -q tests)
"""
from __future__ import annotations

import json
import os
import stat
import sys
import threading

import pytest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import agent  # noqa: E402
from slop_churner.web import Handler, ServerContext  # noqa: E402

OLD_AGENT_DIR = os.environ.get("PI_CODING_AGENT_DIR", None)


@pytest.fixture(autouse=True)
def _restore_agent_dir() -> None:
    """Restore PI_CODING_AGENT_DIR after each test (conftest only guards PATH)."""
    yield
    if OLD_AGENT_DIR is None:
        os.environ.pop("PI_CODING_AGENT_DIR", None)
    else:
        os.environ["PI_CODING_AGENT_DIR"] = OLD_AGENT_DIR


def write_catalog(agent_dir: Path, ids: list[str]) -> None:
    """Write a pi-style models.json catalog with the given model IDs."""
    agent_dir.mkdir(parents=True, exist_ok=True)
    catalog = {
        "providers": {
            "prov-a": {"models": [{"id": i} for i in ids[:1]]},
            "prov-b": {"models": [{"id": i} for i in ids[1:]]},
        }
    }
    (agent_dir / "models.json").write_text(json.dumps(catalog))


def make_stub(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXUSR)


def test_catalog_file(tmp: Path) -> None:
    """The catalog file (PI_CODING_AGENT_DIR/models.json) is the primary source."""
    write_catalog(tmp / "agentdir", ["alpha", "beta", "alpha"])  # dup collapsed
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    assert agent.list_models("pi") == ["alpha", "beta"]
    assert agent.list_models("/usr/bin/pi") == ["alpha", "beta"]


def test_cli_fallback(tmp: Path) -> None:
    """With no catalog file, `pi models` output (back-tick IDs) is scraped."""
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "empty-dir")  # no models.json
    b = tmp / "bin"
    b.mkdir(exist_ok=True)
    make_stub(b, "pi", "echo 'avail: `model-one` and `model-two`'\n")
    old_path = os.environ["PATH"]
    try:
        os.environ["PATH"] = str(b)
        assert agent.list_models("pi") == ["model-one", "model-two"]
    finally:
        os.environ["PATH"] = old_path


def test_failures_return_empty(tmp: Path) -> None:
    """Any failure (missing binary, broken catalog, wrong agent) yields []."""
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "empty-dir")
    # Non-pi agent command: no enumeration possible, must not raise.
    assert agent.list_models("some-other-agent") == []
    # pi on PATH but no catalog and a failing command: [].
    b = tmp / "bin"
    b.mkdir(exist_ok=True)
    make_stub(b, "pi", "echo boom >&2\nexit 1\n")
    old_path = os.environ["PATH"]
    try:
        os.environ["PATH"] = str(b)
        assert agent.list_models("pi") == []
    finally:
        os.environ["PATH"] = old_path
    # Broken catalog JSON also degrades to [].
    write_catalog(tmp / "agentdir", ["x"])
    (tmp / "agentdir" / "models.json").write_text("{not json")
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    old_path = os.environ["PATH"]
    try:
        os.environ["PATH"] = str(tmp / "empty")  # no pi on PATH
        assert agent.list_models("pi") == []
    finally:
        os.environ["PATH"] = old_path


def test_http_api_models(tmp: Path) -> None:
    """GET /api/models returns {"models": [...]} with HTTP 200."""
    write_catalog(tmp / "agentdir", ["alpha", "beta"])
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    Handler.ctx = ServerContext(tmp / "slop-churner.db")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        for query in ("", "?agent=pi"):
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/models{query}") as res:
                assert res.status == 200
                assert json.loads(res.read())["models"] == ["alpha", "beta"]
        # Unknown agent -> 200 with an empty list (graceful fallback).
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/models?agent=nope")
        with urllib.request.urlopen(req) as res:
            assert res.status == 200
            assert json.loads(res.read())["models"] == []
    finally:
        httpd.shutdown()


def main() -> None:
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        for fn in (test_catalog_file, test_cli_fallback,
                   test_failures_return_empty, test_http_api_models):
            fn(tmp)
            print(f"ok: {fn.__name__}")
    print("models test: all tests passed")


if __name__ == "__main__":
    try:
        main()
    finally:
        if OLD_AGENT_DIR is None:
            os.environ.pop("PI_CODING_AGENT_DIR", None)
        else:
            os.environ["PI_CODING_AGENT_DIR"] = OLD_AGENT_DIR
