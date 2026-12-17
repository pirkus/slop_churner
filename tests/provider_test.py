from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import agent, web  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402


@pytest.fixture
def provider():
    state = {"models": ["alpha"], "key": "secret", "requests": []}

    class Provider(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append((self.path, self.headers.get("Authorization")))
            code = 200 if self.headers.get("Authorization") == "Bearer " + state["key"] else 401
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": m} for m in state["models"]]}).encode())

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    server.server_close()


def test_live_models_auth_and_switch(provider):
    url, state = provider
    assert agent.provider_models(url, "secret") == ["alpha"]
    assert state["requests"][-1] == ("/v1/models", "Bearer secret")
    state["models"] = ["beta", "beta"]
    assert agent.provider_models(url + "/v1/", "secret") == ["beta"]
    state["models"] = []
    assert agent.provider_models(url, "secret") == []
    with pytest.raises(SlopChurnerError, match="authentication"):
        agent.provider_models(url, "wrong")


@pytest.mark.parametrize("value", ["file:///etc/passwd", "localhost:8080", "http://", "http://user:key@localhost", "http://localhost/?key=x", "http://localhost:bad"])
def test_invalid_provider_urls(value):
    with pytest.raises(SlopChurnerError):
        agent.normalize_provider_url(value)


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    ctx = web.ServerContext(tmp_path / "runs.db")
    class Handler(web.Handler):
        pass
    Handler.ctx = ctx
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def request(path, payload=None):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}" + path,
                                     data=json.dumps(payload).encode() if payload is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    yield ctx, request
    server.shutdown()
    server.server_close()
    ctx.store.close()


def test_api_refresh_and_missing_models_create_no_run(provider, dashboard):
    url, state = provider
    ctx, request = dashboard
    payload = {"provider_url": url, "provider_api_key": "secret", "model": "alpha", "prompt": "do work"}
    assert request("/api/models", payload) == (200, {"models": ["alpha"]})
    state["models"] = ["beta"]
    assert request("/api/models", payload) == (200, {"models": ["beta"]})
    assert request("/api/runs", payload)[0] == 400  # stale selection
    state["models"] = []
    code, body = request("/api/runs", payload)
    assert code == 400 and "No models" in body["error"]
    assert not ctx.store.list_runs()


def test_approval_and_retry_revalidate_without_mutating_state(provider, dashboard):
    url, state = provider
    ctx, request = dashboard
    params = {"provider_url": url, "provider_api_key": "secret", "model": "alpha"}
    rid = ctx.store.create_run(".", "test", params)
    ctx.store.set_run_status(rid, "awaiting_approval")
    ctx.store.upsert_task(rid, {"id": 1, "title": "test", "description": "test"})
    state["models"] = []
    assert request(f"/api/runs/{rid}/approve", {})[0] == 400
    assert ctx.store.get_run(rid)["status"] == "awaiting_approval"
    ctx.store.set_run_status(rid, "failed")
    assert request(f"/api/runs/{rid}/retry/1", {})[0] == 400
    assert ctx.store.get_run(rid)["status"] == "failed"
    assert not ctx.workers
    assert "provider_api_key" not in request(f"/api/runs/{rid}")[1]["params"]
    assert "provider_api_key" not in request("/api/runs")[1]["runs"][0]["params"]
    assert ctx.store.path.stat().st_mode & 0o077 == 0


def test_agent_uses_isolated_provider_config(provider, tmp_path, monkeypatch):
    url, _ = provider
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    cfg = Config(repo=tmp_path, provider_url=url, provider_api_key="secret", model="alpha")
    captured = {}

    def run(cfg, prompt, *, agent_dir, **kwargs):
        path = Path(agent_dir)
        captured["directory"] = path
        captured["catalog"] = json.loads((path / "models.json").read_text())
        return agent.AgentResult(True, "ok", 0, 0)

    monkeypatch.setattr(agent, "_run_agent", run)
    assert agent.run_agent(cfg, "test", cwd=tmp_path).ok
    config = captured["catalog"]["providers"]["slop-churner"]
    assert config["baseUrl"] == url + "/v1"
    assert config["apiKey"] == "$SLOP_CHURNER_PROVIDER_KEY"
    assert config["models"] == [{"id": "alpha"}]
    assert not captured["directory"].exists()


def test_agent_passes_provider_and_key_to_pi(provider, tmp_path):
    url, _ = provider
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    binary = tmp_path / "pi"
    import sys
    binary.write_text(f"#!{sys.executable}\n" + '''
import json, os, pathlib, sys
args = sys.argv[1:]
config = json.loads((pathlib.Path(args[args.index('--agent-dir') + 1]) / 'models.json').read_text())
assert args[args.index('--provider') + 1] == 'slop-churner'
assert args[args.index('--model') + 1] == 'alpha'
assert os.environ['SLOP_CHURNER_PROVIDER_KEY'] == 'secret'
print(config['providers']['slop-churner']['baseUrl'])
''')
    binary.chmod(0o755)
    cfg = Config(repo=tmp_path, agent_cmd=str(binary), provider_url=url,
                 provider_api_key="secret", model="alpha")
    result = agent.run_agent(cfg, "test", cwd=tmp_path, quiet=True)
    assert result.ok and result.output == url + "/v1"


def test_no_models_does_not_invoke_agent(provider, tmp_path, monkeypatch):
    url, state = provider
    subprocess.run(["git", "init", str(tmp_path)], check=True, capture_output=True)
    cfg = Config(repo=tmp_path, provider_url=url, provider_api_key="secret", model="alpha")
    state["models"] = []
    def forbidden(*args, **kwargs):
        pytest.fail("Agent must not run without an available model")
    monkeypatch.setattr(agent, "_run_agent", forbidden)
    with pytest.raises(SlopChurnerError, match="No models"):
        agent.run_agent(cfg, "test", cwd=tmp_path)


if __name__ == "__main__":
    # pytest-native (fixtures like `provider`/`dashboard`, `monkeypatch`): see
    # tests/isolation_test.py for why running this file hands it to pytest.
    raise SystemExit(pytest.main([__file__, "-q"]))
