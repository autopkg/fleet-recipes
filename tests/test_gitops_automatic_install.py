#!/usr/bin/env python3
"""
Tests for automatic_install and setup_experience in GitOps mode.

Fleet's GitOps package format has no automatic_install key. Its
setup_experience key only installs software on new Macs during setup. So:

  automatic_install  -> an install policy ("[Install software] <title> (pkg)")
                        that installs the package on Macs that don't have it,
                        like the one Fleet creates itself in direct mode
  setup_experience   -> setup_experience: true on the fleet YAML entry

Also covers label scoping on the fleet YAML entry (labels_include_all).

These tests run the real GitOps workflow with S3, git and GitHub stubbed out,
and read the YAML it would have committed.
"""

import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

if sys.version_info >= (3, 14):
    sys.stderr.write(
        "ERROR: Python {}.{} is not supported for this test suite. "
        "Use Python 3.13 (see .python-version).\n".format(
            sys.version_info.major, sys.version_info.minor
        )
    )
    sys.exit(1)

import yaml  # noqa: E402

if "autopkglib" not in sys.modules:
    _stub = types.ModuleType("autopkglib")

    class _Processor:
        def __init__(self):
            self.env = {}

        def output(self, msg, verbose_level=1):
            pass

    class _ProcessorError(Exception):
        pass

    _stub.Processor = _Processor
    _stub.ProcessorError = _ProcessorError
    sys.modules["autopkglib"] = _stub

# GitOps mode imports boto3 when it starts; S3 is stubbed out below.
if "boto3" not in sys.modules:
    sys.modules["boto3"] = types.ModuleType("boto3")
    _botocore = types.ModuleType("botocore")
    _exceptions = types.ModuleType("botocore.exceptions")
    _exceptions.ClientError = type("ClientError", (Exception,), {})
    _exceptions.NoCredentialsError = type("NoCredentialsError", (Exception,), {})
    _botocore.exceptions = _exceptions
    sys.modules["botocore"] = _botocore
    sys.modules["botocore.exceptions"] = _exceptions

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "FleetImporter"))

import FleetImporter  # noqa: E402

FLEET_YAML = "fleets/workstations.yml"
POLICIES = "platforms/macos/policies"
HASH = "a" * 64


class GitOpsRun(unittest.TestCase):
    """Runs the GitOps workflow; the test classes below share it."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.pkg = self.work / "Example-1.2.pkg"
        self.pkg.write_bytes(b"pkg")

    def tearDown(self):
        shutil.rmtree(self.work, ignore_errors=True)

    def _run(self, fleet_yaml=None, bundle_id="com.example.app", **env):
        """Run the GitOps workflow and return what it committed.

        Returns (files, staged, messages): files maps repo-relative paths to
        their parsed YAML at commit time, staged is the list of paths passed
        to git add.
        """
        fi = FleetImporter.FleetImporter()
        messages = []
        fi.output = lambda msg, verbose_level=1: messages.append(msg)
        fi.env = {
            "gitops_mode": True,
            "pkg_path": str(self.pkg),
            "software_title": "Example App",
            "version": "1.2",
            "aws_s3_bucket": "bucket",
            "aws_cloudfront_domain": "cdn.example.com",
            "gitops_repo_url": "https://github.com/example/gitops.git",
            "github_token": "token",
            "self_service": False,
            **env,
        }
        for name, flags in fi.input_variables.items():
            if "default" in flags and name not in fi.env:
                fi.env[name] = flags["default"]

        repo = Path(tempfile.mkdtemp(dir=self.work))
        (repo / "fleets").mkdir()
        (repo / FLEET_YAML).write_text(yaml.safe_dump(fleet_yaml or {"name": "W"}))

        committed = {}
        real_run = FleetImporter.subprocess.run

        def run(cmd, *args, **kwargs):
            """Record git commands; snapshot the repo at `git add`."""
            if cmd[:2] == ["git", "add"]:
                committed["staged"] = cmd[2:]
                committed["files"] = {
                    str(p.relative_to(repo)): yaml.safe_load(p.read_text())
                    for p in repo.rglob("*.yml")
                }
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        FleetImporter.subprocess.run = run
        self.addCleanup(setattr, FleetImporter.subprocess, "run", real_run)

        fi._clone_gitops_repo = lambda *a: str(repo)
        fi._remote_branch_exists = lambda *a: False
        fi._extract_icon_from_pkg = lambda *a: None
        fi._upload_to_s3 = lambda *a: ("Example App/Example-1.2.pkg", True, False)
        fi._calculate_file_sha256 = lambda *a: HASH
        fi._extract_bundle_id_from_pkg = lambda *a: bundle_id
        fi._create_pull_request = lambda *a: "https://github.com/example/gitops/pull/1"

        fi._run_gitops_workflow()
        return committed["files"], committed["staged"], "\n".join(messages)

    @staticmethod
    def _entry(files):
        (entry,) = files[FLEET_YAML]["software"]["packages"]
        return entry


class TestGitOpsAutomaticInstall(GitOpsRun):
    def test_automatic_install_writes_an_install_policy(self):
        files, staged, _ = self._run(automatic_install=True)
        path = f"{POLICIES}/example-app-install.yml"
        self.assertEqual(
            files[path],
            [
                {
                    "name": "[Install software] Example App (pkg)",
                    "query": "SELECT 1 FROM apps WHERE bundle_identifier = 'com.example.app';",
                    "description": (
                        "Policy triggers automatic install of Example App on each "
                        "host that's missing this software. Managed by AutoPkg."
                    ),
                    "resolution": "This device will automatically install Example App",
                    "platform": "darwin",
                    "critical": False,
                    "install_software": {"hash_sha256": HASH},
                }
            ],
        )
        self.assertIn({"path": f"../{path}"}, files[FLEET_YAML]["policies"])
        self.assertIn(path, staged)

    def test_automatic_install_no_longer_means_setup_experience(self):
        files, _, _ = self._run(automatic_install=True)
        self.assertNotIn("setup_experience", self._entry(files))

    def test_setup_experience_sets_the_yaml_key(self):
        files, staged, _ = self._run(setup_experience=True)
        self.assertIs(self._entry(files)["setup_experience"], True)
        self.assertNotIn("policies", files[FLEET_YAML])
        self.assertEqual(len(staged), 2)

    def test_both_together(self):
        files, _, _ = self._run(automatic_install=True, setup_experience=True)
        self.assertIs(self._entry(files)["setup_experience"], True)
        self.assertEqual(
            files[FLEET_YAML]["policies"],
            [{"path": f"../{POLICIES}/example-app-install.yml"}],
        )

    def test_with_automatic_update_both_policies_are_added(self):
        files, staged, _ = self._run(automatic_install=True, automatic_update=True)
        self.assertEqual(
            files[FLEET_YAML]["policies"],
            [
                {"path": f"../{POLICIES}/example-app-install.yml"},
                {"path": f"../{POLICIES}/example-app.yml"},
            ],
        )
        self.assertIn(f"{POLICIES}/example-app.yml", staged)
        self.assertIn(f"{POLICIES}/example-app-install.yml", staged)

    def test_off_by_default(self):
        files, staged, _ = self._run()
        self.assertNotIn("setup_experience", self._entry(files))
        self.assertNotIn("policies", files[FLEET_YAML])
        self.assertEqual(len(staged), 2)

    def test_rerun_does_not_duplicate_the_policy(self):
        path = f"../{POLICIES}/example-app-install.yml"
        files, _, _ = self._run(
            fleet_yaml={"name": "W", "policies": [{"path": path}]},
            automatic_install=True,
        )
        self.assertEqual(files[FLEET_YAML]["policies"], [{"path": path}])

    def test_existing_setup_experience_is_kept(self):
        """Older FleetImporter wrote setup_experience for automatic_install.

        Leaving it in place means upgrading doesn't silently stop installing
        the app during setup; removing it is a one-line edit in the repo.
        """
        pkg_ref = "../platforms/macos/software/example-app.yml"
        existing = {
            "name": "W",
            "software": {
                "packages": [
                    {"path": pkg_ref, "self_service": False, "setup_experience": True}
                ]
            },
        }
        files, _, _ = self._run(fleet_yaml=existing, automatic_install=True)
        self.assertEqual(self._entry(files)["path"], pkg_ref)
        self.assertIs(self._entry(files)["setup_experience"], True)

    def test_empty_software_section(self):
        """A bare `software:` or `packages:` key parses as None."""
        for existing in (
            {"name": "W", "software": None},
            {"software": {"packages": None}},
        ):
            with self.subTest(existing=existing):
                files, _, _ = self._run(fleet_yaml=existing, automatic_install=True)
                self.assertEqual(self._entry(files)["self_service"], False)
                self.assertEqual(len(files[FLEET_YAML]["policies"]), 1)

    def test_quotes_in_bundle_id_are_escaped(self):
        files, _, _ = self._run(bundle_id="com.o'brien.app", automatic_install=True)
        (policy,) = files[f"{POLICIES}/example-app-install.yml"]
        self.assertEqual(
            policy["query"],
            "SELECT 1 FROM apps WHERE bundle_identifier = 'com.o''brien.app';",
        )

    def test_no_bundle_id_skips_the_policy_with_a_warning(self):
        files, staged, messages = self._run(bundle_id=None, automatic_install=True)
        self.assertNotIn(f"{POLICIES}/example-app-install.yml", files)
        self.assertNotIn("policies", files[FLEET_YAML])
        self.assertEqual(len(staged), 2)
        self.assertIn("Skipping the install policy", messages)


class TestDirectModeSetupExperience(unittest.TestCase):
    """Direct mode can't set setup_experience safely, so it says so."""

    def test_direct_mode_warns(self):
        fi = FleetImporter.FleetImporter()
        messages = []
        fi.output = lambda msg, verbose_level=1: messages.append(msg)
        fi.env = {
            "pkg_path": __file__,
            "software_title": "Example App",
            "version": "1.2",
            "fleet_api_base": "https://fleet.example.com",
            "fleet_api_token": "token",
            "fleet_id": 0,
            "self_service": False,
            "setup_experience": True,
        }
        for name, flags in fi.input_variables.items():
            if "default" in flags and name not in fi.env:
                fi.env[name] = flags["default"]

        class StopBeforeFleet(Exception):
            pass

        # The warning comes before the first Fleet API call.
        def stop(*args):
            raise StopBeforeFleet

        fi._get_fleet_version = stop
        with self.assertRaises(StopBeforeFleet):
            fi._run_direct_upload_workflow()
        self.assertIn("setup_experience only works in GitOps mode", "\n".join(messages))

    def test_no_warning_when_off(self):
        fi = FleetImporter.FleetImporter()
        messages = []
        fi.output = lambda msg, verbose_level=1: messages.append(msg)
        fi.env = {
            "pkg_path": __file__,
            "software_title": "Example App",
            "version": "1.2",
            "fleet_api_base": "https://fleet.example.com",
            "fleet_api_token": "token",
            "fleet_id": 0,
            "self_service": False,
        }
        for name, flags in fi.input_variables.items():
            if "default" in flags and name not in fi.env:
                fi.env[name] = flags["default"]

        def stop(*args):
            raise RuntimeError

        fi._get_fleet_version = stop
        with self.assertRaises(RuntimeError):
            fi._run_direct_upload_workflow()
        self.assertNotIn("setup_experience", "\n".join(messages))


class TestGitOpsLabels(GitOpsRun):
    """Label scoping on the fleet YAML entry."""

    PKG_REF = "../platforms/macos/software/example-app.yml"

    def _existing(self, **labels):
        return {
            "name": "W",
            "software": {
                "packages": [{"path": self.PKG_REF, "self_service": False, **labels}]
            },
        }

    def test_labels_include_all_is_written(self):
        files, _, _ = self._run(labels_include_all=["Engineering", "Apple silicon"])
        self.assertEqual(
            self._entry(files)["labels_include_all"], ["Engineering", "Apple silicon"]
        )

    def test_switching_label_kind_drops_the_old_key(self):
        """Fleet rejects an entry with two kinds of label list."""
        for old in ("labels_include_any", "labels_exclude_any"):
            with self.subTest(old=old):
                files, _, _ = self._run(
                    fleet_yaml=self._existing(**{old: ["Beta"]}),
                    labels_include_all=["Engineering"],
                )
                entry = self._entry(files)
                self.assertNotIn(old, entry)
                self.assertEqual(entry["labels_include_all"], ["Engineering"])

    def test_labels_set_by_hand_stay_when_the_recipe_sets_none(self):
        files, _, _ = self._run(
            fleet_yaml=self._existing(labels_include_all=["Engineering"])
        )
        self.assertEqual(self._entry(files)["labels_include_all"], ["Engineering"])

    def test_only_one_kind_of_label(self):
        with self.assertRaises(FleetImporter.ProcessorError) as raised:
            self._run(labels_include_all=["Engineering"], labels_include_any=["Beta"])
        self.assertIn("Only one of", str(raised.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
