"""Exercise recursive discovery without contacting remotes."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from git import Repo

from gitup.cli import _build_parser
from gitup.update import _dispatch


class ExcludeTest(unittest.TestCase):
    def test_exclude_subdirectories(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for path in ("keep", "cache/repo", "nested/vendor", "cache-old"):
                Repo.init(root / path).close()

            def discover(base, *options):
                found = []
                args = _build_parser().parse_args(list(options))
                _dispatch(str(base), lambda repo, name, args: found.append(name), args)
                return sorted(found)

            self.assertEqual(len(discover(root)), 4)
            self.assertEqual(
                discover(root, "-x", "cache", "--exclude", "vendor"),
                ["cache-old", "keep"],
            )
            self.assertEqual(len(discover(root / "nested/vendor", "-x", "vendor")), 1)
