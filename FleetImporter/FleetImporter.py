# -*- coding: utf-8 -*-
#
# FleetImporter AutoPkg Processor
#
# Uploads a package to Fleet for software deployment.
#
# Requires: Python 3.9+
#

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import certifi
import yaml
from autopkglib import Processor, ProcessorError

__all__ = ["FleetImporter"]

# boto3 is only required for GitOps mode (S3 uploads)
# It will be imported lazily when needed to avoid requiring it for direct mode
boto3 = None
ClientError = None
NoCredentialsError = None

# Constants for improved readability
DEFAULT_PLATFORM = "darwin"

# Fleet version constants
FLEET_MINIMUM_VERSION = "4.74.0"
# Fleet 4.84 added labels_include_all for packages. Older servers would ignore
# it and make the package available to every host.
FLEET_LABELS_INCLUDE_ALL_VERSION = (4, 84)
LABEL_KEYS = ("labels_include_any", "labels_exclude_any", "labels_include_all")
# Version assumed for 0.0.0-SNAPSHOT builds. Snapshots are built from Fleet's
# main branch, which is Fleet 5, so they need the Fleet 5 API routes.
FLEET_SNAPSHOT_VERSION = "5.0.0"

# HTTP timeout constants (in seconds)
FLEET_VERSION_TIMEOUT = 30
FLEET_UPLOAD_TIMEOUT = 900  # 15 minutes for large packages

# Fleet 4.90+ stores its built-in categories with emoji and still accepts the
# old plain names (LegacySoftwareCategoryNames in Fleet's server/fleet).
LEGACY_CATEGORY_NAMES = {
    "Browsers": "🌎 Browsers",
    "Communication": "👬 Communication",
    "Developer tools": "🧰 Developer tools",
    "Productivity": "🖥️ Productivity",
    "Security": "🔐 Security",
    "Support": "🛟 Support",
    "Utilities": "🛠️ Utilities",
}

# Matches an AutoPkg "%VARIABLE%" reference left unsubstituted because the
# variable was undefined. Shared by _validate_autopkg_input and main()'s
# direct-mode FLEET_API_* fallback.
_UNSUBSTITUTED_VAR_RE = re.compile(r"^%[a-zA-Z_][a-zA-Z0-9_]*%$")


def _is_unresolved_autopkg_value(value) -> bool:
    """Whether an AutoPkg processor input needs fallback resolution.

    True for missing/empty values (None, "", whitespace-only) and for
    unsubstituted "%VAR%" placeholders. Non-string values (e.g. an int
    team_id) count as explicitly set and are honored as-is so re.match
    never sees a non-string.
    """
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return True
    return bool(_UNSUBSTITUTED_VAR_RE.match(stripped))


class FleetImporter(Processor):
    """
    Upload AutoPkg-built installer packages to Fleet for software deployment.

    This processor uploads software packages (.pkg files) to Fleet and configures
    deployment settings including self-service availability, automatic installation,
    host targeting via labels, and custom install/uninstall scripts.

    Dependencies:
        - boto3>=1.18.0: Required for GitOps mode S3 operations. Will be automatically
          installed if not present when GitOps mode is used.
        - Native Python libraries only for direct mode (no external dependencies)
    """

    description = __doc__
    input_variables = {
        # --- Required basics ---
        "pkg_path": {
            "required": True,
            "description": "Path to the built .pkg from AutoPkg.",
        },
        "software_title": {
            "required": True,
            "description": "Human-readable software title, e.g., 'Firefox.app'.",
        },
        "version": {
            "required": True,
            "description": "Software version string.",
        },
        "platform": {
            "required": False,
            "default": DEFAULT_PLATFORM,
            "description": "Platform (darwin|windows|linux|ios|ipados). Default: darwin",
        },
        # --- Fleet API (required for direct mode, optional for GitOps mode) ---
        "fleet_api_base": {
            "required": False,
            "description": "Fleet base URL, e.g., https://fleet.example.com (required for direct mode)",
        },
        "fleet_api_token": {
            "required": False,
            "description": "Fleet API token (Bearer) (required for direct mode).",
        },
        "fleet_id": {
            "required": False,
            "description": "Fleet ID to upload the package to (required for direct mode; 0 is Unassigned). If not set, read from the FLEET_ID preference. Sent to Fleet as team_id on Fleet 4 and fleet_id on Fleet 5.",
        },
        "team_id": {
            "required": False,
            "description": "Deprecated: use fleet_id. Read from the FLEET_TEAM_ID preference if not set.",
        },
        # --- GitOps mode ---
        "gitops_mode": {
            "required": False,
            "default": False,
            "description": "Enable GitOps mode: upload to S3 and create PR instead of direct Fleet upload.",
        },
        "aws_s3_bucket": {
            "required": False,
            "description": "S3 bucket name for package storage (required for GitOps mode).",
        },
        "aws_cloudfront_domain": {
            "required": False,
            "description": "CloudFront distribution domain (required for GitOps mode), e.g., cdn.example.com",
        },
        "gitops_repo_url": {
            "required": False,
            "description": "GitOps repository URL (required for GitOps mode), e.g., https://github.com/org/fleet-gitops.git. GitHub Enterprise hosts (e.g., https://github.example.com/...) are supported. Use FLEET_GITOPS_REPO_URL environment variable.",
        },
        "gitops_software_dir": {
            "required": False,
            "default": "platforms/macos/software",
            "description": "Directory for software package YAMLs within GitOps repo (default: platforms/macos/software). Use FLEET_GITOPS_SOFTWARE_DIR environment variable.",
        },
        "gitops_scripts_dir": {
            "required": False,
            "default": "platforms/macos/scripts",
            "description": "Directory for install/uninstall/post-install scripts and pre-install queries within GitOps repo (default: platforms/macos/scripts). Use FLEET_GITOPS_SCRIPTS_DIR environment variable.",
        },
        "gitops_icons_dir": {
            "required": False,
            "default": "platforms/all/icons",
            "description": "Directory for software icons within GitOps repo (default: platforms/all/icons). Use FLEET_GITOPS_ICONS_DIR environment variable.",
        },
        "gitops_policies_dir": {
            "required": False,
            "default": "platforms/macos/policies",
            "description": "Directory for auto-update policy YAMLs within GitOps repo (default: platforms/macos/policies). Use FLEET_GITOPS_POLICIES_DIR environment variable.",
        },
        # No "default" on these two: AutoPkg would fill it in, and the
        # deprecated name would always look set. _resolve_renamed_settings()
        # applies the default.
        "gitops_fleet_yaml_path": {
            "required": False,
            "description": "Path to the fleet YAML file within the GitOps repo, e.g. fleets/fleet-name.yml (default: fleets/workstations.yml). If not set, read from the FLEET_GITOPS_FLEET_YAML_PATH preference.",
        },
        "gitops_team_yaml_path": {
            "required": False,
            "description": "Deprecated: use gitops_fleet_yaml_path. Read from FLEET_GITOPS_TEAM_YAML_PATH if not set.",
        },
        "github_token": {
            "required": False,
            "description": "GitHub personal access token for cloning and creating PRs. Use FLEET_GITOPS_GITHUB_TOKEN environment variable. Either this OR the github_app_* inputs are required for GitOps mode; App credentials are preferred so PRs are authored by the App's bot identity rather than a human user.",
        },
        "github_app_id": {
            "required": False,
            "description": "GitHub App ID (numeric). When github_app_id, github_app_installation_id, and github_app_private_key_path are all set, a short-lived installation access token is minted and used in place of github_token. Use FLEET_GITOPS_GITHUB_APP_ID environment variable.",
        },
        "github_app_installation_id": {
            "required": False,
            "description": "GitHub App installation ID (numeric). Found at the URL of the App's installation on the org/repo. Use FLEET_GITOPS_GITHUB_APP_INSTALLATION_ID environment variable.",
        },
        "github_app_private_key_path": {
            "required": False,
            "description": "Filesystem path to the GitHub App's private key in PEM format (chmod 600). The key is never logged and is passed to openssl via -sign. Use FLEET_GITOPS_GITHUB_APP_PRIVATE_KEY_PATH environment variable.",
        },
        "github_app_bot_slug": {
            "required": False,
            "description": "The GitHub App's slug (the bot account login is '<slug>[bot]', e.g. 'my-fleet-app' for 'my-fleet-app[bot]'). Required when using GitHub App auth so the commit author label uses the correct bot name. Use FLEET_GITOPS_GITHUB_APP_BOT_SLUG environment variable.",
        },
        "github_app_bot_user_id": {
            "required": False,
            "description": "Numeric user ID of the App's bot account ('<slug>[bot]'). This is a DIFFERENT integer from the App ID — find it via https://api.github.com/users/<slug>%5Bbot%5D (response 'id' field) or the equivalent on your GitHub Enterprise host. Required when using GitHub App auth so commits link to the bot's GitHub profile via the noreply email format. Use FLEET_GITOPS_GITHUB_APP_BOT_USER_ID environment variable.",
        },
        "github_repo_base_branch": {
            "required": False,
            "default": "main",
            "description": "Base branch of GitOps repository used as destination for pull requests. If undefined, defaults to main.",
        },
        "s3_retention_versions": {
            "required": False,
            "default": 0,
            "description": "Number of old versions to retain per software title in S3. Set to 0 to disable pruning (default: 0).",
        },
        # --- AWS Configuration (required for GitOps mode) ---
        "aws_access_key_id": {
            "required": False,
            "description": "AWS access key ID for S3 operations (required for GitOps mode).",
        },
        "aws_secret_access_key": {
            "required": False,
            "description": "AWS secret access key for S3 operations (required for GitOps mode).",
        },
        "aws_default_region": {
            "required": False,
            "default": "us-east-1",
            "description": "AWS region for S3 operations (default: us-east-1).",
        },
        # --- Fleet deployment options ---
        "self_service": {
            "required": False,
            "default": True,
            "description": "Whether the package is available for self-service installation.",
        },
        "automatic_install": {
            "required": False,
            "default": False,
            "description": (
                "macOS-only: automatically install on hosts that don't have this "
                "software. Direct mode: Fleet adds an install policy when the title "
                "is first created. GitOps mode: FleetImporter writes an install "
                "policy next to the auto-update policy."
            ),
        },
        "setup_experience": {
            "required": False,
            "default": False,
            "description": (
                "GitOps mode only: install this software on new Macs during "
                "setup (Fleet's setup experience). Direct mode ignores it."
            ),
        },
        "labels_include_any": {
            "required": False,
            "default": [],
            "description": "List of label names - software is available on hosts with ANY of these labels.",
        },
        "labels_exclude_any": {
            "required": False,
            "default": [],
            "description": "List of label names - software is excluded from hosts with ANY of these labels.",
        },
        "labels_include_all": {
            "required": False,
            "default": [],
            "description": "List of label names - software is available on hosts with ALL of these labels. Fleet 4.84+. Use only one of labels_include_any, labels_exclude_any or labels_include_all.",
        },
        "install_script": {
            "required": False,
            "default": "",
            "description": "Custom install script - either inline script body (string) or path to .sh file (relative to recipe dir or absolute).",
        },
        "uninstall_script": {
            "required": False,
            "default": "",
            "description": "Custom uninstall script - either inline script body (string) or path to .sh file (relative to recipe dir or absolute).",
        },
        "icon": {
            "required": False,
            "default": "",
            "description": "Path to PNG icon file (square, 120x120 to 1024x1024 px) to upload to Fleet. If not provided, will attempt to extract icon from app bundle automatically.",
        },
        "pre_install_query": {
            "required": False,
            "default": "",
            "description": "Pre-install osquery SQL condition.",
        },
        "post_install_script": {
            "required": False,
            "default": "",
            "description": "Post-install script - either inline script body (string) or path to .sh file (relative to recipe dir or absolute).",
        },
        "categories": {
            "required": False,
            "default": [],
            "description": "List of category names to group self-service software in Fleet Desktop (e.g., ['Productivity', 'Browser']).",
        },
        "display_name": {
            "required": False,
            "default": "",
            "description": "Custom display name for the software in Fleet (e.g., 'CrowdStrike Falcon' instead of 'Falcon.app'). If not provided, Fleet will use the software_title.",
        },
        # --- Auto-update policy options ---
        "automatic_update": {
            "required": False,
            "default": False,
            "description": "Enable auto-update policy creation. Creates a Fleet policy that automatically installs software on devices with outdated versions.",
        },
        "auto_update_policy_name": {
            "required": False,
            "default": "autopkg-auto-update-%NAME%",
            "description": "Template for auto-update policy name. Use %NAME% as placeholder for software title (default: autopkg-auto-update-%NAME%).",
        },
        "auto_update_policy_query": {
            "required": False,
            "default": "",
            "description": "Query template for auto-update policy. Use %VERSION% as placeholder for version number. If not specified, a default query using bundle_identifier will be generated (macOS apps only).",
        },
    }

    output_variables = {
        "fleet_title_id": {"description": "Created/updated Fleet software title ID."},
        "fleet_installer_id": {"description": "Installer ID in Fleet."},
        "hash_sha256": {
            "description": "SHA-256 of the package (from Fleet's response in direct mode, computed locally or from S3 in GitOps mode)."
        },
        "cloudfront_url": {
            "description": "CloudFront URL for the uploaded package (GitOps mode only)."
        },
        "pull_request_url": {
            "description": "URL of the created pull request (GitOps mode only)."
        },
        "git_branch": {
            "description": "Name of the Git branch created for the PR (GitOps mode only)."
        },
        "fleet_importer_summary_result": {
            "description": "Summary of the FleetImporter run. This variable is ingested by AutoPkg's own `summary_results`, and outputted into the PLIST report created when running AutoPkg with `--report-plist`. Note that this variable will only be set when a package is uploaded to Fleet (direct mode) or a pull request is created (GitOps mode)."
        },
        "fleet_importer_deprecation_summary_result": {
            "description": "Deprecated settings this recipe still uses, and what to rename them to, shown in AutoPkg's run summary and report plist. Only set when one is in use."
        },
        "fleet_importer_policy_warning_summary_result": {
            "description": "Old global auto-update policies to delete in Fleet, shown in AutoPkg's run summary and report plist. Only set when one is found (direct mode, FLEET_ID 0 with automatic_update)."
        },
        "fleet_importer_category_warning_summary_result": {
            "description": "Categories Fleet didn't save because it has no category by that name in this fleet, shown in AutoPkg's run summary and report plist. Only set when one is dropped (direct mode)."
        },
        "fleet_importer_warning_summary_result": {
            "description": "Software titles with packages that need attention in Fleet, shown in AutoPkg's run summary and report plist. Only set when there's something to do (direct mode, Fleet 4.90+)."
        },
    }

    def _get_ssl_context(self):
        """Create an SSL context using certifi's CA bundle."""
        return ssl.create_default_context(cafile=certifi.where())

    def _build_version_query(
        self, version: str, query_template: str = None, bundle_id: str = None
    ) -> str:
        """Build osquery query to detect outdated software versions.

        Supports two modes:
        1. Template mode: Use provided query_template with %VERSION% placeholder
        2. Default mode: Generate query using bundle_identifier and version_compare()

        Args:
            version: Current version to check against
            query_template: Optional query template with %VERSION% placeholder
            bundle_id: App bundle identifier (required for default mode)

        Returns:
            osquery SQL query string with version substituted

        Raises:
            ProcessorError: If template mode is used without query_template,
                          or default mode is used without bundle_id
        """
        # Sanitize version for SQL (escape single quotes)
        safe_version = version.replace("'", "''")

        if query_template:
            # Template mode: Replace %VERSION% placeholder with actual version
            query = query_template.replace("%VERSION%", safe_version)
            return query
        elif bundle_id:
            # Default mode: Generate query using apps table and version_compare
            # This is the legacy behavior for macOS apps
            safe_bundle_id = bundle_id.replace("'", "''")

            # Build query using apps table for version checking
            # Policy passes when no instances exist with incorrect version
            # This means: app not installed OR all instances have correct version
            # Policy fails when any instance has wrong version (needs update)
            safe_bundle_id = bundle_id.replace("'", "''")

            query = (
                f"SELECT 1 WHERE NOT EXISTS ("
                f"SELECT 1 FROM apps WHERE bundle_identifier = '{safe_bundle_id}' "
                f"AND bundle_short_version != '{safe_version}'"
                f");"
            )
            return query
        else:
            raise ProcessorError(
                "Either query_template or bundle_id must be provided to build version query"
            )

    def _format_policy_name(self, software_title: str, template: str = None) -> str:
        """Format policy name from template.

        Args:
            software_title: Software title to use in policy name
            template: Optional template string with %NAME% placeholder

        Returns:
            Formatted policy name
        """
        if template is None:
            template = self.env.get(
                "auto_update_policy_name", "autopkg-auto-update-%NAME%"
            )

        # Create slug from software title (lowercase, hyphens only)
        slug = self._slugify(software_title)

        # Replace %NAME% placeholder with slug
        policy_name = template.replace("%NAME%", slug)

        return policy_name

    # Major Fleet version, set after the server version check. Defaults to the
    # 4.x API routes until the version is known.
    _fleet_major = 4

    @property
    def _fleet_id_param(self) -> str:
        """Name of the fleet ID query parameter and form field.

        Fleet 5 renamed team_id to fleet_id and rejects team_id (422). Every
        Fleet 4 release accepts team_id (4.82+ also accepts fleet_id, but
        not on every endpoint), so Fleet 4 keeps the name it always used.

        TODO: always use fleet_id when Fleet 4 support ends.
        """
        return "fleet_id" if self._fleet_major >= 5 else "team_id"

    @staticmethod
    def _parse_fleet_major(fleet_version: str) -> int:
        """Return the major version from a string like "5.0.0" or "4.74.1-dev"."""
        try:
            return int(fleet_version.split("-")[0].split(".")[0])
        except (ValueError, IndexError, AttributeError):
            return 4

    def _policy_urls(self, fleet_api_base: str, fleet_id: int) -> tuple[str, str, str]:
        """Return (list_url, create_url, item_url_template) for fleet policies.

        Fleet 5 removed the per-team routes in favor of /policies, with fleet_id
        as a query parameter (list) or in the request body (create). Fleet 4
        keeps /teams/{id}/policies, which every 4.x release serves (4.82+ as
        a deprecated alias of /fleets/{id}/policies). fleet_id 0 is the
        Unassigned fleet ("No team") on both versions.
        item_url_template takes a {policy_id} placeholder.

        TODO: drop the 4.x branch when Fleet 4 support ends.
        """
        api = f"{fleet_api_base}/api/v1/fleet"
        if self._fleet_major >= 5:
            return (
                f"{api}/policies?fleet_id={fleet_id}",
                f"{api}/policies",
                f"{api}/policies/{{policy_id}}",
            )
        root = f"{api}/teams/{fleet_id}/policies"
        return (root, root, f"{root}/{{policy_id}}")

    def _find_existing_policy(
        self, fleet_api_base: str, fleet_token: str, fleet_id: int, policy_name: str
    ) -> dict | None:
        """Find existing policy by name.

        Args:
            fleet_api_base: Fleet base URL
            fleet_token: Fleet API token
            fleet_id: Fleet ID (0 for Unassigned)
            policy_name: Policy name to search for

        Returns:
            Policy dict if found, None otherwise
        """
        try:
            endpoint, _, _ = self._policy_urls(fleet_api_base, fleet_id)

            headers = {
                "Authorization": f"Bearer {fleet_token}",
                "Accept": "application/json",
            }
            req = urllib.request.Request(endpoint, headers=headers)

            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() == 200:
                    data = json.loads(resp.read().decode())
                    policies = data.get("policies") or []

                    # Search for policy by name, in the target fleet only.
                    # The list endpoints return only that fleet's policies
                    # (Fleet 4 puts global ones under inherited_policies;
                    # Fleet 5.0 leaves them out), but a global policy with
                    # the same name must never match: Fleet won't attach the
                    # install automation to it. Global policies report null,
                    # and Unassigned reports 0, so compare exactly. Fleet 5
                    # reports team_id null on every policy, so read the
                    # field for this version.
                    fleet_key = self._fleet_id_param
                    for policy in policies:
                        if policy.get("name") != policy_name:
                            continue
                        if fleet_key in policy and policy[fleet_key] != fleet_id:
                            continue
                        return policy
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
        ) as e:
            self.output(f"Warning: Could not query policies: {e}")

        return None

    def _warn_about_global_policy(
        self, fleet_api_base: str, fleet_token: str, policy_name: str
    ):
        """Warn if an old global policy has this auto-update policy's name.

        Before Fleet 5 support, fleet ID 0 created the auto-update policy as
        a global ("All fleets") policy, which never installed anything. It now
        goes in Unassigned, and the old global policy is left behind, reporting
        hosts as failing. Warn on every run until it's deleted, and set
        fleet_importer_policy_warning_summary_result for AutoPkg's run summary.
        FleetImporter never deletes it. A failed check doesn't stop the run.
        """
        api = f"{fleet_api_base}/api/v1/fleet"
        # Fleet 5 lists global policies at /policies without a fleet_id.
        url = f"{api}/policies" if self._fleet_major >= 5 else f"{api}/global/policies"
        headers = {
            "Authorization": f"Bearer {fleet_token}",
            "Accept": "application/json",
        }
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers),
                timeout=FLEET_VERSION_TIMEOUT,
                context=self._get_ssl_context(),
            ) as resp:
                policies = json.loads(resp.read().decode()).get("policies") or []
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
            AttributeError,
            TimeoutError,
            socket.timeout,
        ) as e:
            self.output(
                f"Could not check for an old global policy named {policy_name}: "
                f"{str(e) or type(e).__name__}"
            )
            return

        old = next((p for p in policies if p.get("name") == policy_name), None)
        if not old:
            return
        action = (
            "Delete this global policy in Fleet. It never installed updates, and "
            "the policy in Unassigned replaces it"
        )
        self.output(
            f"Warning: Old global policy {policy_name} (ID {old.get('id')}): {action}."
        )
        # AutoPkg measures every value with len(), so they must all be strings.
        self.env["fleet_importer_policy_warning_summary_result"] = {
            "summary_text": "The following old global policies can be deleted in Fleet:",
            "report_fields": ["policy", "policy_id", "action"],
            "data": {
                "policy": policy_name,
                "policy_id": str(old.get("id")),
                "action": action,
            },
        }

    def _create_or_update_policy_direct(
        self,
        fleet_api_base: str,
        fleet_token: str,
        fleet_id: int,
        software_title: str,
        version: str,
        title_id: int,
        pkg_path: str,
        package_id: int | None = None,
    ):
        """Create or update auto-update policy via Fleet API.

        Args:
            fleet_api_base: Fleet base URL
            fleet_token: Fleet API token
            fleet_id: Fleet ID (0 for Unassigned)
            software_title: Software title
            version: Software version
            title_id: Software title ID for linking policy to package
            pkg_path: Path to package file for bundle ID extraction
            package_id: Package the policy installs. Set this when the server
                supports several packages per title; with only a title ID, Fleet
                installs the title's first-added package.
        """
        # Build policy name
        policy_name = self._format_policy_name(software_title)
        self.output(f"Auto-update policy name: {policy_name}")
        if fleet_id == 0:
            self._warn_about_global_policy(fleet_api_base, fleet_token, policy_name)

        # Build version detection query
        query_template = self.env.get("auto_update_policy_query", "").strip()

        if query_template:
            # Use custom query template from recipe
            self.output("Using custom query template from recipe")
            query = self._build_version_query(version, query_template=query_template)
        else:
            # Fall back to default bundle_identifier-based query
            self.output(
                "No query template specified, using default bundle_identifier detection"
            )
            bundle_id = self._extract_bundle_id_from_pkg(Path(pkg_path))
            if not bundle_id:
                self.output(
                    f"Warning: Could not extract bundle ID from package and no query template provided. "
                    "Skipping auto-update policy creation."
                )
                return
            query = self._build_version_query(version, bundle_id=bundle_id)

        self.output(f"Auto-update policy query: {query}")

        # Check if policy already exists
        existing_policy = self._find_existing_policy(
            fleet_api_base, fleet_token, fleet_id, policy_name
        )

        # Prepare policy payload
        payload = {
            "name": policy_name,
            "query": query,
            "description": f"Auto-update policy for {software_title}. Managed by AutoPkg.",
            "resolution": f"This device will automatically install {software_title} {version}",
            "platform": "darwin",
            "critical": False,
            "software_title_id": title_id,
        }
        if package_id:
            # Accepted from Fleet 4.91.
            payload["software_package_id"] = package_id

        if self._fleet_major >= 5:
            # Fleet 5 requires automation_type with software_title_id on create
            # ("software_title_id requires automation_type"). Sending it on
            # update too lets a PATCH attach the install automation to a policy
            # that doesn't have it yet. Fleet 4 has no automation_type field.
            payload["automation_type"] = "software"

        _, create_endpoint, item_endpoint = self._policy_urls(fleet_api_base, fleet_id)

        headers = {
            "Authorization": f"Bearer {fleet_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        try:
            if existing_policy:
                # Update existing policy
                policy_id = existing_policy["id"]
                endpoint = item_endpoint.format(policy_id=policy_id)
                self.output(f"Updating existing auto-update policy (ID: {policy_id})")

                req = urllib.request.Request(
                    endpoint,
                    data=json.dumps(payload).encode(),
                    headers=headers,
                    method="PATCH",
                )
            else:
                # Create new policy
                endpoint = create_endpoint
                if self._fleet_major >= 5:
                    # Fleet 5 picks the policy's fleet from the request body.
                    payload["fleet_id"] = fleet_id
                self.output("Creating new auto-update policy")

                req = urllib.request.Request(
                    endpoint,
                    data=json.dumps(payload).encode(),
                    headers=headers,
                    method="POST",
                )

            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() in (200, 201):
                    response_data = json.loads(resp.read().decode())
                    policy_id = response_data.get("policy", {}).get("id")
                    self.output(
                        f"Auto-update policy {'updated' if existing_policy else 'created'} successfully (ID: {policy_id})"
                    )
                else:
                    raise ProcessorError(
                        f"Failed to create/update policy: {resp.getcode()}"
                    )
        except urllib.error.HTTPError as e:
            error_body = e.read().decode()
            raise ProcessorError(
                f"Failed to create/update auto-update policy: {e.code} {error_body}"
            )
        except urllib.error.URLError as e:
            raise ProcessorError(
                f"Failed to connect to Fleet API for policy creation: {e}"
            )

    def _create_or_update_policy_gitops(
        self,
        repo_dir: str,
        policies_dir: str,
        software_title: str,
        version: str,
        pkg_path: str,
        hash_sha256: str,
    ):
        """Create or update auto-update policy in GitOps repository.

        Args:
            repo_dir: Path to Git repository
            policies_dir: Repo-relative directory for policy YAMLs
                (e.g. platforms/macos/policies)
            software_title: Software title (used to reference the software package)
            version: Software version
            pkg_path: Path to package file for bundle ID extraction
            hash_sha256: SHA-256 hash of the package (used to reference the
                software package in install_software)

        Note:
            In GitOps mode, the policy references the software package by its
            SHA-256 hash. Fleet resolves the hash to the matching software
            title when it processes the GitOps configuration.
        """
        # Build policy name
        policy_name = self._format_policy_name(software_title)
        self.output(f"Auto-update policy name: {policy_name}")

        # Build version detection query
        query_template = self.env.get("auto_update_policy_query", "").strip()

        if query_template:
            # Use custom query template from recipe
            self.output("Using custom query template from recipe")
            query = self._build_version_query(version, query_template=query_template)
        else:
            # Fall back to default bundle_identifier-based query
            self.output(
                "No query template specified, using default bundle_identifier detection"
            )
            bundle_id = self._extract_bundle_id_from_pkg(Path(pkg_path))
            if not bundle_id:
                self.output(
                    f"Warning: Could not extract bundle ID from package and no query template provided. "
                    "Skipping auto-update policy creation."
                )
                return None
            query = self._build_version_query(version, bundle_id=bundle_id)

        self.output(f"Auto-update policy query: {query}")

        # Create policy YAML structure
        # In GitOps mode, reference the software package by its SHA-256 hash.
        # Fleet's install_software requires one of package_path, app_store_id,
        # hash_sha256, or fleet_maintained_app_slug (not a software title name).
        policy_yaml = {
            "name": policy_name,
            "query": query,
            "description": f"Auto-update policy for {software_title}. Managed by AutoPkg.",
            "resolution": f"This device will automatically install {software_title} {version}",
            "platform": "darwin",
            "critical": False,
            "install_software": {
                "hash_sha256": hash_sha256,
            },
        }

        # Create the policies directory if it doesn't exist
        policies_path = Path(repo_dir) / policies_dir
        policies_path.mkdir(parents=True, exist_ok=True)

        # Write policy file
        slug = self._slugify(software_title)
        policy_filename = f"{slug}.yml"
        policy_path = policies_path / policy_filename

        # Fleet expects a policy file referenced via `path:` to contain a list
        # of policies ([]*spec.Policy), even when there's only one. Writing a
        # bare object fails with: expected type []*spec.Policy but got object.
        self.output(f"Writing auto-update policy to: {policies_dir}/{policy_filename}")
        self._write_yaml(policy_path, [policy_yaml])

        # Return repo-relative path for Git operations
        return f"{policies_dir}/{policy_filename}"

    def _create_install_policy_gitops(
        self,
        repo_dir: str,
        policies_dir: str,
        software_title: str,
        pkg_path: str,
        hash_sha256: str,
    ):
        """Write a policy that installs the package on Macs that don't have it.

        This is what Fleet creates itself when a package is uploaded with
        automatic_install in direct mode: same name, description and query,
        so a fleet moving from direct mode to GitOps keeps one policy.

        Args:
            repo_dir: Path to Git repository
            policies_dir: Repo-relative directory for policy YAMLs
            software_title: Software title
            pkg_path: Path to package file for bundle ID extraction
            hash_sha256: SHA-256 hash of the package, for install_software

        Returns:
            Repo-relative path of the policy YAML, or None if the package has
            no bundle ID to check for.
        """
        bundle_id = self._extract_bundle_id_from_pkg(Path(pkg_path))
        if not bundle_id:
            self.output(
                "Warning: Could not extract a bundle ID from the package, so "
                "FleetImporter can't tell which Macs are missing it. Skipping "
                "the install policy."
            )
            return None

        safe_bundle_id = bundle_id.replace("'", "''")
        policy_yaml = {
            "name": f"[Install software] {software_title} (pkg)",
            "query": f"SELECT 1 FROM apps WHERE bundle_identifier = '{safe_bundle_id}';",
            "description": (
                f"Policy triggers automatic install of {software_title} on each "
                "host that's missing this software. Managed by AutoPkg."
            ),
            "resolution": f"This device will automatically install {software_title}",
            "platform": "darwin",
            "critical": False,
            "install_software": {
                "hash_sha256": hash_sha256,
            },
        }

        policies_path = Path(repo_dir) / policies_dir
        policies_path.mkdir(parents=True, exist_ok=True)
        policy_filename = f"{self._slugify(software_title)}-install.yml"
        self.output(f"Writing install policy to: {policies_dir}/{policy_filename}")
        # Fleet expects a list of policies in a file referenced via `path:`.
        self._write_yaml(policies_path / policy_filename, [policy_yaml])
        return f"{policies_dir}/{policy_filename}"

    def main(self):
        # Check if GitOps mode is enabled
        gitops_mode = bool(self.env.get("gitops_mode", False))
        self._import_occurred = False
        # clear any pre-existing summary results
        self.env.pop("fleet_importer_summary_result", None)
        self.env.pop("fleet_importer_warning_summary_result", None)
        self.env.pop("fleet_importer_policy_warning_summary_result", None)
        self.env.pop("fleet_importer_category_warning_summary_result", None)
        self.env.pop("fleet_importer_deprecation_summary_result", None)
        self._resolve_renamed_settings(gitops_mode)

        if gitops_mode:
            self._run_gitops_workflow()
        else:
            if _is_unresolved_autopkg_value(self.env.get("fleet_api_token")):
                self.env["fleet_api_token"] = self.env.get("FLEET_API_TOKEN")
            if _is_unresolved_autopkg_value(self.env.get("fleet_api_base")):
                self.env["fleet_api_base"] = self.env.get("FLEET_API_BASE")
            self._run_direct_upload_workflow()

        # Only report a summary when something was actually imported; skip
        # it on "nothing changed" paths (package/branch already exists,
        # etc.) so consumers of fleet_importer_summary_result (e.g. a
        # post-run webhook) don't see false "new items imported" reports.
        if self._import_occurred:
            self._build_run_summary()

    # Settings renamed to match Fleet 5, which calls teams "fleets":
    # (new input, new preference, old input, old preference, default, mode).
    # The old names keep working, with a deprecation warning.
    RENAMED_SETTINGS = (
        ("fleet_id", "FLEET_ID", "team_id", "FLEET_TEAM_ID", None, "direct"),
        (
            "gitops_fleet_yaml_path",
            "FLEET_GITOPS_FLEET_YAML_PATH",
            "gitops_team_yaml_path",
            "FLEET_GITOPS_TEAM_YAML_PATH",
            "fleets/workstations.yml",
            "gitops",
        ),
    )

    def _resolve_renamed_settings(self, gitops_mode: bool):
        """Set each renamed input from its new or old name.

        For each name, a processor argument beats a preference or recipe Input
        variable. If the new and old names are both set to different values,
        stop: guessing could upload to the wrong fleet. Old names in use are
        listed in fleet_importer_deprecation_summary_result, which AutoPkg shows
        in its run summary on every run, since processor output is hidden by
        default.
        """
        mode = "gitops" if gitops_mode else "direct"
        renames = []
        for (
            new_arg,
            new_pref,
            old_arg,
            old_pref,
            default,
            used_in,
        ) in self.RENAMED_SETTINGS:
            if used_in != mode:
                continue

            def first_set(*keys):
                for key in keys:
                    value = self.env.get(key)
                    if not _is_unresolved_autopkg_value(value):
                        return key, value
                return None, None

            new_key, new_value = first_set(new_arg, new_pref)
            old_key, old_value = first_set(old_arg, old_pref)
            renames += [
                f"{key} to {new}"
                for key, new in ((old_arg, new_arg), (old_pref, new_pref))
                if not _is_unresolved_autopkg_value(self.env.get(key))
            ]
            if new_key and old_key and str(new_value).strip() != str(old_value).strip():
                raise ProcessorError(
                    f"{new_key} is {new_value!r} but {old_key} is {old_value!r}. "
                    f"{old_key} is the old name for {new_key}, so FleetImporter "
                    f"can't tell which you want. Remove {old_key} from your AutoPkg "
                    "preferences and recipe overrides, and set only the new name."
                )
            value = new_value if new_key else old_value
            self.env[new_arg] = default if value is None else value

        if not renames:
            return
        self.output(
            "Warning: Deprecated FleetImporter settings: rename "
            f"{', '.join(renames)} in your AutoPkg preferences and recipe overrides."
        )
        recipe = os.path.basename(self.env.get("RECIPE_PATH", "")) or str(
            self.env.get("software_title", "")
        )
        recipe = re.sub(r"\.recipe(\.yaml|\.plist)?$", "", recipe)
        self.env["fleet_importer_deprecation_summary_result"] = {
            "summary_text": "The following recipes use deprecated FleetImporter "
            "settings. Rename them in your AutoPkg preferences and recipe overrides:",
            "report_fields": ["recipe", "rename"],
            "data": {"recipe": recipe, "rename": ", ".join(renames)},
        }

    def _build_run_summary(self):
        gitops_mode = bool(self.env.get("gitops_mode", False))
        summary = {
            "summary_text": "The following new items were imported into Fleet:",
            "report_fields": [
                "name",
                "version",
                "pkg_name",
                "pkg_sha256",
                "categories",
                "gitops_mode",
            ],
            "data": {
                "name": self.env.get("display_name", ""),
                "version": self.env.get("version", ""),
                "pkg_name": Path(self.env["pkg_path"]).name,
                "pkg_sha256": self.env.get("hash_sha256", ""),
                "categories": ",".join(self.env.get("categories", [])),
                "gitops_mode": str(gitops_mode),
            },
        }
        if gitops_mode:
            summary["report_fields"].append("git_branch")
            summary["report_fields"].append("pull_request_url")
            summary["report_fields"].append("cloudfront_url")
            summary["data"]["git_branch"] = self.env.get("git_branch", "")
            summary["data"]["pull_request_url"] = self.env.get("pull_request_url", "")
            summary["data"]["cloudfront_url"] = self.env.get("cloudfront_url", "")
        else:
            summary["report_fields"].append("title_id")
            summary["report_fields"].append("installer_id")
            summary["report_fields"].append("fleet_instance")
            summary["data"]["title_id"] = str(self.env.get("fleet_title_id", ""))
            summary["data"]["installer_id"] = str(
                self.env.get("fleet_installer_id", "")
            )
            summary["data"]["fleet_instance"] = self.env.get("fleet_api_base", "")

        self.env["fleet_importer_summary_result"] = summary

    def _run_direct_upload_workflow(self):
        """Run the original direct upload workflow to Fleet API."""
        # Validate inputs
        pkg_path = Path(self.env["pkg_path"]).expanduser().resolve()
        if not pkg_path.is_file():
            raise ProcessorError(f"pkg_path not found: {pkg_path}")

        software_title = self.env["software_title"].strip()
        version = self.env["version"].strip()
        # Platform parameter accepted for future use but not currently utilized
        _ = self.env.get("platform", DEFAULT_PLATFORM)  # noqa: F841

        # Validate required direct mode parameters
        fleet_api_base = self.env.get("fleet_api_base")
        fleet_token = self.env.get("fleet_api_token")
        fleet_id = self.env.get("fleet_id")

        # fleet_id can't use a truthiness check: 0 (the Unassigned fleet) is
        # valid, including as an int from a recipe or `defaults write -int`.
        if (
            not fleet_api_base
            or not fleet_token
            or _is_unresolved_autopkg_value(fleet_id)
        ):
            raise ProcessorError(
                "Direct mode requires: fleet_api_base, fleet_api_token, and fleet_id. "
                "These can be set via recipe Input variables or AutoPkg preferences:\n"
                "  defaults write com.github.autopkg FLEET_API_BASE 'https://fleet.example.com'\n"
                "  defaults write com.github.autopkg FLEET_API_TOKEN 'your-token'\n"
                "  defaults write com.github.autopkg FLEET_ID '1'"
            )

        # Now safe to use - strip/convert values
        fleet_api_base = fleet_api_base.rstrip("/")
        try:
            fleet_id = int(fleet_id)
        except (TypeError, ValueError):
            raise ProcessorError(
                f"fleet_id must be a number (0 for Unassigned), not {fleet_id!r}."
            )

        # Fleet deployment options
        self_service = bool(self.env.get("self_service", False))
        automatic_install = bool(self.env.get("automatic_install", False))
        if self.env.get("setup_experience"):
            # Fleet's API only sets install-during-setup by replacing the whole
            # setup software list for a fleet, so direct mode leaves it alone.
            self.output(
                "Warning: setup_experience only works in GitOps mode. In direct "
                "mode, choose setup software in Fleet under Controls > Setup "
                "experience."
            )
        labels_include_any = list(self.env.get("labels_include_any", []))
        labels_exclude_any = list(self.env.get("labels_exclude_any", []))
        labels_include_all = list(self.env.get("labels_include_all", []))
        categories = list(self.env.get("categories", []))

        # Display name: optional custom display name for Fleet UI
        # If not provided, use software_title as default
        display_name = self.env.get("display_name", "").strip()
        if not display_name:
            display_name = software_title

        # Resolve each script/query input to its literal content. Inputs may be
        # either an inline body or a path to a file containing one; see
        # _resolve_script_content for how the two are distinguished.
        install_script = self._resolve_script_content(
            self.env.get("install_script", "")
        )
        uninstall_script = self._resolve_script_content(
            self.env.get("uninstall_script", "")
        )
        pre_install_query = self._resolve_script_content(
            self.env.get("pre_install_query", "")
        )
        post_install_script = self._resolve_script_content(
            self.env.get("post_install_script", "")
        )

        # Validate label targeting - Fleet allows only one kind
        self._check_label_scope(
            labels_include_any, labels_exclude_any, labels_include_all
        )

        # Validate categories - required when self_service is enabled
        if self_service and not categories:
            raise ProcessorError(
                "CATEGORIES is required when SELF_SERVICE is true. Please specify at least one category."
            )

        # Query Fleet API to get server version
        self.output("Querying Fleet server version...")
        fleet_version = self._get_fleet_version(fleet_api_base, fleet_token)
        self.output(f"Detected Fleet version: {fleet_version}")

        # Check minimum version requirements
        if not self._is_fleet_minimum_supported(fleet_version):
            raise ProcessorError(
                f"Fleet version {fleet_version} is not supported. "
                f"This processor requires Fleet v{FLEET_MINIMUM_VERSION} or higher. "
                f"Please upgrade your Fleet server to a supported version."
            )
        self._fleet_major = self._parse_fleet_major(fleet_version)
        if labels_include_all and not self._supports_labels_include_all(fleet_version):
            raise ProcessorError(
                f"labels_include_all needs Fleet 4.84 or later, and this server "
                f"runs {fleet_version}. Older Fleet ignores it, which would make "
                "the package available to every host. Upgrade Fleet or use "
                "labels_include_any."
            )

        # Check if package already exists in Fleet
        self.output(
            f"Checking if {software_title} {version} already exists in Fleet..."
        )
        existing_package = self._check_existing_package(
            fleet_api_base, fleet_token, fleet_id, software_title, version, pkg_path
        )

        if existing_package:
            self.output(
                f"Package {software_title} {version} already exists in Fleet. Skipping upload."
            )
            # Calculate hash from local package file
            hash_sha256 = self._calculate_file_sha256(pkg_path)
            self.output(
                f"Calculated SHA-256 hash from local file: {hash_sha256[:16]}..."
            )
            # Set output variables for existing package
            title_id = existing_package.get("title_id")
            self.env["fleet_title_id"] = title_id
            self.env["fleet_installer_id"] = None
            self.env["hash_sha256"] = hash_sha256

            package_id = None
            if title_id:
                packages = self._get_title_packages(
                    fleet_api_base, fleet_token, fleet_id, title_id
                )
                package_id = self._match_package_id(
                    packages, hash_sha256, pkg_path.name
                )
                self._warn_about_other_packages(
                    software_title, title_id, packages, package_id
                )

            # Update display name if provided (even for existing packages)
            if title_id and display_name:
                self.output(
                    f"Updating display name for existing software title ID {title_id}..."
                )
                try:
                    self._fleet_update_display_name(
                        fleet_api_base,
                        fleet_token,
                        title_id,
                        fleet_id,
                        display_name,
                        package_id,
                    )
                except Exception as e:
                    # Log warning but don't fail the entire workflow
                    self.output(
                        f"Warning: Failed to update display name: {e}. "
                        "Display name may show default value."
                    )

            # Still create/update auto-update policy if enabled
            automatic_update = bool(self.env.get("automatic_update", False))
            if automatic_update and title_id:
                self.output("Auto-update policy enabled - creating/updating policy...")
                try:
                    self._create_or_update_policy_direct(
                        fleet_api_base,
                        fleet_token,
                        fleet_id,
                        software_title,
                        version,
                        title_id,
                        pkg_path,
                        package_id,
                    )
                except Exception as e:
                    # Log warning but don't fail the entire workflow
                    self.output(
                        f"Warning: Failed to create auto-update policy: {e}. "
                        "Package already exists, but policy creation failed."
                    )
            return

        # Fleet 4.90+ lets a title hold several packages, so uploading a new
        # version adds a second package instead of failing with a 409. Find the
        # package this version supersedes first, and replace it.
        software_package = None
        replaceable = self._find_package_to_replace(
            fleet_api_base,
            fleet_token,
            fleet_id,
            software_title,
            display_name,
            pkg_path,
            labels_include_any,
            labels_exclude_any,
            labels_include_all=labels_include_all,
        )
        if replaceable:
            self.output(
                f"Software title '{replaceable['title_name']}' "
                f"(ID: {replaceable['title_id']}) already has a package "
                f"(ID: {replaceable['installer_id']}). Replacing it with the new "
                "version..."
            )
            software_package = self._fleet_update_package_installer(
                fleet_api_base,
                fleet_token,
                replaceable["title_id"],
                pkg_path,
                fleet_id,
                self_service,
                labels_include_any,
                labels_exclude_any,
                install_script,
                uninstall_script,
                pre_install_query,
                post_install_script,
                categories,
                display_name,
                replaceable["installer_id"],
                labels_include_all=labels_include_all,
            )
            if not software_package:
                self.output(
                    "Warning: Failed to replace the existing installer. "
                    "Exiting gracefully without updating Fleet."
                )
                self.env["fleet_title_id"] = replaceable["title_id"]
                self.env["fleet_installer_id"] = None
                return
            if software_package.get("different_software"):
                self.output(
                    "Fleet reports that title is different software. "
                    "Uploading as a new package instead."
                )
                software_package = None
            elif automatic_install:
                self.output(
                    "Warning: automatic_install has no effect when replacing the "
                    "installer of an existing software title; it only applies "
                    "when a title is first created."
                )

        uploaded_as_new = not software_package
        if uploaded_as_new:
            software_package = self._upload_new_package(
                fleet_api_base,
                fleet_token,
                pkg_path,
                software_title,
                version,
                fleet_id,
                self_service,
                automatic_install,
                labels_include_any,
                labels_exclude_any,
                install_script,
                uninstall_script,
                pre_install_query,
                post_install_script,
                categories,
                display_name,
                labels_include_all=labels_include_all,
            )
            if software_package is None:
                return

        self._import_occurred = True

        # Extract upload results
        title_id = software_package.get("title_id")
        installer_id = software_package.get("installer_id")
        hash_sha256 = software_package.get("hash_sha256")

        # Set output variables
        self.output(
            f"Package uploaded successfully. Title ID: {title_id}, Installer ID: {installer_id}"
        )
        self.env["fleet_title_id"] = title_id
        self.env["fleet_installer_id"] = installer_id
        if hash_sha256:
            self.env["hash_sha256"] = hash_sha256

        self._warn_about_dropped_categories(
            software_title, title_id, categories, software_package
        )

        # Servers that allow several packages per title need to be told which
        # one to edit or install. Older servers don't list packages.
        package_id = None
        if title_id:
            packages = self._get_title_packages(
                fleet_api_base, fleet_token, fleet_id, title_id
            )
            if packages:
                package_id = installer_id
                self._warn_about_other_packages(
                    software_title, title_id, packages, package_id, uploaded_as_new
                )

        # Upload icon if provided
        icon_path_str = self.env.get("icon", "").strip()

        extracted_icon_path = None  # Track if we need to clean up

        if icon_path_str and title_id:
            # Manual icon path provided - use it
            # Try to resolve icon path relative to recipe directory first
            icon_path = Path(icon_path_str)
            if not icon_path.is_absolute():
                # Get recipe directory from AutoPkg environment
                recipe_dir = self.env.get("RECIPE_DIR")
                if recipe_dir:
                    icon_path = (Path(recipe_dir) / icon_path_str).resolve()
                else:
                    icon_path = icon_path.expanduser().resolve()
            else:
                icon_path = icon_path.expanduser().resolve()

            if icon_path.exists():
                self.output(f"Using manual icon file: {icon_path}")
                self._fleet_upload_icon(
                    fleet_api_base,
                    fleet_token,
                    title_id,
                    fleet_id,
                    icon_path,
                )
            else:
                self.output(
                    f"Warning: Icon file not found: {icon_path}. Skipping icon upload."
                )
        elif title_id:
            # No manual icon - try to extract from package automatically
            self.output("Attempting to extract icon from package automatically...")
            extracted_icon_path = self._extract_icon_from_pkg(pkg_path)

            if extracted_icon_path and extracted_icon_path.exists():
                self.output(f"Successfully extracted icon: {extracted_icon_path.name}")
                try:
                    self._fleet_upload_icon(
                        fleet_api_base,
                        fleet_token,
                        title_id,
                        fleet_id,
                        extracted_icon_path,
                    )
                finally:
                    # Clean up extracted icon temp directory
                    if extracted_icon_path.parent.exists():
                        try:
                            shutil.rmtree(extracted_icon_path.parent)
                        except Exception as e:
                            self.output(
                                f"Warning: Failed to cleanup icon temp dir: {e}"
                            )
            else:
                self.output(
                    "Could not extract icon from package. Skipping icon upload."
                )

        # Update display name if provided and different from software_title
        if title_id and display_name:
            self.output(f"Updating display name for software title ID {title_id}...")
            try:
                self._fleet_update_display_name(
                    fleet_api_base,
                    fleet_token,
                    title_id,
                    fleet_id,
                    display_name,
                    package_id,
                )
            except Exception as e:
                # Log warning but don't fail the entire workflow
                self.output(
                    f"Warning: Failed to update display name: {e}. "
                    "Package upload succeeded, but display name may show default value."
                )

        # Create auto-update policy if enabled
        automatic_update = bool(self.env.get("automatic_update", False))
        if automatic_update and title_id:
            self.output("Auto-update policy enabled - creating/updating policy...")
            try:
                self._create_or_update_policy_direct(
                    fleet_api_base,
                    fleet_token,
                    fleet_id,
                    software_title,
                    version,
                    title_id,
                    pkg_path,
                    package_id,
                )
            except Exception as e:
                # Log warning but don't fail the entire workflow
                self.output(
                    f"Warning: Failed to create auto-update policy: {e}. "
                    "Package upload succeeded, but policy creation failed."
                )
        elif automatic_update and not title_id:
            self.output(
                "Warning: Auto-update policy enabled but no software title ID available. "
                "Skipping policy creation."
            )

    def _upload_new_package(
        self,
        fleet_api_base: str,
        fleet_token: str,
        pkg_path: Path,
        software_title: str,
        version: str,
        fleet_id: int,
        self_service: bool,
        automatic_install: bool,
        labels_include_any: list[str],
        labels_exclude_any: list[str],
        install_script: str,
        uninstall_script: str,
        pre_install_query: str,
        post_install_script: str,
        categories: list[str],
        display_name: str,
        labels_include_all: list[str] | None = None,
    ) -> dict | None:
        """Upload a package, replacing the title's installer if Fleet returns 409.

        Returns the software package dict, or None if Fleet wasn't updated (the
        output variables are already set in that case).
        """
        # Upload to Fleet
        self.output("Uploading package to Fleet...")
        upload_info = self._fleet_upload_package(
            fleet_api_base,
            fleet_token,
            pkg_path,
            software_title,
            version,
            fleet_id,
            self_service,
            automatic_install,
            labels_include_any,
            labels_exclude_any,
            install_script,
            uninstall_script,
            pre_install_query,
            post_install_script,
            categories,
            display_name,
            labels_include_all=labels_include_all,
        )

        if not upload_info:
            raise ProcessorError("Fleet package upload failed; no data returned")

        # Before Fleet 4.90, POST /software/package only ever creates the first
        # installer for a title; Fleet returns 409 if the title already has one
        # (from an earlier AutoPkg run, or a manual upload in the UI). Since
        # _check_existing_package() already ruled out an identical hash/filename
        # match, this is a genuinely new version that's blocked only because
        # Fleet has no "upsert" on the create endpoint. Recover by finding the
        # existing title and pushing the new version via the update endpoint
        # instead (PATCH .../software/titles/:id/package), which does version.
        if upload_info.get("package_exists"):
            existing_title_name = upload_info.get("existing_title_name")
            resolved_title_id = None
            if existing_title_name:
                resolved_title_id = self._find_software_title_id_by_name(
                    fleet_api_base, fleet_token, fleet_id, existing_title_name
                )

            if not resolved_title_id:
                self.output(
                    "Could not resolve the existing software title to replace its "
                    "installer. Exiting gracefully without updating Fleet."
                )
                self.env["fleet_title_id"] = None
                self.env["fleet_installer_id"] = None
                return None

            if automatic_install:
                self.output(
                    "Warning: automatic_install has no effect when replacing the "
                    "installer of an existing software title; it only applies "
                    "when a title is first created."
                )

            self.output(
                f"Software title '{existing_title_name}' (ID: {resolved_title_id}) "
                "already has an installer. Replacing it with the new version..."
            )
            software_package = self._fleet_update_package_installer(
                fleet_api_base,
                fleet_token,
                resolved_title_id,
                pkg_path,
                fleet_id,
                self_service,
                labels_include_any,
                labels_exclude_any,
                install_script,
                uninstall_script,
                pre_install_query,
                post_install_script,
                categories,
                display_name,
                labels_include_all=labels_include_all,
            )
            if not software_package:
                self.output(
                    "Warning: Failed to replace the existing installer. "
                    "Exiting gracefully without updating Fleet."
                )
                self.env["fleet_title_id"] = resolved_title_id
                self.env["fleet_installer_id"] = None
                return None
            if software_package.get("different_software"):
                self.output(
                    "Warning: Fleet rejected the package as different software. "
                    "Exiting gracefully without updating Fleet."
                )
                self.env["fleet_title_id"] = resolved_title_id
                self.env["fleet_installer_id"] = None
                return None
            return software_package

        return upload_info.get("software_package") or {}

    def _run_gitops_workflow(self):
        """Run the GitOps workflow: upload to S3, update YAML, create PR."""
        # Import boto3 for GitOps mode (required for S3 operations)
        global boto3, ClientError, NoCredentialsError
        try:
            import boto3
            from botocore.exceptions import ClientError, NoCredentialsError
        except ImportError:
            raise ProcessorError(
                "boto3 is required for GitOps mode.\n\n"
                "Install it into AutoPkg's Python environment with:\n"
                "  /Library/AutoPkg/Python3/Python.framework/Versions/Current/bin/python3 -m pip install boto3>=1.18.0\n\n"
                "Or use direct mode to upload directly to Fleet API without S3/GitOps:\n"
                "  Set gitops_mode to false in your recipe or AutoPkg preferences."
            )

        # Validate inputs
        pkg_path = Path(self.env["pkg_path"]).expanduser().resolve()
        if not pkg_path.is_file():
            raise ProcessorError(f"pkg_path not found: {pkg_path}")

        software_title = self.env["software_title"].strip()
        version = self.env["version"].strip()

        # GitOps mode required parameters
        aws_s3_bucket = self.env.get("aws_s3_bucket")
        aws_cloudfront_domain = self.env.get("aws_cloudfront_domain")
        gitops_repo_url = self.env.get("gitops_repo_url")
        gitops_software_dir = self._validate_autopkg_input(
            "gitops_software_dir", "platforms/macos/software"
        )
        gitops_scripts_dir = self._validate_autopkg_input(
            "gitops_scripts_dir", "platforms/macos/scripts"
        )
        gitops_icons_dir = self._validate_autopkg_input(
            "gitops_icons_dir", "platforms/all/icons"
        )
        gitops_policies_dir = self._validate_autopkg_input(
            "gitops_policies_dir", "platforms/macos/policies"
        )
        gitops_fleet_yaml_path = self._validate_autopkg_input(
            "gitops_fleet_yaml_path", "fleets/workstations.yml"
        )
        github_repo_base_branch = self._validate_autopkg_input(
            "github_repo_base_branch", "main"
        )

        # Overrides opt in to App auth by mapping github_app_* to
        # %FLEET_GITOPS_GITHUB_APP_*% in Input. When the preference isn't set,
        # AutoPkg leaves the placeholder literal; treat that as unset so PAT
        # users with the mapping in place aren't switched to App auth. The
        # same applies to an unset %FLEET_GITOPS_GITHUB_TOKEN%, so a missing
        # token is reported up front instead of as a git login failure.
        def _resolved_input(key):
            value = self.env.get(key)
            return None if _is_unresolved_autopkg_value(value) else value

        github_token = _resolved_input("github_token")
        github_app_id = _resolved_input("github_app_id")
        github_app_installation_id = _resolved_input("github_app_installation_id")
        github_app_private_key_path = _resolved_input("github_app_private_key_path")
        s3_retention_versions = int(self.env.get("s3_retention_versions", 0))

        have_app_creds = bool(
            github_app_id and github_app_installation_id and github_app_private_key_path
        )

        # Warn if App config is partial — silent fallback to PAT is easy to miss.
        _app_fields = (
            ("github_app_id", github_app_id),
            ("github_app_installation_id", github_app_installation_id),
            ("github_app_private_key_path", github_app_private_key_path),
        )
        _set_app_fields = [n for n, v in _app_fields if v]
        if 0 < len(_set_app_fields) < 3:
            _missing_app_fields = [n for n, v in _app_fields if not v]
            self.output(
                "WARNING: Partial GitHub App configuration detected — "
                f"set: {', '.join(_set_app_fields)}; "
                f"missing: {', '.join(_missing_app_fields)}. "
                "GitHub App auth will NOT be used; falling back to PAT. "
                "Set all three github_app_* inputs (or none) to silence this warning."
            )

        # Validate required GitOps parameters. Parameters with default
        # values are omitted here because they always resolve to a value
        # (recipe Input or the default applied by _validate_autopkg_input).
        # github_token is also omitted here because it's optional when GitHub
        # App creds are supplied (see the have_app_creds check below).
        if not all(
            [
                aws_s3_bucket,
                aws_cloudfront_domain,
                gitops_repo_url,
            ]
        ) or not (have_app_creds or github_token):
            raise ProcessorError(
                "GitOps mode requires: aws_s3_bucket, aws_cloudfront_domain, "
                "gitops_repo_url, and EITHER "
                "(github_app_id + github_app_installation_id + github_app_private_key_path) "
                "OR github_token"
            )

        # Prefer GitHub App auth so PRs are authored by the App's bot identity
        # rather than the human user behind the PAT. The minted installation
        # token is itself a Bearer credential the rest of the workflow can use
        # interchangeably with a PAT for both git HTTPS and the REST API.
        using_github_app = False
        github_host = None
        bot_slug = None
        bot_user_id = None
        if have_app_creds:
            # Validate the bot identity before minting so misconfiguration
            # fails fast, without a network call or a wasted token.
            bot_slug = _resolved_input("github_app_bot_slug")
            bot_user_id_env = _resolved_input("github_app_bot_user_id")
            if not bot_slug or not bot_user_id_env:
                raise ProcessorError(
                    "GitHub App authentication requires github_app_bot_slug "
                    "and github_app_bot_user_id. The bot login is "
                    "'<slug>[bot]'; the user ID is a SEPARATE integer from "
                    "the App ID. Both are required so commits link to the "
                    "bot's GitHub profile via the noreply email format."
                )
            try:
                bot_user_id = int(str(bot_user_id_env).strip())
            except ValueError:
                raise ProcessorError(
                    "github_app_bot_user_id must be numeric, got: "
                    f"{bot_user_id_env!r}"
                )

            github_host, _, _, api_base = self._parse_github_repo_url(gitops_repo_url)
            self.output("Minting GitHub App installation token...")
            github_token = self._get_installation_token(
                api_base,
                github_app_id,
                github_app_installation_id,
                github_app_private_key_path,
            )
            using_github_app = True

            self.output(
                f"Using GitHub App authentication (App ID {github_app_id}, "
                f"installation {github_app_installation_id}, bot "
                f"{bot_slug}[bot] id={bot_user_id}) — PRs and commits will "
                f"be authored by {bot_slug}[bot]."
            )
        else:
            self.output(
                "Using PAT authentication — PRs and commits will be authored "
                "by the PAT owner."
            )

        # Fleet deployment options
        self_service = bool(self.env.get("self_service", True))
        automatic_install = bool(self.env.get("automatic_install", False))
        setup_experience = bool(self.env.get("setup_experience", False))
        labels_include_any = list(self.env.get("labels_include_any", []))
        labels_exclude_any = list(self.env.get("labels_exclude_any", []))
        labels_include_all = list(self.env.get("labels_include_all", []))
        categories = list(self.env.get("categories", []))

        # Display name: optional custom display name for Fleet UI
        # If not provided, use software_title as default
        display_name = self.env.get("display_name", "").strip()
        if not display_name:
            display_name = software_title

        # Resolve each script/query input to its literal content. Inputs may be
        # either an inline body or a path to a file containing one; see
        # _resolve_script_content for how the two are distinguished.
        install_script = self._resolve_script_content(
            self.env.get("install_script", "")
        )
        uninstall_script = self._resolve_script_content(
            self.env.get("uninstall_script", "")
        )
        pre_install_query = self._resolve_script_content(
            self.env.get("pre_install_query", "")
        )
        post_install_script = self._resolve_script_content(
            self.env.get("post_install_script", "")
        )

        icon_path_str = self.env.get("icon", "").strip()

        # Validate label targeting - Fleet allows only one kind
        self._check_label_scope(
            labels_include_any, labels_exclude_any, labels_include_all
        )

        # Validate categories - required when self_service is enabled
        if self_service and not categories:
            raise ProcessorError(
                "CATEGORIES is required when SELF_SERVICE is true. Please specify at least one category."
            )

        # Clone GitOps repository first (fail early if this doesn't work)
        self.output(f"Cloning GitOps repository: {gitops_repo_url}")
        temp_dir = None
        extracted_icon_path = None  # Track extracted icon for cleanup
        try:
            temp_dir = self._clone_gitops_repo(
                gitops_repo_url, github_token, github_repo_base_branch
            )
            self.output(f"Repository cloned to: {temp_dir}")

            # Idempotency gate (see #70): if the per-version branch was already
            # pushed by a prior run, do not re-do the S3 upload + YAML edits +
            # push (which would fail with a non-fast-forward error against the
            # orphan branch). Mirror the "already exists in Fleet/S3" pattern.
            branch_name = f"autopkg/{self._slugify(software_title)}-{version}"
            if self._remote_branch_exists(temp_dir, branch_name, github_token):
                self.output(
                    f"Remote branch '{branch_name}' already exists — "
                    f"{software_title} {version} was previously imported."
                )
                existing_pr_url = self._find_open_pr_for_branch(
                    gitops_repo_url, github_token, branch_name
                )
                if existing_pr_url:
                    self.output(
                        f"Open pull request already exists: {existing_pr_url}. "
                        "Skipping GitOps workflow."
                    )
                else:
                    self.output(
                        "Remote branch has no open pull request — opening one "
                        "against the existing branch."
                    )
                    existing_pr_url = self._create_pull_request(
                        gitops_repo_url,
                        github_token,
                        branch_name,
                        github_repo_base_branch,
                        software_title,
                        version,
                    )
                    self.output(f"Pull request created: {existing_pr_url}")
                self.env["git_branch"] = branch_name
                self.env["pull_request_url"] = existing_pr_url
                return

            # Handle icon - either from manual path or auto-extraction.
            # icon_yaml_path is referenced from the package YAML (relative to
            # it); icon_repo_path is repo-root-relative for git staging.
            icon_yaml_path = None
            icon_repo_path = None

            if icon_path_str:
                # Manual icon path provided
                icon_yaml_path, icon_repo_path = self._copy_icon_to_gitops_repo(
                    temp_dir,
                    icon_path_str,
                    software_title,
                    gitops_icons_dir,
                    gitops_software_dir,
                )
            else:
                # Try to extract icon from package automatically
                self.output("Attempting to extract icon from package automatically...")
                extracted_icon_path = self._extract_icon_from_pkg(pkg_path)

                if extracted_icon_path and extracted_icon_path.exists():
                    self.output(
                        f"Successfully extracted icon: {extracted_icon_path.name}"
                    )
                    # Copy extracted icon to GitOps repo
                    icon_yaml_path, icon_repo_path = self._copy_icon_to_gitops_repo(
                        temp_dir,
                        str(extracted_icon_path),
                        software_title,
                        gitops_icons_dir,
                        gitops_software_dir,
                    )
                else:
                    self.output(
                        "Could not extract icon from package. Skipping icon in GitOps."
                    )

            # Upload package to S3
            self.output(f"Uploading package to S3 bucket: {aws_s3_bucket}")
            s3_key, package_was_uploaded, package_was_reuploaded = self._upload_to_s3(
                aws_s3_bucket, software_title, version, pkg_path
            )
            self.output(f"Package in S3: {s3_key}")

            # Invalidate CloudFront cache when an existing S3 object was replaced,
            # otherwise Fleet's GitOps will download a stale cached version whose
            # hash won't match the newly-uploaded file.
            if package_was_reuploaded:
                self.output("Invalidating CloudFront cache for re-uploaded package...")
                distribution_id = self._lookup_cloudfront_distribution_id(
                    aws_cloudfront_domain
                )
                if distribution_id:
                    self._invalidate_cloudfront_path(distribution_id, s3_key)
                else:
                    self.output("!" * 70)
                    self.output(
                        "WARNING: Package was re-uploaded to S3 but the CloudFront"
                    )
                    self.output(
                        f"distribution for '{aws_cloudfront_domain}' could not be found."
                    )
                    self.output(
                        "CloudFront will likely serve the old cached file, causing"
                    )
                    self.output(
                        "Fleet's GitOps job to fail with a hash mismatch error."
                    )
                    self.output(
                        "Ensure your AWS credentials have cloudfront:ListDistributions"
                    )
                    self.output(
                        "permission and that the domain matches a distribution alias."
                    )
                    self.output("!" * 70)

            # Calculate SHA-256 hash
            # If package was uploaded, hash the local file
            # If package already existed in S3, download and hash it to ensure accuracy
            if package_was_uploaded:
                self.output(
                    f"Calculating SHA-256 hash from local file: {pkg_path.name}"
                )
                hash_sha256 = self._calculate_file_sha256(pkg_path)
            else:
                self.output(
                    "Package already exists in S3. Downloading to calculate accurate SHA-256 hash..."
                )
                hash_sha256 = self._calculate_s3_file_sha256(aws_s3_bucket, s3_key)

            self.output(f"SHA-256: {hash_sha256}")

            # Construct CloudFront URL
            cloudfront_url = self._construct_cloudfront_url(
                aws_cloudfront_domain, s3_key
            )
            self.output(f"CloudFront URL: {cloudfront_url}")
            self.env["cloudfront_url"] = cloudfront_url
            self.env["hash_sha256"] = hash_sha256

            # Clean up old versions in S3
            if s3_retention_versions > 0:
                self.output(
                    f"Cleaning up old S3 versions (retaining {s3_retention_versions} most recent)..."
                )
                self._cleanup_old_s3_versions(
                    aws_s3_bucket, software_title, version, s3_retention_versions
                )
            else:
                self.output("S3 pruning disabled (s3_retention_versions = 0)")

            # Create software package YAML file
            self.output(f"Creating software package YAML in {gitops_software_dir}")
            package_yaml_path, script_repo_paths = self._create_software_package_yaml(
                temp_dir,
                gitops_software_dir,
                gitops_scripts_dir,
                software_title,
                cloudfront_url,
                hash_sha256,
                install_script,
                uninstall_script,
                pre_install_query,
                post_install_script,
                icon_yaml_path,
                display_name,
            )

            # Update fleet YAML file to reference the package
            self.output(f"Updating fleet YAML: {gitops_fleet_yaml_path}")
            fleet_yaml_path = Path(temp_dir) / gitops_fleet_yaml_path
            self._update_fleet_yaml(
                fleet_yaml_path,
                package_yaml_path,
                software_title,
                self_service,
                setup_experience,
                labels_include_any,
                labels_exclude_any,
                categories,
                labels_include_all=labels_include_all,
            )

            # Create the install policy if automatic_install is on. Fleet's
            # GitOps package format has no automatic_install key: a policy with
            # install_software is how GitOps installs software that's missing.
            install_policy_yaml_path = None
            if automatic_install:
                self.output(
                    "Automatic install enabled - creating install policy YAML..."
                )
                try:
                    install_policy_yaml_path = self._create_install_policy_gitops(
                        temp_dir,
                        gitops_policies_dir,
                        software_title,
                        pkg_path,
                        hash_sha256,
                    )
                    if install_policy_yaml_path:
                        self._add_policy_to_fleet_yaml(
                            fleet_yaml_path,
                            f"../{install_policy_yaml_path}",
                            software_title,
                            kind="install policy",
                        )
                except Exception as e:
                    self.output(
                        f"Warning: Failed to create install policy YAML: {e}. "
                        "Package upload succeeded, but policy creation failed."
                    )

            # Create auto-update policy if enabled
            policy_yaml_path = None
            automatic_update = bool(self.env.get("automatic_update", False))
            if automatic_update:
                self.output("Auto-update policy enabled - creating policy YAML...")
                try:
                    policy_yaml_path = self._create_or_update_policy_gitops(
                        temp_dir,
                        gitops_policies_dir,
                        software_title,
                        version,
                        pkg_path,
                        hash_sha256,
                    )
                    # Wire the policy into the same fleet YAML that references
                    # the package. Fleet only honors the install_software
                    # automation when the policy lives in the same fleet
                    # that defines the software. policy_yaml_path is relative to
                    # the repo root (e.g., platforms/macos/policies/chrome.yml);
                    # the fleet YAML references it relative to itself (../...),
                    # matching the convention used for package references.
                    self._add_policy_to_fleet_yaml(
                        fleet_yaml_path,
                        f"../{policy_yaml_path}",
                        software_title,
                    )
                except Exception as e:
                    # Log warning but don't fail the entire workflow
                    self.output(
                        f"Warning: Failed to create auto-update policy YAML: {e}. "
                        "Package upload succeeded, but policy creation failed."
                    )

            # Create Git branch, commit, and push
            self.output(f"Creating Git branch: {branch_name}")
            committed = self._commit_and_push(
                temp_dir,
                branch_name,
                software_title,
                version,
                package_yaml_path,
                fleet_yaml_path,
                icon_repo_path,
                policy_yaml_path,
                script_repo_paths,
                github_token=github_token,
                using_github_app=using_github_app,
                github_host=github_host,
                bot_slug=bot_slug,
                bot_user_id=bot_user_id,
                install_policy_yaml_path=install_policy_yaml_path,
            )
            if not committed:
                # Repo already reflects the desired state for this version, so
                # there is no branch to push and no PR to open. Not a failure.
                self.env["pull_request_url"] = ""
                return

            self.env["git_branch"] = branch_name

            # Create pull request
            self.output("Creating pull request...")
            pr_url = self._create_pull_request(
                gitops_repo_url,
                github_token,
                branch_name,
                github_repo_base_branch,
                software_title,
                version,
            )
            self.output(f"Pull request created: {pr_url}")
            self.env["pull_request_url"] = pr_url
            self._import_occurred = True

        except Exception as e:
            # If we have a CloudFront URL, log it so it can be manually added
            if "cloudfront_url" in self.env:
                self.output(
                    f"ERROR: GitOps workflow failed, but package was uploaded to: {self.env['cloudfront_url']}"
                )
            raise ProcessorError(f"GitOps workflow failed: {e}")
        finally:
            # Clean up extracted icon temp directory
            if extracted_icon_path and extracted_icon_path.parent.exists():
                try:
                    shutil.rmtree(extracted_icon_path.parent)
                except Exception as e:
                    self.output(f"Warning: Failed to cleanup icon temp dir: {e}")
            # Always clean up temporary directory
            if temp_dir and Path(temp_dir).exists():
                self.output(f"Cleaning up temporary directory: {temp_dir}")
                try:
                    shutil.rmtree(temp_dir)
                except Exception as e:
                    self.output(f"Warning: Failed to cleanup temp dir: {e}")

    # ------------------- helpers -------------------

    def _slugify(self, text: str) -> str:
        """Convert text to a URL-safe slug.

        Args:
            text: Text to slugify

        Returns:
            Lowercase slug with hyphens instead of spaces/special chars
        """
        # Convert to lowercase and replace non-alphanumeric with hyphens
        slug = re.sub(r"[^a-z0-9]+", "-", text.lower())
        # Remove leading/trailing hyphens
        return slug.strip("-")

    # Extensions that mark a single-line input as *intended* to be a file path
    # rather than a one-line inline script/query.
    _SCRIPT_PATH_EXTENSIONS = (".sh", ".zsh", ".bash", ".ps1", ".sql")

    def _resolve_script_content(self, value: str) -> str:
        """Resolve a script/query input to its literal content.

        The input may be either an inline script/query body or a path to a
        file containing one. We must not treat the mere presence of a "/" as
        proof of a path: real script bodies are full of slashes (e.g.
        "/usr/sbin/chown", the "#!/bin/sh" shebang). Resolution rules:

          - Empty -> empty.
          - Contains a newline, or starts with "#!" (shebang) -> inline body.
            Paths never contain newlines, and a shebang is unambiguous.
          - Single line that resolves to an existing file -> file contents.
          - Single line ending in a known script/query extension but with no
            such file on disk -> warn and return empty (it was meant to be a
            path that doesn't exist - matches the prior "file not found"
            behavior rather than silently shipping a bogus path).
          - Anything else -> treat as an inline one-liner.

        Args:
            value: Raw input - an inline body or a path (relative or absolute).

        Returns:
            The resolved script/query content as a string ("" if unresolved).

        Notes:
            - Relative paths resolve against RECIPE_DIR when available.
        """
        if not value:
            return ""

        # A newline or shebang means this is a body, never a path.
        if "\n" in value or value.lstrip().startswith("#!"):
            return value

        # Single-line input: it might be a path to a script/query file.
        script_path = Path(value)
        if not script_path.is_absolute():
            recipe_dir = self.env.get("RECIPE_DIR")
            if recipe_dir:
                script_path = (Path(recipe_dir) / value).resolve()
            else:
                script_path = script_path.expanduser().resolve()
        else:
            script_path = script_path.expanduser().resolve()

        if script_path.is_file():
            try:
                content = script_path.read_text(encoding="utf-8")
                self.output(f"Read script file: {script_path}")
                return content
            except Exception as e:
                self.output(
                    f"Warning: Could not read script file {script_path}: {e}. "
                    "Using empty script."
                )
                return ""

        # Looks like it was meant to be a path (by extension) but no file exists.
        if value.endswith(self._SCRIPT_PATH_EXTENSIONS):
            self.output(
                f"Warning: Script file not found: {script_path}. Using empty script."
            )
            return ""

        # Otherwise it's a short inline one-liner script/query.
        return value

    def _validate_autopkg_input(self, key: str, default: str) -> str:
        """Resolve an AutoPkg input, falling back to the default.

        Returns the default when the value is unset/empty or when AutoPkg left a
        "%PLACEHOLDER%" unsubstituted (which happens when the corresponding
        recipe Input variable is undefined). Without this guard an undefined
        variable would be used literally — e.g. creating a directory named
        "%FLEET_GITOPS_SCRIPTS_DIR%" — because AutoPkg's own default only
        applies when the processor argument is absent entirely, not when it is
        present but references an undefined variable.

        Args:
            key: Processor env key (e.g. "gitops_scripts_dir").
            default: Value to use when unset/empty/unsubstituted.

        Returns:
            The configured path, or the default.
        """
        value = (self.env.get(key) or "").strip()
        if not value or _UNSUBSTITUTED_VAR_RE.match(value):
            return default
        return value

    def _extract_icon_from_pkg(self, pkg_path: Path) -> Path | None:
        """Extract and convert app icon from a package to PNG format.

        Args:
            pkg_path: Path to .pkg file

        Returns:
            Path to extracted PNG icon file in temp directory, or None if extraction fails

        Raises:
            ProcessorError: If icon extraction fails critically
        """
        try:
            # Create temporary directory for extraction
            temp_dir = Path(tempfile.mkdtemp(prefix="fleetimporter-icon-"))

            # First, expand the pkg to find the app bundle
            # Note: pkgutil --expand will create the target directory, so don't create it beforehand
            pkg_expand_dir = temp_dir / "pkg_contents"

            self.output(f"Expanding package to find app bundle: {pkg_path.name}")
            result = subprocess.run(
                ["pkgutil", "--expand", str(pkg_path), str(pkg_expand_dir)],
                capture_output=True,
                text=True,
            )

            if result.returncode != 0:
                self.output(
                    f"Warning: Could not expand package: {result.stderr}. Skipping icon extraction."
                )
                shutil.rmtree(temp_dir, ignore_errors=True)
                return None

            # Find .app bundles within the expanded package
            app_bundles = list(pkg_expand_dir.rglob("*.app"))

            # If no .app bundles found directly, check for Payload archives
            if not app_bundles:
                self.output(
                    "No .app bundle found directly in package. Checking Payload archives..."
                )
                payload_files = list(pkg_expand_dir.rglob("Payload"))

                for payload_file in payload_files:
                    if payload_file.is_file():
                        self.output(f"Found Payload archive: {payload_file}")
                        # Extract Payload archive to find .app bundles
                        payload_extract_dir = temp_dir / "payload_extracted"
                        payload_extract_dir.mkdir(exist_ok=True)

                        try:
                            # Try to extract as gzip compressed tar (most common)
                            result = subprocess.run(
                                [
                                    "tar",
                                    "-xzf",
                                    str(payload_file),
                                    "-C",
                                    str(payload_extract_dir),
                                ],
                                capture_output=True,
                                text=True,
                            )

                            if result.returncode != 0:
                                # Try as bzip2 compressed tar
                                result = subprocess.run(
                                    [
                                        "tar",
                                        "-xjf",
                                        str(payload_file),
                                        "-C",
                                        str(payload_extract_dir),
                                    ],
                                    capture_output=True,
                                    text=True,
                                )

                            if result.returncode != 0:
                                # Try as uncompressed tar
                                result = subprocess.run(
                                    [
                                        "tar",
                                        "-xf",
                                        str(payload_file),
                                        "-C",
                                        str(payload_extract_dir),
                                    ],
                                    capture_output=True,
                                    text=True,
                                )

                            if result.returncode == 0:
                                # Search for .app bundles in extracted payload
                                app_bundles = list(payload_extract_dir.rglob("*.app"))
                                if app_bundles:
                                    self.output(
                                        f"Found {len(app_bundles)} .app bundle(s) in Payload archive"
                                    )
                                    break
                                else:
                                    # Some packages have app bundle contents without the .app wrapper
                                    # Look for directories containing Contents/Info.plist OR
                                    # a Contents directory with Info.plist directly inside it
                                    self.output(
                                        "No .app bundles found. Checking for unwrapped app bundle contents..."
                                    )
                                    for candidate_dir in payload_extract_dir.iterdir():
                                        if candidate_dir.is_dir():
                                            # Case 1: Directory contains Contents/Info.plist
                                            info_plist = (
                                                candidate_dir
                                                / "Contents"
                                                / "Info.plist"
                                            )
                                            if info_plist.exists():
                                                self.output(
                                                    f"Found unwrapped app bundle contents at: {candidate_dir}"
                                                )
                                                # Treat this as an app bundle (the directory containing Contents/)
                                                app_bundles.append(candidate_dir)
                                                break

                                            # Case 2: Directory IS the Contents directory with Info.plist inside
                                            if candidate_dir.name == "Contents":
                                                info_plist = (
                                                    candidate_dir / "Info.plist"
                                                )
                                                if info_plist.exists():
                                                    self.output(
                                                        f"Found Contents directory directly at: {candidate_dir}"
                                                    )
                                                    # Treat the parent directory as the app bundle
                                                    app_bundles.append(
                                                        payload_extract_dir
                                                    )
                                                    break
                                    if app_bundles:
                                        break
                        except Exception as e:
                            self.output(f"Warning: Could not extract Payload: {e}")
                            continue

            if not app_bundles:
                self.output(
                    "Warning: No .app bundle found in package or Payload archives. Skipping icon extraction."
                )
                shutil.rmtree(temp_dir, ignore_errors=True)
                return None

            # Use the first app bundle found
            app_bundle = app_bundles[0]
            self.output(f"Found app bundle: {app_bundle.name}")

            # Extract icon using the _extract_icon_from_app helper
            icon_path = self._extract_icon_from_app(app_bundle, temp_dir)

            if icon_path and icon_path.exists():
                # Verify the icon meets size requirements
                icon_size_bytes = icon_path.stat().st_size
                icon_size_kb = icon_size_bytes / 1024

                if icon_size_bytes > 100 * 1024:  # 100KB limit
                    self.output(
                        f"Warning: Extracted icon is {icon_size_kb:.1f} KB, which exceeds Fleet's 100 KB limit. "
                        f"Attempting to compress..."
                    )
                    # Try to compress the icon
                    compressed_icon = self._compress_icon(icon_path, temp_dir)
                    if compressed_icon:
                        icon_path = compressed_icon
                        icon_size_kb = icon_path.stat().st_size / 1024
                        self.output(
                            f"Compressed icon to {icon_size_kb:.1f} KB successfully"
                        )
                    else:
                        self.output(
                            "Warning: Could not compress icon below 100 KB. Skipping icon upload."
                        )
                        shutil.rmtree(temp_dir, ignore_errors=True)
                        return None

                self.output(
                    f"Successfully extracted icon: {icon_path.name} ({icon_size_kb:.1f} KB)"
                )
                return icon_path
            else:
                shutil.rmtree(temp_dir, ignore_errors=True)
                return None

        except Exception as e:
            self.output(
                f"Warning: Icon extraction failed with error: {e}. Skipping icon extraction."
            )
            if temp_dir and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            return None

    def _extract_icon_from_app(self, app_bundle: Path, temp_dir: Path) -> Path | None:
        """Extract icon from an .app bundle and convert to PNG.

        Args:
            app_bundle: Path to .app bundle or directory containing Contents/
            temp_dir: Temporary directory for output

        Returns:
            Path to PNG icon file, or None if extraction fails
        """
        try:
            # Handle both .app bundles and unwrapped app bundle contents
            # Check if we have Contents/Info.plist directly (unwrapped bundle)
            info_plist = app_bundle / "Contents" / "Info.plist"
            if not info_plist.exists():
                # Maybe we were passed the Contents directory itself?
                # This shouldn't happen with current code, but handle it for robustness
                if (
                    app_bundle.name == "Contents"
                    and (app_bundle / "Info.plist").exists()
                ):
                    # Adjust app_bundle to be the parent directory
                    app_bundle = app_bundle.parent
                    info_plist = app_bundle / "Contents" / "Info.plist"

            if not info_plist.exists():
                self.output(f"Warning: Info.plist not found in {app_bundle.name}")
                return None

            icon_file = None

            # Try CFBundleIconFile first (legacy .icns approach)
            result = subprocess.run(
                ["plutil", "-extract", "CFBundleIconFile", "raw", str(info_plist)],
                capture_output=True,
                text=True,
            )

            if result.returncode == 0 and result.stdout.strip():
                icon_name = result.stdout.strip()
                # Add .icns extension if not present
                if not icon_name.endswith(".icns"):
                    icon_name += ".icns"

                # Find the icon file in the app bundle
                icon_file = app_bundle / "Contents" / "Resources" / icon_name
                if not icon_file.exists():
                    # Try without extension
                    icon_name_no_ext = icon_name.replace(".icns", "")
                    icon_file = (
                        app_bundle
                        / "Contents"
                        / "Resources"
                        / f"{icon_name_no_ext}.icns"
                    )

                if icon_file.exists():
                    self.output(f"Found icon file: {icon_file.name}")
                else:
                    icon_file = None

            # If CFBundleIconFile not found, try CFBundleIconName (modern asset catalog approach)
            if not icon_file:
                result = subprocess.run(
                    ["plutil", "-extract", "CFBundleIconName", "raw", str(info_plist)],
                    capture_output=True,
                    text=True,
                )

                if result.returncode == 0 and result.stdout.strip():
                    icon_name = result.stdout.strip()
                    self.output(
                        f"App uses asset catalog (CFBundleIconName: {icon_name}). Searching for icon..."
                    )
                    resources_dir = app_bundle / "Contents" / "Resources"

                    # First try: Look for .icns files in Resources
                    icns_files = list(resources_dir.glob("*.icns"))
                    if icns_files:
                        icon_file = icns_files[0]
                        self.output(f"Found icon file: {icon_file.name}")

                    # Second try: Use macOS icon services via Python/Cocoa to extract icon
                    if not icon_file:
                        self.output(
                            "No .icns file found. Attempting to extract icon using macOS icon services..."
                        )
                        temp_png = (
                            Path(tempfile.gettempdir()) / f"{app_bundle.stem}_icon.png"
                        )
                        try:
                            # Use Python with Cocoa (PyObjC) to get the app's icon
                            # This is available in macOS's system Python
                            import Cocoa

                            workspace = Cocoa.NSWorkspace.sharedWorkspace()
                            app_icon = workspace.iconForFile_(str(app_bundle))

                            if app_icon:
                                # Get the largest representation (usually 512x512 or 1024x1024)
                                tiff_data = app_icon.TIFFRepresentation()
                                bitmap_rep = Cocoa.NSBitmapImageRep.imageRepWithData_(
                                    tiff_data
                                )

                                # Convert to PNG
                                png_data = (
                                    bitmap_rep.representationUsingType_properties_(
                                        Cocoa.NSBitmapImageFileTypePNG, None
                                    )
                                )

                                # Write PNG file
                                png_data.writeToFile_atomically_(str(temp_png), True)

                                if temp_png.exists() and temp_png.stat().st_size > 0:
                                    icon_file = temp_png
                                    self.output(
                                        f"Successfully extracted icon using macOS icon services ({temp_png.stat().st_size} bytes)"
                                    )
                                else:
                                    self.output("Warning: Icon file created but empty")
                            else:
                                self.output(
                                    "Warning: Could not get app icon from macOS"
                                )

                        except ImportError:
                            self.output(
                                "Warning: PyObjC (Cocoa module) not available. Cannot extract icon from asset catalog."
                            )
                        except Exception as e:
                            self.output(f"Warning: Error extracting icon: {str(e)}")
                            if temp_png.exists():
                                temp_png.unlink()

                    if not icon_file:
                        self.output(
                            f"Warning: Could not find or extract icon for {app_bundle.name}"
                        )
                        return None
                else:
                    self.output(
                        f"Warning: Neither CFBundleIconFile nor CFBundleIconName found in Info.plist for {app_bundle.name}"
                    )
                    return None

            if not icon_file or not icon_file.exists():
                self.output(f"Warning: Icon file not found in {app_bundle.name}")
                return None

            # Convert .icns to PNG using sips (macOS built-in tool)
            output_png = temp_dir / "icon.png"
            result = subprocess.run(
                [
                    "sips",
                    "-s",
                    "format",
                    "png",
                    str(icon_file),
                    "--out",
                    str(output_png),
                ],
                capture_output=True,
                text=True,
            )

            if result.returncode != 0:
                self.output(f"Warning: Could not convert icon to PNG: {result.stderr}")
                return None

            if not output_png.exists():
                self.output("Warning: PNG conversion produced no output file")
                return None

            return output_png

        except Exception as e:
            self.output(f"Warning: Icon extraction from app bundle failed: {e}")
            return None

    def _compress_icon(self, icon_path: Path, temp_dir: Path) -> Path | None:
        """Compress a PNG icon to meet Fleet's 100 KB size limit.

        Uses sips to resize the icon progressively until it's under 100 KB.

        Args:
            icon_path: Path to original PNG icon
            temp_dir: Temporary directory for output

        Returns:
            Path to compressed PNG icon, or None if compression fails
        """
        try:
            # Try progressively smaller sizes: 512, 256, 128
            for size in [512, 256, 128]:
                compressed_path = temp_dir / f"icon_compressed_{size}.png"

                result = subprocess.run(
                    [
                        "sips",
                        "-Z",
                        str(size),
                        str(icon_path),
                        "--out",
                        str(compressed_path),
                    ],
                    capture_output=True,
                    text=True,
                )

                if result.returncode != 0:
                    continue

                if compressed_path.exists():
                    compressed_size = compressed_path.stat().st_size
                    if compressed_size <= 100 * 1024:  # Under 100 KB
                        self.output(
                            f"Compressed icon to {size}x{size}px ({compressed_size / 1024:.1f} KB)"
                        )
                        return compressed_path

            # If we get here, even 128px was too large - this is unusual
            self.output("Warning: Could not compress icon below 100 KB even at 128px")
            return None

        except Exception as e:
            self.output(f"Warning: Icon compression failed: {e}")
            return None

    def _extract_bundle_id_from_pkg(self, pkg_path: Path) -> str | None:
        """Extract bundle identifier from a package file.

        Args:
            pkg_path: Path to .pkg file

        Returns:
            Bundle identifier string, or None if extraction fails
        """
        temp_dir = None
        try:
            # Create temporary directory for extraction
            temp_dir = Path(tempfile.mkdtemp(prefix="fleetimporter-bundleid-"))

            # Expand the pkg to find the app bundle
            pkg_expand_dir = temp_dir / "pkg_contents"

            self.output(f"Extracting bundle ID from package: {pkg_path.name}")
            result = subprocess.run(
                ["pkgutil", "--expand-full", str(pkg_path), str(pkg_expand_dir)],
                capture_output=True,
                text=True,
            )

            if result.returncode != 0:
                self.output(
                    f"Warning: Could not expand package for bundle ID extraction: {result.stderr}"
                )
                shutil.rmtree(temp_dir, ignore_errors=True)
                return None

            # Find .app bundles within the expanded package
            app_bundles = list(pkg_expand_dir.rglob("*.app"))
            if not app_bundles:
                self.output(
                    "Warning: No .app bundle found in package for bundle ID extraction."
                )
                shutil.rmtree(temp_dir, ignore_errors=True)
                return None

            # Use the first app bundle found
            app_bundle = app_bundles[0]
            info_plist = app_bundle / "Contents" / "Info.plist"

            if not info_plist.exists():
                self.output(f"Warning: Info.plist not found in {app_bundle.name}")
                shutil.rmtree(temp_dir, ignore_errors=True)
                return None

            # Extract CFBundleIdentifier using PlistBuddy
            result = subprocess.run(
                [
                    "/usr/libexec/PlistBuddy",
                    "-c",
                    "Print :CFBundleIdentifier",
                    str(info_plist),
                ],
                capture_output=True,
                text=True,
            )

            # Clean up temp directory
            shutil.rmtree(temp_dir, ignore_errors=True)

            if result.returncode != 0:
                self.output(
                    f"Warning: Could not read CFBundleIdentifier from Info.plist: {result.stderr}"
                )
                return None

            bundle_id = result.stdout.strip()
            if not bundle_id:
                self.output("Warning: CFBundleIdentifier is empty in Info.plist")
                return None

            self.output(f"Extracted bundle identifier: {bundle_id}")
            return bundle_id

        except Exception as e:
            self.output(f"Warning: Bundle ID extraction failed with error: {e}")
            if temp_dir and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            return None

    def _get_aws_credentials(self) -> tuple[str, str, str]:
        """Get AWS credentials from processor environment.

        Uses standard AutoPkg variable precedence: recipe arguments override
        AutoPkg preferences, which override defaults.

        Returns:
            Tuple of (access_key_id, secret_access_key, region)

        Raises:
            ProcessorError: If required credentials are missing
        """
        access_key = self.env.get("aws_access_key_id")
        secret_key = self.env.get("aws_secret_access_key")
        region = self.env.get("aws_default_region", "us-east-1")

        if not access_key or not secret_key:
            raise ProcessorError(
                "AWS credentials not found. Please provide aws_access_key_id and "
                "aws_secret_access_key as recipe arguments or set in AutoPkg preferences:\n"
                "  defaults write com.github.autopkg AWS_ACCESS_KEY_ID 'your-key'\n"
                "  defaults write com.github.autopkg AWS_SECRET_ACCESS_KEY 'your-secret'"
            )

        return access_key, secret_key, region

    def _get_s3_client(self):
        """Get configured boto3 S3 client.

        Returns:
            boto3 S3 client

        Raises:
            ProcessorError: If boto3 is not available or credentials are missing
        """
        if boto3 is None:
            raise ProcessorError(
                "boto3 is required for S3 operations but could not be imported or installed. "
                "Please install it manually: pip install boto3"
            )

        access_key, secret_key, region = self._get_aws_credentials()

        try:
            s3_client = boto3.client(
                "s3",
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
            )
            return s3_client
        except Exception as e:
            raise ProcessorError(f"Failed to create S3 client: {e}")

    def _get_cloudfront_client(self):
        """Get configured boto3 CloudFront client.

        Returns:
            boto3 CloudFront client

        Raises:
            ProcessorError: If boto3 is not available or credentials are missing
        """
        if boto3 is None:
            raise ProcessorError(
                "boto3 is required for CloudFront operations but could not be imported or installed. "
                "Please install it manually: pip install boto3"
            )

        access_key, secret_key, region = self._get_aws_credentials()

        try:
            cf_client = boto3.client(
                "cloudfront",
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
            )
            return cf_client
        except Exception as e:
            raise ProcessorError(f"Failed to create CloudFront client: {e}")

    def _lookup_cloudfront_distribution_id(self, domain: str) -> str | None:
        """Look up CloudFront distribution ID by matching domain or alias.

        Args:
            domain: CloudFront domain or custom alias to search for

        Returns:
            Distribution ID string, or None if not found or lookup fails
        """
        try:
            cf_client = self._get_cloudfront_client()
            domain = domain.rstrip(".")
            paginator = cf_client.get_paginator("list_distributions")
            for page in paginator.paginate():
                for dist in page.get("DistributionList", {}).get("Items", []):
                    if dist.get("DomainName", "").rstrip(".") == domain:
                        return dist["Id"]
                    for alias in dist.get("Aliases", {}).get("Items", []):
                        if alias.rstrip(".") == domain:
                            return dist["Id"]
        except Exception as e:
            self.output(f"Warning: CloudFront distribution lookup failed: {e}")
        return None

    def _invalidate_cloudfront_path(self, distribution_id: str, s3_key: str) -> None:
        """Invalidate a CloudFront cache entry for the given S3 key.

        Args:
            distribution_id: CloudFront distribution ID
            s3_key: S3 key to invalidate (will be prefixed with /)

        Raises:
            ProcessorError: If the invalidation request fails
        """
        cf_client = self._get_cloudfront_client()
        path = f"/{s3_key}"
        caller_reference = f"fleetimporter-{int(time.time())}"
        try:
            cf_client.create_invalidation(
                DistributionId=distribution_id,
                InvalidationBatch={
                    "Paths": {"Quantity": 1, "Items": [path]},
                    "CallerReference": caller_reference,
                },
            )
            self.output(f"CloudFront cache invalidated for: {path}")
        except Exception as e:
            raise ProcessorError(f"CloudFront invalidation failed: {e}")

    def _upload_to_s3(
        self, bucket: str, software_title: str, version: str, pkg_path: Path
    ) -> tuple[str, bool, bool]:
        """Upload package to S3 and return the S3 key.

        Args:
            bucket: S3 bucket name
            software_title: Software title for path construction
            version: Software version for path construction
            pkg_path: Path to the package file

        Returns:
            Tuple of (S3 key, was_uploaded: bool, was_reupload: bool)
            - S3 key: path within bucket
            - was_uploaded: True if file was uploaded (new or re-upload), False if already existed
            - was_reupload: True if an existing S3 object was replaced due to size mismatch

        Raises:
            ProcessorError: If upload fails
        """
        try:
            # Get S3 client
            s3_client = self._get_s3_client()

            # Use AutoPkg standard naming: software/Title/Title-Version.pkg
            extension = pkg_path.suffix
            s3_key = f"software/{software_title}/{software_title}-{version}{extension}"

            is_reupload = False

            # Check if package already exists in S3
            try:
                head_response = s3_client.head_object(Bucket=bucket, Key=s3_key)
                # Package exists - verify it matches local file
                s3_etag = head_response.get("ETag", "").strip('"')
                s3_size = head_response.get("ContentLength", 0)
                local_size = pkg_path.stat().st_size

                if s3_size != local_size:
                    self.output(
                        f"Warning: S3 package size ({s3_size} bytes) differs from local file ({local_size} bytes). "
                        f"Re-uploading package."
                    )
                    is_reupload = True
                    # Continue to upload
                else:
                    self.output(
                        f"Package {software_title} {version} already exists in S3 at {s3_key}. "
                        f"Skipping upload (size: {s3_size} bytes, ETag: {s3_etag})."
                    )
                    return s3_key, False, False
            except ClientError as e:
                if e.response["Error"]["Code"] == "404":
                    self.output("Package not found in S3, proceeding with upload")
                else:
                    raise ProcessorError(f"S3 HEAD request failed: {e}")

            # Upload file to S3
            self.output(f"Uploading to s3://{bucket}/{s3_key}")
            s3_client.upload_file(
                str(pkg_path),
                bucket,
                s3_key,
                ExtraArgs={"ContentType": "application/octet-stream"},
            )
            self.output(f"Upload complete: s3://{bucket}/{s3_key}")
            return s3_key, True, is_reupload

        except NoCredentialsError:
            raise ProcessorError(
                "AWS credentials not found. Please configure AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY."
            )
        except ClientError as e:
            raise ProcessorError(f"S3 upload failed: {e}")
        except Exception as e:
            raise ProcessorError(f"S3 upload failed: {e}")

    def _construct_cloudfront_url(self, cloudfront_domain: str, s3_key: str) -> str:
        """Construct CloudFront URL from S3 key.

        Args:
            cloudfront_domain: CloudFront distribution domain
            s3_key: S3 key (path within bucket)

        Returns:
            Full CloudFront HTTPS URL
        """
        # Remove any leading/trailing slashes from domain
        domain = cloudfront_domain.strip("/")
        # Ensure s3_key doesn't start with /
        key = s3_key.lstrip("/")
        return f"https://{domain}/{key}"

    def _cleanup_old_s3_versions(
        self,
        bucket: str,
        software_title: str,
        current_version: str,
        retention_count: int,
    ):
        """Clean up old package versions in S3, keeping the N most recent.

        Args:
            bucket: S3 bucket name
            software_title: Software title
            current_version: Current version (just uploaded)
            retention_count: Number of versions to keep (0 means no pruning)

        Safety rules:
        - Never delete the only remaining version
        - Keep the N most recent versions based on version sort
        - If retention_count is 0, skip pruning entirely
        """
        # Skip pruning if retention_count is 0
        if retention_count <= 0:
            self.output("S3 version pruning disabled (retention_count <= 0)")
            return

        try:
            # Get S3 client
            s3_client = self._get_s3_client()
            prefix = f"software/{software_title}/"

            # List all objects for this software title
            response = s3_client.list_objects_v2(Bucket=bucket, Prefix=prefix)

            if "Contents" not in response:
                self.output(f"No existing versions found in S3 for {software_title}")
                return

            # Extract version information from S3 keys
            # Key format: software/Title/Title-Version.pkg
            versions = {}
            for obj in response["Contents"]:
                key = obj["Key"]
                # Extract version from filename pattern: Title-Version.pkg
                # Match: software/Title/Title-Version.ext
                match = re.search(rf"{re.escape(software_title)}-([^/]+)\.", key)
                if match:
                    ver = match.group(1)
                    if ver not in versions:
                        versions[ver] = []
                    versions[ver].append(key)

            self.output(
                f"Found {len(versions)} version(s) in S3: {list(versions.keys())}"
            )

            # Safety check: never delete if only one version exists
            if len(versions) <= 1:
                self.output("Only one version exists, skipping cleanup")
                return

            # Sort versions (semantic versioning)
            try:
                from packaging import version as pkg_version

                sorted_versions = sorted(
                    versions.keys(),
                    key=lambda v: pkg_version.parse(v),
                    reverse=True,
                )
            except Exception:
                # Fallback to string sort if packaging not available
                sorted_versions = sorted(versions.keys(), reverse=True)

            # Determine which versions to delete
            versions_to_keep = sorted_versions[:retention_count]
            versions_to_delete = [
                v for v in sorted_versions if v not in versions_to_keep
            ]

            if not versions_to_delete:
                self.output(
                    f"All versions within retention limit ({retention_count}), skipping cleanup"
                )
                return

            # Delete old versions
            for ver in versions_to_delete:
                for key in versions[ver]:
                    self.output(f"Deleting old version from S3: {key}")
                    try:
                        s3_client.delete_object(Bucket=bucket, Key=key)
                    except ClientError as e:
                        self.output(f"Warning: Failed to delete {key}: {e}")

            self.output(
                f"Cleanup complete. Kept versions: {versions_to_keep}, "
                f"Deleted versions: {versions_to_delete}"
            )

        except ClientError as e:
            # Log error but don't fail the entire workflow
            self.output(f"Warning: S3 cleanup failed: {e}")
        except Exception as e:
            # Log error but don't fail the entire workflow
            self.output(f"Warning: S3 cleanup failed: {e}")

    def _copy_icon_to_gitops_repo(
        self,
        repo_dir: str,
        icon_path_str: str,
        software_title: str,
        icons_dir: str,
        software_dir: str,
    ) -> tuple:
        """Copy icon file into the GitOps repository's icons directory.

        Args:
            repo_dir: Path to Git repository
            icon_path_str: Path to icon file (relative to recipe or absolute)
            software_title: Software title for naming
            icons_dir: Repo-relative directory for icons (e.g. platforms/all/icons)
            software_dir: Repo-relative directory holding the package YAML, used
                to compute the icon's path relative to that YAML

        Returns:
            Tuple of (yaml_relative_path, repo_relative_path):
              - yaml_relative_path references the icon from the package YAML
                (e.g. ../../all/icons/claude.png).
              - repo_relative_path is relative to the repo root, for `git add`.

        Raises:
            ProcessorError: If icon file not found or invalid
        """
        # Resolve icon path relative to recipe directory first
        icon_path = Path(icon_path_str)
        if not icon_path.is_absolute():
            # Get recipe directory from AutoPkg environment
            recipe_dir = self.env.get("RECIPE_DIR")
            if recipe_dir:
                icon_path = (Path(recipe_dir) / icon_path_str).resolve()
            else:
                icon_path = icon_path.expanduser().resolve()
        else:
            icon_path = icon_path.expanduser().resolve()

        if not icon_path.exists():
            raise ProcessorError(f"Icon file not found: {icon_path}")

        # Validate icon is PNG
        if icon_path.suffix.lower() != ".png":
            self.output(
                f"Warning: Icon file {icon_path.name} is not a PNG file. Fleet requires PNG format."
            )

        # Check file size (must be <= 100KB)
        icon_size_bytes = icon_path.stat().st_size
        icon_size_kb = icon_size_bytes / 1024
        if icon_size_bytes > 100 * 1024:  # 100KB in bytes
            raise ProcessorError(
                f"Icon file {icon_path.name} is too large ({icon_size_kb:.1f} KB). "
                f"Maximum allowed size is 100 KB. Please use a smaller icon file."
            )

        # Create icons directory in GitOps repo
        icons_path = Path(repo_dir) / icons_dir
        icons_path.mkdir(parents=True, exist_ok=True)

        # Use slugified software title for icon filename
        slug = self._slugify(software_title)
        icon_filename = f"{slug}.png"
        dest_icon_path = icons_path / icon_filename

        # Copy icon to GitOps repo
        self.output(f"Copying icon to GitOps repo: {icons_dir}/{icon_filename}")
        shutil.copy2(icon_path, dest_icon_path)

        # repo-relative path for git staging; yaml-relative path (relative to the
        # package YAML's directory) for the `icon.path` reference.
        repo_relative_path = dest_icon_path.relative_to(repo_dir).as_posix()
        yaml_relative_path = Path(
            os.path.relpath(dest_icon_path, Path(repo_dir) / software_dir)
        ).as_posix()
        return yaml_relative_path, repo_relative_path

    def _clone_gitops_repo(
        self, repo_url: str, github_token: str, github_repo_base_branch: str
    ) -> str:
        """Clone GitOps repository to a temporary directory.

        Args:
            repo_url: Git repository URL
            github_token: GitHub PAT or App installation access token
            github_repo_base_branch: Base branch of GitOps repository

        Returns:
            Path to temporary directory containing cloned repo

        Raises:
            ProcessorError: If clone fails
        """
        temp_dir = tempfile.mkdtemp(prefix="fleetimporter-gitops-")
        askpass_script = None
        try:
            askpass_script, git_env = self._make_git_auth_env(github_token)
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--branch",
                    github_repo_base_branch,
                    repo_url,
                    temp_dir,
                ],
                check=True,
                capture_output=True,
                text=True,
                env=git_env,
            )
            return temp_dir
        except subprocess.CalledProcessError as e:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise ProcessorError(
                f"Failed to clone GitOps repository: {e.stderr or e.stdout}"
            )
        except BaseException:
            # Any other failure between mkdtemp and the successful return —
            # most plausibly mkstemp/os.write inside _make_git_auth_env —
            # would otherwise orphan temp_dir, since the only narrow except
            # above won't match. Clean up then re-raise so callers see the
            # original exception unchanged.
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        finally:
            if askpass_script and os.path.exists(askpass_script):
                try:
                    os.unlink(askpass_script)
                except Exception:
                    pass  # Best effort cleanup

    def _read_yaml(self, yaml_path: Path) -> dict:
        """Read and parse YAML file.

        Args:
            yaml_path: Path to YAML file

        Returns:
            Parsed YAML data as dict

        Raises:
            ProcessorError: If file cannot be read or parsed
        """
        try:
            if not yaml_path.exists():
                return {}
            with open(yaml_path, "r") as f:
                return yaml.safe_load(f) or {}
        except (yaml.YAMLError, IOError) as e:
            raise ProcessorError(f"Failed to read YAML file {yaml_path}: {e}")

    def _write_yaml(self, yaml_path: Path, data: dict):
        """Write data to YAML file.

        Args:
            yaml_path: Path to YAML file
            data: Data to write

        Raises:
            ProcessorError: If file cannot be written
        """
        try:
            # Ensure parent directory exists
            yaml_path.parent.mkdir(parents=True, exist_ok=True)
            with open(yaml_path, "w") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False, indent=2)
        except (yaml.YAMLError, IOError) as e:
            raise ProcessorError(f"Failed to write YAML file {yaml_path}: {e}")

    def _create_software_package_yaml(
        self,
        repo_dir: str,
        software_dir: str,
        scripts_dir: str,
        software_title: str,
        cloudfront_url: str,
        hash_sha256: str,
        install_script: str,
        uninstall_script: str,
        pre_install_query: str,
        post_install_script: str,
        icon_path: str = None,
        display_name: str = "",
    ) -> tuple:
        """Create the software package YAML in the GitOps software directory.

        Args:
            repo_dir: Path to Git repository
            software_dir: Directory for software YAMLs (e.g. platforms/macos/software)
            scripts_dir: Directory for script/query files (e.g. platforms/macos/scripts)
            software_title: Software title
            cloudfront_url: CloudFront URL for package
            hash_sha256: SHA-256 hash of package
            install_script: Custom install script
            uninstall_script: Custom uninstall script
            pre_install_query: Pre-install query
            post_install_script: Post-install script
            icon_path: Path to icon file relative to the package YAML
                (e.g. ../../all/icons/claude.png)
            display_name: Custom display name for the software in Fleet UI

        Returns:
            Tuple of (package_yaml_relative_path, script_repo_paths):
              - package_yaml_relative_path is the path from the fleet YAML to the
                created package YAML (e.g. ../platforms/macos/software/chrome.yml).
              - script_repo_paths is a list of repo-root-relative paths for any
                script/query files written alongside the package YAML, so the
                caller can stage them for commit.

        Raises:
            ProcessorError: If YAML creation fails
        """
        # Create slugified filename
        slug = self._slugify(software_title)
        package_filename = f"{slug}.yml"
        package_path = Path(repo_dir) / software_dir / package_filename

        # Build package entry (Fleet expects a list with single item)
        package_entry = {
            "url": cloudfront_url,
            "hash_sha256": hash_sha256,
        }

        # Add optional display name if provided
        if display_name:
            package_entry["display_name"] = display_name

        # Add optional icon path if provided
        if icon_path:
            package_entry["icon"] = {"path": icon_path}

        # Scripts and the pre-install query must be referenced by a *path* to a
        # file in the repo; Fleet reads each file's contents during the GitOps
        # run (install_script.path, post_install_script.path, etc.). They cannot
        # be embedded inline, so write each non-empty value to its own file in
        # the scripts directory and reference it by a path relative to this
        # package YAML. See https://fleetdm.com/docs/configuration/yaml-files.
        script_repo_paths = []
        for field, kind, content, extension in (
            ("install_script", "install", install_script, ".sh"),
            ("uninstall_script", "uninstall", uninstall_script, ".sh"),
            ("post_install_script", "postinstall", post_install_script, ".sh"),
            ("pre_install_query", "preinstall-query", pre_install_query, ".sql"),
        ):
            if not content:
                continue
            repo_rel_path, yaml_rel_path = self._write_gitops_script(
                repo_dir, software_dir, scripts_dir, slug, kind, content, extension
            )
            package_entry[field] = {"path": yaml_rel_path}
            script_repo_paths.append(repo_rel_path)

        # Package YAML is a list with single entry
        self._write_yaml(package_path, [package_entry])

        # Return relative path from fleet YAML to package YAML.
        # E.g. if fleet YAML is fleets/fleet-name.yml and package is
        # platforms/macos/software/chrome.yml, the relative path is
        # ../platforms/macos/software/chrome.yml
        return f"../{software_dir}/{package_filename}", script_repo_paths

    def _write_gitops_script(
        self,
        repo_dir: str,
        software_dir: str,
        scripts_dir: str,
        slug: str,
        kind: str,
        content: str,
        extension: str,
    ) -> tuple:
        """Write a script/query body to a file in the GitOps repo.

        Fleet's GitOps software spec references scripts and the pre-install
        query by *path* (install_script.path, post_install_script.path, etc.),
        not inline content. This writes the resolved body to a standalone file
        in the scripts directory and returns the paths needed to (a) reference
        it from the package YAML and (b) stage it for commit.

        Args:
            repo_dir: Path to the cloned GitOps repository.
            software_dir: Directory holding the package YAML (e.g.
                platforms/macos/software), used to compute the relative reference.
            scripts_dir: Directory for the script file (e.g.
                platforms/macos/scripts), relative to the repo root.
            slug: Slugified software title, used in the filename.
            kind: Short descriptor of the script role (e.g. "postinstall").
            content: The script or query body to write.
            extension: File extension, including the leading dot (e.g. ".sh").

        Returns:
            Tuple of (repo_relative_path, yaml_relative_path):
              - repo_relative_path is relative to the repo root, for `git add`.
              - yaml_relative_path is relative to the package YAML directory,
                for the `path:` reference inside the package YAML.
        """
        scripts_path = Path(repo_dir) / scripts_dir
        scripts_path.mkdir(parents=True, exist_ok=True)

        filename = f"{slug}-{kind}{extension}"
        script_path = scripts_path / filename

        # Normalize to a single trailing newline so files are POSIX-clean.
        self.output(f"Writing {kind} script to: {scripts_dir}/{filename}")
        script_path.write_text(content.rstrip("\n") + "\n", encoding="utf-8")

        repo_relative_path = script_path.relative_to(repo_dir).as_posix()
        # Reference relative to the package YAML's directory; Fleet resolves
        # package-level script paths against the package YAML's location.
        yaml_relative_path = Path(
            os.path.relpath(script_path, Path(repo_dir) / software_dir)
        ).as_posix()
        return repo_relative_path, yaml_relative_path

    def _update_fleet_yaml(
        self,
        fleet_yaml_path: Path,
        package_yaml_relative_path: str,
        software_title: str,
        self_service: bool,
        setup_experience: bool,
        labels_include_any: list,
        labels_exclude_any: list,
        categories: list,
        labels_include_all: list | None = None,
    ):
        """Update fleet YAML file to include software package reference.

        Args:
            fleet_yaml_path: Path to fleet YAML file
            package_yaml_relative_path: Relative path to package YAML
            software_title: Software title (for logging)
            self_service: Self-service flag
            setup_experience: Install during Fleet's setup experience. Only
                written when True: an existing setup_experience key is left as
                it is, so turning this off never removes one set by hand or by
                an older FleetImporter.
            labels_include_any: Include labels
            labels_exclude_any: Exclude labels
            labels_include_all: Labels a host must all have
            categories: List of category names for grouping software

        Raises:
            ProcessorError: If YAML update fails
        """
        data = self._read_yaml(fleet_yaml_path)

        # Ensure the software section exists. A bare `software:` or
        # `packages:` key parses as None.
        if data.get("software") is None:
            data["software"] = {}
        if data["software"].get("packages") is None:
            data["software"]["packages"] = []

        packages_list = data["software"]["packages"]

        # Find existing entry for this package path
        existing_entry = None
        for entry in packages_list:
            if entry.get("path") == package_yaml_relative_path:
                existing_entry = entry
                break

        # Build package reference entry
        new_entry = {
            "path": package_yaml_relative_path,
            "self_service": self_service,
        }

        # Add optional fields according to Fleet docs
        if categories:
            new_entry["categories"] = categories
        if setup_experience:
            new_entry["setup_experience"] = True
        if labels_include_any:
            new_entry["labels_include_any"] = labels_include_any
        if labels_exclude_any:
            new_entry["labels_exclude_any"] = labels_exclude_any
        if labels_include_all:
            new_entry["labels_include_all"] = labels_include_all

        if existing_entry:
            # Fleet allows only one kind of label list. When the recipe sets
            # one, drop the others so a switch doesn't leave two behind.
            if any(key in new_entry for key in LABEL_KEYS):
                for key in LABEL_KEYS:
                    if key not in new_entry:
                        existing_entry.pop(key, None)
            # Update existing entry
            self.output(f"Updating existing fleet entry for {software_title}")
            existing_entry.update(new_entry)
        else:
            # Add new entry
            self.output(f"Adding new fleet entry for {software_title}")
            packages_list.append(new_entry)

        data["software"]["packages"] = packages_list
        self._write_yaml(fleet_yaml_path, data)

    def _add_policy_to_fleet_yaml(
        self,
        fleet_yaml_path: Path,
        policy_yaml_relative_path: str,
        software_title: str,
        kind: str = "auto-update policy",
    ):
        """Add a policy reference to the fleet YAML.

        Fleet only honors the `install_software` policy automation when the
        policy is defined in the same fleet that defines the software
        package. This wires the generated policy file into the same fleet YAML
        that references the package.

        Args:
            fleet_yaml_path: Path to fleet YAML file
            policy_yaml_relative_path: Path to the policy YAML relative to the
                fleet YAML (e.g., ../platforms/macos/policies/chrome.yml)
            software_title: Software title (for logging)
            kind: What the policy is (for logging)

        Raises:
            ProcessorError: If YAML update fails
        """
        data = self._read_yaml(fleet_yaml_path)

        # Ensure policies section exists and is a list. Fleet parses a
        # `path:`-referenced policies block as a list of references.
        if not data.get("policies"):
            data["policies"] = []

        policies_list = data["policies"]

        # Idempotent: skip if this policy file is already referenced, so
        # per-version branch reruns don't create duplicate entries.
        for entry in policies_list:
            if (
                isinstance(entry, dict)
                and entry.get("path") == policy_yaml_relative_path
            ):
                self.output(
                    f"Fleet YAML already references {kind} for {software_title}"
                )
                return

        self.output(f"Adding {kind} reference for {software_title}")
        policies_list.append({"path": policy_yaml_relative_path})
        data["policies"] = policies_list
        self._write_yaml(fleet_yaml_path, data)

    def _commit_and_push(
        self,
        repo_dir: str,
        branch_name: str,
        software_title: str,
        version: str,
        package_yaml_path: str,
        fleet_yaml_path: str,
        icon_path: str = None,
        policy_yaml_path: str = None,
        script_paths: list = None,
        *,
        github_token: str,
        using_github_app: bool = False,
        github_host: str = None,
        bot_slug: str = None,
        bot_user_id: int = None,
        install_policy_yaml_path: str = None,
    ):
        """Create Git branch, commit changes, and push to remote.

        Args:
            repo_dir: Path to Git repository
            branch_name: Name of branch to create
            software_title: Software title for commit message
            version: Software version for commit message
            package_yaml_path: Relative path to package YAML file
            fleet_yaml_path: Relative path to fleet YAML file
            icon_path: Optional repo-root-relative path to the icon file
                (e.g., platforms/all/icons/chrome.png)
            policy_yaml_path: Optional repo-root-relative path to the policy YAML
                file (e.g., platforms/macos/policies/chrome.yml)
            script_paths: Optional list of repo-root-relative paths to script/
                query files referenced by the package YAML (e.g.,
                platforms/macos/scripts/chrome-postinstall.sh)
            github_token: PAT or App installation access token used for the push.
            using_github_app: When True, attribute commits to the App bot using
                ``bot_slug`` and ``bot_user_id`` so the commit author label
                links to the bot's GitHub profile.
            github_host: Hostname of the GitHub instance (e.g. ``github.com``
                or a GitHub Enterprise Server host). Sets the noreply email
                domain for bot commits; defaults to ``github.com``.
            bot_slug: App slug (the bot login is ``<bot_slug>[bot]``). Required
                when ``using_github_app`` is True.
            bot_user_id: Numeric user ID of the ``<bot_slug>[bot]`` account.
                Different from the App ID. Required when ``using_github_app``
                is True so the noreply email links commits to the bot's
                profile.
            install_policy_yaml_path: Optional repo-root-relative path to the
                install policy YAML (written when automatic_install is on)

        Returns:
            True if a commit was created and pushed; False if there was nothing
            to commit (the repo already matches the desired state), in which
            case no push or PR should follow.

        Raises:
            ProcessorError: If Git operations fail
        """
        askpass_script = None
        try:
            askpass_script, git_env = self._make_git_auth_env(github_token)

            # Create and checkout new branch
            subprocess.run(
                ["git", "checkout", "-b", branch_name],
                cwd=repo_dir,
                check=True,
                capture_output=True,
                text=True,
                env=git_env,
            )

            # When the workflow authenticated as a GitHub App, attribute the
            # commit to the App's bot account so `git log` doesn't show the
            # host user. PR author is set independently by whoever calls the
            # create-PR API, but commit author is what most reviewers look at.
            # The noreply format <user_id>+<login>@users.noreply.<host> is
            # what makes the commit author label link back to the bot's
            # profile in GitHub's UI (GitHub Enterprise Server uses its own
            # hostname). The ID and slug are caller-supplied since the bot
            # user ID is distinct from the App ID and the slug is whatever
            # the App owner chose.
            if using_github_app:
                if not bot_slug or bot_user_id is None:
                    raise ProcessorError(
                        "using_github_app=True requires bot_slug and bot_user_id"
                    )
                bot_name = f"{bot_slug}[bot]"
                noreply_host = github_host or "github.com"
                bot_email = (
                    f"{bot_user_id}+{bot_slug}[bot]@users.noreply.{noreply_host}"
                )
                subprocess.run(
                    ["git", "config", "user.name", bot_name],
                    cwd=repo_dir,
                    check=True,
                    capture_output=True,
                    text=True,
                    env=git_env,
                )
                subprocess.run(
                    ["git", "config", "user.email", bot_email],
                    cwd=repo_dir,
                    check=True,
                    capture_output=True,
                    text=True,
                    env=git_env,
                )

            # Stage YAML files and icon (all paths relative to the repo root).
            # package_yaml_path is like ../platforms/macos/software/chrome.yml
            # (relative to the fleet YAML); strip the leading ../ to get a
            # repo-root-relative path. fleet_yaml_path is an absolute Path.
            pkg_file = package_yaml_path.replace("../", "")
            fleet_file = str(fleet_yaml_path.relative_to(repo_dir))

            files_to_add = [pkg_file, fleet_file]

            # Add icon file if provided (already repo-root-relative)
            if icon_path:
                files_to_add.append(icon_path)

            # Add policy file if provided (already repo-root-relative)
            if policy_yaml_path:
                files_to_add.append(policy_yaml_path)
            if install_policy_yaml_path:
                files_to_add.append(install_policy_yaml_path)

            # Add script/query files if provided (already repo-root-relative)
            if script_paths:
                files_to_add.extend(script_paths)

            subprocess.run(
                ["git", "add"] + files_to_add,
                cwd=repo_dir,
                check=True,
                capture_output=True,
                text=True,
                env=git_env,
            )

            # If the generated YAML/files already match what's in the repo (e.g.
            # this version was imported before, or only a policy was removed
            # elsewhere), there is nothing to commit. Treat this as a graceful
            # no-op rather than letting `git commit` exit non-zero — mirrors the
            # "already exists in Fleet/S3" and "branch already exists"
            # idempotency patterns so an up-to-date app does not fail the run.
            # `git diff --cached --quiet` exits 0 when the index is clean and 1
            # when there are staged changes (including newly added files).
            staged = subprocess.run(
                ["git", "diff", "--cached", "--quiet"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                env=git_env,
            )
            if staged.returncode == 0:
                self.output(
                    f"{software_title} {version} is already up to date in the "
                    "GitOps repo — nothing to commit. Skipping commit, push, "
                    "and PR."
                )
                return False

            # Commit
            commit_msg = f"Add {software_title} {version}"
            subprocess.run(
                ["git", "commit", "-m", commit_msg],
                cwd=repo_dir,
                check=True,
                capture_output=True,
                text=True,
                env=git_env,
            )

            # Push to remote
            subprocess.run(
                ["git", "push", "origin", branch_name],
                cwd=repo_dir,
                check=True,
                capture_output=True,
                text=True,
                env=git_env,
            )
            return True
        except subprocess.CalledProcessError as e:
            raise ProcessorError(f"Git operation failed: {e.stderr or e.stdout}")
        finally:
            if askpass_script and os.path.exists(askpass_script):
                try:
                    os.unlink(askpass_script)
                except Exception:
                    pass  # Best effort cleanup

    def _parse_github_repo_url(self, repo_url: str) -> tuple[str, str, str, str]:
        """Parse a GitHub repo URL into (host, owner, repo, api_base).

        Supports github.com and GitHub Enterprise hosts, both HTTPS and SSH
        forms (e.g., https://github.example.com/owner/repo.git,
        git@github.example.com:owner/repo.git).
        """
        match = re.search(
            r"(?:https?://(?:[^@/]+@)?|git@)([\w.-]+)[:/]([^/]+)/([^/\.]+)",
            repo_url,
        )
        if not match:
            raise ProcessorError(
                f"Could not parse GitHub repository from URL: {repo_url}"
            )
        host = match.group(1)
        owner = match.group(2)
        repo = match.group(3)
        # GitHub Enterprise serves the REST API at /api/v3 on the same host,
        # while github.com uses the separate api.github.com hostname.
        api_base = (
            "https://api.github.com"
            if host == "github.com"
            else f"https://{host}/api/v3"
        )
        return host, owner, repo, api_base

    @staticmethod
    def _b64url(data: bytes) -> str:
        """Base64url-encode bytes without padding (JWT format)."""
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    def _sign_jwt_rs256(self, payload: dict, private_key_path: str) -> str:
        """Build a JWT signed with RS256 using a private key on disk.

        Shells out to openssl so we don't add a Python crypto dependency.
        The key is passed via ``-sign <path>`` so it never appears in argv
        or the environment.
        """
        if not os.path.isfile(private_key_path):
            raise ProcessorError(
                f"GitHub App private key not found at: {private_key_path}"
            )
        header_b64 = self._b64url(b'{"alg":"RS256","typ":"JWT"}')
        payload_b64 = self._b64url(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        try:
            result = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", private_key_path, "-binary"],
                input=signing_input,
                check=True,
                capture_output=True,
            )
        except FileNotFoundError:
            raise ProcessorError(
                "openssl binary not found; required to sign GitHub App JWTs."
            )
        except subprocess.CalledProcessError as e:
            # Do not echo stderr verbatim — it can contain key-format hints.
            raise ProcessorError(
                "Failed to sign JWT with GitHub App private key "
                f"(openssl exit {e.returncode})."
            )
        return f"{header_b64}.{payload_b64}.{self._b64url(result.stdout)}"

    def _get_installation_token(
        self,
        api_base: str,
        app_id: str,
        installation_id: str,
        private_key_path: str,
    ) -> str:
        """Mint a GitHub App installation access token.

        Args:
            api_base: GitHub REST API base, e.g. https://api.github.com or
                https://github.example.com/api/v3.
            app_id: Numeric GitHub App ID.
            installation_id: Numeric installation ID.
            private_key_path: Path to the App's PEM private key.

        Returns:
            Installation access token (valid ~1 hour).
        """
        try:
            app_id_int = int(str(app_id).strip())
        except ValueError:
            raise ProcessorError(f"github_app_id must be numeric, got: {app_id!r}")
        try:
            installation_id_int = int(str(installation_id).strip())
        except ValueError:
            raise ProcessorError(
                f"github_app_installation_id must be numeric, got: {installation_id!r}"
            )
        now = int(time.time())
        # 60s clock-skew tolerance on iat; 9-minute lifetime (max is 10).
        jwt = self._sign_jwt_rs256(
            {"iat": now - 60, "exp": now + 540, "iss": app_id_int},
            private_key_path,
        )
        url = f"{api_base}/app/installations/{installation_id_int}/access_tokens"
        headers = {
            "Authorization": f"Bearer {jwt}",
            "Accept": "application/vnd.github+json",
        }
        try:
            req = urllib.request.Request(url, method="POST", headers=headers)
            with urllib.request.urlopen(
                req, timeout=30, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() != 201:
                    raise ProcessorError(
                        "GitHub API returned unexpected status when minting "
                        f"installation token: {resp.getcode()}"
                    )
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            error_body = e.read().decode()
            raise ProcessorError(
                f"Failed to mint GitHub App installation token: {e.code} {error_body}"
            )
        except urllib.error.URLError as e:
            raise ProcessorError(
                f"Failed to connect to GitHub API for installation token: {e}"
            )
        token = data.get("token")
        if not token:
            raise ProcessorError(
                "GitHub API response missing 'token' field for installation token."
            )
        return token

    def _make_git_auth_env(self, github_token: str) -> tuple[str, dict]:
        """Create a temporary GIT_ASKPASS script and the git env that uses it.

        The token is supplied to git via the ``GIT_AUTH_TOKEN`` env var so it
        never lands on disk or in process argv. Credential helpers are
        disabled so git always uses this token and never stores it. The askpass script answers
        both the Username and Password prompts, which lets the same auth path
        work for personal access tokens AND GitHub App installation tokens
        (the latter requires username ``x-access-token``).

        Returns:
            (askpass_path, git_env). Caller must ``os.unlink(askpass_path)``
            once all git operations are finished.
        """
        askpass_fd, askpass_path = tempfile.mkstemp(
            prefix="git-askpass-", suffix=".sh", text=True
        )
        os.write(
            askpass_fd,
            (
                "#!/bin/sh\n"
                'case "$1" in\n'
                '  Username*) echo "x-access-token" ;;\n'
                '  *)         echo "$GIT_AUTH_TOKEN" ;;\n'
                "esac\n"
            ).encode(),
        )
        os.close(askpass_fd)
        os.chmod(askpass_path, 0o700)
        git_env = {
            "GIT_ASKPASS": askpass_path,
            "GIT_AUTH_TOKEN": github_token,
            # Git asks credential helpers (e.g. osxkeychain) before askpass.
            # An empty credential.helper resets the helper list so a stored
            # credential - an expired installation token from an earlier
            # run, or a person's saved login - can't replace this run's
            # token. Needs git 2.31+ for GIT_CONFIG_COUNT.
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_TERMINAL_PROMPT": "0",
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
        }
        return askpass_path, git_env

    def _remote_branch_exists(
        self, repo_dir: str, branch_name: str, github_token: str
    ) -> bool:
        """Return True if ``branch_name`` exists on the ``origin`` remote.

        Used to keep the GitOps workflow idempotent: re-running a recipe for
        a version whose branch was already pushed must not blow up with a
        non-fast-forward push (see #70).

        ``github_token`` must be threaded through (rather than relying on the
        macOS credential helper having cached creds during the preceding
        clone) so this works under GitHub App auth, where each run uses a
        short-lived installation token the keychain has never seen. The
        previous implicit-cache path also risked silently falling back to
        the host user's PAT, which would defeat the bot-identity isolation.
        """
        askpass_script = None
        try:
            askpass_script, git_env = self._make_git_auth_env(github_token)
            # `--exit-code` returns 2 when no refs match, 0 on match.
            result = subprocess.run(
                [
                    "git",
                    "ls-remote",
                    "--exit-code",
                    "origin",
                    f"refs/heads/{branch_name}",
                ],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                env=git_env,
            )
        finally:
            if askpass_script and os.path.exists(askpass_script):
                try:
                    os.unlink(askpass_script)
                except Exception:
                    pass  # Best effort cleanup
        if result.returncode == 0:
            return True
        if result.returncode == 2:
            return False
        raise ProcessorError(
            f"git ls-remote failed while probing for branch {branch_name}: "
            f"{result.stderr or result.stdout}"
        )

    def _find_open_pr_for_branch(
        self, repo_url: str, github_token: str, branch_name: str
    ) -> str | None:
        """Return the html_url of an open PR with head=branch_name, else None."""
        _, owner, repo, api_base = self._parse_github_repo_url(repo_url)
        query = urllib.parse.urlencode(
            {"head": f"{owner}:{branch_name}", "state": "open"}
        )
        api_url = f"{api_base}/repos/{owner}/{repo}/pulls?{query}"
        headers = {
            "Authorization": f"Bearer {github_token}",
            "Accept": "application/vnd.github.v3+json",
        }
        try:
            req = urllib.request.Request(api_url, headers=headers, method="GET")
            with urllib.request.urlopen(
                req, timeout=30, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() != 200:
                    raise ProcessorError(
                        "GitHub API returned unexpected status when listing "
                        f"pull requests: {resp.getcode()}"
                    )
                prs = json.loads(resp.read().decode())
                if prs:
                    return prs[0].get("html_url")
                return None
        except urllib.error.HTTPError as e:
            error_body = e.read().decode()
            raise ProcessorError(
                f"Failed to list pull requests for branch {branch_name}: "
                f"{e.code} {error_body}"
            )
        except urllib.error.URLError as e:
            raise ProcessorError(f"Failed to connect to GitHub API: {e}")

    def _create_pull_request(
        self,
        repo_url: str,
        github_token: str,
        branch_name: str,
        github_repo_base_branch: str,
        software_title: str,
        version: str,
    ) -> str:
        """Create a pull request using GitHub API.

        Args:
            repo_url: Git repository URL
            github_token: GitHub personal access token
            branch_name: Name of branch to create PR from
            github_repo_base_branch: Base branch of GitOps repository
            software_title: Software title for PR title
            version: Software version for PR title

        Returns:
            URL of created pull request

        Raises:
            ProcessorError: If PR creation fails
        """
        _, owner, repo, api_base = self._parse_github_repo_url(repo_url)

        # Construct PR details
        pr_title = f"Add {software_title} {version}"
        pr_body = f"""
## AutoPkg Package Upload

This PR adds a new version of {software_title}.

- **Version**: {version}
- **Source**: AutoPkg FleetImporter
- **Branch**: `{branch_name}`

### Changes
- Updated software definition in GitOps YAML
- Package uploaded to S3 and available via CloudFront

This PR was automatically generated by the FleetImporter AutoPkg processor.
""".strip()

        # Create PR using GitHub API
        api_url = f"{api_base}/repos/{owner}/{repo}/pulls"
        headers = {
            "Authorization": f"Bearer {github_token}",
            "Accept": "application/vnd.github.v3+json",
            "Content-Type": "application/json",
        }
        data = {
            "title": pr_title,
            "body": pr_body,
            "head": branch_name,
            "base": github_repo_base_branch,
        }

        try:
            req = urllib.request.Request(
                api_url,
                data=json.dumps(data).encode(),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(
                req, timeout=30, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() in (200, 201):
                    response_data = json.loads(resp.read().decode())
                    pr_url = response_data.get("html_url")
                    return pr_url
                else:
                    raise ProcessorError(
                        f"GitHub API returned unexpected status: {resp.getcode()}"
                    )
        except urllib.error.HTTPError as e:
            error_body = e.read().decode()
            raise ProcessorError(
                f"Failed to create pull request: {e.code} {error_body}"
            )
        except urllib.error.URLError as e:
            raise ProcessorError(f"Failed to connect to GitHub API: {e}")

    def _calculate_file_sha256(self, file_path: Path) -> str:
        """Calculate SHA-256 hash of a file.

        Args:
            file_path: Path to the file to hash

        Returns:
            Lowercase hexadecimal SHA-256 hash string
        """
        sha256_hash = hashlib.sha256()
        with open(file_path, "rb") as f:
            # Read in chunks to handle large files efficiently
            for chunk in iter(lambda: f.read(8192), b""):
                sha256_hash.update(chunk)
        return sha256_hash.hexdigest()

    def _calculate_s3_file_sha256(self, bucket: str, s3_key: str) -> str:
        """Calculate SHA-256 hash of a file in S3 by downloading it.

        Args:
            bucket: S3 bucket name
            s3_key: S3 key (path within bucket)

        Returns:
            Lowercase hexadecimal SHA-256 hash string

        Raises:
            ProcessorError: If download fails
        """
        try:
            s3_client = self._get_s3_client()

            # Download file in chunks and calculate hash
            sha256_hash = hashlib.sha256()
            response = s3_client.get_object(Bucket=bucket, Key=s3_key)

            # Read body in chunks
            for chunk in iter(lambda: response["Body"].read(8192), b""):
                sha256_hash.update(chunk)

            return sha256_hash.hexdigest()
        except ClientError as e:
            raise ProcessorError(
                f"Failed to download S3 file for hash calculation: {e}"
            )
        except Exception as e:
            raise ProcessorError(f"Failed to calculate S3 file hash: {e}")

    def _is_fleet_minimum_supported(self, fleet_version: str) -> bool:
        """Check if Fleet version meets minimum requirements."""
        try:
            # Parse version string like "4.70.0" or "4.70.0-dev"
            version_parts = fleet_version.split("-")[0].split(".")
            major = int(version_parts[0])
            minor = int(version_parts[1])
            patch = int(version_parts[2]) if len(version_parts) > 2 else 0

            # Parse minimum version from constant
            min_parts = FLEET_MINIMUM_VERSION.split(".")
            min_major = int(min_parts[0])
            min_minor = int(min_parts[1])
            min_patch = int(min_parts[2]) if len(min_parts) > 2 else 0

            # Check if >= minimum version
            if major > min_major:
                return True
            elif major == min_major and minor > min_minor:
                return True
            elif major == min_major and minor == min_minor and patch >= min_patch:
                return True
            return False
        except (ValueError, IndexError):
            # If we can't parse the version, assume it's supported to avoid blocking
            return True

    def _check_existing_package(
        self,
        fleet_api_base: str,
        fleet_token: str,
        fleet_id: int,
        software_title: str,
        version: str,
        pkg_path: Path,
    ) -> dict | None:
        """Query Fleet API to check if a package already exists by hash or package name.

        Uses the native Fleet API filters (requires Fleet v4.81.0+):
          1. hash_sha256: exact binary match - if found, use existing installer
          2. package_name: same filename match - if found, treat as name collision

        Returns a dict with package info if it exists, None otherwise.
        """
        headers = {
            "Authorization": f"Bearer {fleet_token}",
            "Accept": "application/json",
        }

        # Compute SHA-256 hash of the local package
        hash_sha256 = self._calculate_file_sha256(pkg_path)
        self.output(f"Package SHA-256: {hash_sha256[:16]}...")

        # Step 1: Check by hash_sha256 (exact binary match)
        try:
            hash_url = (
                f"{fleet_api_base}/api/v1/fleet/software/titles"
                f"?available_for_install=true"
                f"&{self._fleet_id_param}={fleet_id}"
                f"&hash_sha256={urllib.parse.quote(hash_sha256)}"
            )
            req = urllib.request.Request(hash_url, headers=headers)
            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() == 200:
                    data = json.loads(resp.read().decode())
                    titles = data.get("software_titles") or []
                    if titles:
                        title = titles[0]
                        title_id = title.get("id")
                        self.output(
                            f"Found existing package by hash match: '{title.get('name')}' "
                            f"(title_id: {title_id})"
                        )
                        return {
                            "version": version,
                            "hash_sha256": hash_sha256,
                            "package_name": pkg_path.name,
                            "title_id": title_id,
                        }
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
        ) as e:
            self.output(f"Warning: Could not check by hash: {e}")

        # Step 2: Check by package_name (filename match)
        package_name = pkg_path.name
        try:
            name_url = (
                f"{fleet_api_base}/api/v1/fleet/software/titles"
                f"?available_for_install=true"
                f"&{self._fleet_id_param}={fleet_id}"
                f"&package_name={urllib.parse.quote(package_name)}"
            )
            req = urllib.request.Request(name_url, headers=headers)
            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() == 200:
                    data = json.loads(resp.read().decode())
                    titles = data.get("software_titles") or []
                    if titles:
                        title = titles[0]
                        title_id = title.get("id")
                        self.output(
                            f"Found existing package by name collision: '{title.get('name')}' "
                            f"for package '{package_name}' (title_id: {title_id})"
                        )
                        return {
                            "version": version,
                            "hash_sha256": hash_sha256,
                            "package_name": package_name,
                            "title_id": title_id,
                        }
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
        ) as e:
            self.output(f"Warning: Could not check by package name: {e}")

        return None

    def _get_fleet_version(self, fleet_api_base: str, fleet_token: str) -> str:
        """Query Fleet API to get the server version.

        Returns the semantic version string (e.g., "4.74.0").
        Snapshot builds (0.0.0-SNAPSHOT) return FLEET_SNAPSHOT_VERSION.
        If the query fails, defaults to FLEET_MINIMUM_VERSION and prints a
        warning, because the version picks the API routes and a Fleet 5
        server given Fleet 4 routes rejects them.
        """
        reason = "no version in response"
        try:
            url = f"{fleet_api_base}/api/v1/fleet/version"
            headers = {
                "Authorization": f"Bearer {fleet_token}",
                "Accept": "application/json",
            }
            req = urllib.request.Request(url, headers=headers)

            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() == 200:
                    data = json.loads(resp.read().decode())
                    version = data.get("version", "")
                    if version:
                        # Parse version string like "4.74.0-dev", "4.74.0", or "0.0.0-SNAPSHOT"
                        # Extract just the semantic version part
                        base_version = version.split("-")[0]
                        # If version is 0.0.0, it's a snapshot/development build
                        # from Fleet's main branch; treat it as Fleet 5. Old
                        # snapshots built before Fleet 5 get the wrong routes.
                        if base_version == "0.0.0":
                            self.output(
                                f"Detected Fleet snapshot build: {version}. "
                                f"Assuming Fleet {FLEET_SNAPSHOT_VERSION} API compatibility. "
                                "Snapshot builds from before Fleet 5 aren't "
                                "supported; if requests fail with HTTP 404 or "
                                "410, upgrade the server or run a release build."
                            )
                            return FLEET_SNAPSHOT_VERSION
                        return base_version
                else:
                    reason = f"HTTP {resp.getcode()}"

        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
            KeyError,
            # A timeout while reading the response isn't wrapped in URLError.
            # socket.timeout is TimeoutError from Python 3.10, but not on 3.9.
            TimeoutError,
            socket.timeout,
        ) as e:
            reason = str(e) or type(e).__name__

        self.output(
            f"Warning: Could not determine Fleet server version ({reason}). "
            f"Assuming Fleet {FLEET_MINIMUM_VERSION} and using Fleet 4 API routes. "
            "If the server runs Fleet 5, the requests that follow will fail "
            "(usually HTTP 422)."
        )
        return FLEET_MINIMUM_VERSION

    def _fleet_upload_package(
        self,
        base_url,
        token,
        pkg_path: Path,
        software_title: str,
        version: str,
        fleet_id: int,
        self_service: bool,
        automatic_install: bool,
        labels_include_any: list[str],
        labels_exclude_any: list[str],
        install_script: str,
        uninstall_script: str,
        pre_install_query: str,
        post_install_script: str,
        categories: list[str],
        display_name: str = "",
        labels_include_all: list[str] | None = None,
    ) -> dict:
        url = f"{base_url}/api/v1/fleet/software/package"
        self.output(f"Uploading file to Fleet: {pkg_path}")
        labels_include_all = labels_include_all or []
        self._check_label_scope(
            labels_include_any, labels_exclude_any, labels_include_all
        )

        boundary = "----FleetUploadBoundary" + hashlib.sha1(os.urandom(16)).hexdigest()
        body = io.BytesIO()

        def write_field(name: str, value: str):
            body.write(f"--{boundary}\r\n".encode())
            body.write(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            )
            body.write(str(value).encode())
            body.write(b"\r\n")

        def write_file(name: str, filename: str, path: Path):
            body.write(f"--{boundary}\r\n".encode())
            body.write(
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
            )
            body.write(b"Content-Type: application/octet-stream\r\n\r\n")
            with open(path, "rb") as f:
                shutil.copyfileobj(f, body)
            body.write(b"\r\n")

        write_field(self._fleet_id_param, str(fleet_id))
        write_field("self_service", json.dumps(bool(self_service)).lower())
        # Note: display_name is NOT supported by POST /api/v1/fleet/software/package
        # It must be set via PATCH /api/v1/fleet/software/titles/:id/package after upload
        if install_script:
            write_field("install_script", install_script)
        if uninstall_script:
            write_field("uninstall_script", uninstall_script)
        if pre_install_query:
            write_field("pre_install_query", pre_install_query)
        if post_install_script:
            write_field("post_install_script", post_install_script)
        if automatic_install:
            write_field("automatic_install", "true")

        for label in labels_include_any:
            write_field("labels_include_any", label)
        for label in labels_exclude_any:
            write_field("labels_exclude_any", label)
        for label in labels_include_all:
            write_field("labels_include_all", label)
        for category in categories:
            write_field("categories", category)

        write_file("software", pkg_path.name, pkg_path)
        body.write(f"--{boundary}--\r\n".encode())

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        req = urllib.request.Request(url, data=body.getvalue(), headers=headers)
        try:
            with urllib.request.urlopen(
                req, timeout=FLEET_UPLOAD_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                resp_body = resp.read()
                status = resp.getcode()
        except urllib.error.HTTPError as e:
            if e.code == 409:
                # POST only creates a title's first installer; Fleet returns 409
                # here whenever the title already has one - regardless of
                # whether this package's hash/version differs from it. Pull the
                # title name out of Fleet's error body so the caller can look up
                # the title and replace its installer instead of treating this
                # as a true no-op duplicate. Fleet's message wording depends on
                # which conflict check catches it server-side:
                #   "Couldn't add software. google-chrome-stable already has an
                #    installer available for the Workstations fleet."
                #   SoftwareInstaller "google-chrome-stable" already exists with
                #    fleet "Fleet 1".
                error_body = e.read().decode(errors="replace")
                self.output(
                    f"Package already exists in Fleet (409 Conflict): {error_body}"
                )
                existing_title_name = None
                # Fleet's JSON error body escapes the embedded quotes around the
                # title name (e.g. `"reason": "SoftwareInstaller \"foo\" already
                # exists..."`), so pull the already-unescaped "reason" string out
                # via json.loads before regexing it - regexing the raw body
                # directly would capture the literal backslash along with it.
                reason = error_body
                try:
                    reason = (
                        json.loads(error_body)
                        .get("errors", [{}])[0]
                        .get("reason", error_body)
                    )
                except (json.JSONDecodeError, IndexError, AttributeError):
                    pass
                for pattern in (
                    r"Couldn't add software\.\s+(.+?)\s+already has an installer available for",
                    r'"([^"]+)"\s+already exists',
                ):
                    match = re.search(pattern, reason)
                    if match:
                        existing_title_name = match.group(1)
                        break
                return {
                    "package_exists": True,
                    "existing_title_name": existing_title_name,
                }
            raise ProcessorError(f"Fleet upload failed: {e.code} {e.read().decode()}")
        if status != 200:
            raise ProcessorError(f"Fleet upload failed: {status} {resp_body.decode()}")
        return json.loads(resp_body or b"{}")

    def _find_software_title_id_by_name(
        self, fleet_api_base: str, fleet_token: str, fleet_id: int, title_name: str
    ) -> int | None:
        """Look up a software title's ID by its exact Fleet-reported name.

        Used to recover from a 409 on package creation: the hash/package_name
        checks in _check_existing_package() found no match (this is a genuinely
        new version), but Fleet rejected the create anyway because the title
        already has an installer. The software/titles endpoint has no exact-name
        filter, so we fuzzy-search with `query` and then confirm an exact match
        client-side, since the fuzzy match alone could pick the wrong title.
        """
        headers = {
            "Authorization": f"Bearer {fleet_token}",
            "Accept": "application/json",
        }
        url = (
            f"{fleet_api_base}/api/v1/fleet/software/titles"
            f"?{self._fleet_id_param}={fleet_id}"
            f"&query={urllib.parse.quote(title_name)}"
            f"&available_for_install=true"
        )
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                if resp.getcode() == 200:
                    data = json.loads(resp.read().decode())
                    for title in data.get("software_titles") or []:
                        if title.get("name") == title_name:
                            return title.get("id")
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
        ) as e:
            self.output(
                f"Warning: Could not look up existing software title "
                f"'{title_name}': {e}"
            )
        return None

    def _get_title_packages(
        self, fleet_api_base: str, fleet_token: str, fleet_id: int, title_id: int
    ) -> list[dict] | None:
        """Return a title's packages, first-added first.

        Returns None if the server doesn't list packages (before Fleet 4.90, when
        a title could only hold one) or the lookup fails.
        """
        url = (
            f"{fleet_api_base}/api/v1/fleet/software/titles/{title_id}"
            f"?{self._fleet_id_param}={fleet_id}"
        )
        headers = {
            "Authorization": f"Bearer {fleet_token}",
            "Accept": "application/json",
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                data = json.loads(resp.read().decode())
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            json.JSONDecodeError,
        ) as e:
            self.output(f"Warning: Could not list packages for title {title_id}: {e}")
            return None
        title = data.get("software_title") or {}
        if "packages" not in title:
            return None
        return title["packages"] or []

    @staticmethod
    def _match_package_id(
        packages: list[dict] | None, hash_sha256: str, package_name: str
    ) -> int | None:
        """Return the ID of the package with this hash, or else this filename."""
        for key, value in (("hash_sha256", hash_sha256), ("name", package_name)):
            for package in packages or []:
                if package.get(key) == value:
                    return package.get("installer_id")
        return None

    @staticmethod
    def _check_label_scope(labels_include_any, labels_exclude_any, labels_include_all):
        """Fleet scopes a package with only one kind of label list."""
        if (
            sum(
                bool(x)
                for x in (labels_include_any, labels_exclude_any, labels_include_all)
            )
            > 1
        ):
            raise ProcessorError(
                "Only one of labels_include_any, labels_exclude_any or "
                "labels_include_all may be specified."
            )

    @staticmethod
    def _supports_labels_include_all(fleet_version: str) -> bool:
        """Whether this Fleet version accepts labels_include_all for packages."""
        try:
            major, minor = (int(x) for x in fleet_version.split("-")[0].split(".")[:2])
        except ValueError:
            return False
        return (major, minor) >= FLEET_LABELS_INCLUDE_ALL_VERSION

    @staticmethod
    def _package_labels(package: dict) -> tuple[set, set, set]:
        """Return a package's include-any, exclude-any and include-all labels."""
        include_any, exclude_any, include_all = (
            {label.get("name") for label in package.get(key) or []}
            for key in (
                "labels_include_any",
                "labels_exclude_any",
                "labels_include_all",
            )
        )
        return include_any, exclude_any, include_all

    @staticmethod
    def _category_key(name: str) -> str:
        """Compare category names the way Fleet does.

        Fleet ignores case and Unicode variation selectors (U+FE00-U+FE0F), so
        "🖥️ Productivity" and "🖥 productivity" are the same category.
        """
        return "".join(
            c for c in str(name) if not 0xFE00 <= ord(c) <= 0xFE0F
        ).casefold()

    def _warn_about_dropped_categories(
        self,
        software_title: str,
        title_id: int,
        requested: list[str],
        software_package: dict,
    ):
        """Warn about categories Fleet didn't save.

        Fleet silently drops a category name it can't match to a category in
        the package's fleet: for example one an admin renamed or deleted, or a
        built-in one that older Fleet versions don't have. The response to an
        upload or edit lists the categories Fleet actually saved.

        Sets fleet_importer_category_warning_summary_result, so the warning
        also shows in AutoPkg's run summary.
        """
        if not requested or "categories" not in (software_package or {}):
            return
        saved = software_package.get("categories") or []
        saved_keys = {self._category_key(name) for name in saved}

        def kept(name):
            # Fleet maps the old plain names to its emoji ones by exact name.
            candidates = (name, LEGACY_CATEGORY_NAMES.get(name, name))
            return any(self._category_key(c) in saved_keys for c in candidates)

        missing = [name for name in dict.fromkeys(requested) if not kept(name)]
        if not missing:
            return

        missing_text = ", ".join(missing)
        saved_text = ", ".join(saved) if saved else "none"
        self.output(
            f"Warning: {software_title} (title ID {title_id}): Fleet has no "
            f"category named {missing_text} in this fleet, so it didn't save "
            f"it. Saved categories: {saved_text}. Add the category in Fleet or "
            "change the name in your override."
        )
        # AutoPkg measures every value with len(), so they must all be strings.
        self.env["fleet_importer_category_warning_summary_result"] = {
            "summary_text": "The following software titles have categories Fleet didn't save:",
            "report_fields": ["name", "title_id", "missing", "saved"],
            "data": {
                "name": software_title,
                "title_id": str(title_id),
                "missing": missing_text,
                "saved": saved_text,
            },
        }

    def _warn_about_other_packages(
        self,
        software_title: str,
        title_id: int,
        packages: list[dict] | None,
        package_id: int | None,
        uploaded_as_new: bool = False,
    ):
        """Warn if the title has packages the admin may need to delete.

        Packages with the same labels as the current one are leftovers, so warn on
        every run until they're gone. Packages with other labels may be deliberate
        variants, so only mention them when a new package was added next to them.

        Sets fleet_importer_warning_summary_result, so the warning also shows in
        AutoPkg's run summary. FleetImporter never deletes packages itself.
        """
        current = next(
            (p for p in packages or [] if p.get("installer_id") == package_id), None
        )
        if not current:
            return
        others = [
            p
            for p in packages
            if p is not current and not p.get("fleet_maintained_app_id")
        ]
        leftovers = [
            p
            for p in others
            if self._package_labels(p) == self._package_labels(current)
        ]
        if leftovers:
            others = leftovers
            action = "Delete these other packages if you don't need them"
        elif others and uploaded_as_new:
            action = "If you changed this recipe's labels, delete these packages"
        else:
            return

        listed = ", ".join(
            f"{p.get('name')} (version {p.get('version')}, ID {p.get('installer_id')})"
            for p in others
        )
        self.output(
            f"Warning: {software_title} (title ID {title_id}): {action}: {listed}"
        )
        # AutoPkg measures every value with len(), so they must all be strings.
        self.env["fleet_importer_warning_summary_result"] = {
            "summary_text": "The following software titles have packages to review in Fleet:",
            "report_fields": ["name", "title_id", "action", "packages"],
            "data": {
                "name": software_title,
                "title_id": str(title_id),
                "action": action,
                "packages": listed,
            },
        }

    def _find_package_to_replace(
        self,
        fleet_api_base: str,
        fleet_token: str,
        fleet_id: int,
        software_title: str,
        display_name: str,
        pkg_path: Path,
        labels_include_any: list[str],
        labels_exclude_any: list[str],
        labels_include_all: list[str] | None = None,
    ) -> dict | None:
        """Find the package a new version supersedes on Fleet 4.90+.

        The title is matched by bundle identifier, then by exact name. Only a
        package with the same label targeting as the recipe is replaced: packages
        with other labels are separate variants (e.g. Intel and Apple silicon).

        Returns title_id, title_name and installer_id, or None if there's nothing
        to replace or the server only allows one package per title. In that case
        the upload either creates the package or returns 409, which
        _upload_new_package() handles.
        """
        title = self._find_title_with_packages(
            fleet_api_base,
            fleet_token,
            fleet_id,
            software_title,
            display_name,
            pkg_path,
        )
        if not title:
            return None

        packages = self._get_title_packages(
            fleet_api_base, fleet_token, fleet_id, title["id"]
        )
        # Fleet-maintained apps can't have their package replaced.
        packages = [p for p in packages or [] if not p.get("fleet_maintained_app_id")]
        if not packages:
            return None

        recipe_labels = (
            set(labels_include_any),
            set(labels_exclude_any),
            set(labels_include_all or []),
        )
        matches = [p for p in packages if self._package_labels(p) == recipe_labels]
        if not matches:
            self.output(
                f"Software title '{title.get('name')}' (ID: {title['id']}) has "
                "packages, but none with this recipe's labels. Adding this one as "
                "a separate package."
            )
            return None

        # Fleet installs the first-added package a host is in scope for, so that's
        # the one that has to hold the new version.
        return {
            "title_id": title["id"],
            "title_name": title.get("name"),
            "installer_id": matches[0]["installer_id"],
        }

    def _find_title_with_packages(
        self,
        fleet_api_base: str,
        fleet_token: str,
        fleet_id: int,
        software_title: str,
        display_name: str,
        pkg_path: Path,
    ) -> dict | None:
        """Find the title for this software, if the server lists its packages."""
        bundle_id = self._extract_bundle_id_from_pkg(pkg_path)
        names = {software_title, display_name}

        def matches_name(title: dict) -> bool:
            return title.get("name") in names or title.get("display_name") in names

        searches = []
        if bundle_id:
            searches.append(
                (bundle_id, lambda t: t.get("bundle_identifier") == bundle_id)
            )
        searches.extend((name, matches_name) for name in sorted(names))

        headers = {
            "Authorization": f"Bearer {fleet_token}",
            "Accept": "application/json",
        }
        for query, is_match in searches:
            url = (
                f"{fleet_api_base}/api/v1/fleet/software/titles"
                f"?{self._fleet_id_param}={fleet_id}"
                f"&query={urllib.parse.quote(query)}"
                f"&available_for_install=true"
            )
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(
                    req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
                ) as resp:
                    data = json.loads(resp.read().decode())
            except (
                urllib.error.HTTPError,
                urllib.error.URLError,
                json.JSONDecodeError,
            ) as e:
                self.output(f"Warning: Could not search titles for '{query}': {e}")
                continue
            for title in data.get("software_titles") or []:
                if title.get("packages") and is_match(title):
                    return title
        return None

    def _fleet_update_package_installer(
        self,
        base_url: str,
        token: str,
        title_id: int,
        pkg_path: Path,
        fleet_id: int,
        self_service: bool,
        labels_include_any: list[str],
        labels_exclude_any: list[str],
        install_script: str,
        uninstall_script: str,
        pre_install_query: str,
        post_install_script: str,
        categories: list[str],
        display_name: str = "",
        installer_id: int | None = None,
        labels_include_all: list[str] | None = None,
    ) -> dict | None:
        """Replace/version the installer of an existing software title.

        Unlike POST /software/package (which adds a package, or returns 409 before
        Fleet 4.90 if the title already has one), PATCH .../software/titles/:id/package updates it -
        this is how a new AutoPkg-built version reaches Fleet when the title
        already has a package, whether from a prior AutoPkg run or a manual
        upload in the UI. Returns a dict with title_id/installer_id/hash_sha256
        on success, {"different_software": True} if Fleet says the package isn't
        this title's software, or None on any other failure (caller falls back to
        a graceful skip). installer_id picks the package to replace; Fleet 4.90+
        requires it when the title has more than one.
        """
        url = f"{base_url}/api/v1/fleet/software/titles/{title_id}/package"
        self.output(f"Uploading replacement package to Fleet: {pkg_path}")

        labels_include_all = labels_include_all or []
        self._check_label_scope(
            labels_include_any, labels_exclude_any, labels_include_all
        )

        boundary = (
            "----FleetReplaceInstallerBoundary"
            + hashlib.sha1(os.urandom(16)).hexdigest()
        )
        body = io.BytesIO()

        def write_field(name: str, value: str):
            body.write(f"--{boundary}\r\n".encode())
            body.write(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            )
            body.write(str(value).encode())
            body.write(b"\r\n")

        def write_file(name: str, filename: str, path: Path):
            body.write(f"--{boundary}\r\n".encode())
            body.write(
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
            )
            body.write(b"Content-Type: application/octet-stream\r\n\r\n")
            with open(path, "rb") as f:
                shutil.copyfileobj(f, body)
            body.write(b"\r\n")

        write_field(self._fleet_id_param, str(fleet_id))
        if installer_id:
            write_field("installer_id", str(installer_id))
        write_field("self_service", json.dumps(bool(self_service)).lower())
        if install_script:
            write_field("install_script", install_script)
        if uninstall_script:
            write_field("uninstall_script", uninstall_script)
        if pre_install_query:
            write_field("pre_install_query", pre_install_query)
        if post_install_script:
            write_field("post_install_script", post_install_script)
        if display_name:
            write_field("display_name", display_name)

        for label in labels_include_any:
            write_field("labels_include_any", label)
        for label in labels_exclude_any:
            write_field("labels_exclude_any", label)
        for label in labels_include_all:
            write_field("labels_include_all", label)
        for category in categories:
            write_field("categories", category)

        write_file("software", pkg_path.name, pkg_path)
        body.write(f"--{boundary}--\r\n".encode())

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        req = urllib.request.Request(
            url, data=body.getvalue(), headers=headers, method="PATCH"
        )
        try:
            with urllib.request.urlopen(
                req, timeout=FLEET_UPLOAD_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                resp_body = resp.read()
                status = resp.getcode()
        except urllib.error.HTTPError as e:
            error_body = e.read().decode(errors="replace")
            self.output(
                f"Warning: Failed to replace installer for title ID {title_id}: "
                f"{e.code} {error_body}"
            )
            if e.code == 400 and "is for different software" in error_body:
                return {"different_software": True}
            return None
        except urllib.error.URLError as e:
            self.output(
                f"Warning: Failed to connect to Fleet API to replace installer: {e}"
            )
            return None

        if status not in (200, 201):
            self.output(
                f"Warning: Unexpected status {status} when replacing installer: "
                f"{resp_body.decode(errors='replace')}"
            )
            return None

        data = json.loads(resp_body or b"{}")
        installer = data.get("software_installer", {})
        result = {
            "title_id": installer.get("title_id"),
            "installer_id": installer.get("installer_id"),
            "hash_sha256": installer.get("hash_sha256"),
        }
        # The categories Fleet saved, for _warn_about_dropped_categories.
        if "categories" in installer:
            result["categories"] = installer["categories"]
        return result

    def _fleet_upload_icon(
        self, base_url: str, token: str, title_id: int, fleet_id: int, icon_path: Path
    ) -> None:
        """
        Upload a software icon to Fleet with retry logic for race condition errors.

        Fleet has a known issue (#33917, #34281, #36090) where icon uploads can fail
        with "500 sql: no rows in result set" due to a race condition in activity
        logging. The icon usually uploads successfully despite the error, but the
        activity feed entry fails. Retrying after a brief delay typically succeeds.

        Args:
            base_url: Fleet base URL
            token: Fleet API token
            title_id: Software title ID from package upload
            fleet_id: Fleet ID for the icon
            icon_path: Path to PNG icon file (square, 120x120 to 1024x1024 px)
        """
        url = (
            f"{base_url}/api/v1/fleet/software/titles/{title_id}/icon"
            f"?{self._fleet_id_param}={fleet_id}"
        )
        self.output(f"Uploading icon to Fleet: {icon_path}")

        # Validate icon file exists and is PNG
        if not icon_path.exists():
            raise ProcessorError(f"Icon file not found: {icon_path}")

        # Check file extension
        if icon_path.suffix.lower() != ".png":
            self.output(
                f"Warning: Icon file {icon_path.name} is not a PNG file. Fleet requires PNG format."
            )

        # Check file size (must be <= 100KB)
        icon_size_bytes = icon_path.stat().st_size
        icon_size_kb = icon_size_bytes / 1024
        if icon_size_bytes > 100 * 1024:  # 100KB in bytes
            raise ProcessorError(
                f"Icon file {icon_path.name} is too large ({icon_size_kb:.1f} KB). "
                f"Maximum allowed size is 100 KB. Please use a smaller icon file."
            )

        boundary = (
            "----FleetIconUploadBoundary" + hashlib.sha1(os.urandom(16)).hexdigest()
        )
        body = io.BytesIO()

        # Write the icon file
        body.write(f"--{boundary}\r\n".encode())
        body.write(
            f'Content-Disposition: form-data; name="icon"; filename="{icon_path.name}"\r\n'.encode()
        )
        body.write(b"Content-Type: image/png\r\n\r\n")
        with open(icon_path, "rb") as f:
            shutil.copyfileobj(f, body)
        body.write(b"\r\n")
        body.write(f"--{boundary}--\r\n".encode())

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }

        # Retry logic to work around Fleet race condition bug
        max_retries = 3
        retry_delays = [2, 4, 8]  # Exponential backoff: 2s, 4s, 8s

        last_error = None
        for attempt in range(max_retries):
            if attempt > 0:
                delay = retry_delays[attempt - 1]
                self.output(
                    f"Retrying icon upload after {delay}s delay (attempt {attempt + 1}/{max_retries})..."
                )
                time.sleep(delay)

            req = urllib.request.Request(
                url, data=body.getvalue(), headers=headers, method="PUT"
            )

            try:
                with urllib.request.urlopen(
                    req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
                ) as resp:
                    status = resp.getcode()

                if status != 200:
                    last_error = f"Fleet icon upload failed with status: {status}"
                    continue

                self.output(
                    f"Icon uploaded successfully for software title ID: {title_id}"
                )
                return  # Success!

            except urllib.error.HTTPError as e:
                error_body = e.read().decode()
                # Check if this is the known race condition error
                if e.code == 500 and "sql: no rows in result set" in error_body:
                    last_error = f"Fleet race condition error (known bug): {error_body}"
                    self.output(
                        f"Encountered Fleet race condition bug on attempt {attempt + 1}/{max_retries}"
                    )
                    continue  # Retry
                else:
                    # Different error - don't retry
                    raise ProcessorError(
                        f"Fleet icon upload failed: {e.code} {error_body}"
                    )

        # All retries exhausted
        raise ProcessorError(
            f"Fleet icon upload failed after {max_retries} attempts. Last error: {last_error}"
        )

    def _fleet_update_display_name(
        self,
        base_url: str,
        token: str,
        title_id: int,
        fleet_id: int,
        display_name: str,
        installer_id: int | None = None,
    ) -> None:
        """
        Update the display name for a software title in Fleet.

        The POST /api/v1/fleet/software/package endpoint does not accept display_name,
        so we must use PATCH /api/v1/fleet/software/titles/:id/package to set it
        after the initial upload. This fixes the issue where software titles show
        helper process names instead of friendly names.

        Args:
            base_url: Fleet base URL
            token: Fleet API token
            title_id: Software title ID from package upload
            fleet_id: Fleet ID for the software
            display_name: Human-readable display name (e.g., "Claude" instead of "Claude Helper (Renderer)")
            installer_id: Package to send the edit through. Fleet 4.90+ requires
                it when the title has more than one package.
        """
        if not display_name or not display_name.strip():
            return  # Nothing to update

        url = f"{base_url}/api/v1/fleet/software/titles/{title_id}/package"
        self.output(f"Updating display name to: {display_name}")

        # Build multipart form data for PATCH request
        boundary = (
            "----FleetDisplayNameUpdateBoundary"
            + hashlib.sha1(os.urandom(16)).hexdigest()
        )
        body = io.BytesIO()

        def write_field(name: str, value: str):
            body.write(f"--{boundary}\r\n".encode())
            body.write(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            )
            body.write(str(value).encode())
            body.write(b"\r\n")

        write_field(self._fleet_id_param, str(fleet_id))
        if installer_id:
            write_field("installer_id", str(installer_id))
        write_field("display_name", display_name)
        body.write(f"--{boundary}--\r\n".encode())

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }

        # Use PATCH method via Request with method override
        req = urllib.request.Request(
            url, data=body.getvalue(), headers=headers, method="PATCH"
        )

        try:
            with urllib.request.urlopen(
                req, timeout=FLEET_VERSION_TIMEOUT, context=self._get_ssl_context()
            ) as resp:
                status = resp.getcode()
                if status in (200, 204):
                    self.output(
                        f"Display name updated successfully for software title ID: {title_id}"
                    )
                else:
                    self.output(
                        f"Warning: Unexpected status {status} when updating display name"
                    )
        except urllib.error.HTTPError as e:
            error_body = e.read().decode()
            self.output(
                f"Warning: Failed to update display name: {e.code} {error_body}. "
                "Package was uploaded successfully, but display name may show default value."
            )


if __name__ == "__main__":
    PROCESSOR = FleetImporter()
    PROCESSOR.execute_shell()
