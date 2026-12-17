"""Acceptance publishes a review branch and never changes either base ref."""
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import engine, forge, gitutil, planner, runner  # noqa: E402
from slop_churner.config import Config  # noqa: E402
from slop_churner.errors import SlopChurnerError  # noqa: E402
from slop_churner.state import State  # noqa: E402
from tests.smoke import StubAgent, make_repo  # noqa: E402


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

    def run(pr=True):
        cfg = Config(repo=repo, base_branch='main', pr_enabled=pr)
        with patch.object(planner, 'run_agent', StubAgent()), \
             patch.object(runner, 'run_agent', StubAgent()), \
             patch.object(runner, 'run_tests', return_value=runner.StageResult(True, 'ok', 0)), \
             patch.object(forge, 'create_pr') as create:
            report = engine.run(cfg, 'add subtract')
            create.assert_not_called()
        assert report.all_done
        state = State.load(cfg.state_path)
        assert state and state.run_branch
        assert git(remote, 'for-each-ref', '--format=%(refname)', 'refs/heads') == 'refs/heads/main'
        assert git(remote, 'rev-parse', 'refs/heads/main') == initial
        return cfg, state

    return repo, remote, initial, run


def test_default_acceptance_opens_pr_without_merging(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    branch = state.run_branch
    seen = []

    def create_pr(repo, base, head, title, body):
        assert git(remote, 'rev-parse', 'refs/heads/main') == initial
        assert git(repo, 'rev-parse', 'main') == initial
        assert 'def subtract' in git(remote, 'show', f'{head}:app.py')
        assert State.load(cfg.state_path).run_branch == branch
        return forge.PRResult(True, 'https://example.com/pr/1', '', '')

    # Later CLI acceptance also honors the stored default PR preference.
    cfg = Config(repo=repo, base_branch='main')
    state = State.load(cfg.state_path)
    with patch.object(forge, 'create_pr', side_effect=create_pr) as create:
        url = engine.accept_run(cfg, state, sink=lambda name, data: seen.append((name, data)))
    create.assert_called_once()
    assert create.call_args.kwargs['head'] == branch
    assert url == 'https://example.com/pr/1'
    assert any(name == 'pr_created' and data['ok'] for name, data in seen)
    assert 'def subtract' not in (repo / 'app.py').read_text()
    assert gitutil.branch_exists(repo, branch)
    saved = State.load(cfg.state_path)
    assert saved.run_branch is None and saved.accepted_branch == branch and saved.pr_url == url
    assert git(repo, 'rev-parse', 'main') == git(remote, 'rev-parse', 'main') == initial


def test_explicit_no_pr_only_pushes_run_branch(staged):
    repo, remote, initial, run = staged
    cfg, state = run(pr=False)
    branch = state.run_branch
    with patch.object(forge, 'create_pr') as create:
        engine.accept_run(cfg, state)
        create.assert_not_called()
    assert git(remote, 'rev-parse', branch) == git(repo, 'rev-parse', branch)
    assert git(repo, 'rev-parse', 'main') == git(remote, 'rev-parse', 'main') == initial


def test_rejection_never_pushes(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    engine.reject_run(cfg, state)
    assert git(remote, 'rev-parse', 'main') == initial
    assert git(remote, 'for-each-ref', '--format=%(refname)', 'refs/heads') == 'refs/heads/main'


def test_push_failure_keeps_acceptance_pending(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    branch = state.run_branch
    hook = remote / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\necho "push rejected for test" >&2\nexit 1\n')
    hook.chmod(0o755)
    with patch.object(forge, 'create_pr') as create:
        with pytest.raises(SlopChurnerError, match='push rejected for test'):
            engine.accept_run(cfg, state)
        create.assert_not_called()
    assert State.load(cfg.state_path).run_branch == branch
    assert git(repo, 'rev-parse', 'main') == git(remote, 'rev-parse', 'main') == initial


@pytest.mark.parametrize('failure', [forge.PRResult(False, '', '', 'authentication failed'), RuntimeError('forge error')])
def test_pr_failure_is_retryable_and_never_merges(staged, failure):
    repo, remote, initial, run = staged
    cfg, state = run()
    branch = state.run_branch
    opts = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
    with patch.object(forge, 'create_pr', **opts):
        with pytest.raises(SlopChurnerError, match='PR creation failed'):
            engine.accept_run(cfg, state)
    assert State.load(cfg.state_path).run_branch == branch
    assert git(repo, 'rev-parse', 'main') == git(remote, 'rev-parse', 'main') == initial
    with patch.object(forge, 'create_pr', return_value=forge.PRResult(True, 'https://example.com/pr/2', '', '')):
        assert engine.accept_run(cfg, state) == 'https://example.com/pr/2'
    assert State.load(cfg.state_path).run_branch is None
    assert git(repo, 'rev-parse', 'main') == initial


def test_acceptance_preserves_dirty_base_checkout(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    dirty = 'uncommitted local changes\n'
    (repo / 'app.py').write_text(dirty)
    with patch.object(forge, 'create_pr', return_value=forge.PRResult(True, 'https://example.com/pr/3', '', '')):
        engine.accept_run(cfg, state)
    assert (repo / 'app.py').read_text() == dirty
    assert git(repo, 'rev-parse', 'main') == git(remote, 'rev-parse', 'main') == initial


def test_no_remote_keeps_reviewed_work_local(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    branch = state.run_branch
    git(repo, 'remote', 'remove', 'origin')
    with patch.object(forge, 'create_pr') as create:
        assert engine.accept_run(cfg, state) is None
        create.assert_not_called()
    assert State.load(cfg.state_path).accepted_branch == branch
    assert gitutil.branch_exists(repo, branch)
    assert git(repo, 'rev-parse', 'main') == initial


def test_base_branch_cannot_be_published_as_run(staged):
    repo, remote, initial, run = staged
    cfg, state = run()
    state.run_branch = 'main'
    with patch.object(gitutil, 'push') as push:
        with pytest.raises(SlopChurnerError, match='refusing to publish the base'):
            engine.accept_run(cfg, state)
        push.assert_not_called()


def test_web_accept_can_retry_without_pr(staged, tmp_path):
    from slop_churner.web import Handler, ServerContext

    repo, remote, initial, run = staged
    cfg, state = run()
    ctx = ServerContext(tmp_path / 'web.db')
    try:
        rid = ctx.store.create_run(str(repo), state.prompt,
                                   {'repo': str(repo), 'base': 'main', 'pr_enabled': True})
        branch = gitutil.run_branch_name(rid)
        git(repo, 'branch', branch, state.run_branch)
        state.run_branch = branch
        state.save(cfg.state_path)
        ctx.store.set_run_status(rid, 'awaiting_acceptance')
        handler = Handler.__new__(Handler)
        handler.ctx = ctx
        handler._json = Mock()
        handler._body = Mock(return_value={})
        with patch.object(forge, 'create_pr', return_value=forge.PRResult(False, '', '', 'unsupported forge')):
            handler._accept_run(rid)
        assert handler._json.call_args.args[0] == 409
        assert ctx.store.get_run(rid)['status'] == 'awaiting_acceptance'

        handler._body.return_value = {'pr_enabled': 'false'}
        with patch.object(gitutil, 'push') as push:
            handler._accept_run(rid)
            push.assert_not_called()
        assert handler._json.call_args.args[0] == 400

        handler._body.return_value = {'pr_enabled': False}
        with patch.object(forge, 'create_pr') as create:
            handler._accept_run(rid)
            create.assert_not_called()
        assert handler._json.call_args.args == (200, {'ok': True, 'status': 'accepted', 'pr_url': None})
        assert ctx.store.get_run(rid)['status'] == 'accepted'
        assert State.load(cfg.state_path).accepted_branch == branch
        assert git(remote, 'rev-parse', branch) == git(repo, 'rev-parse', branch)
        assert git(repo, 'rev-parse', 'main') == git(remote, 'rev-parse', 'main') == initial
    finally:
        ctx.store.close()


if __name__ == "__main__":
    # pytest-native (fixtures like `provider`/`staged`, `monkeypatch`): see
    # tests/isolation_test.py for why running this file hands it to pytest.
    raise SystemExit(pytest.main([__file__, "-q"]))
