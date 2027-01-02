import argparse
import os
import subprocess
from unittest.mock import MagicMock

from git import Repo, exc

from gitup.update import _fetch_remotes, _update_repository


def _git(cwd, *args):
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def test_fetch_remotes_continues_after_git_command_error():
    bad = MagicMock()
    bad.name = "broken"
    bad.config_reader.has_option.return_value = True
    bad.fetch.side_effect = exc.GitCommandError(
        ["git", "fetch", "broken"], 128, stderr="fatal: repository not found"
    )

    good = MagicMock()
    good.name = "upstream"
    good.config_reader.has_option.return_value = True
    good.fetch.return_value = []

    _fetch_remotes([bad, good], prune=False)

    bad.fetch.assert_called_once()
    good.fetch.assert_called_once()


def test_fetch_remotes_continues_after_assertion_error():
    bad = MagicMock()
    bad.name = "flaky"
    bad.config_reader.has_option.return_value = True
    bad.fetch.side_effect = AssertionError("auto-gc")

    good = MagicMock()
    good.name = "upstream"
    good.config_reader.has_option.return_value = True
    good.fetch.return_value = []

    _fetch_remotes([bad, good], prune=False)

    bad.fetch.assert_called_once()
    good.fetch.assert_called_once()


def test_update_repository_fetches_remaining_remotes_after_error(tmp_path):
    upstream_bare = tmp_path / "upstream.git"
    _git(tmp_path, "init", "--bare", str(upstream_bare))

    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(upstream_bare), str(seed))
    (seed / "file.txt").write_text("v1\n")
    _git(seed, "add", "file.txt")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", "-u", "origin", "HEAD")

    local = tmp_path / "local"
    _git(tmp_path, "clone", str(upstream_bare), str(local))
    _git(local, "remote", "rename", "origin", "z_healthy")
    _git(local, "remote", "add", "a_broken", str(tmp_path / "does-not-exist.git"))

    (seed / "file.txt").write_text("v2\n")
    _git(seed, "add", "file.txt")
    _git(seed, "commit", "-m", "second")
    _git(seed, "push")

    args = argparse.Namespace(
        current_only=False, fetch_only=False, prune=False, dry_run=False
    )
    repo = Repo(str(local))
    _update_repository(repo, str(local), args)
    assert (local / "file.txt").read_text() == "v2\n"
    assert repo.head.commit.message.strip() == "second"
