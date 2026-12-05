"""Acceptance is the only point allowed to publish task work."""
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from slop_churner import engine, forge, gitutil, planner, runner
from slop_churner.config import Config
from slop_churner.state import State
from tests.smoke import StubAgent, make_repo


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def staged(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    make_repo(repo)
    remote = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', str(remote)], check=True,
                   capture_output=True)
    git(repo, 'remote', 'add', 'origin', str(remote))
    git(repo, 'push', 'origin', 'main')
    initial = git(remote, 'rev-parse', 'refs/heads/main')

    def run(pr=False):
        cfg = Config(repo=repo, base_branch='main', pr_enabled=pr)
        with patch.object(planner, 'run_agent', StubAgent()), \
             patch.object(runner, 'run_agent', StubAgent()), \
             patch.object(runner, 'run_tests', return_value=runner.StageResult(True, 'ok', 0)), \
             patch.object(forge, 'create_pr', side_effect=AssertionError('PR before acceptance')):
            report = engine.run(cfg, 'add subtract')
        assert report.all_done
        state = State.load(cfg.state_path)
        assert state and state.run_branch
        assert git(remote, 'for-each-ref', '--format=%(refname)', 'refs/heads') == 'refs/heads/main'
        assert git(remote, 'rev-parse', 'refs/heads/main') == initial
        return cfg, state

    return repo, remote, initial, run


def test_push_base_only_after_acceptance(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    engine.accept_run(cfg, state)
    assert git(remote, 'rev-parse', 'refs/heads/main') == git(repo, 'rev-parse', 'main')
    assert git(remote, 'rev-parse', 'refs/heads/main') != initial
    assert 'def subtract' in git(remote, 'show', 'main:app.py')
    assert State.load(cfg.state_path).run_branch is None
    assert git(repo, 'for-each-ref', '--format=%(refname)', 'refs/heads/slop-churner') == ''


def test_rejection_never_pushes(staged):
    repo, remote, initial, run = staged
    cfg, state = run(pr=True)
    engine.reject_run(cfg, state)
    assert git(remote, 'rev-parse', 'refs/heads/main') == initial
    assert git(remote, 'for-each-ref', '--format=%(refname)', 'refs/heads') == 'refs/heads/main'


def test_later_acceptance_honors_saved_pr_preference(staged):
    repo, remote, initial, run = staged
    cfg, state = run(pr=True)
    branch = state.run_branch
    # Simulate `slop-churner accept` in a separate process, without --pr.
    cfg = Config(repo=repo, base_branch='main')
    state = State.load(cfg.state_path)
    seen = []

    def create_pr(repo, base, head, title, body):
        assert git(remote, 'rev-parse', 'refs/heads/main') == initial
        assert 'def subtract' in git(remote, 'show', f'{head}:app.py')
        assert State.load(cfg.state_path).run_branch is None
        return forge.PRResult(True, 'https://example.com/pr/1', '', '')

    with patch.object(forge, 'create_pr', side_effect=create_pr) as create:
        engine.accept_run(cfg, state, sink=lambda name, data: seen.append((name, data)))
    create.assert_called_once()
    assert create.call_args.kwargs['head'] == branch
    assert any(name == 'pr_created' and data['ok'] for name, data in seen)
    assert 'def subtract' in (repo / 'app.py').read_text()
    assert not gitutil.branch_exists(repo, branch)


def test_push_failure_preserves_acceptance(staged, capsys):
    repo, remote, initial, run = staged
    cfg, state = run()
    hook = remote / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\necho "push rejected for test" >&2\nexit 1\n')
    hook.chmod(0o755)
    engine.accept_run(cfg, state)
    output = capsys.readouterr().out
    assert 'accepted locally, but push failed' in output
    assert 'push rejected for test' in output
    assert 'pushed main to origin' not in output
    assert State.load(cfg.state_path).run_branch is None
    assert 'def subtract' in (repo / 'app.py').read_text()
    assert git(remote, 'rev-parse', 'refs/heads/main') == initial


def test_merge_failure_never_pushes(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    (repo / 'app.py').write_text('conflicting change\n')
    git(repo, 'add', 'app.py')
    git(repo, 'commit', '-m', 'conflict on base')
    with patch.object(gitutil, 'push') as push:
        with pytest.raises(gitutil.GitError):
            engine.accept_run(cfg, state)
        push.assert_not_called()
    assert State.load(cfg.state_path).run_branch == state.run_branch
    assert git(remote, 'rev-parse', 'refs/heads/main') == initial
