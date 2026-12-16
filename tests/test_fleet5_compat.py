#!/usr/bin/env python3
"""
Tests for Fleet 5 API compatibility in FleetImporter.

Fleet 5 rejects the old team names (team_id as a query parameter or multipart
form field returns 422) and removes the per-team policy routes (410).
FleetImporter picks names and routes from the server's major version, so
Fleet 4 gets exactly what it always got and only Fleet 5 gets the new names:

  Fleet 4  param/field  team_id
           list/create  /teams/{id}/policies
           update       /teams/{id}/policies/{policy_id}
  Fleet 5  param/field  fleet_id
           list         /policies?fleet_id={id}
           create       /policies  (fleet_id in the JSON body)
           update       /policies/{policy_id}
           body         automation_type "software" with software_title_id

Fleet 4.82+ also accepts fleet_id, but not everywhere: its icon endpoint
reads only team_id ("team_id is required"), which is why Fleet 4 keeps it.

fleet_id 0 is the Unassigned fleet on both versions. 0.0.0-SNAPSHOT builds
come from Fleet's main branch and are treated as Fleet 5.

Like test_variable_insertion.py, the real FleetImporter is imported with
AutoPkg stubbed. urlopen is mocked, so no network is touched.
"""

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# PyYAML's libyaml C-extension currently segfaults on import under Python 3.14+
# (see test_style_guide_compliance.py). FleetImporter imports yaml, so guard.
if sys.version_info >= (3, 14):
    sys.stderr.write(
        "ERROR: Python {}.{} is not supported for this test suite. "
        "Use Python 3.13 (see .python-version).\n".format(
            sys.version_info.major, sys.version_info.minor
        )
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

BASE = "https://fleet.example.com"
API = f"{BASE}/api/v1/fleet"


class _FakeResponse:
    """Minimal stand-in for the object urlopen returns."""

    def __init__(self, body, status=200):
        self._body = json.dumps(body).encode()
        self._status = status

    def getcode(self):
        return self._status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _RecordingUrlopen:
    """Records each request and answers with the next queued response body."""

    def __init__(self, *bodies):
        self.bodies = list(bodies)
        self.requests = []

    def __call__(self, req, timeout=None, context=None):
        self.requests.append(req)
        body = self.bodies.pop(0) if self.bodies else {}
        return _FakeResponse(body)


def _importer(fleet_major=None):
    fi = FleetImporter.FleetImporter()
    fi.env = {}
    if fleet_major is not None:
        fi._fleet_major = fleet_major
    return fi


class TestParseFleetMajor(unittest.TestCase):
    def test_parses_major(self):
        parse = FleetImporter.FleetImporter._parse_fleet_major
        self.assertEqual(parse("5.0.0"), 5)
        self.assertEqual(parse("5.1.2-rc1"), 5)
        self.assertEqual(parse("4.82.0"), 4)
        self.assertEqual(parse("4.95.0-dev"), 4)

    def test_unparseable_falls_back_to_4(self):
        parse = FleetImporter.FleetImporter._parse_fleet_major
        self.assertEqual(parse(""), 4)
        self.assertEqual(parse("garbage"), 4)
        self.assertEqual(parse(None), 4)

    def test_default_before_version_check_is_4(self):
        self.assertEqual(_importer()._fleet_major, 4)


class TestPolicyUrls(unittest.TestCase):
    def test_fleet4(self):
        fi = _importer(4)
        self.assertEqual(
            fi._policy_urls(BASE, 3),
            (
                f"{API}/teams/3/policies",
                f"{API}/teams/3/policies",
                f"{API}/teams/3/policies/{{policy_id}}",
            ),
        )

    def test_fleet4_unassigned_uses_team_0_not_global(self):
        list_url, create_url, item_url = _importer(4)._policy_urls(BASE, 0)
        self.assertEqual(list_url, f"{API}/teams/0/policies")
        self.assertEqual(create_url, f"{API}/teams/0/policies")
        self.assertEqual(item_url, f"{API}/teams/0/policies/{{policy_id}}")

    def test_fleet5(self):
        fi = _importer(5)
        self.assertEqual(
            fi._policy_urls(BASE, 3),
            (
                f"{API}/policies?fleet_id=3",
                f"{API}/policies",
                f"{API}/policies/{{policy_id}}",
            ),
        )

    def test_fleet5_unassigned(self):
        list_url, _, _ = _importer(5)._policy_urls(BASE, 0)
        self.assertEqual(list_url, f"{API}/policies?fleet_id=0")

    def test_never_global(self):
        for major in (4, 5):
            for fleet_id in (0, 3):
                for url in _importer(major)._policy_urls(BASE, fleet_id):
                    self.assertNotIn("/global/", url)

    def test_fleet5_has_no_removed_routes(self):
        for fleet_id in (0, 3):
            for url in _importer(5)._policy_urls(BASE, fleet_id):
                self.assertNotIn("/teams/", url)
                self.assertNotIn("/fleets/", url)
                self.assertNotIn("team_id", url)


class TestFindExistingPolicy(unittest.TestCase):
    def _find(self, fleet_major, fleet_id=3):
        fi = _importer(fleet_major)
        fake = _RecordingUrlopen(
            {"policies": [{"id": 9, "name": "Other"}, {"id": 11, "name": "Wanted"}]}
        )
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            found = fi._find_existing_policy(BASE, "tok", fleet_id, "Wanted")
        return found, fake.requests

    def test_fleet4_lists_team_policies(self):
        found, reqs = self._find(4)
        self.assertEqual(found["id"], 11)
        self.assertEqual(reqs[0].full_url, f"{API}/teams/3/policies")

    def test_fleet5_lists_with_fleet_id_query(self):
        found, reqs = self._find(5)
        self.assertEqual(found["id"], 11)
        self.assertEqual(reqs[0].full_url, f"{API}/policies?fleet_id=3")


class TestFindExistingPolicyFleetGuard(unittest.TestCase):
    """A global ("All fleets") policy with the same name must never match.

    Fleet won't attach the install automation to a global policy (Fleet 4
    drops software_title_id; Fleet 5 rejects it), so updating one fails.
    Fleet 5.0.0 leaves global policies out of /policies?fleet_id=N, but the
    match is checked anyway. Shapes below match real responses: Fleet 5
    reports team_id null on every policy and fleet_id null on global ones.
    """

    SHAPES = {
        4: (
            {"id": 21, "name": "Wanted", "team_id": None},
            lambda fid: {"id": 22, "name": "Wanted", "team_id": fid},
        ),
        5: (
            {"id": 21, "name": "Wanted", "fleet_id": None, "team_id": None},
            lambda fid: {
                "id": 22,
                "name": "Wanted",
                "fleet_id": fid,
                "team_id": None,
            },
        ),
    }

    def _find(self, fleet_major, fleet_id, policies):
        fi = _importer(fleet_major)
        fake = _RecordingUrlopen({"policies": policies})
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            return fi._find_existing_policy(BASE, "tok", fleet_id, "Wanted")

    def test_skips_global_policy_with_same_name(self):
        for major, (global_policy, fleet_policy) in self.SHAPES.items():
            for fleet_id in (0, 3):
                for order in ("global first", "global last"):
                    with self.subTest(major=major, fleet_id=fleet_id, order=order):
                        policies = [global_policy, fleet_policy(fleet_id)]
                        if order == "global last":
                            policies.reverse()
                        found = self._find(major, fleet_id, policies)
                        self.assertEqual(found["id"], 22)

    def test_only_global_policy_is_not_a_match(self):
        for major, (global_policy, _) in self.SHAPES.items():
            for fleet_id in (0, 3):
                with self.subTest(major=major, fleet_id=fleet_id):
                    self.assertIsNone(self._find(major, fleet_id, [global_policy]))

    def test_skips_policy_from_another_fleet(self):
        for major, (_, fleet_policy) in self.SHAPES.items():
            with self.subTest(major=major):
                self.assertIsNone(self._find(major, 3, [fleet_policy(5)]))

    def test_unassigned_does_not_match_global(self):
        # Unassigned is 0 and global is null; a falsy check would mix them up.
        for major, (global_policy, fleet_policy) in self.SHAPES.items():
            with self.subTest(major=major):
                found = self._find(major, 0, [global_policy, fleet_policy(0)])
                self.assertEqual(found["id"], 22)


class TestNullListResponses(unittest.TestCase):
    """Fleet returns {"policies": null} / {"software_titles": null} when empty.

    dict.get(key, []) only defaults when the key is missing, so a null value
    used to raise TypeError ("'NoneType' object is not iterable"), which
    skipped policy creation on a fleet with no policies yet.
    """

    def test_find_policy_with_null_policies(self):
        fi = _importer(5)
        fake = _RecordingUrlopen({"policies": None})
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            self.assertIsNone(fi._find_existing_policy(BASE, "tok", 3, "Wanted"))

    def test_find_title_with_null_titles(self):
        fi = _importer()
        fake = _RecordingUrlopen({"software_titles": None})
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            self.assertIsNone(
                fi._find_software_title_id_by_name(BASE, "tok", 3, "Firefox")
            )

    def test_check_existing_package_with_null_titles(self):
        fi = _importer()
        fake = _RecordingUrlopen({"software_titles": None}, {"software_titles": None})
        with tempfile.NamedTemporaryFile(suffix=".pkg") as pkg:
            pkg.write(b"pkg")
            pkg.flush()
            with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
                self.assertIsNone(
                    fi._check_existing_package(
                        BASE, "tok", 3, "Firefox", "1.2.3", Path(pkg.name)
                    )
                )


class TestCreateOrUpdatePolicy(unittest.TestCase):
    def _run(self, fleet_major, existing, fleet_id=3):
        fi = _importer(fleet_major)
        # A query template avoids bundle-ID extraction from a real package.
        fi.env["auto_update_policy_query"] = (
            "SELECT 1 FROM apps WHERE bundle_short_version = '%VERSION%';"
        )
        fi._find_existing_policy = lambda *a: existing
        # Tested in test_package_replacement.py; it adds a request for fleet 0.
        fi._warn_about_global_policy = lambda *a: None
        fake = _RecordingUrlopen({"policy": {"id": 42}})
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            fi._create_or_update_policy_direct(
                BASE, "tok", fleet_id, "Firefox", "1.2.3", 77, "/tmp/x.pkg"
            )
        self.assertEqual(len(fake.requests), 1)
        req = fake.requests[0]
        return req, json.loads(req.data.decode())

    def test_fleet4_create(self):
        req, body = self._run(4, existing=None)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, f"{API}/teams/3/policies")
        self.assertNotIn("fleet_id", body)
        self.assertNotIn("automation_type", body)
        self.assertEqual(body["software_title_id"], 77)

    def test_fleet4_update(self):
        req, body = self._run(4, existing={"id": 11})
        self.assertEqual(req.get_method(), "PATCH")
        self.assertEqual(req.full_url, f"{API}/teams/3/policies/11")
        self.assertNotIn("fleet_id", body)
        self.assertNotIn("automation_type", body)

    def test_fleet5_create_sends_fleet_id_in_body(self):
        req, body = self._run(5, existing=None)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, f"{API}/policies")
        self.assertEqual(body["fleet_id"], 3)
        self.assertEqual(body["software_title_id"], 77)
        # "software_title_id requires automation_type" without it.
        self.assertEqual(body["automation_type"], "software")

    def test_fleet5_create_unassigned_sends_fleet_id_0(self):
        # fleet_id 0 must be sent explicitly: omitting it makes a global policy.
        _, body = self._run(5, existing=None, fleet_id=0)
        self.assertIn("fleet_id", body)
        self.assertEqual(body["fleet_id"], 0)

    def test_fleet5_update(self):
        req, body = self._run(5, existing={"id": 11})
        self.assertEqual(req.get_method(), "PATCH")
        self.assertEqual(req.full_url, f"{API}/policies/11")
        self.assertNotIn("fleet_id", body)
        self.assertEqual(body["automation_type"], "software")

    def test_no_removed_policy_keys_in_body(self):
        for major in (4, 5):
            for existing in (None, {"id": 11}):
                _, body = self._run(major, existing)
                for removed in ("team_id", "patch_software_title_id", "query_id"):
                    self.assertNotIn(removed, body)


class TestFleetVersion(unittest.TestCase):
    def _version(self, reported):
        fi = _importer()
        fake = _RecordingUrlopen({"version": reported})
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            return fi._get_fleet_version(BASE, "tok")

    def test_snapshot_is_treated_as_fleet5(self):
        version = self._version("0.0.0-SNAPSHOT-abc123")
        self.assertEqual(version, FleetImporter.FLEET_SNAPSHOT_VERSION)
        self.assertEqual(FleetImporter.FleetImporter._parse_fleet_major(version), 5)

    def test_snapshot_message_warns_about_old_snapshots(self):
        fi = _importer()
        messages = []
        fi.output = messages.append
        fake = _RecordingUrlopen({"version": "0.0.0-SNAPSHOT-abc123"})
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            fi._get_fleet_version(BASE, "tok")
        self.assertEqual(len(messages), 1)
        self.assertIn("0.0.0-SNAPSHOT-abc123", messages[0])
        self.assertIn("before Fleet 5 aren't supported", messages[0])

    def test_release_versions_pass_through(self):
        self.assertEqual(self._version("4.95.0"), "4.95.0")
        self.assertEqual(self._version("5.0.0"), "5.0.0")

    def _fallback(self, urlopen):
        fi = _importer()
        messages = []
        fi.output = messages.append
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", urlopen):
            version = fi._get_fleet_version(BASE, "tok")
        return version, messages

    def test_no_warning_when_version_is_known(self):
        fi = _importer()
        messages = []
        fi.output = messages.append
        fake = _RecordingUrlopen({"version": "5.0.0"})
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
            fi._get_fleet_version(BASE, "tok")
        self.assertFalse([m for m in messages if "Warning" in m])

    def test_network_error_falls_back_with_warning(self):
        def fail(*args, **kwargs):
            raise FleetImporter.urllib.error.URLError("connection refused")

        version, messages = self._fallback(fail)
        self.assertEqual(version, FleetImporter.FLEET_MINIMUM_VERSION)
        self.assertEqual(len(messages), 1)
        self.assertIn("Warning: Could not determine Fleet server version", messages[0])
        self.assertIn("connection refused", messages[0])
        self.assertIn("Fleet 5", messages[0])

    def test_missing_version_falls_back_with_warning(self):
        version, messages = self._fallback(_RecordingUrlopen({}))
        self.assertEqual(version, FleetImporter.FLEET_MINIMUM_VERSION)
        self.assertIn("no version in response", messages[0])

    def test_non_200_falls_back_with_warning(self):
        def not_ok(*args, **kwargs):
            return _FakeResponse({}, status=204)

        version, messages = self._fallback(not_ok)
        self.assertEqual(version, FleetImporter.FLEET_MINIMUM_VERSION)
        self.assertIn("HTTP 204", messages[0])

    def test_read_timeout_falls_back_with_warning(self):
        # urlopen wraps connect timeouts in URLError, but a timeout while
        # reading the response body raises TimeoutError directly.
        class _SlowResponse(_FakeResponse):
            def read(self):
                raise TimeoutError("The read operation timed out")

        version, messages = self._fallback(lambda *a, **k: _SlowResponse({}))
        self.assertEqual(version, FleetImporter.FLEET_MINIMUM_VERSION)
        self.assertIn("The read operation timed out", messages[0])

    def test_timeout_without_message_names_the_error(self):
        def fail(*args, **kwargs):
            raise TimeoutError()

        version, messages = self._fallback(fail)
        self.assertEqual(version, FleetImporter.FLEET_MINIMUM_VERSION)
        self.assertIn("(TimeoutError)", messages[0])

    def test_minimum_is_4_74(self):
        fi = _importer()
        self.assertFalse(fi._is_fleet_minimum_supported("4.73.9"))
        self.assertTrue(fi._is_fleet_minimum_supported("4.74.0"))
        self.assertTrue(fi._is_fleet_minimum_supported("4.82.0"))
        self.assertTrue(fi._is_fleet_minimum_supported("5.0.0"))
        self.assertTrue(
            fi._is_fleet_minimum_supported(FleetImporter.FLEET_SNAPSHOT_VERSION)
        )


class TestRequiredTeamIdInput(unittest.TestCase):
    """fleet_id 0 is the Unassigned fleet, so it must pass the required check.

    The check used all([...]), which treated an int 0 (a recipe input or
    `defaults write ... FLEET_TEAM_ID -int 0`) as missing.
    """

    class _ReachedVersionCheck(Exception):
        pass

    def _validate(self, team_id):
        """Run direct mode until the version check; True if validation passed."""
        with tempfile.NamedTemporaryFile(suffix=".pkg") as pkg:
            fi = _importer()
            fi.env = {
                "pkg_path": pkg.name,
                "software_title": "Caffeine",
                "version": "1.0",
                "fleet_api_base": BASE,
                "fleet_api_token": "tok",
                "fleet_id": team_id,
            }
            with mock.patch.object(
                fi, "_get_fleet_version", side_effect=self._ReachedVersionCheck
            ):
                try:
                    fi._run_direct_upload_workflow()
                except self._ReachedVersionCheck:
                    return True
                except FleetImporter.ProcessorError as e:
                    if "Direct mode requires" in str(e):
                        return False
                    raise
        self.fail("direct mode neither validated nor rejected the inputs")

    def test_zero_is_accepted(self):
        for team_id in (0, "0"):
            with self.subTest(team_id=team_id):
                self.assertTrue(self._validate(team_id))

    def test_other_ids_are_accepted(self):
        for team_id in (3, "3"):
            with self.subTest(team_id=team_id):
                self.assertTrue(self._validate(team_id))

    def test_missing_is_rejected(self):
        for team_id in (None, "", "  ", "%FLEET_TEAM_ID%"):
            with self.subTest(team_id=team_id):
                self.assertFalse(self._validate(team_id))


class TestSoftwareRequestsFleetIdParam(unittest.TestCase):
    """Fleet 4 gets team_id; Fleet 5 gets fleet_id (it returns 422 for team_id)."""

    EXPECTED = {4: ("team_id", "fleet_id"), 5: ("fleet_id", "team_id")}

    def test_param_name(self):
        self.assertEqual(_importer(4)._fleet_id_param, "team_id")
        self.assertEqual(_importer(5)._fleet_id_param, "fleet_id")

    def test_check_existing_package_queries(self):
        for major, (sent, absent) in self.EXPECTED.items():
            with self.subTest(fleet_major=major):
                fi = _importer(major)
                fake = _RecordingUrlopen(
                    {"software_titles": []}, {"software_titles": []}
                )
                with tempfile.NamedTemporaryFile(suffix=".pkg") as pkg:
                    pkg.write(b"pkg")
                    pkg.flush()
                    with mock.patch.object(
                        FleetImporter.urllib.request, "urlopen", fake
                    ):
                        fi._check_existing_package(
                            BASE, "tok", 3, "Firefox", "1.2.3", Path(pkg.name)
                        )
                self.assertEqual(len(fake.requests), 2)
                for req in fake.requests:
                    self.assertIn(f"&{sent}=3", req.full_url)
                    self.assertNotIn(absent, req.full_url)

    def test_find_title_by_name_query(self):
        for major, (sent, absent) in self.EXPECTED.items():
            with self.subTest(fleet_major=major):
                fi = _importer(major)
                fake = _RecordingUrlopen(
                    {"software_titles": [{"id": 5, "name": "Firefox"}]}
                )
                with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
                    title_id = fi._find_software_title_id_by_name(
                        BASE, "tok", 3, "Firefox"
                    )
                self.assertEqual(title_id, 5)
                self.assertIn(f"?{sent}=3", fake.requests[0].full_url)
                self.assertNotIn(absent, fake.requests[0].full_url)

    def test_upload_form_fields(self):
        for major, (sent, absent) in self.EXPECTED.items():
            with self.subTest(fleet_major=major):
                fi = _importer(major)
                fake = _RecordingUrlopen({"software_package": {"title_id": 5}})
                with tempfile.NamedTemporaryFile(suffix=".pkg") as pkg:
                    pkg.write(b"pkg")
                    pkg.flush()
                    with mock.patch.object(
                        FleetImporter.urllib.request, "urlopen", fake
                    ):
                        fi._fleet_upload_package(
                            BASE,
                            "tok",
                            Path(pkg.name),
                            "Firefox",
                            "1.2.3",
                            3,
                            False,
                            False,
                            [],
                            [],
                            "",
                            "",
                            "",
                            "",
                            [],
                        )
                body = fake.requests[0].data
                self.assertIn(f'name="{sent}"'.encode(), body)
                self.assertNotIn(f'name="{absent}"'.encode(), body)

    def test_update_installer_form_fields(self):
        for major, (sent, absent) in self.EXPECTED.items():
            with self.subTest(fleet_major=major):
                fi = _importer(major)
                fake = _RecordingUrlopen({})
                with tempfile.NamedTemporaryFile(suffix=".pkg") as pkg:
                    pkg.write(b"pkg")
                    pkg.flush()
                    with mock.patch.object(
                        FleetImporter.urllib.request, "urlopen", fake
                    ):
                        fi._fleet_update_package_installer(
                            BASE,
                            "tok",
                            5,
                            Path(pkg.name),
                            3,
                            False,
                            [],
                            [],
                            "",
                            "",
                            "",
                            "",
                            [],
                        )
                body = fake.requests[0].data
                self.assertIn(f'name="{sent}"'.encode(), body)
                self.assertNotIn(f'name="{absent}"'.encode(), body)

    def test_icon_upload_query(self):
        # Fleet 4.82.x's icon handler only reads team_id ("team_id is required").
        for major, (sent, _) in self.EXPECTED.items():
            with self.subTest(fleet_major=major):
                fi = _importer(major)
                fake = _RecordingUrlopen({})
                with tempfile.TemporaryDirectory() as d:
                    icon = Path(d) / "icon.png"
                    icon.write_bytes(b"\x89PNG\r\n\x1a\n")
                    with mock.patch.object(
                        FleetImporter.urllib.request, "urlopen", fake
                    ):
                        fi._fleet_upload_icon(BASE, "tok", 5, 3, icon)
                self.assertEqual(
                    fake.requests[0].full_url,
                    f"{API}/software/titles/5/icon?{sent}=3",
                )

    def test_display_name_form_fields(self):
        for major, (sent, absent) in self.EXPECTED.items():
            with self.subTest(fleet_major=major):
                fi = _importer(major)
                fake = _RecordingUrlopen({})
                with mock.patch.object(FleetImporter.urllib.request, "urlopen", fake):
                    fi._fleet_update_display_name(BASE, "tok", 5, 3, "Firefox")
                body = fake.requests[0].data
                self.assertIn(f'name="{sent}"'.encode(), body)
                self.assertNotIn(f'name="{absent}"'.encode(), body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
