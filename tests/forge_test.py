"""Offline test for slop_churner.forge with stub gh/glab binaries.

Run:  python3 tests/forge_test.py
"""
from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import slop_churner.forge as forge  # noqa: E402

OLD_PATH = os.environ.get("PATH", "")
GIT = shutil.which("git")


def make_stub(bin_dir: Path, name: str, body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXUSR)


def set_bin(bin_dir: Path) -> None:
    if not (bin_dir / "git").exists():
        (bin_dir / "git").symlink_to(GIT)
    os.environ["PATH"] = str(bin_dir)


def make_repo(root: Path) -> None:
    """Throwaway git repo to pass as the `repo` arg of create_pr."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(root), check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.email", "slop-churner@test"],
                   cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "slop-churner"],
                   cwd=str(root), check=True, capture_output=True)
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    subprocess.run(["git", "add", "-A"], cwd=str(root), check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True,
                   capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:example/repo.git"],
                   cwd=str(root), check=True, capture_output=True)


def clear_bin() -> None:
    os.environ["PATH"] = "/usr/bin:/bin"


def test_no_clis(tmp: Path) -> None:
    """check_forge and create_pr must not raise when no gh/glab exist."""
    empty = tmp / "empty"
    empty.mkdir()
    set_bin(empty)
    infos = forge.check_forge()
    assert [i.name for i in infos] == ["gh", "glab", "tgl"]
    for info in infos:
        assert not info.available and not info.authenticated
        assert info.detail == "not on PATH"
    r = forge.create_pr(tmp, "main", "feature", "t", "b")
    assert not r.ok and r.url == ""
    assert "no gh/glab/tgl CLI found on PATH" in r.error


def test_gh_success(tmp: Path) -> None:
    b = tmp / "gh_ok"
    repo = tmp / "repo_gh_ok"
    b.mkdir()
    make_stub(b, "gh", """
if [ "$1" = "auth" ] && [ "$2" = "status" ]; then
  echo "Logged in to github.com account (token gho_testtoken123)"; exit 0; fi
echo "Created pull request"
echo "https://github.com/x/y/pull/42"
exit 0
""")
    make_repo(repo)
    set_bin(b)
    infos = forge.check_forge()
    gh = infos[0]
    assert gh.name == "gh" and gh.available and gh.authenticated
    glab = infos[1]
    assert glab.name == "glab" and not glab.available

    r = forge.create_pr(repo, "main", "feature", "My title", "My body")
    assert r.ok, r.error
    assert r.url == "https://github.com/x/y/pull/42"
    assert "https://github.com/x/y/pull/42" in r.output
    assert r.error == ""


def test_gh_failure_includes_tail(tmp: Path) -> None:
    b = tmp / "gh_fail"
    repo = tmp / "repo_gh_fail"
    b.mkdir()
    make_stub(b, "gh", """
if [ "$1" = "auth" ] && [ "$2" = "status" ]; then
  echo "github.com: Not logged in" >&2; exit 1; fi
echo "no remote named 'origin'" >&2
exit 1
""")
    set_bin(b)
    infos = forge.check_forge()
    assert infos[0].available and not infos[0].authenticated
    assert "auth status failed" in infos[0].detail

    make_repo(repo)
    r = forge.create_pr(repo, "main", "feature", "t", "b")
    assert not r.ok and r.url == ""
    assert "no remote named 'origin'" in r.error


def test_glab_success(tmp: Path) -> None:
    b = tmp / "glab_ok"
    repo = tmp / "repo_glab_ok"
    b.mkdir()
    make_stub(b, "glab", """
if [ "$1" = "auth" ] && [ "$2" = "status" ]; then exit 0; fi
echo "Creating merge request for feature into main"
echo "Opened merge request !7"
echo "https://gitlab.com/example/repo/-/merge_requests/7"
exit 0
""")
    set_bin(b)
    infos = forge.check_forge()
    assert not infos[0].available          # no gh
    assert infos[1].available and infos[1].authenticated

    make_repo(repo)
    subprocess.run(["git", "remote", "set-url", "origin", "https://gitlab.com/example/repo.git"],
                   cwd=repo, check=True)
    r = forge.create_pr(repo, "main", "feature", "t", "b")
    assert r.ok, r.error
    assert r.url == "https://gitlab.com/example/repo/-/merge_requests/7"


def test_gh_preferred_over_glab(tmp: Path) -> None:
    b = tmp / "both"
    b.mkdir()
    make_stub(b, "gh", "echo https://github.com/example/repo/pull/1\n")
    make_stub(b, "glab", "echo https://gitlab.com/example/repo/-/merge_requests/2\n")
    set_bin(b)
    repo = tmp / "repo_both"
    make_repo(repo)
    r = forge.create_pr(repo, "main", "feature", "t", "b")
    assert r.ok and r.url.startswith("https://github.com/"), r


def test_gitlab_remote_uses_glab_even_when_gh_is_authenticated(tmp: Path) -> None:
    b = tmp / "gitlab_both"
    b.mkdir()
    make_stub(b, "gh", 'if [ "$1" = "auth" ]; then exit 0; fi\nexit 99\n')
    make_stub(b, "glab", "echo https://gitlab.com/example/repo/-/merge_requests/2\n")
    repo = tmp / "repo_gitlab_both"
    make_repo(repo)
    subprocess.run(["git", "remote", "set-url", "origin", "git@gitlab.com:example/repo.git"],
                   cwd=repo, check=True)
    set_bin(b)
    r = forge.create_pr(repo, "main", "feature", "t", "b")
    assert r.ok and r.url.startswith("https://gitlab.com/"), r


def test_tangled_remote_does_not_call_gh(tmp: Path) -> None:
    b = tmp / "tangled"
    b.mkdir()
    make_stub(b, "gh", "echo should-not-run >&2; exit 99\n")
    repo = tmp / "repo_tangled"
    make_repo(repo)
    subprocess.run(["git", "remote", "set-url", "origin",
                    "user@tangled.org:did:plc:example"], cwd=repo, check=True)
    set_bin(b)
    info = forge.check_forge(repo)
    assert len(info) == 1 and info[0].name == 'tgl' and not info[0].available, info
    r = forge.create_pr(repo, "main", "feature", "t", "b")
    assert not r.ok and "tgl is required" in r.error, r
    assert "tgl auth login" in r.error and not r.output, r


def test_push_url_determines_forge(tmp: Path) -> None:
    b = tmp / "push_url"
    b.mkdir()
    make_stub(b, "gh", "echo https://github.com/example/repo/pull/1\n")
    repo = tmp / "repo_push_url"
    make_repo(repo)
    subprocess.run(["git", "remote", "set-url", "--push", "origin",
                    "ssh://user@tangled.org/did:plc:example"], cwd=repo, check=True)
    set_bin(b)
    r = forge.create_pr(repo, "main", "feature", "t", "b")
    assert not r.ok and "tgl is required" in r.error, r


def test_tgl_success_with_did_and_legacy_remotes(tmp: Path) -> None:
    for i, (url, target) in enumerate([
        ('filip.lovich.us@tangled.org:did:plc:example', 'did:plc:example'),
        ('ssh://user@tangled.org/did:plc:example', 'did:plc:example'),
        ('https://tangled.org/did:plc:example', 'did:plc:example'),
        ('git@tangled.sh:alice.example/budget.git', 'alice.example/budget'),
    ]):
        os.environ['PATH'] = OLD_PATH
        b = tmp / f'tgl_{i}'
        b.mkdir()
        log = b / 'args'
        make_stub(b, 'tgl', f'''
if [ "$1" = auth ]; then echo 'Logged in'; exit 0; fi
printf '%s\\n' "$PWD" "$@" > {shlex.quote(str(log))}
echo 'See it at: https://tangled.org/did:plc:example/pulls/42 (indexing)'
''')
        make_stub(b, 'gh', 'exit 99\n')
        repo = tmp / f'repo_tgl_{i}'
        make_repo(repo)
        subprocess.run(['git', 'remote', 'set-url', 'origin', url], cwd=repo, check=True)
        set_bin(b)
        info = forge.check_forge()[2]
        assert info.name == 'tgl' and info.available and info.authenticated, info
        selected = forge.check_forge(repo)
        assert len(selected) == 1 and selected[0].name == 'tgl' and selected[0].authenticated, selected
        r = forge.create_pr(repo, 'main', 'slop-churner/run-31', 'A title', 'A body')
        assert r.ok and r.url == 'https://tangled.org/did:plc:example/pulls/42', r
        assert log.read_text().splitlines() == [
            str(repo), 'pr', 'create', '--repo', target, '--base', 'main',
            '--head', 'slop-churner/run-31', '--title', 'A title', '--body', 'A body',
        ]
        assert subprocess.check_output(['git', 'branch', '--show-current'], cwd=repo, text=True).strip() == 'main'


def test_tgl_failure_and_missing_url(tmp: Path) -> None:
    b = tmp / 'tgl_fail'
    b.mkdir()
    repo = tmp / 'repo_tgl_fail'
    make_repo(repo)
    subprocess.run(['git', 'remote', 'set-url', 'origin', 'git@tangled.org:did:plc:example'],
                   cwd=repo, check=True)
    make_stub(b, 'tgl', 'echo "not logged in" >&2; exit 1\n')
    set_bin(b)
    r = forge.create_pr(repo, 'main', 'feature', 'title', 'body')
    assert not r.ok and 'not logged in' in r.error and 'tgl auth login' in r.error, r
    make_stub(b, 'tgl', 'echo "no URL returned"\n')
    r = forge.create_pr(repo, 'main', 'feature', 'title', 'body')
    assert not r.ok and 'no PR/MR URL' in r.error, r


def test_timeout_never_raises(tmp: Path) -> None:
    b = tmp / "slow"
    b.mkdir()
    make_stub(b, "gh", "while :; do :; done\n")
    repo = tmp / "repo_timeout"
    make_repo(repo)
    set_bin(b)
    old_auth, old_pr = forge.AUTH_TIMEOUT, forge.PR_TIMEOUT
    forge.AUTH_TIMEOUT = 1
    forge.PR_TIMEOUT = 1
    try:
        info = forge.check_forge()[0]
        assert info.available and not info.authenticated
        r = forge.create_pr(repo, "main", "feature", "t", "b")
        assert not r.ok and "timed out" in r.error
    finally:
        forge.AUTH_TIMEOUT, forge.PR_TIMEOUT = old_auth, old_pr


def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        for fn in (test_no_clis, test_gh_success, test_gh_failure_includes_tail,
                   test_glab_success, test_gh_preferred_over_glab,
                   test_gitlab_remote_uses_glab_even_when_gh_is_authenticated,
                   test_tangled_remote_does_not_call_gh, test_push_url_determines_forge,
                   test_tgl_success_with_did_and_legacy_remotes, test_tgl_failure_and_missing_url,
                   test_timeout_never_raises):
            fn(tmp)
            os.environ["PATH"] = OLD_PATH  # restore so later tests find git etc.
            print(f"ok: {fn.__name__}")
    print("forge test: all tests passed")


if __name__ == "__main__":
    try:
        main()
    finally:
        os.environ["PATH"] = OLD_PATH
