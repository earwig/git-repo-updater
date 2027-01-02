# -*- coding: utf-8  -*-
#
# Copyright (C) 2011-2018 Ben Kurtovic <ben.kurtovic@gmail.com>
# Released under the terms of the MIT License. See LICENSE for details.

import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from gitup import update
from gitup.cli import _build_parser


def _args(*argv):
    return _build_parser().parse_args(list(argv))


def _make_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", str(path)], check=True, stdout=subprocess.DEVNULL
    )
    return str(path)


@pytest.fixture
def parent(tmp_path):
    """A directory containing repos a, b, c (created out of order)."""
    base = tmp_path / "repos"
    base.mkdir()
    for name in ("c", "a", "b"):
        _make_repo(base / name)
    return base


# --- CLI parsing -------------------------------------------------------


def test_jobs_defaults_to_one():
    assert _args().jobs == 1


@pytest.mark.parametrize("argv", [["-j", "4"], ["--jobs", "4"], ["-j4"], ["--jobs=4"]])
def test_jobs_parsing(argv):
    assert _args(*argv).jobs == 4


@pytest.mark.parametrize(
    "argv", [["-j", "0"], ["-j", "-1"], ["--jobs=0"], ["--jobs=-1"], ["-j", "abc"]]
)
def test_jobs_rejects_invalid_values(argv):
    with pytest.raises(SystemExit) as excinfo:
        _args(*argv)
    assert excinfo.value.code == 2


# --- concurrency --------------------------------------------------------


def test_bookmarks_run_concurrently_across_paths(parent, monkeypatch):
    """Three single-repo bookmarks must be in flight at the same time.

    The barrier only releases if all three workers run simultaneously;
    a serial (or per-directory-group) implementation would time out,
    proving parallelism spans paths, not just one directory.
    """
    args = _args("-j", "3")
    paths = [str(parent / name) for name in ("a", "b", "c")]
    barrier = threading.Barrier(3, timeout=10)

    def callback(repo, name, _args):
        barrier.wait()
        print("done {0}".format(name))

    monkeypatch.setattr(update, "_update_repository", callback)
    update.update_bookmarks(paths, args)


def test_parallel_output_is_contiguous_and_sorted(parent, capsys):
    """Workers finish out of order; flushed blocks must not interleave
    and must appear in sorted (collection) order."""
    args = _args("-j", "3")
    delays = {"a": 0.06, "b": 0.03, "c": 0.0}

    def callback(repo, name, _args):
        print("repo {0}".format(name))
        for i in range(5):
            print("  {0}-{1}".format(name, i))
            time.sleep(delays[name] / 5)

    update._dispatch_many([str(parent)], callback, args)
    out = capsys.readouterr().out
    assert "\b" not in out
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    # Header line first, then each repo's 6 lines as one contiguous block.
    assert lines[0].endswith("(3 repos):")
    blocks = [lines[1:7], lines[7:13], lines[13:19]]
    assert len(lines) == 19
    for name, block in zip(("a", "b", "c"), blocks):
        expected = ["repo {0}".format(name)] + [
            "{0}-{1}".format(name, i) for i in range(5)
        ]
        assert block == expected


def test_error_in_one_repo_does_not_abort_siblings(parent, capsys):
    args = _args("-j", "3")

    def callback(repo, name, _args):
        print("repo {0}".format(name))
        if name == "b":
            raise AssertionError("boom")

    # Must not propagate.
    update._dispatch_many([str(parent)], callback, args)
    out = capsys.readouterr().out
    assert "repo a" in out
    assert "repo c" in out
    assert "repo b" in out
    assert "AssertionError: boom" in out
    # Order preserved despite b failing.
    assert out.index("repo a") < out.index("repo b") < out.index("repo c")


def test_default_jobs_one_is_serial_and_unchanged(parent, capsys, monkeypatch):
    """No `jobs` attribute (old callers) => serial, no ThreadPoolExecutor."""

    def boom(*a, **k):
        raise AssertionError("ThreadPoolExecutor used in serial mode")

    monkeypatch.setattr(update, "ThreadPoolExecutor", boom)
    args = SimpleNamespace(max_depth=3)  # deliberately no .jobs
    calls = []

    def callback(repo, name, _args):
        calls.append(name)
        print("repo {0}".format(name))

    update._dispatch_many([str(parent)], callback, args)
    assert calls == ["a", "b", "c"]
    out = capsys.readouterr().out
    assert out.index("repo a") < out.index("repo b") < out.index("repo c")


# --- progress monitor ----------------------------------------------------


class _FakeConfigReader:
    def has_option(self, _name):
        return True


class _FakeRemote:
    name = "origin"
    config_reader = _FakeConfigReader()

    def __init__(self):
        self.progress = "unset"

    def fetch(self, progress=None, prune=False):
        self.progress = progress
        return []


def test_progress_monitor_disabled_when_requested(capsys):
    remote = _FakeRemote()
    update._fetch_remotes([remote], prune=False, use_progress=False)
    assert remote.progress is None
    assert "\b" not in capsys.readouterr().out


def test_progress_monitor_used_by_default(capsys):
    remote = _FakeRemote()
    update._fetch_remotes([remote], prune=False)
    assert isinstance(remote.progress, update._ProgressMonitor)


# --- end-to-end with real repos -------------------------------------------


def test_parallel_update_real_repos(parent, capsys):
    args = _args("-j", "2", "-f")
    update.update_directories([str(parent)], args)
    out = capsys.readouterr().out
    assert "\b" not in out
    for name in ("a", "b", "c"):
        assert "{0}:".format(name) in out
    # Empty repos have no remotes; that existing error path still runs.
    assert out.count("no remotes configured to fetch.") == 3


def test_parallel_run_command(parent, capsys):
    args = _args("-j", "2", "--exec", "echo hello-from-command")
    update.run_command([str(parent)], args)
    out = capsys.readouterr().out
    assert out.count("hello-from-command") == 3
    for name in ("a", "b", "c"):
        assert "{0}:".format(name) in out


# --- deduplication (parallel mode only) ------------------------------------


def test_parallel_dedupes_repos_across_overlapping_paths(parent, capsys):
    """parent, parent/a, parent again: each repo runs exactly once, and
    fully-duplicate groups emit no header."""
    args = _args("-j", "3")
    calls = []
    lock = threading.Lock()

    def callback(repo, name, _args):
        with lock:
            calls.append(name)
        print("repo {0}".format(name))

    update._dispatch_many([str(parent), str(parent / "a"), str(parent)], callback, args)
    assert sorted(calls) == ["a", "b", "c"]
    out = capsys.readouterr().out
    assert out.count("(3 repos):") == 1
    assert "(0 repos)" not in out
    for name in ("a", "b", "c"):
        assert out.count("repo {0}".format(name)) == 1


def test_parallel_dedup_header_counts_survivors(parent, capsys):
    """a first, then parent: the second header counts only b and c."""
    args = _args("-j", "3")

    def callback(repo, name, _args):
        print("repo {0}".format(name))

    update._dispatch_many([str(parent / "a"), str(parent)], callback, args)
    out = capsys.readouterr().out
    assert out.count("(1 repo):") == 1
    assert out.count("(2 repos):") == 1
    for name in ("a", "b", "c"):
        assert out.count("repo {0}".format(name)) == 1


def test_parallel_dedupes_duplicate_bookmarks(parent, monkeypatch):
    args = _args("-j", "2")
    calls = []

    def callback(repo, name, _args):
        calls.append(name)

    monkeypatch.setattr(update, "_update_repository", callback)
    update.update_bookmarks(
        [str(parent / "a"), str(parent / "b"), str(parent / "a")], args
    )
    assert sorted(calls) == ["a", "b"]


def test_serial_runs_duplicate_occurrences(parent):
    """Serial mode preserves the original per-occurrence behavior."""
    args = _args()
    calls = []

    def callback(repo, name, _args):
        calls.append(name)

    update._dispatch_many([str(parent / "a"), str(parent / "a")], callback, args)
    assert calls == ["a", "a"]
