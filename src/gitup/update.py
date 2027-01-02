# -*- coding: utf-8  -*-
#
# Copyright (C) 2011-2018 Ben Kurtovic <ben.kurtovic@gmail.com>
# Released under the terms of the MIT License. See LICENSE for details.
import io
import logging
import os
import re
import shlex
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from glob import glob

from colorama import Fore, Style
from git import RemoteReference as RemoteRef, Repo, exc
from git.util import RemoteProgress

logger = logging.getLogger(__name__)

__all__ = ["update_bookmarks", "update_directories", "run_command"]

BOLD = Style.BRIGHT
BLUE = Fore.BLUE + BOLD
GREEN = Fore.GREEN + BOLD
RED = Fore.RED + BOLD
CYAN = Fore.CYAN + BOLD
YELLOW = Fore.YELLOW + BOLD
RESET = Style.RESET_ALL

INDENT1 = " " * 3
INDENT2 = " " * 7
ERROR = RED + "Error:" + RESET


def _get_jobs(args):
    """Return the configured job count (>= 1), defaulting to 1 (serial).

    ``args`` may be an argparse namespace without a ``jobs`` attribute
    (e.g. constructed by older callers/tests); that is treated as 1.
    Values below 1 are clamped to 1 here -- the CLI rejects them.
    """
    try:
        jobs = int(getattr(args, "jobs", 1) or 1)
    except (TypeError, ValueError):
        return 1
    return max(1, jobs)


# Per-worker stdout buffering for parallel execution. Workers never write
# to the real stdout: a routing proxy sends each thread's writes to that
# thread's buffer, and the dispatcher flushes whole buffers atomically.
_worker_state = threading.local()


class _RoutingStdout:
    """Proxy for sys.stdout routing writes to a per-thread buffer if set."""

    def __init__(self, real):
        self._real = real

    def write(self, data):
        buffer = getattr(_worker_state, "buffer", None)
        if buffer is not None:
            return buffer.write(data)
        return self._real.write(data)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        buffer = getattr(_worker_state, "buffer", None)
        if buffer is not None:
            return buffer.flush()
        return self._real.flush()

    def __getattr__(self, name):
        return getattr(self._real, name)


class _ProgressMonitor(RemoteProgress):
    """Displays relevant output during the fetching process."""

    def __init__(self):
        super(_ProgressMonitor, self).__init__()
        self._started = False

    def update(self, op_code, cur_count, max_count=None, message=""):
        """Called whenever progress changes. Overrides default behavior."""
        if op_code & (self.COMPRESSING | self.RECEIVING):
            cur_count = str(int(cur_count))
            if max_count:
                max_count = str(int(max_count))
            if op_code & self.BEGIN:
                print("\b, " if self._started else " (", end="")
                if not self._started:
                    self._started = True
            if op_code & self.END:
                end = ")"
            elif max_count:
                end = "\b" * (1 + len(cur_count) + len(max_count))
            else:
                end = "\b" * len(cur_count)
            if max_count:
                print("{0}/{1}".format(cur_count, max_count), end=end)
            else:
                print(str(cur_count), end=end)


def _fetch_remotes(remotes, prune, use_progress=True):
    """Fetch a list of remotes, displaying progress info along the way.

    With *use_progress* false (parallel mode), no _ProgressMonitor is
    created: its backspace-based inline updates would interleave between
    workers and corrupt buffered output.
    """

    def _get_name(ref):
        """Return the local name of a remote or tag reference."""
        return ref.remote_head if isinstance(ref, RemoteRef) else ref.name

    # TODO: missing branch deleted (via --prune):
    info = [
        ("NEW_HEAD", "new branch", "new branches"),
        ("NEW_TAG", "new tag", "new tags"),
        ("FAST_FORWARD", "branch update", "branch updates"),
    ]
    up_to_date = BLUE + "up to date" + RESET

    for remote in remotes:
        print(INDENT2, "Fetching", BOLD + remote.name, end="")

        if not remote.config_reader.has_option("fetch"):
            print(":", YELLOW + "skipped:", "no configured refspec.")
            continue

        try:
            progress = _ProgressMonitor() if use_progress else None
            results = remote.fetch(progress=progress, prune=prune)
        except exc.GitCommandError as err:
            # We should have to do this ourselves, but GitPython doesn't give
            # us a sensible way to get the raw stderr...
            msg = re.sub(r"\s+", " ", err.stderr).strip()
            msg = re.sub(r"^stderr: *'(fatal: *)?", "", msg).strip("'")
            if not msg:
                command = " ".join(shlex.quote(arg) for arg in err.command)
                msg = "{0} failed with status {1}.".format(command, err.status)
            elif not msg.endswith("."):
                msg += "."
            print(":", RED + "error:", msg)
            return
        except AssertionError:  # Seems to be the result of a bug in GitPython
            # This happens when git initiates an auto-gc during fetch:
            print(
                ":",
                RED + "error:",
                "something went wrong in GitPython,",
                "but the fetch might have been successful.",
            )
            return
        rlist = []
        for attr, singular, plural in info:
            names = [
                _get_name(res.ref) for res in results if res.flags & getattr(res, attr)
            ]
            if names:
                desc = singular if len(names) == 1 else plural
                colored = GREEN + desc + RESET
                rlist.append("{0} ({1})".format(colored, ", ".join(names)))
        print(":", (", ".join(rlist) if rlist else up_to_date) + ".")


def _update_branch(repo, branch, is_active=False):
    """Update a single branch."""
    print(INDENT2, "Updating", BOLD + branch.name, end=": ")
    upstream = branch.tracking_branch()
    if not upstream:
        print(YELLOW + "skipped:", "no upstream is tracked.")
        return
    try:
        branch.commit
    except ValueError:
        print(YELLOW + "skipped:", "branch has no revisions.")
        return
    try:
        upstream.commit
    except ValueError:
        print(YELLOW + "skipped:", "upstream does not exist.")
        return

    try:
        base = repo.git.merge_base(branch.commit, upstream.commit)
    except exc.GitCommandError as err:
        logger.debug(err)
        print(YELLOW + "skipped:", "can't find merge base with upstream.")
        return

    if repo.commit(base) == upstream.commit:
        print(BLUE + "up to date", end=".\n")
        return

    if is_active:
        try:
            repo.git.merge(upstream.name, ff_only=True)
            print(GREEN + "done", end=".\n")
        except exc.GitCommandError as err:
            msg = err.stderr
            if "local changes" in msg and "would be overwritten" in msg:
                print(YELLOW + "skipped:", "uncommitted changes.")
            else:
                print(YELLOW + "skipped:", "not possible to fast-forward.")
    else:
        status = repo.git.merge_base(
            branch.commit,
            upstream.commit,
            is_ancestor=True,
            with_extended_output=True,
            with_exceptions=False,
        )[0]
        if status != 0:
            print(YELLOW + "skipped:", "not possible to fast-forward.")
        else:
            repo.git.branch(branch.name, upstream.name, force=True)
            print(GREEN + "done", end=".\n")


def _update_repository(repo, repo_name, args):
    """Update a single git repository by fetching remotes and rebasing/merging.

    The specific actions depend on the arguments given. We will fetch all
    remotes if *args.current_only* is ``False``, or only the remote tracked by
    the current branch if ``True``. If *args.fetch_only* is ``False``, we will
    also update all fast-forwardable branches that are tracking valid
    upstreams. If *args.prune* is ``True``, remote-tracking branches that no
    longer exist on their remote after fetching will be deleted.
    """
    print(INDENT1, BOLD + repo_name + ":")

    try:
        active = repo.active_branch
    except TypeError:  # Happens when HEAD is detached
        active = None
    if args.current_only:
        if not active:
            print(
                INDENT2,
                ERROR,
                "--current-only doesn't make sense with a detached HEAD.",
            )
            return
        ref = active.tracking_branch()
        if not ref:
            print(INDENT2, ERROR, "no remote tracked by current branch.")
            return
        remotes = [repo.remotes[ref.remote_name]]
    else:
        remotes = repo.remotes

    if not remotes:
        print(INDENT2, ERROR, "no remotes configured to fetch.")
        return
    _fetch_remotes(remotes, args.prune, use_progress=_get_jobs(args) <= 1)

    if not args.fetch_only:
        for branch in sorted(repo.heads, key=lambda b: b.name):
            _update_branch(repo, branch, branch == active)


def _run_command(repo, repo_name, args):
    """Run an arbitrary shell command on the given repository."""
    print(INDENT1, BOLD + repo_name + ":")

    cmd = shlex.split(args.command)
    try:
        out = repo.git.execute(cmd, with_extended_output=True, with_exceptions=False)
    except exc.GitCommandNotFound as err:
        print(INDENT2, ERROR, err)
        return

    for line in out[1].splitlines() + out[2].splitlines():
        print(INDENT2, line)


def _collect_repos(base_path, args, seen=None):
    """Resolve *base_path* to (header_lines, sorted_entries) without running.

    *header_lines* are the lines the original _dispatch printed for this
    path (a comment, an error, or the "(N repos):" header). *entries* are
    ``(name, abspath)`` pairs sorted by name, as before. Separating
    collection from execution lets _dispatch_many collect every group up
    front, preserving the original print-then-run order within _execute
    while letting parallel workers span groups.

    When *seen* (a set of realpaths) is given -- parallel mode only --
    entries already in *seen* are dropped and the survivors are added, so
    a repository listed twice (or reached via overlapping paths) is only
    ever queued once and cannot be updated by two workers at the same
    time. The header count reflects the surviving entries, and a group
    whose entries were all duplicates produces no header at all.
    """

    def _collect(paths, max_depth):
        """Return all valid repo paths in the given paths, recursively."""
        if max_depth == 0:
            return []

        valid = []
        for path in paths:
            try:
                Repo(path)
                valid.append(path)
            except exc.InvalidGitRepositoryError:
                if not os.path.isdir(path):
                    continue
                children = [os.path.join(path, it) for it in os.listdir(path)]
                valid += _collect(children, max_depth - 1)
            except exc.NoSuchPathError:
                continue
        return valid

    def _get_basename(base, path):
        """Return a reasonable name for a repo path in the given base."""
        if path.startswith(base + os.path.sep):
            return path.split(base + os.path.sep, 1)[1]
        prefix = os.path.commonprefix([base, path])
        while not base.startswith(prefix + os.path.sep):
            old = prefix
            prefix = os.path.split(prefix)[0]
            if prefix == old:
                break  # Prevent infinite loop, but should be almost impossible
        return path.split(prefix + os.path.sep, 1)[1]

    base = os.path.expanduser(base_path)
    max_depth = args.max_depth
    if max_depth >= 0:
        max_depth += 1

    try:
        Repo(base)
        valid = [base]
    except exc.NoSuchPathError:
        if is_comment(base):
            comment = get_comment(base)
            lines = [CYAN + BOLD + comment] if comment else []
            return lines, []
        paths = glob(base)
        if not paths:
            return ["{0} {1} doesn't exist!".format(ERROR, BOLD + base)], []
        valid = _collect(paths, max_depth)
    except exc.InvalidGitRepositoryError:
        if not os.path.isdir(base) or args.max_depth == 0:
            return ["{0} {1} isn't a repository!".format(ERROR, BOLD + base)], []
        valid = _collect([base], max_depth)

    base = os.path.abspath(base)

    valid = [os.path.abspath(path) for path in valid]
    paths = sorted((_get_basename(base, path), path) for path in valid)

    if seen is not None:
        unique = []
        for name, path in paths:
            key = os.path.realpath(path)
            if key not in seen:
                seen.add(key)
                unique.append((name, path))
        if paths and not unique:
            return [], []
        paths = unique

    suffix = "" if len(paths) == 1 else "s"
    header = "{0} ({1} repo{2}):".format(BOLD + base, len(paths), suffix)
    return [header], paths


def _execute(events, callback, args):
    """Run *events* (``("header", line)`` / ``("job", (name, path))``).

    Serial (jobs == 1): headers printed and callbacks run inline, exactly
    as before, including _ProgressMonitor streaming.

    Parallel (jobs > 1): all jobs are submitted to a bounded
    ThreadPoolExecutor. Each worker buffers its own stdout (see
    _RoutingStdout), an exception in one worker is caught, appended to
    that repo's buffer, and never aborts siblings. The dispatcher then
    walks *events* in collection order -- headers in place, job blocks
    flushed atomically under a lock as soon as every earlier block has
    been flushed -- so output is deterministic (group order as given,
    repos sorted within a group) and never interleaved, even though
    workers may finish out of order.
    """
    jobs = _get_jobs(args)
    if jobs <= 1:
        for kind, payload in events:
            if kind == "header":
                print(payload)
            else:
                name, path = payload
                callback(Repo(path), name, args)
        return

    jobs_list = [payload for kind, payload in events if kind == "job"]
    lock = threading.Lock()
    real_stdout = sys.stdout

    def _worker(name, path):
        buffer = io.StringIO()
        _worker_state.buffer = buffer
        try:
            callback(Repo(path), name, args)
        except Exception as err:  # isolate: one repo must not abort siblings
            print(INDENT2, ERROR, "{0}: {1}".format(type(err).__name__, err))
        finally:
            _worker_state.buffer = None
        return buffer.getvalue()

    sys.stdout = _RoutingStdout(real_stdout)
    try:
        with ThreadPoolExecutor(max_workers=jobs) as executor:
            futures = iter(
                [executor.submit(_worker, name, path) for name, path in jobs_list]
            )
            for kind, payload in events:
                if kind == "header":
                    with lock:
                        print(payload)
                        real_stdout.flush()
                else:
                    text = next(futures).result()
                    if text:
                        with lock:
                            real_stdout.write(text)
                            real_stdout.flush()
    finally:
        sys.stdout = real_stdout


def _dispatch(base_path, callback, args):
    """Apply a callback function on each valid repo in the given path.

    Determine whether the directory is a git repo on its own, a directory of
    git repositories, a shell glob pattern, or something invalid. If the first,
    apply the callback on it; if the second or third, apply the callback on all
    repositories contained within; if the last, print an error.

    The given args are passed directly to the callback function after the repo.
    With ``args.jobs > 1`` the repos in this path run in parallel (bounded);
    see _execute. Public multi-path entry points go through _dispatch_many
    so parallelism spans paths/bookmarks, not just one directory.
    """
    _dispatch_many([base_path], callback, args)


def _dispatch_many(base_paths, callback, args):
    """Apply *callback* to every repo under each of *base_paths*.

    All paths are collected first, then executed (see _execute): serially
    in the original order when ``jobs == 1``, or by one bounded pool
    spanning every path when ``jobs > 1`` -- so bookmarks or arguments
    that are each a single repo still update concurrently. Parallel mode
    shares one *seen* set so each repository is queued at most once;
    serial mode passes none and runs each occurrence, as before.
    """
    seen = set() if _get_jobs(args) > 1 else None
    events = []
    for base_path in base_paths:
        lines, entries = _collect_repos(base_path, args, seen=seen)
        events += [("header", line) for line in lines]
        events += [("job", entry) for entry in entries]
    _execute(events, callback, args)


def is_comment(path):
    """Does the line start with a # symbol?"""
    return path.lstrip().startswith("#")


def get_comment(path):
    """Return the string minus the comment symbol."""
    return path.lstrip().lstrip("#").strip()


def update_bookmarks(bookmarks, args):
    """Loop through and update all bookmarks."""
    if not bookmarks:
        print("You don't have any bookmarks configured! Get help with 'gitup -h'.")
        return

    _dispatch_many(bookmarks, _update_repository, args)


def update_directories(paths, args):
    """Update a list of directories supplied by command arguments."""
    _dispatch_many(paths, _update_repository, args)


def run_command(paths, args):
    """Run an arbitrary shell command on all repos."""
    _dispatch_many(paths, _run_command, args)
