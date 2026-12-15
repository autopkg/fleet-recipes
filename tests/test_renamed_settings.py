#!/usr/bin/env python3
"""
Tests for settings renamed to match Fleet 5, which calls teams "fleets":

  fleet_id / FLEET_ID                                (was team_id / FLEET_TEAM_ID)
  gitops_fleet_yaml_path / FLEET_GITOPS_FLEET_YAML_PATH
                       (was gitops_team_yaml_path / FLEET_GITOPS_TEAM_YAML_PATH)

The old names keep working, with a warning in AutoPkg's run summary. If old and
new names disagree, FleetImporter stops rather than guess which fleet to use.
"""

import os
import sys
import types
import unittest

if sys.version_info >= (3, 14):
    sys.stderr.write(
        "ERROR: Python {}.{} is not supported for this test suite. "
        "Use Python 3.13 (see .python-version).\n".format(
            sys.version_info.major, sys.version_info.minor
        )
    )
    sys.exit(1)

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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "FleetImporter"))

import FleetImporter  # noqa: E402

SUMMARY = "fleet_importer_deprecation_summary_result"
RECIPE = "/Users/me/Library/AutoPkg/RecipeOverrides/Firefox.fleet.recipe.yaml"


class TestRenamedSettings(unittest.TestCase):
    def _run(self, gitops=False, **env):
        """Run main() as AutoPkg would, with the workflows stubbed out."""
        fi = FleetImporter.FleetImporter()
        messages = []
        fi.output = lambda msg, verbose_level=1: messages.append(msg)
        fi.env = {"RECIPE_PATH": RECIPE, "gitops_mode": gitops, **env}
        # AutoPkg fills in input defaults before main(); see Processor.process().
        for name, flags in fi.input_variables.items():
            if "default" in flags and name not in fi.env:
                fi.env[name] = flags["default"]
        fi._run_direct_upload_workflow = lambda: None
        fi._run_gitops_workflow = lambda: None
        fi.main()
        return fi.env, "\n".join(messages)

    def _renames(self, env):
        return env[SUMMARY]["data"]["rename"] if SUMMARY in env else None

    # --- fleet ID (direct mode) --------------------------------------------

    def test_new_names(self):
        env, output = self._run(FLEET_ID="3")
        self.assertEqual(env["fleet_id"], "3")
        self.assertIsNone(self._renames(env))
        self.assertNotIn("Deprecated", output)

    def test_argument_beats_preference(self):
        # An override or custom recipe can pick a fleet for just one recipe.
        env, _ = self._run(fleet_id="7", FLEET_ID="3")
        self.assertEqual(env["fleet_id"], "7")
        env, _ = self._run(team_id="7", FLEET_TEAM_ID="3")
        self.assertEqual(env["fleet_id"], "7")

    def test_old_preference_still_works_with_warning(self):
        env, output = self._run(FLEET_TEAM_ID="3")
        self.assertEqual(env["fleet_id"], "3")
        self.assertEqual(self._renames(env), "FLEET_TEAM_ID to FLEET_ID")
        self.assertEqual(env[SUMMARY]["data"]["recipe"], "Firefox.fleet")
        self.assertIn("rename FLEET_TEAM_ID to FLEET_ID", output)

    def test_old_argument_still_works_with_warning(self):
        env, _ = self._run(team_id="3")
        self.assertEqual(env["fleet_id"], "3")
        self.assertEqual(self._renames(env), "team_id to fleet_id")

    def test_every_old_name_in_use_is_listed(self):
        env, _ = self._run(team_id="3", FLEET_TEAM_ID="3")
        self.assertEqual(
            self._renames(env), "team_id to fleet_id, FLEET_TEAM_ID to FLEET_ID"
        )

    def test_same_value_under_both_names_warns(self):
        env, _ = self._run(FLEET_ID="3", FLEET_TEAM_ID="3")
        self.assertEqual(env["fleet_id"], "3")
        self.assertEqual(self._renames(env), "FLEET_TEAM_ID to FLEET_ID")

    def test_different_values_stop_the_run(self):
        # e.g. FLEET_ID set globally, but an override still sets FLEET_TEAM_ID.
        for env in (
            {"FLEET_ID": "3", "FLEET_TEAM_ID": "7"},
            {"fleet_id": "3", "team_id": "7"},
            {"FLEET_ID": "3", "team_id": "7"},
        ):
            with self.subTest(env=env):
                with self.assertRaises(FleetImporter.ProcessorError) as caught:
                    self._run(**env)
                message = str(caught.exception)
                self.assertIn("'3'", message)
                self.assertIn("'7'", message)
                self.assertIn("can't tell which you want", message)

    def test_unassigned_as_int_and_string_match(self):
        env, _ = self._run(FLEET_ID=0, FLEET_TEAM_ID="0")
        self.assertEqual(env["fleet_id"], 0)
        env, _ = self._run(FLEET_ID=0)
        self.assertEqual(env["fleet_id"], 0)
        self.assertIsNone(self._renames(env))

    def test_unsubstituted_old_references_are_ignored(self):
        # Recipes from before the rename pass team_id: "%FLEET_TEAM_ID%".
        env, _ = self._run(team_id="%FLEET_TEAM_ID%", FLEET_ID="3")
        self.assertEqual(env["fleet_id"], "3")
        self.assertIsNone(self._renames(env))

    def test_nothing_set_leaves_fleet_id_unset(self):
        env, _ = self._run()
        self.assertIsNone(env["fleet_id"])
        self.assertIsNone(self._renames(env))

    def test_gitops_settings_are_ignored_in_direct_mode(self):
        # Overrides copied the recipe Input, including this old GitOps default.
        env, _ = self._run(
            FLEET_ID="3", FLEET_GITOPS_TEAM_YAML_PATH="fleets/workstations.yml"
        )
        self.assertIsNone(self._renames(env))

    # --- fleet YAML path (GitOps mode) -------------------------------------

    def test_gitops_path_default(self):
        env, _ = self._run(gitops=True)
        self.assertEqual(env["gitops_fleet_yaml_path"], "fleets/workstations.yml")
        self.assertIsNone(self._renames(env))

    def test_gitops_path_new_name(self):
        env, _ = self._run(
            gitops=True, FLEET_GITOPS_FLEET_YAML_PATH="fleets/servers.yml"
        )
        self.assertEqual(env["gitops_fleet_yaml_path"], "fleets/servers.yml")
        self.assertIsNone(self._renames(env))

    def test_gitops_path_old_name_with_warning(self):
        env, _ = self._run(
            gitops=True, FLEET_GITOPS_TEAM_YAML_PATH="fleets/servers.yml"
        )
        self.assertEqual(env["gitops_fleet_yaml_path"], "fleets/servers.yml")
        self.assertEqual(
            self._renames(env),
            "FLEET_GITOPS_TEAM_YAML_PATH to FLEET_GITOPS_FLEET_YAML_PATH",
        )

    def test_gitops_path_conflict_stops_the_run(self):
        # The new preference, plus the default an old override copied.
        with self.assertRaises(FleetImporter.ProcessorError):
            self._run(
                gitops=True,
                FLEET_GITOPS_FLEET_YAML_PATH="fleets/servers.yml",
                FLEET_GITOPS_TEAM_YAML_PATH="fleets/workstations.yml",
            )

    def test_fleet_id_is_ignored_in_gitops_mode(self):
        env, _ = self._run(gitops=True, FLEET_TEAM_ID="3")
        self.assertIsNone(self._renames(env))

    # --- run summary ---------------------------------------------------------

    def test_summary_is_usable_by_autopkg(self):
        env, _ = self._run(FLEET_TEAM_ID="3")
        summary = env[SUMMARY]
        self.assertIn(SUMMARY, FleetImporter.FleetImporter.output_variables)
        self.assertEqual(set(summary["report_fields"]), set(summary["data"]))
        for value in summary["data"].values():
            self.assertIsInstance(value, str)

    def test_summary_cleared_between_runs(self):
        env, _ = self._run(FLEET_ID="3", **{SUMMARY: {"stale": True}})
        self.assertNotIn(SUMMARY, env)

    def test_renamed_inputs_have_no_autopkg_default(self):
        # A default would make the old name look set on every run.
        for name in (
            "fleet_id",
            "team_id",
            "gitops_fleet_yaml_path",
            "gitops_team_yaml_path",
        ):
            self.assertNotIn(
                "default", FleetImporter.FleetImporter.input_variables[name]
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
