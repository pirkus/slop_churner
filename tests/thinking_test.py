"""Pytest tests for the `thinking` level an agent call runs at: the `Config.thinking`
field a run defaults to, the `--thinking` flag `agent._build_cmd` hands the pi agent
(and only the pi agent), and the `slop-churner run --thinking` flag that sets the
level the whole run is built at.

Everything here is offline/hermetic: pi is stood in for by a stub binary that records
the argv it was invoked with (the `provider_test.py` trick), and the isolated path is
asserted on the argv a recording `isolation.run` receives (the `isolation_test.py`
trick). No pi, no VM, no network.

Run:  python3 -m pytest -q tests/thinking_test.py
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import agent, cli, isolation, planner, workflow  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.workflow import DEFAULT_THINKING, THINKING_LEVELS  # noqa: E402

# Every subcommand whose Config `cli._cfg()` builds: `run` (planning, dry-run and
# the pipeline it walks) plus the resume/retry/inspection paths that rebuild one.
CONFIG_SUBCOMMANDS = ["run", "status", "tasks", "retry", "retry-failed", "clean"]


@pytest.fixture
def repo(tmp: Path) -> Path:
    """Config.__post_init__ rejects non-git directories, so hand it a real repo."""
    subprocess.run(["git", "init", "-b", "main", str(tmp)], check=True, capture_output=True)
    return tmp


def pi_stub(directory: Path, name: str = "pi",
            transcript: str | None = None) -> tuple[Path, Path]:
    """An executable named `name` that records the argv it was invoked with.

    Returns ``(binary, record)``: running it writes the argv (minus the program
    name) as JSON into `record`, and prints a `pi --mode json`-shaped `transcript`
    when one is given, else the same argv JSON on stdout.

    The basename is what `agent.py` reads to decide whether an agent is pi, so a
    stub named ``pi`` takes the pi code path (the ``--thinking`` flag, JSON mode)
    and a stub named anything else takes the plain one.
    """
    bindir = directory / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    binary = bindir / name
    record = directory / f"{name}-argv.json"
    binary.write_text(f"""#!{sys.executable}
import json, sys
with open({str(record)!r}, "w") as handle:
    json.dump(sys.argv[1:], handle)
transcript = {transcript!r}
print(transcript if transcript is not None else json.dumps(sys.argv[1:]))
""")
    binary.chmod(0o755)
    return binary, record


def recorded_argv(record: Path) -> list[str]:
    """What a stub agent reported having been invoked with."""
    return json.loads(record.read_text())


def _thinking_of(argv: list[str]) -> str | None:
    """The level `argv` asks pi for, or None when it asks for none."""
    return argv[argv.index("--thinking") + 1] if "--thinking" in argv else None


def agent_cfg(repo: Path, binary: Path, **overrides) -> Config:
    return Config(repo=repo, base_branch="main", agent_cmd=str(binary), **overrides)


# ---------------------------------------------------------------------------
# Config.thinking — the level a run defaults to
# ---------------------------------------------------------------------------

def test_config_thinking_defaults_to_low(repo: Path) -> None:
    assert Config(repo=repo).thinking == "low" == DEFAULT_THINKING


def test_config_thinking_round_trips(repo: Path) -> None:
    cfg = Config(repo=repo, thinking="medium")
    assert cfg.thinking == "medium"
    # Re-feeding the normalized value yields the same config (state/web round-trip).
    again = Config(repo=repo, thinking=cfg.thinking)
    assert again.thinking == "medium"


@pytest.mark.parametrize("level", THINKING_LEVELS)
def test_config_accepts_every_level_of_the_vocabulary(repo: Path, level: str) -> None:
    assert Config(repo=repo, thinking=level).thinking == level


@pytest.mark.parametrize("value, expected", [
    ("  Medium  ", "medium"),
    ("HIGH", "high"),
    ("XHigh", "xhigh"),
    ("Off", "off"),
])
def test_config_thinking_is_case_and_whitespace_tolerant(repo: Path, value: str,
                                                         expected: str) -> None:
    assert Config(repo=repo, thinking=value).thinking == expected


@pytest.mark.parametrize("value", [None, "", "   "])
def test_empty_config_thinking_normalizes_to_the_default(repo: Path, value) -> None:
    assert Config(repo=repo, thinking=value).thinking == DEFAULT_THINKING


@pytest.mark.parametrize("value", ["bogus", "ultra", "maxmax", "very-high", "medium-ish"])
def test_unknown_config_thinking_rejected(repo: Path, value: str) -> None:
    with pytest.raises(SlopChurnerError) as excinfo:
        Config(repo=repo, thinking=value)
    message = str(excinfo.value)
    assert value.casefold() in message
    assert all(level in message for level in THINKING_LEVELS)
    assert DEFAULT_THINKING in message  # the level a blank would have meant


def test_config_thinking_leaves_the_rest_of_the_config_alone(repo: Path) -> None:
    """Adding a thinking level must not disturb the existing layout or validation."""
    plain = Config(repo=repo)
    thinking = Config(repo=repo, thinking="max")
    assert thinking.slop_churner_dir == plain.slop_churner_dir
    assert thinking.worktrees_dir == plain.worktrees_dir
    assert thinking.state_path == plain.state_path
    assert thinking.base_branch == plain.base_branch == "main"
    assert thinking.model is plain.model is None
    assert thinking.isolation == plain.isolation == "none"


# ---------------------------------------------------------------------------
# agent._build_cmd — the flag the argv carries
# ---------------------------------------------------------------------------

def test_build_cmd_sends_the_configured_level_to_pi(repo: Path) -> None:
    binary, _ = pi_stub(repo)
    cfg = agent_cfg(repo, binary, thinking="medium")
    assert _thinking_of(agent._build_cmd(cfg, "do it")) == "medium"


def test_build_cmd_defaults_to_the_config_default_for_pi(repo: Path) -> None:
    binary, _ = pi_stub(repo)
    cfg = agent_cfg(repo, binary)
    assert _thinking_of(agent._build_cmd(cfg, "do it")) == "low"


def test_build_cmd_call_level_beats_the_config_level(repo: Path) -> None:
    binary, _ = pi_stub(repo)
    cfg = agent_cfg(repo, binary, thinking="low")
    assert _thinking_of(agent._build_cmd(cfg, "do it", thinking="high")) == "high"


def test_build_cmd_thinking_sits_after_the_model_block(repo: Path) -> None:
    """--model, then --thinking, then --tools: the argv _build_cmd writes down."""
    binary, _ = pi_stub(repo)
    cfg = agent_cfg(repo, binary, model="gpt-5.1", thinking="medium")
    argv = agent._build_cmd(cfg, "do it", tools="read,edit", json_mode=True)
    assert argv == [cfg.agent_cmd, "--mode", "json", "-p", "do it",
                    "--model", "gpt-5.1", "--thinking", "medium",
                    "--tools", "read,edit"]


def test_build_cmd_no_thinking_flag_for_a_non_pi_agent(repo: Path) -> None:
    """A level is pi's to be given; any other agent command gets no such flag."""
    binary, _ = pi_stub(repo, name="other-agent")
    cfg = agent_cfg(repo, binary, thinking="high")
    argv = agent._build_cmd(cfg, "do it", tools="read", json_mode=True, thinking="max")
    assert "--thinking" not in argv
    assert argv == [cfg.agent_cmd, "--mode", "json", "-p", "do it", "--tools", "read"]


def test_build_cmd_blank_thinking_sends_no_flag(repo: Path) -> None:
    """No level named means pi runs at its own default rather than one we invent."""
    binary, _ = pi_stub(repo)
    cfg = agent_cfg(repo, binary)
    cfg.thinking = ""  # Config normalized it once; _build_cmd guards anyway
    assert _thinking_of(agent._build_cmd(cfg, "do it")) is None
    assert _thinking_of(agent._build_cmd(cfg, "do it", thinking="")) is None


# ---------------------------------------------------------------------------
# agent.run_agent — the level a real invocation runs at
# ---------------------------------------------------------------------------

def test_pi_runs_at_the_configured_level(repo: Path) -> None:
    binary, record = pi_stub(repo)
    cfg = agent_cfg(repo, binary, thinking="medium")
    result = agent.run_agent(cfg, "add a feature", cwd=repo, quiet=True)
    assert result.ok, result.output
    argv = recorded_argv(record)
    assert _thinking_of(argv) == "medium"
    assert argv[:2] == ["-p", "add a feature"]  # plain print mode: no --mode json


def test_pi_runs_at_the_level_the_call_names(repo: Path) -> None:
    """An explicit call level outranks the run's, and leaves the config untouched."""
    binary, record = pi_stub(repo)
    cfg = agent_cfg(repo, binary, model="gpt-5.1", thinking="medium")
    result = agent.run_agent(cfg, "think hard", cwd=repo, quiet=True, thinking="high")
    assert result.ok, result.output
    argv = recorded_argv(record)
    assert _thinking_of(argv) == "high"
    assert argv[argv.index("--model"):argv.index("--thinking") + 2] == \
        ["--model", "gpt-5.1", "--thinking", "high"]
    assert cfg.thinking == "medium"


def test_pi_streaming_run_keeps_the_level(repo: Path) -> None:
    """A live on_output turns the run into pi JSON mode; the level goes with it."""
    transcript = json.dumps({
        "type": "message_end",
        "message": {"role": "assistant",
                    "content": [{"type": "text", "text": "streamed answer"}],
                    "stopReason": "end_turn"},
    })
    binary, record = pi_stub(repo, transcript=transcript)
    cfg = agent_cfg(repo, binary, thinking="high")
    seen: list[str] = []
    result = agent.run_agent(cfg, "stream it", cwd=repo, quiet=True, on_output=seen.append)
    assert result.ok, result.output
    assert result.output == "streamed answer"
    argv = recorded_argv(record)
    assert argv[:2] == ["--mode", "json"]
    assert _thinking_of(argv) == "high"


def test_non_pi_agent_gets_no_thinking_flag(repo: Path) -> None:
    binary, record = pi_stub(repo, name="other-agent")
    cfg = agent_cfg(repo, binary, thinking="high")
    result = agent.run_agent(cfg, "do it", cwd=repo, quiet=True, thinking="max")
    assert result.ok, result.output
    argv = recorded_argv(record)
    assert "--thinking" not in argv
    assert argv == ["-p", "do it"]


# ---------------------------------------------------------------------------
# The isolated path: the same argv, handed on unchanged
# ---------------------------------------------------------------------------

class RecordingIsolation:
    """Stand-in for `isolation.run` / `require_firecracker`: records, runs nothing."""

    def __init__(self) -> None:
        self.argv: list[str] = []

    def require_firecracker(self, cfg: Config) -> None:
        pass

    def run(self, cfg, argv, cwd, *, timeout, shell=False, capture=True,
            on_output=None) -> isolation.IsolatedResult:
        self.argv = list(argv)
        return isolation.IsolatedResult(True, "done in the guest", 0, 0.5)


@pytest.fixture
def fake_isolation(monkeypatch) -> RecordingIsolation:
    fake = RecordingIsolation()
    monkeypatch.setattr(isolation, "run", fake.run)
    monkeypatch.setattr(isolation, "require_firecracker", fake.require_firecracker)
    return fake


@pytest.fixture
def isolated_cfg(repo: Path) -> Config:
    """A firecracker-mode Config over the `repo` fixture, agent stub named `pi`."""
    binary, _ = pi_stub(repo)
    return agent_cfg(repo, binary, isolation="firecracker")


def test_isolated_agent_gets_the_same_thinking_argv(repo: Path, isolated_cfg: Config,
                                                    fake_isolation: RecordingIsolation) -> None:
    isolated_cfg.model = "gpt-5.1"
    isolated_cfg.thinking = "medium"
    work = repo / "work"
    work.mkdir()
    result = agent.run_agent(isolated_cfg, "implement it", cwd=work, quiet=True,
                             thinking="high")
    assert (result.ok, result.output) == (True, "done in the guest")
    argv = fake_isolation.argv
    assert argv[0] == isolated_cfg.agent_cmd
    assert _thinking_of(argv) == "high"
    # The same argv the local path would have run: --thinking straight after --model.
    assert argv[argv.index("--model"):argv.index("--model") + 4] == \
        ["--model", "gpt-5.1", "--thinking", "high"]


def test_isolated_agent_falls_back_to_the_config_level(repo: Path, isolated_cfg: Config,
                                                       fake_isolation: RecordingIsolation) -> None:
    result = agent.run_agent(isolated_cfg, "implement it", cwd=repo, quiet=True)
    assert result.ok, result.output
    assert _thinking_of(fake_isolation.argv) == "low"


def test_isolated_non_pi_agent_gets_no_flag(repo: Path, fake_isolation: RecordingIsolation) -> None:
    binary, _ = pi_stub(repo, name="other-agent")
    cfg = agent_cfg(repo, binary, isolation="firecracker", thinking="high")
    result = agent.run_agent(cfg, "do it", cwd=repo, quiet=True)
    assert result.ok, result.output
    assert "--thinking" not in fake_isolation.argv


# ---------------------------------------------------------------------------
# cli — the run-wide default `--thinking` sets, and the Config it threads into
# ---------------------------------------------------------------------------

def _subparser(parser, name: str):
    """Pull a subcommand parser out of the top-level one to inspect its own help."""
    for action in parser._subparsers._group_actions:
        for sp in action.choices.values():
            if sp.prog == f"slop-churner {name}":
                return sp
    raise AssertionError(f"no subcommand parser named {name}")


def _plan_stub(repo: Path) -> tuple[Path, Path]:
    """A `pi` stub that answers like the planner: one JSON task list, recorded argv."""
    transcript = json.dumps({
        "type": "message_end",
        "message": {"role": "assistant", "content": [{"type": "text", "text": json.dumps(
            {"test_cmd": "python3 -m pytest -q tests",
             "tasks": [{"title": "Add the flag", "description": "Thread it through."}]})}],
                    "stopReason": "end_turn"},
    })
    return pi_stub(repo, transcript=transcript)


# The real agent entry point, captured at import time: another test module stubs
# `planner.run_agent` process-wide, and a test that means to read a real agent's
# argv has to undo that stub first (as `real_agent` in `isolation_test.py` does).
_REAL_RUN_AGENT = agent.run_agent


@pytest.fixture
def real_planner_agent(monkeypatch):
    """Undo any process-wide `planner.run_agent` stub for the duration of a test."""
    monkeypatch.setattr(planner, "run_agent", _REAL_RUN_AGENT)
    return _REAL_RUN_AGENT


def test_cli_run_thinking_defaults_to_low() -> None:
    args = cli.build_parser().parse_args(["run", "x"])
    assert args.thinking == "low" == DEFAULT_THINKING == workflow.DEFAULT_THINKING


@pytest.mark.parametrize("level", THINKING_LEVELS)
def test_cli_run_accepts_every_level_of_the_vocabulary(level: str) -> None:
    assert cli.build_parser().parse_args(["run", "x", "--thinking", level]).thinking == level


def test_cli_run_thinking_high_reaches_the_config(repo: Path) -> None:
    """The flag a run is parsed with is the level the run's Config carries."""
    args = cli.build_parser().parse_args(["run", "x", "--thinking", "high"])
    assert args.thinking == "high"
    args.repo = str(repo)
    cfg = cli._cfg(args)
    assert cfg.thinking == "high"
    # A level named by the CLI changes nothing else about the run.
    assert cfg.model is None and cfg.isolation == "none" and cfg.self_review is True


def test_cli_run_thinking_default_reaches_the_config(repo: Path) -> None:
    args = cli.build_parser().parse_args(["run", "x", "--repo", str(repo)])
    assert cli._cfg(args).thinking == DEFAULT_THINKING


def test_cli_thinking_reaches_every_config_the_cli_builds(repo: Path) -> None:
    """`_cfg()` is shared, so the Config a run plans and walks with is the parsed one.

    `run` is the subcommand that names a level — the level of a run is decided when
    the run is planned — so the other Config-building subcommands (a dry-run over an
    existing state, a status, a retry of one failed task, a clean) rebuild that
    run's Config at the default level rather than at no level at all.
    """
    repo_arg = str(repo)
    run_args = cli.build_parser().parse_args(
        ["run", "x", "--thinking", "high", "--repo", repo_arg])
    assert cli._cfg(run_args).thinking == "high"
    for name in CONFIG_SUBCOMMANDS:
        if name == "run":
            continue
        argv = ([name, "1"] if name == "retry" else [name]) + ["--repo", repo_arg]
        cfg = cli._cfg(cli.build_parser().parse_args(argv))
        assert cfg.thinking == DEFAULT_THINKING, name


@pytest.mark.parametrize("value", ["bogus", "ultra", "maxmax", "very-high", "HIGH", ""])
def test_cli_rejects_an_unknown_thinking_level(capsys, value: str) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run", "x", "--thinking", value])
    err = capsys.readouterr().err
    assert "invalid choice" in err
    assert all(level in err for level in THINKING_LEVELS)


def test_cli_run_help_documents_thinking(capsys) -> None:
    """`slop-churner run --help` prints the flag, its choices and its meaning."""
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run", "--help"])
    out = capsys.readouterr().out
    assert "--thinking" in out
    m = re.search(r"--thinking \{([^}]*)\}", out)
    assert m is not None and set(m.group(1).split(",")) == set(THINKING_LEVELS)
    help_text = _subparser(cli.build_parser(), "run").format_help()
    flat = " ".join(help_text.split())  # argparse wraps; match the wording, not the layout
    assert "every stage of the run" in flat  # a run-wide default, not one stage's flag
    assert "workflow canvas" in flat  # where a single stage is overridden


def test_cli_thinking_levels_are_the_workflows_vocabulary() -> None:
    """The CLI offers exactly the levels `workflow.THINKING_LEVELS` defines."""
    action = next(a for a in _subparser(cli.build_parser(), "run")._actions
                  if "--thinking" in a.option_strings)
    assert list(action.choices) == list(THINKING_LEVELS)
    assert action.default == DEFAULT_THINKING


def test_cli_planner_runs_at_the_cli_level(repo: Path, real_planner_agent) -> None:
    """A run planned from `--thinking high` asks its planning agent for `high`."""
    binary, record = _plan_stub(repo)
    args = cli.build_parser().parse_args(["run", "build a thing", "--thinking", "high"])
    args.repo = str(repo)
    args.agent = str(binary)
    plan = planner.plan(cli._cfg(args), "build a thing")
    assert [t.title for t in plan.tasks] == ["Add the flag"]
    assert _thinking_of(recorded_argv(record)) == "high"


def test_cli_planner_runs_at_the_default_level(repo: Path, real_planner_agent) -> None:
    """With no flag given, the planner is asked at the run's default level."""
    binary, record = _plan_stub(repo)
    args = cli.build_parser().parse_args(["run", "build a thing"])
    args.repo = str(repo)
    args.agent = str(binary)
    planner.plan(cli._cfg(args), "build a thing")
    assert _thinking_of(recorded_argv(record)) == DEFAULT_THINKING
