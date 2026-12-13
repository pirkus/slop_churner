"""Tests for model enumeration: agent.list_models + GET /api/models, and the
per-model thinking levels (agent.model_thinking_levels).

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
from slop_churner.workflow import THINKING_LEVELS  # noqa: E402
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


def write_model_catalog(agent_dir: Path, models: list[dict]) -> None:
    """Write a pi-style models.json whose records carry reasoning/thinking fields."""
    agent_dir.mkdir(parents=True, exist_ok=True)
    catalog = {
        "providers": {
            "prov-a": {"models": models[:1]},
            "prov-b": {"models": models[1:]},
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


def test_catalog_models_is_the_shared_read(tmp: Path) -> None:
    """The catalog is read once into whole records; ID enumeration reuses it as-is."""
    write_model_catalog(tmp / "agentdir", [
        {"id": "alpha", "reasoning": True},
        {"id": "beta"},
        {"id": "alpha", "reasoning": False},  # duplicate id: first record wins
        {"no_id": True},                      # unusable record: dropped
    ])
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    records = agent._catalog_models()
    assert [r["id"] for r in records] == ["alpha", "beta"]  # whole records, catalog order
    assert records[0].get("reasoning") is True  # the model's own fields survive the read
    # _models_from_catalog (i.e. list_models) is unchanged: same ids, same order.
    assert agent.list_models("pi") == ["alpha", "beta"]


def test_thinking_levels_non_reasoning(tmp: Path) -> None:
    """reasoning false (or absent) -> the model has exactly one level: off."""
    write_model_catalog(tmp / "agentdir", [
        {"id": "loud", "reasoning": False},
        {"id": "quiet"},  # no reasoning field at all
    ])
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    assert agent.model_thinking_levels("loud") == ("off",)
    assert agent.model_thinking_levels("quiet") == ("off",)


def test_thinking_levels_reasoning_default(tmp: Path) -> None:
    """reasoning true with no thinkingLevelMap -> the always-available levels."""
    write_model_catalog(tmp / "agentdir", [{"id": "thinker", "reasoning": True}])
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    assert agent.model_thinking_levels("thinker") == ("off", "minimal", "low", "medium", "high")
    assert agent.model_thinking_levels("thinker") == agent.DEFAULT_THINKING_LEVELS


def test_thinking_levels_map(tmp: Path) -> None:
    """A null hides a level; xhigh/max appear only when mapped to a string."""
    write_model_catalog(tmp / "agentdir", [
        # minimal and off are hidden -> the three remaining default levels.
        {"id": "trimmed", "reasoning": True,
         "thinkingLevelMap": {"off": None, "minimal": None}},
        # Levels left out of the map keep pi's default mapping: xhigh is offered
        # (mapped to a string), max is not.
        {"id": "wide", "reasoning": True, "thinkingLevelMap": {"xhigh": "xhigh"}},
        # max mapped to null is hidden; a non-string mapping is not an offer.
        {"id": "narrow", "reasoning": True,
         "thinkingLevelMap": {"minimal": None, "max": None, "xhigh": 5}},
    ])
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    assert agent.model_thinking_levels("trimmed") == ("low", "medium", "high")
    assert agent.model_thinking_levels("wide") == ("off", "minimal", "low", "medium", "high", "xhigh")
    assert agent.model_thinking_levels("narrow") == ("off", "low", "medium", "high")
    # Every reported level is a level the workflow vocabulary knows, in its order.
    for mid in ("trimmed", "wide", "narrow"):
        levels = agent.model_thinking_levels(mid)
        assert list(levels) == [lv for lv in THINKING_LEVELS if lv in levels]


def test_thinking_levels_provider_id_form(tmp: Path) -> None:
    """A model may be named provider/id: the id part is what is matched."""
    write_model_catalog(tmp / "agentdir", [
        {"id": "alpha", "reasoning": True, "thinkingLevelMap": {"minimal": None}},
        {"id": "nested/beta", "reasoning": True, "thinkingLevelMap": {"xhigh": "xhigh"}},
    ])
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "agentdir")
    assert agent.model_thinking_levels("prov-b/alpha") == ("off", "low", "medium", "high")
    assert agent.model_thinking_levels("beta") == agent.model_thinking_levels("nested/beta")
    assert agent.model_thinking_levels("beta") == ("off", "minimal", "low", "medium", "high", "xhigh")


def test_thinking_levels_fallback(tmp: Path) -> None:
    """Unknown model, missing/broken catalog, non-pi agent: the fallback list."""
    fallback = agent.DEFAULT_THINKING_LEVELS
    agent_dir = tmp / "agentdir"
    write_model_catalog(agent_dir, [{"id": "loud", "reasoning": False}])
    os.environ["PI_CODING_AGENT_DIR"] = str(agent_dir)
    # A model the catalog does not list (e.g. a provider's /v1/models id, which
    # names no reasoning/thinkingLevelMap because the record is not here at all).
    assert agent.model_thinking_levels("not-in-the-catalog") == fallback
    # A non-pi agent: nothing here reads another agent's model records, so even a
    # catalog entry that would answer ("off",) is answered with the fallback.
    assert agent.model_thinking_levels("loud", agent_cmd="some-other-agent") == fallback
    assert agent.model_thinking_levels("loud", agent_cmd="/usr/bin/other") == fallback
    # A missing catalog and a broken one answer nothing either.
    os.environ["PI_CODING_AGENT_DIR"] = str(tmp / "empty-dir")
    assert agent.model_thinking_levels("loud") == fallback
    (agent_dir / "models.json").write_text("{not json")
    os.environ["PI_CODING_AGENT_DIR"] = str(agent_dir)
    assert agent.model_thinking_levels("loud") == fallback
    # Nothing about the model can be answered for an unusable name either.
    assert agent.model_thinking_levels("") == fallback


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
                   test_failures_return_empty, test_catalog_models_is_the_shared_read,
                   test_thinking_levels_non_reasoning, test_thinking_levels_reasoning_default,
                   test_thinking_levels_map, test_thinking_levels_provider_id_form,
                   test_thinking_levels_fallback, test_http_api_models):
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
