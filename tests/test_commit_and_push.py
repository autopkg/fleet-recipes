"""Regression tests for FleetImporter._commit_and_push idempotency.

Covers the "nothing to commit" case: when the package YAML/scripts generated
for a version already match what's in the GitOps repo, _commit_and_push must
return False (graceful no-op) instead of letting `git commit` exit non-zero and
surfacing as "GitOps workflow failed" (which trips failed-run alerting).

Unlike most modules these import the real FleetImporter, so they stub autopkglib
and run git against throwaway local repos. No network access.
"""

import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

# PyYAML's libyaml C-extension currently segfaults on import under Python 3.14+.
# FleetImporter imports yaml, so guard.
if sys.version_info >= (3, 14):
    sys.stderr.write(
        "ERROR: Python {}.{} is not supported for this test suite. "
        "Use Python 3.13.\n".format(sys.version_info.major, sys.version_info.minor)
    )
    sys.exit(1)

# Stub the autopkglib module so FleetImporter imports without AutoPkg installed.
if "autopkglib" not in sys.modules:
    _stub = types.ModuleType("autopkglib")

    class _Processor:
        def __init__(self):
            self.env = {}

        def output(self, msg):
            pass

    class _ProcessorError(Exception):
        pass

    _stub.Processor = _Processor
    _stub.ProcessorError = _ProcessorError
    sys.modules["autopkglib"] = _stub

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "FleetImporter"))

import FleetImporter  # noqa: E402


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


class TestCommitAndPushIdempotency(unittest.TestCase):
    """_commit_and_push returns False when there is nothing to commit."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)

        # Bare repo standing in for origin, so the push in the "changed" case
        # has somewhere to go without touching the network.
        self.remote = root / "remote.git"
        self.remote.mkdir()
        _git(self.remote, "init", "--bare", "-b", "main")

        # Working clone with the software + team YAML already committed.
        self.repo = root / "work"
        _git(root, "clone", str(self.remote), "work")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")
        # Don't inherit the developer's global commit.gpgsign — signing has no
        # key available in the test environment and is irrelevant here.
        _git(self.repo, "config", "commit.gpgsign", "false")

        self.software_dir = self.repo / "lib/macos/software"
        self.software_dir.mkdir(parents=True)
        self.pkg_yaml = self.software_dir / "testapp.yml"
        self.pkg_yaml.write_text("name: TestApp\nversion: 1.0.0\n")
        self.team_yaml = self.repo / "teams/workstations.yml"
        self.team_yaml.parent.mkdir(parents=True)
        self.team_yaml.write_text("software:\n  packages: []\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "seed")
        _git(self.repo, "push", "origin", "main")

        self.fi = FleetImporter.FleetImporter()
        # package_yaml_path is passed relative to the team YAML (leading ../),
        # matching how _create_software_package_yaml returns it.
        self.package_yaml_path = "../lib/macos/software/testapp.yml"

    def tearDown(self):
        self._tmp.cleanup()

    def test_returns_false_when_nothing_to_commit(self):
        result = self.fi._commit_and_push(
            str(self.repo),
            "autopkg/testapp-1.0.0",
            "TestApp",
            "1.0.0",
            self.package_yaml_path,
            self.team_yaml,
            github_token="ghp_example_token",
        )
        self.assertIs(result, False)
        # No commit should have been created beyond the seed.
        log = subprocess.run(
            ["git", "log", "--oneline"],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(len(log.stdout.strip().splitlines()), 1)

    def test_returns_true_and_pushes_when_there_is_a_change(self):
        # Simulate a new version: change the package YAML so the index is dirty.
        self.pkg_yaml.write_text("name: TestApp\nversion: 2.0.0\n")
        result = self.fi._commit_and_push(
            str(self.repo),
            "autopkg/testapp-2.0.0",
            "TestApp",
            "2.0.0",
            self.package_yaml_path,
            self.team_yaml,
            github_token="ghp_example_token",
        )
        self.assertIs(result, True)
        # The new branch was pushed to the (bare) remote.
        branches = subprocess.run(
            ["git", "branch", "--list", "autopkg/testapp-2.0.0"],
            cwd=self.remote,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("autopkg/testapp-2.0.0", branches.stdout)


if __name__ == "__main__":
    unittest.main()
