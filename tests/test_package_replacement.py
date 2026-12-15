#!/usr/bin/env python3
"""
Tests for replacing a title's package when a recipe produces a new version.

Before Fleet 4.90 a title held one package, and uploading another returned 409.
Fleet 4.90+ lets a title hold several, so the same upload silently adds a second
package. Policies that only name the title then install the first-added (old) one.

These tests run the real direct upload workflow against FakeFleet, an in-memory
stand-in for the Fleet API that follows either rule. Only urlopen and the bundle
ID/icon extraction (which need macOS tools) are replaced.
"""

import hashlib
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.parse
from email.parser import BytesParser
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
BUNDLE_ID = "com.example.app"


class _Response:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def getcode(self):
        return 200

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# Categories a new fleet gets: Fleet 4.90+ and Fleet 4.74.
EMOJI_CATEGORIES = [
    "🖥️ Productivity",
    "🌎 Browsers",
    "👬 Communication",
    "🧰 Developer tools",
    "🔐 Security",
    "🛠️ Utilities",
    "🛟 Support",
]
PLAIN_CATEGORIES = ["Browsers", "Communication", "Developer tools", "Productivity"]
LEGACY = {name.split(" ", 1)[1]: name for name in EMOJI_CATEGORIES}


class FakeFleet:
    """In-memory Fleet API. multi_package=False behaves like Fleet before 4.90,
    and fleet5=True like Fleet 5, which renamed team_id to fleet_id.

    A package file's contents are "<bundle id> <version>", which stands in for
    the metadata Fleet reads from a real installer.
    """

    def __init__(self, multi_package=True, fleet5=False):
        self.multi_package = multi_package or fleet5
        self.fleet5 = fleet5
        self.titles = {}
        self.policies = {}
        # "All fleets" policies, as earlier FleetImporter versions made them.
        self.global_policies = {}
        self.global_policies_error = None
        self.global_lookups = 0
        self.requests = []
        self._next_id = 100
        # The fleet's categories, as stored.
        self.categories = list(EMOJI_CATEGORIES)
        # Fleet's upload and edit responses list the categories it saved.
        self.categories_in_response = True
        # Report this version instead of the one the mode implies.
        self.version = None

    def new_id(self):
        self._next_id += 1
        return self._next_id

    def add_package(self, version, bundle_id=BUNDLE_ID, title_name="App.app", **extra):
        """Seed a package, as if uploaded earlier."""
        title = next(
            (t for t in self.titles.values() if t["bundle_identifier"] == bundle_id),
            None,
        )
        if title is None:
            title_id = self.new_id()
            title = self.titles[title_id] = {
                "id": title_id,
                "name": title_name,
                "display_name": "",
                "bundle_identifier": bundle_id,
                "packages": [],
            }
        content = f"{bundle_id} {version}".encode()
        package = {
            "installer_id": self.new_id(),
            "title_id": title["id"],
            "name": f"App-{version}.pkg",
            "version": version,
            "hash_sha256": hashlib.sha256(content).hexdigest(),
            "fleet_maintained_app_id": None,
            "labels_include_any": None,
            "labels_exclude_any": None,
            "labels_include_all": None,
            **extra,
        }
        title["packages"].append(package)
        return title, package

    # --- request handling -------------------------------------------------

    def urlopen(self, req, timeout=None, context=None):
        url = urllib.parse.urlsplit(req.full_url)
        query = dict(urllib.parse.parse_qsl(url.query))
        path = url.path.removeprefix("/api/v1/fleet")
        method = req.get_method()
        self.requests.append((method, path))
        if path == "/version" and self.version:
            return _Response({"version": self.version})
        if path == "/version":
            version = "4.96.0" if self.multi_package else "4.89.3"
            return _Response({"version": "5.0.0" if self.fleet5 else version})
        if self.fleet5:
            fields = set(query)
            if req.data and "multipart" in (req.get_header("Content-type") or ""):
                fields |= set(self._form(req))
            if "team_id" in fields:
                self._error(req, 422, "team_id is no longer supported, use fleet_id")
        if path == "/software/titles":
            return _Response({"software_titles": self._search(query) or None})
        if path == "/software/package":
            return self._upload(req)
        match = re.fullmatch(r"/software/titles/(\d+)(/package)?", path)
        if match:
            title = self.titles[int(match[1])]
            if method == "PATCH":
                return self._edit(req, title)
            return _Response({"software_title": self._render(title)})
        global_route = path == "/global/policies" and not self.fleet5
        if self.fleet5 and path == "/policies" and method == "GET":
            # Fleet 5 lists "All fleets" policies when there's no fleet_id.
            global_route = "fleet_id" not in query
        if global_route:
            self.global_lookups += 1
            if self.global_policies_error:
                self._error(req, self.global_policies_error, "forbidden")
            return _Response({"policies": list(self.global_policies.values())})
        policies = r"/policies(/\d+)?" if self.fleet5 else r"/teams/\d+/policies(/\d+)?"
        if re.fullmatch(policies, path):
            return self._policy(req, method, path)
        raise AssertionError(f"unexpected request: {method} {path}")

    def _error(self, req, code, reason):
        body = json.dumps({"errors": [{"name": "base", "reason": reason}]})
        raise urllib.error.HTTPError(
            req.full_url, code, reason, {}, io.BytesIO(body.encode())
        )

    def _render(self, title):
        # Servers before 4.90 don't have the packages key at all.
        hidden = () if self.multi_package else ("packages",)
        return {k: v for k, v in title.items() if k not in hidden}

    def _search(self, query):
        found = []
        for title in self.titles.values():
            packages = title["packages"]
            if "hash_sha256" in query and not any(
                p["hash_sha256"] == query["hash_sha256"] for p in packages
            ):
                continue
            if "package_name" in query and not any(
                p["name"] == query["package_name"] for p in packages
            ):
                continue
            text = (title["name"], title["bundle_identifier"], title["display_name"])
            if "query" in query and not any(
                query["query"].lower() in value.lower() for value in text
            ):
                continue
            rendered = self._render(title)
            if "packages" in rendered:
                # The list response leaves out hashes and labels.
                rendered["packages"] = [
                    {k: p[k] for k in ("installer_id", "name", "version")}
                    for p in packages
                ]
            found.append(rendered)
        return found

    @staticmethod
    def _form(req):
        header = f"Content-Type: {req.get_header('Content-type')}\r\n\r\n"
        message = BytesParser().parsebytes(header.encode() + req.data)
        form = {}
        for part in message.get_payload():
            name = part.get_param("name", header="content-disposition")
            value = part.get_payload(decode=True)
            if part.get_filename():
                value = (part.get_filename(), value)
            else:
                value = value.decode()
            form.setdefault(name, []).append(value)
        return form

    @staticmethod
    def _file_fields(form):
        filename, content = form["software"][0]
        bundle_id, version = content.decode().split(" ")
        fields = {
            "name": filename,
            "version": version,
            "hash_sha256": hashlib.sha256(content).hexdigest(),
        }
        for key in ("labels_include_any", "labels_exclude_any", "labels_include_all"):
            if key in form:
                fields[key] = [{"name": label, "id": 1} for label in form[key]]
        return bundle_id, fields

    def _saved_categories(self, form):
        """Keep the requested names that match one of the fleet's categories.

        Like Fleet: case and variation selectors don't matter, the old plain
        names match the emoji ones, and anything else is dropped silently.
        """

        def key(name):
            return name.replace("\ufe0f", "").casefold()

        saved = []
        for name in form.get("categories", []):
            for stored in self.categories:
                if key(stored) in (key(name), key(LEGACY.get(name, name))):
                    if stored not in saved:
                        saved.append(stored)
                    break
        return saved

    def _response(self, key, package):
        body = dict(package)
        if not self.categories_in_response:
            body.pop("categories", None)
        return _Response({key: body})

    def _upload(self, req):
        form = self._form(req)
        bundle_id, fields = self._file_fields(form)
        fields["categories"] = self._saved_categories(form)
        existing = [
            t for t in self.titles.values() if t["bundle_identifier"] == bundle_id
        ]
        if existing and not self.multi_package:
            self._error(
                req,
                409,
                f"Couldn't add software. {existing[0]['name']} already has an "
                "installer available for the Workstations fleet.",
            )
        _, package = self.add_package(fields.pop("version"), bundle_id, **fields)
        return self._response("software_package", package)

    def _edit(self, req, title):
        form = self._form(req)
        packages = title["packages"]
        if "installer_id" in form:
            wanted = int(form["installer_id"][0])
            package = next(p for p in packages if p["installer_id"] == wanted)
        elif len(packages) > 1:
            self._error(
                req,
                400,
                "installer_id is required when the title has multiple packages.",
            )
        else:
            package = packages[0]
        if "software" in form:
            bundle_id, fields = self._file_fields(form)
            if bundle_id != title["bundle_identifier"]:
                self._error(req, 400, "The selected package is for different software.")
            package.update(fields)
        if "display_name" in form:
            title["display_name"] = form["display_name"][0]
        if "categories" in form:
            package["categories"] = self._saved_categories(form)
        return self._response("software_installer", package)

    def _policy(self, req, method, path):
        if method == "GET":
            return _Response({"policies": list(self.policies.values())})
        body = json.loads(req.data)
        if self.fleet5 and method == "POST" and "automation_type" not in body:
            self._error(req, 422, "software_title_id requires automation_type")
        if method == "PATCH":
            policy = self.policies[int(path.rsplit("/", 1)[1])]
        else:
            policy = {"id": self.new_id()}
            self.policies[policy["id"]] = policy
        policy.update(body)
        packages = self.titles[body["software_title_id"]]["packages"]
        policy["installs"] = (
            body.get("software_package_id") or packages[0]["installer_id"]
        )
        return _Response({"policy": policy})

    # --- assertions helpers -----------------------------------------------

    def versions(self):
        return [p["version"] for t in self.titles.values() for p in t["packages"]]

    def policy_version(self):
        (policy,) = self.policies.values()
        for title in self.titles.values():
            for package in title["packages"]:
                if package["installer_id"] == policy["installs"]:
                    return package["version"]
        return None


class TestPackageReplacement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _import(self, fleet, version, bundle_id=BUNDLE_ID, extracted="same", **env):
        """Run one recipe's import and return the processor and its output."""
        pkg = self.tmp / f"App-{version}.pkg"
        pkg.write_bytes(f"{bundle_id} {version}".encode())
        fi = FleetImporter.FleetImporter()
        messages = []
        fi.output = messages.append
        fi._extract_bundle_id_from_pkg = lambda path: (
            bundle_id if extracted == "same" else extracted
        )
        fi._extract_icon_from_pkg = lambda path: None
        fi.env = {
            "pkg_path": str(pkg),
            "software_title": "App",
            "version": version,
            "fleet_api_base": BASE,
            "fleet_api_token": "tok",
            "fleet_id": "3",
            "automatic_update": True,
            **env,
        }
        with mock.patch.object(FleetImporter.urllib.request, "urlopen", fleet.urlopen):
            fi.main()
        return fi, "\n".join(messages)

    def test_new_version_replaces_old_one(self):
        for multi_package in (False, True):
            with self.subTest(multi_package=multi_package):
                fleet = FakeFleet(multi_package)
                self._import(fleet, "1.0")
                fi, output = self._import(fleet, "2.0")
                self.assertEqual(fleet.versions(), ["2.0"])
                self.assertEqual(fleet.policy_version(), "2.0")
                self.assertIn("2.0", next(iter(fleet.policies.values()))["query"])
                self.assertIn("fleet_importer_summary_result", fi.env)
                self.assertNotIn("Warning", output)

    def test_fleet_5(self):
        """Fleet 5 rejects team_id, so every request has to use fleet_id."""
        fleet = FakeFleet(fleet5=True)
        self._import(fleet, "1.0", display_name="My App")
        fi, output = self._import(fleet, "2.0", display_name="My App")
        self.assertEqual(fleet.versions(), ["2.0"])
        self.assertEqual(fleet.policy_version(), "2.0")
        self.assertIn("PATCH", [method for method, _ in fleet.requests])
        self.assertNotIn("Warning", output)
        self.assertNotIn("Failed", output)

        _, extra = fleet.add_package("2.5")
        fi, output = self._import(fleet, "3.0", display_name="My App")
        self.assertEqual(fleet.versions(), ["3.0", "2.5"])
        self.assertEqual(fleet.policy_version(), "3.0")
        self.assertEqual(next(iter(fleet.titles.values()))["display_name"], "My App")
        self.assertIn(
            str(extra["installer_id"]),
            fi.env["fleet_importer_warning_summary_result"]["data"]["packages"],
        )
        self.assertNotIn("Failed", output)

    def _add_global_policy(self, fleet, name=None):
        importer = FleetImporter.FleetImporter()
        importer.env = {}
        policy = {
            "id": fleet.new_id(),
            "name": name or importer._format_policy_name("App"),
        }
        fleet.global_policies[policy["id"]] = policy
        return policy

    def test_old_global_policy_is_in_the_run_summary_until_deleted(self):
        for fleet5, multi_package in ((False, False), (False, True), (True, True)):
            with self.subTest(fleet5=fleet5, multi_package=multi_package):
                fleet = FakeFleet(multi_package, fleet5=fleet5)
                old = self._add_global_policy(fleet)
                self._add_global_policy(fleet, name="someone-elses-policy")
                # New version, then a rerun with nothing new.
                for version in ("1.0", "1.0"):
                    fi, output = self._import(fleet, version, fleet_id="0")
                    warning = fi.env["fleet_importer_policy_warning_summary_result"]
                    self.assertEqual(warning["data"]["policy_id"], str(old["id"]))
                    self.assertEqual(warning["data"]["policy"], old["name"])
                    self.assertEqual(
                        set(warning["report_fields"]), set(warning["data"])
                    )
                    for value in warning["data"].values():
                        self.assertIsInstance(value, str)
                    self.assertIn(f"Old global policy {old['name']}", output)
                # The new policy goes in Unassigned, not the global one.
                self.assertEqual(fleet.policy_version(), "1.0")
                self.assertEqual(len(fleet.global_policies), 2)

                del fleet.global_policies[old["id"]]
                fi, _ = self._import(fleet, "1.0", fleet_id="0")
                self.assertNotIn("fleet_importer_policy_warning_summary_result", fi.env)

    def test_global_policies_only_checked_for_fleet_0(self):
        for fleet5 in (False, True):
            with self.subTest(fleet5=fleet5):
                fleet = FakeFleet(fleet5=fleet5)
                self._add_global_policy(fleet)
                fi, _ = self._import(fleet, "1.0")
                self.assertNotIn("fleet_importer_policy_warning_summary_result", fi.env)
                self.assertEqual(fleet.global_lookups, 0)
                fi, _ = self._import(fleet, "2.0", fleet_id="0", automatic_update=False)
                self.assertEqual(fleet.global_lookups, 0)

    def test_failed_global_policy_check_does_not_stop_the_run(self):
        fleet = FakeFleet()
        self._add_global_policy(fleet)
        fleet.global_policies_error = 403
        fi, output = self._import(fleet, "1.0", fleet_id="0")
        self.assertIn("Could not check for an old global policy", output)
        self.assertNotIn("fleet_importer_policy_warning_summary_result", fi.env)
        self.assertEqual(fleet.policy_version(), "1.0")
        self.assertIn("fleet_importer_summary_result", fi.env)

    def test_first_import_creates_package(self):
        fleet = FakeFleet()
        _, output = self._import(fleet, "1.0")
        self.assertEqual(fleet.versions(), ["1.0"])
        self.assertEqual(fleet.policy_version(), "1.0")
        self.assertNotIn("Warning", output)

    def test_package_id_not_sent_before_fleet_4_90(self):
        fleet = FakeFleet(multi_package=False)
        self._import(fleet, "1.0")
        self.assertNotIn("software_package_id", next(iter(fleet.policies.values())))

    def test_leftover_packages_from_earlier_versions(self):
        """Titles that already piled up packages get the first one replaced."""
        fleet = FakeFleet()
        fleet.add_package("1.0")
        _, extra = fleet.add_package("2.0")
        _, output = self._import(fleet, "3.0", display_name="My App")
        self.assertEqual(fleet.versions(), ["3.0", "2.0"])
        self.assertEqual(fleet.policy_version(), "3.0")
        self.assertIn(f"App-2.0.pkg (version 2.0, ID {extra['installer_id']})", output)
        # Needs installer_id on a title with several packages.
        self.assertEqual(next(iter(fleet.titles.values()))["display_name"], "My App")
        self.assertNotIn("Failed", output)

    def test_existing_package_rerun_fixes_policy(self):
        """Rerunning the current version points the policy at it, not the oldest."""
        fleet = FakeFleet()
        fleet.add_package("1.0")
        fleet.add_package("2.0")
        fi, output = self._import(fleet, "2.0", display_name="My App")
        self.assertEqual(fleet.versions(), ["1.0", "2.0"])
        self.assertEqual(fleet.policy_version(), "2.0")
        self.assertNotIn("Failed", output)
        self.assertNotIn("fleet_importer_summary_result", fi.env)

    def test_label_variants_are_kept_separate(self):
        fleet = FakeFleet()
        self._import(fleet, "1.0", labels_include_any=["Intel"])
        _, output = self._import(fleet, "1.1", labels_include_any=["Apple silicon"])
        self.assertEqual(fleet.versions(), ["1.0", "1.1"])
        self.assertIn("If you changed this recipe's labels", output)
        _, output = self._import(fleet, "2.0", labels_include_any=["Apple silicon"])
        self.assertEqual(fleet.versions(), ["1.0", "2.0"])
        self.assertEqual(fleet.policy_version(), "2.0")
        self.assertNotIn("Warning", output)

    def _warning(self, fi):
        return fi.env.get("fleet_importer_warning_summary_result")

    def test_leftovers_are_in_the_run_summary_until_deleted(self):
        fleet = FakeFleet()
        fleet.add_package("1.0")
        title, extra = fleet.add_package("2.0")
        # Once when importing a new version, then again when nothing is new.
        for _ in range(2):
            fi, _ = self._import(fleet, "3.0")
            warning = self._warning(fi)
            self.assertEqual(warning["data"]["name"], "App")
            self.assertEqual(warning["data"]["title_id"], str(title["id"]))
            self.assertEqual(
                warning["data"]["packages"],
                f"App-2.0.pkg (version 2.0, ID {extra['installer_id']})",
            )
            self.assertIn("Delete", warning["data"]["action"])
        title["packages"].remove(extra)
        fi, _ = self._import(fleet, "3.0")
        self.assertIsNone(self._warning(fi))

    def test_label_mismatch_is_in_the_run_summary_once(self):
        fleet = FakeFleet()
        self._import(fleet, "1.0", labels_include_any=["Intel"])
        fi, _ = self._import(fleet, "1.1", labels_include_any=["Apple silicon"])
        self.assertIn("labels", self._warning(fi)["data"]["action"])
        self.assertIn("App-1.0.pkg", self._warning(fi)["data"]["packages"])
        # Deliberate variants don't warn on every run.
        for version in ("1.1", "2.0"):
            fi, _ = self._import(fleet, version, labels_include_any=["Apple silicon"])
            self.assertIsNone(self._warning(fi))

    def test_warning_summary_is_usable_by_autopkg(self):
        fleet = FakeFleet()
        fleet.add_package("1.0")
        fleet.add_package("2.0")
        fi, _ = self._import(fleet, "3.0")
        warning = self._warning(fi)
        # AutoPkg only reads declared outputs, and calls len() on each value.
        self.assertIn("fleet_importer_warning_summary_result", fi.output_variables)
        self.assertEqual(set(warning["report_fields"]), set(warning["data"]))
        for value in warning["data"].values():
            self.assertIsInstance(value, str)

    def test_no_warning_summary_when_nothing_needs_attention(self):
        for multi_package in (False, True):
            with self.subTest(multi_package=multi_package):
                fleet = FakeFleet(multi_package)
                for version in ("1.0", "2.0"):
                    fi, _ = self._import(
                        fleet,
                        version,
                        fleet_importer_warning_summary_result={"stale": True},
                    )
                    self.assertIsNone(self._warning(fi))

    def test_include_and_exclude_labels_are_not_confused(self):
        fleet = FakeFleet()
        self._import(fleet, "1.0", labels_include_any=["Beta"])
        self._import(fleet, "2.0", labels_exclude_any=["Beta"])
        self.assertEqual(fleet.versions(), ["1.0", "2.0"])

    def test_title_found_by_name_without_bundle_id(self):
        fleet = FakeFleet()
        fleet.add_package("1.0", title_name="App")
        query = "SELECT 1 WHERE '%VERSION%' != '';"
        self._import(fleet, "2.0", extracted=None, auto_update_policy_query=query)
        self.assertEqual(fleet.versions(), ["2.0"])

    def test_same_name_different_software_is_not_replaced(self):
        """Fleet rejects the replacement, so it's uploaded as its own title."""
        fleet = FakeFleet()
        fleet.add_package("1.0", bundle_id="com.other.app", title_name="App")
        self._import(fleet, "2.0")
        self.assertEqual(fleet.versions(), ["1.0", "2.0"])
        self.assertEqual(len(fleet.titles), 2)
        self.assertEqual(fleet.policy_version(), "2.0")

    def test_fleet_maintained_app_is_not_replaced(self):
        fleet = FakeFleet()
        fleet.add_package("1.0", fleet_maintained_app_id=7)
        self._import(fleet, "2.0")
        self.assertIn("1.0", fleet.versions())
        self.assertIn(("POST", "/software/package"), fleet.requests)

    def test_failed_replacement_does_not_add_a_package(self):
        fleet = FakeFleet()
        fleet.add_package("1.0")

        def fail(req, title):
            fleet._error(req, 500, "database is down")

        fleet._edit = fail
        fi, output = self._import(fleet, "2.0")
        self.assertEqual(fleet.versions(), ["1.0"])
        self.assertIn("Failed to replace the existing installer", output)
        self.assertNotIn("fleet_importer_summary_result", fi.env)


class TestDroppedCategories(unittest.TestCase):
    """Fleet silently drops categories it has no match for in the fleet."""

    CATEGORY_SUMMARY = "fleet_importer_category_warning_summary_result"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _import(self, fleet, version, categories, **env):
        return TestPackageReplacement._import(
            self, fleet, version, categories=categories, automatic_update=False, **env
        )

    def _warning(self, fi):
        warning = fi.env.get(self.CATEGORY_SUMMARY)
        return warning["data"] if warning else None

    def test_known_categories_do_not_warn(self):
        fleet = FakeFleet()
        fi, _ = self._import(fleet, "1.0", ["Productivity", "🛠️ Utilities"])
        self.assertIsNone(self._warning(fi))

    def test_dropped_category_is_in_the_run_summary(self):
        fleet = FakeFleet()
        fleet.categories.remove("🛠️ Utilities")
        fi, messages = self._import(fleet, "1.0", ["Productivity", "Utilities"])
        title_id = fi.env["fleet_title_id"]
        self.assertEqual(
            self._warning(fi),
            {
                "name": "App",
                "title_id": str(title_id),
                "missing": "Utilities",
                "saved": "🖥️ Productivity",
            },
        )
        self.assertIn("didn't save", messages)

    def test_replacing_a_package_also_checks(self):
        fleet = FakeFleet()
        self._import(fleet, "1.0", ["Productivity"])
        fi, _ = self._import(fleet, "2.0", ["Productivity", "Internal tools"])
        self.assertEqual(fleet.versions(), ["2.0"])
        self.assertEqual(self._warning(fi)["missing"], "Internal tools")

    def test_replacing_before_fleet_4_90_also_checks(self):
        fleet = FakeFleet(multi_package=False)
        self._import(fleet, "1.0", ["Productivity"])
        fi, _ = self._import(fleet, "2.0", ["Productivity", "Internal tools"])
        self.assertEqual(fleet.versions(), ["2.0"])
        self.assertEqual(self._warning(fi)["missing"], "Internal tools")

    def test_fleet_4_74_has_fewer_built_in_categories(self):
        fleet = FakeFleet(multi_package=False)
        fleet.categories = list(PLAIN_CATEGORIES)
        fi, _ = self._import(fleet, "1.0", ["Productivity", "Security"])
        self.assertEqual(self._warning(fi)["missing"], "Security")
        self.assertEqual(self._warning(fi)["saved"], "Productivity")

    def test_case_and_variation_selectors_do_not_matter(self):
        fleet = FakeFleet()
        # "🖥 productivity" has no variation selector (U+FE0F) and is lower case.
        fi, _ = self._import(fleet, "1.0", ["\U0001f5a5 productivity", "BROWSERS"])
        self.assertEqual(
            fleet.titles[fi.env["fleet_title_id"]]["packages"][0]["categories"],
            ["🖥️ Productivity"],
        )
        # BROWSERS isn't an old name Fleet maps (that's exact), so it's dropped.
        self.assertEqual(self._warning(fi)["missing"], "BROWSERS")

    def test_every_category_dropped(self):
        fleet = FakeFleet()
        fi, _ = self._import(fleet, "1.0", ["Internal tools"])
        self.assertEqual(self._warning(fi)["saved"], "none")

    def test_no_categories_requested(self):
        fleet = FakeFleet()
        fi, _ = self._import(fleet, "1.0", [])
        self.assertIsNone(self._warning(fi))

    def test_no_warning_when_fleet_does_not_say(self):
        fleet = FakeFleet()
        fleet.categories_in_response = False
        for version in ("1.0", "2.0"):
            fi, _ = self._import(fleet, version, ["Internal tools"])
            self.assertIsNone(self._warning(fi))

    def test_warning_clears_once_fixed(self):
        fleet = FakeFleet()
        fi, _ = self._import(fleet, "1.0", ["Internal tools"])
        self.assertIsNotNone(self._warning(fi))
        fleet.categories.append("Internal tools")
        fi, _ = self._import(
            fleet, "2.0", ["Internal tools"], **{self.CATEGORY_SUMMARY: {"stale": 1}}
        )
        self.assertIsNone(self._warning(fi))

    def test_summary_is_usable_by_autopkg(self):
        fleet = FakeFleet()
        fi, _ = self._import(fleet, "1.0", ["Internal tools"])
        warning = fi.env[self.CATEGORY_SUMMARY]
        self.assertIn(self.CATEGORY_SUMMARY, fi.output_variables)
        self.assertEqual(set(warning["report_fields"]), set(warning["data"]))
        for value in warning["data"].values():
            self.assertIsInstance(value, str)


class TestLabelsIncludeAll(unittest.TestCase):
    """labels_include_all: available on hosts with every one of these labels."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _import(self, fleet, version, **env):
        return TestPackageReplacement._import(self, fleet, version, **env)

    @staticmethod
    def _labels(package):
        return FleetImporter.FleetImporter._package_labels(package)

    def test_new_package_is_scoped_to_all_labels(self):
        fleet = FakeFleet()
        self._import(fleet, "1.0", labels_include_all=["Engineering", "Apple silicon"])
        ((title_id, title),) = fleet.titles.items()
        (package,) = title["packages"]
        self.assertEqual(
            self._labels(package), (set(), set(), {"Engineering", "Apple silicon"})
        )

    def test_new_version_replaces_the_package_with_the_same_labels(self):
        fleet = FakeFleet()
        labels = ["Engineering", "Apple silicon"]
        self._import(fleet, "1.0", labels_include_all=["Engineering"])
        self._import(fleet, "1.0", labels_include_all=labels)
        fi, _ = self._import(fleet, "2.0", labels_include_all=labels)
        (title,) = fleet.titles.values()
        by_labels = {
            frozenset(self._labels(p)[2]): p["version"] for p in title["packages"]
        }
        # The variant scoped to Engineering alone is left alone.
        self.assertEqual(
            by_labels,
            {frozenset({"Engineering"}): "1.0", frozenset(labels): "2.0"},
        )
        self.assertEqual(fleet.policy_version(), "2.0")

    def test_replacement_keeps_the_labels(self):
        """The edit request has to send them too, or Fleet would drop them."""
        fleet = FakeFleet()
        self._import(fleet, "1.0", labels_include_all=["Engineering"])
        self._import(fleet, "2.0", labels_include_all=["Engineering"])
        (title,) = fleet.titles.values()
        (package,) = title["packages"]
        self.assertEqual(package["version"], "2.0")
        self.assertEqual(self._labels(package)[2], {"Engineering"})
        self.assertIn(
            ("PATCH", f"/software/titles/{title['id']}/package"), fleet.requests
        )

    def test_fleet_5(self):
        fleet = FakeFleet(fleet5=True)
        self._import(fleet, "1.0", labels_include_all=["Engineering"])
        self._import(fleet, "2.0", labels_include_all=["Engineering"])
        self.assertEqual(fleet.versions(), ["2.0"])

    def test_before_fleet_4_84_it_stops_before_uploading(self):
        for version in ("4.74.0", "4.83.2"):
            with self.subTest(version=version):
                fleet = FakeFleet(multi_package=False)
                fleet.version = version
                with self.assertRaises(FleetImporter.ProcessorError) as raised:
                    self._import(fleet, "1.0", labels_include_all=["Engineering"])
                self.assertIn("Fleet 4.84", str(raised.exception))
                self.assertEqual(fleet.titles, {})

    def test_fleet_4_84_is_enough(self):
        fleet = FakeFleet(multi_package=False)
        fleet.version = "4.84.0"
        self._import(fleet, "1.0", labels_include_all=["Engineering"])
        self.assertEqual(fleet.versions(), ["1.0"])

    def test_older_fleet_is_fine_without_it(self):
        fleet = FakeFleet(multi_package=False)
        fleet.version = "4.74.0"
        self._import(fleet, "1.0", labels_include_any=["Engineering"])
        self.assertEqual(fleet.versions(), ["1.0"])

    def test_only_one_kind_of_label(self):
        for other in ("labels_include_any", "labels_exclude_any"):
            with self.subTest(other=other):
                fleet = FakeFleet()
                with self.assertRaises(FleetImporter.ProcessorError) as raised:
                    self._import(
                        fleet,
                        "1.0",
                        labels_include_all=["Engineering"],
                        **{other: ["Beta"]},
                    )
                self.assertIn("Only one of", str(raised.exception))
                self.assertEqual(fleet.requests, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
