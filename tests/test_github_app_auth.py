#!/usr/bin/env python3
"""
Tests for GitHub App authentication in GitOps mode.

Covers:

  * _sign_jwt_rs256: the JWT is RS256-signed with the App's private key and
    verifies against the matching public key (checked with real openssl);
  * _get_installation_token: POSTs to the installation access-token endpoint
    with the JWT and returns the minted token; API errors become ProcessorError;
  * _make_git_auth_env: the GIT_ASKPASS script never contains the token on
    disk; it answers "x-access-token" for the username and reads the token
    from the GIT_AUTH_TOKEN env var for the password;
  * auth selection in _run_gitops_workflow: App credentials win over a PAT;
    a partial App config warns and falls back to the PAT; the bot slug and
    numeric bot user ID are required with App auth;
  * _commit_and_push under App auth: commits are attributed to
    <slug>[bot] with the <user_id>+<slug>[bot]@users.noreply.github.com email.

The real FleetImporter is imported with AutoPkg stubbed. No network access.
"""

import base64
import json
import os
import shutil
import subprocess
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

HAVE_OPENSSL = bool(shutil.which("openssl"))
BOT_SLUG = "example-bot"
BOT_USER_ID = 3003


def _b64url_decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class _FakeResponse:
    def __init__(self, status, body):
        self._status = status
        self._body = json.dumps(body).encode()

    def getcode(self):
        return self._status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@unittest.skipUnless(HAVE_OPENSSL, "requires openssl")
class TestJWTAndInstallationToken(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.key = root / "app.pem"
        self.pub = root / "app.pub.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(self.key), "2048"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["openssl", "rsa", "-in", str(self.key), "-pubout", "-out", str(self.pub)],
            check=True,
            capture_output=True,
        )
        self.root = root
        self.fi = FleetImporter.FleetImporter()

    def test_jwt_is_rs256_signed_by_the_app_key(self):
        jwt = self.fi._sign_jwt_rs256({"iss": 1001, "iat": 1, "exp": 2}, str(self.key))
        header, payload, signature = jwt.split(".")
        self.assertEqual(
            json.loads(_b64url_decode(header)), {"alg": "RS256", "typ": "JWT"}
        )
        self.assertEqual(
            json.loads(_b64url_decode(payload)), {"iss": 1001, "iat": 1, "exp": 2}
        )
        (self.root / "input").write_bytes(f"{header}.{payload}".encode())
        (self.root / "sig").write_bytes(_b64url_decode(signature))
        verify = subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-verify",
                str(self.pub),
                "-signature",
                str(self.root / "sig"),
                str(self.root / "input"),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)

    def test_missing_private_key_is_reported(self):
        with self.assertRaisesRegex(FleetImporter.ProcessorError, "not found"):
            self.fi._sign_jwt_rs256({"iss": 1}, str(self.root / "missing.pem"))

    def test_installation_token_is_minted_with_the_jwt(self):
        seen = {}

        def fake_urlopen(req, timeout, context):
            seen["url"] = req.full_url
            seen["method"] = req.get_method()
            seen["auth"] = req.get_header("Authorization")
            return _FakeResponse(201, {"token": "ghs_installation_token"})

        with mock.patch.object(
            FleetImporter.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            token = self.fi._get_installation_token(
                "https://api.github.com", "1001", "2002", str(self.key)
            )
        self.assertEqual(token, "ghs_installation_token")
        self.assertEqual(
            seen["url"], "https://api.github.com/app/installations/2002/access_tokens"
        )
        self.assertEqual(seen["method"], "POST")
        self.assertTrue(seen["auth"].startswith("Bearer "))
        claims = json.loads(_b64url_decode(seen["auth"].split(".")[1]))
        self.assertEqual(claims["iss"], 1001)
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)

    def test_api_error_becomes_processor_error(self):
        err = FleetImporter.urllib.error.HTTPError(
            "https://api.github.com/x", 401, "Unauthorized", {}, None
        )
        err.read = lambda: b'{"message":"Bad credentials"}'
        with mock.patch.object(
            FleetImporter.urllib.request, "urlopen", side_effect=err
        ):
            with self.assertRaisesRegex(FleetImporter.ProcessorError, "401"):
                self.fi._get_installation_token(
                    "https://api.github.com", "1001", "2002", str(self.key)
                )

    def test_non_numeric_app_id_is_rejected(self):
        with self.assertRaisesRegex(FleetImporter.ProcessorError, "numeric"):
            self.fi._get_installation_token(
                "https://api.github.com", "abc", "2002", str(self.key)
            )

    def test_non_numeric_installation_id_is_rejected_before_any_request(self):
        with mock.patch.object(FleetImporter.urllib.request, "urlopen") as urlopen:
            with self.assertRaisesRegex(
                FleetImporter.ProcessorError, "github_app_installation_id"
            ):
                self.fi._get_installation_token(
                    "https://api.github.com", "1001", "2002/../x", str(self.key)
                )
        urlopen.assert_not_called()


class TestGitAskpass(unittest.TestCase):
    def test_token_is_passed_via_env_not_written_to_disk(self):
        fi = FleetImporter.FleetImporter()
        token = "ghs_example_secret_value"
        script, env = fi._make_git_auth_env(token)
        try:
            self.assertNotIn(token, Path(script).read_text())
            self.assertEqual(os.stat(script).st_mode & 0o777, 0o700)
            self.assertEqual(env["GIT_ASKPASS"], script)
            self.assertEqual(env["GIT_AUTH_TOKEN"], token)
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

            def ask(prompt):
                return subprocess.run(
                    [script, prompt], env=env, capture_output=True, text=True
                ).stdout.strip()

            self.assertEqual(
                ask("Username for 'https://github.com': "), "x-access-token"
            )
            self.assertEqual(ask("Password for 'https://github.com': "), token)
        finally:
            os.unlink(script)

    def test_stored_credentials_cannot_replace_the_run_token(self):
        # A credential helper holding an expired token (or a person's saved
        # login) must not be used: git asks helpers before askpass.
        # `git credential fill` is the lookup git runs before HTTPS auth.
        with tempfile.TemporaryDirectory() as home:
            store = Path(home) / "credentials"
            store.write_text("https://stale-user:ghs_expired_token@github.com\n")
            (Path(home) / ".gitconfig").write_text(
                f"[credential]\n\thelper = store --file {store}\n"
            )
            with mock.patch.dict(os.environ, {"HOME": home}):
                fi = FleetImporter.FleetImporter()
                script, env = fi._make_git_auth_env("ghs_current_token")
            try:
                query = "protocol=https\nhost=github.com\n\n"

                def fill(git_env):
                    return subprocess.run(
                        ["git", "credential", "fill"],
                        input=query,
                        env=git_env,
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout

                # Sanity check: without the override, git uses the stale entry.
                no_override = {
                    k: v for k, v in env.items() if not k.startswith("GIT_CONFIG_")
                }
                self.assertIn("password=ghs_expired_token", fill(no_override))

                filled = fill(env)
                self.assertIn("username=x-access-token", filled)
                self.assertIn("password=ghs_current_token", filled)
                self.assertNotIn("ghs_expired_token", filled)
            finally:
                os.unlink(script)
            # The run token is not written back to the helper's store.
            self.assertNotIn("ghs_current_token", store.read_text())

    def test_clone_removes_temp_dir_if_auth_setup_fails(self):
        fi = FleetImporter.FleetImporter()
        temp_dir = tempfile.mkdtemp(prefix="fi-test-clone-")
        self.addCleanup(shutil.rmtree, temp_dir, ignore_errors=True)
        with mock.patch.object(
            FleetImporter.tempfile, "mkdtemp", return_value=temp_dir
        ), mock.patch.object(
            fi, "_make_git_auth_env", side_effect=OSError("mkstemp failed")
        ):
            with self.assertRaisesRegex(OSError, "mkstemp failed"):
                fi._clone_gitops_repo(
                    "https://github.com/example/fleet-gitops.git", "tok", "main"
                )
        self.assertFalse(os.path.exists(temp_dir))

    def test_remote_branch_check_uses_the_run_token(self):
        # ls-remote must authenticate with this run's token via askpass, not
        # rely on credentials cached by a credential helper during clone.
        fi = FleetImporter.FleetImporter()
        seen = {}

        def fake_run(cmd, **kwargs):
            env = kwargs["env"]
            seen["cmd"] = cmd
            seen["token"] = env.get("GIT_AUTH_TOKEN")
            seen["askpass"] = env.get("GIT_ASKPASS")
            seen["askpass_existed"] = os.path.exists(env.get("GIT_ASKPASS", ""))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(FleetImporter.subprocess, "run", side_effect=fake_run):
            exists = fi._remote_branch_exists(
                ".", "autopkg/testapp-1.0", "ghs_example_minted"
            )
        self.assertTrue(exists)
        self.assertIn("ls-remote", seen["cmd"])
        self.assertEqual(seen["token"], "ghs_example_minted")
        self.assertTrue(seen["askpass_existed"])
        self.assertFalse(os.path.exists(seen["askpass"]))  # cleaned up after


class TestAuthSelection(unittest.TestCase):
    """_run_gitops_workflow picks App auth vs PAT before cloning."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        pkg = Path(self._tmp.name) / "Test.pkg"
        pkg.write_bytes(b"pkg")
        self.fi = FleetImporter.FleetImporter()
        self.messages = []
        self.fi.output = self.messages.append
        self.fi.env = {
            "pkg_path": str(pkg),
            "software_title": "TestApp",
            "version": "1.0",
            "self_service": False,
            "aws_s3_bucket": "bucket",
            "aws_cloudfront_domain": "cdn.example.com",
            "gitops_repo_url": "https://github.com/example/fleet-gitops.git",
        }
        self.clone_tokens = []

        def fake_clone(url, token, branch):
            self.clone_tokens.append(token)
            raise RuntimeError("STOP after auth")

        self.fi._clone_gitops_repo = fake_clone

        # GitOps mode imports boto3 before auth selection; these tests never
        # reach S3, so a stub keeps them runnable without boto3 installed.
        boto3_stub = types.ModuleType("boto3")
        botocore_stub = types.ModuleType("botocore")
        exceptions_stub = types.ModuleType("botocore.exceptions")
        exceptions_stub.ClientError = type("ClientError", (Exception,), {})
        exceptions_stub.NoCredentialsError = type(
            "NoCredentialsError", (Exception,), {}
        )
        botocore_stub.exceptions = exceptions_stub
        patcher = mock.patch.dict(
            sys.modules,
            {
                "boto3": boto3_stub,
                "botocore": botocore_stub,
                "botocore.exceptions": exceptions_stub,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # _run_gitops_workflow rebinds these module globals; restore them after.
        globals_patcher = mock.patch.multiple(
            FleetImporter,
            boto3=FleetImporter.boto3,
            ClientError=FleetImporter.ClientError,
            NoCredentialsError=FleetImporter.NoCredentialsError,
        )
        globals_patcher.start()
        self.addCleanup(globals_patcher.stop)

    def run_until_clone(self):
        with self.assertRaisesRegex(FleetImporter.ProcessorError, "STOP after auth"):
            self.fi._run_gitops_workflow()

    def app_env(self):
        return {
            "github_app_id": "1001",
            "github_app_installation_id": "2002",
            "github_app_private_key_path": "/path/to/app.pem",
            "github_app_bot_slug": BOT_SLUG,
            "github_app_bot_user_id": str(BOT_USER_ID),
        }

    def test_app_credentials_win_over_pat(self):
        self.fi.env.update(self.app_env(), github_token="ghp_example_pat")
        with mock.patch.object(
            self.fi, "_get_installation_token", return_value="ghs_example_minted"
        ) as mint:
            self.run_until_clone()
        mint.assert_called_once_with(
            "https://api.github.com", "1001", "2002", "/path/to/app.pem"
        )
        self.assertEqual(self.clone_tokens, ["ghs_example_minted"])
        self.assertTrue(
            any(f"{BOT_SLUG}[bot]" in m for m in self.messages), self.messages
        )

    def test_partial_app_config_warns_and_uses_pat(self):
        self.fi.env.update(github_app_id="1001", github_token="ghp_example_pat")
        with mock.patch.object(self.fi, "_get_installation_token") as mint:
            self.run_until_clone()
        mint.assert_not_called()
        self.assertEqual(self.clone_tokens, ["ghp_example_pat"])
        warning = next(m for m in self.messages if m.startswith("WARNING"))
        self.assertIn("github_app_installation_id", warning)
        self.assertIn("github_app_private_key_path", warning)

    def test_requires_a_token_or_full_app_config(self):
        with self.assertRaisesRegex(FleetImporter.ProcessorError, "EITHER"):
            self.fi._run_gitops_workflow()

    def test_unsubstituted_pat_placeholder_counts_as_missing(self):
        self.fi.env.update(
            github_app_id="1001", github_token="%FLEET_GITOPS_GITHUB_TOKEN%"
        )
        with self.assertRaisesRegex(FleetImporter.ProcessorError, "EITHER"):
            self.fi._run_gitops_workflow()
        self.assertEqual(self.clone_tokens, [])

    def test_app_auth_requires_bot_slug_and_numeric_user_id(self):
        env = self.app_env()
        del env["github_app_bot_slug"]
        self.fi.env.update(env)
        with mock.patch.object(
            self.fi, "_get_installation_token", return_value="t"
        ) as mint:
            with self.assertRaisesRegex(
                FleetImporter.ProcessorError, "github_app_bot_slug"
            ):
                self.fi._run_gitops_workflow()
            self.fi.env.update(
                github_app_bot_slug=BOT_SLUG, github_app_bot_user_id="abc"
            )
            with self.assertRaisesRegex(FleetImporter.ProcessorError, "numeric"):
                self.fi._run_gitops_workflow()
        # Both checks run before a token is minted.
        mint.assert_not_called()

    def test_unsubstituted_app_placeholders_are_treated_as_unset(self):
        # An override that maps github_app_* to %FLEET_GITOPS_GITHUB_APP_*%
        # on a host without those preferences still uses the PAT, silently.
        self.fi.env.update(
            {key: f"%FLEET_GITOPS_{key.upper()}%" for key in self.app_env()},
            github_token="ghp_example_pat",
        )
        with mock.patch.object(self.fi, "_get_installation_token") as mint:
            self.run_until_clone()
        mint.assert_not_called()
        self.assertEqual(self.clone_tokens, ["ghp_example_pat"])
        self.assertFalse(
            any(m.startswith("WARNING") for m in self.messages), self.messages
        )


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )


class TestBotCommitIdentity(unittest.TestCase):
    def test_commit_is_attributed_to_the_app_bot(self):
        self.assertEqual(
            self.commit_identity(None),
            self.bot_identity("users.noreply.github.com"),
        )

    def test_ghes_commit_uses_the_instance_noreply_domain(self):
        self.assertEqual(
            self.commit_identity("github.example.com"),
            self.bot_identity("users.noreply.github.example.com"),
        )

    @staticmethod
    def bot_identity(noreply_domain):
        bot = f"{BOT_SLUG}[bot] <{BOT_USER_ID}+{BOT_SLUG}[bot]@{noreply_domain}>"
        return f"{bot}|{bot}"

    def commit_identity(self, github_host):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remote.git"
            remote.mkdir()
            _git(remote, "init", "--bare", "-b", "main")
            repo = root / "work"
            _git(root, "clone", str(remote), "work")
            _git(repo, "config", "user.email", "host-user@example.com")
            _git(repo, "config", "user.name", "Host User")
            _git(repo, "config", "commit.gpgsign", "false")
            sw = repo / "lib/macos/software"
            sw.mkdir(parents=True)
            (sw / "testapp.yml").write_text("name: TestApp\nversion: 1.0\n")
            team = repo / "teams/workstations.yml"
            team.parent.mkdir(parents=True)
            team.write_text("software:\n  packages: []\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "seed")
            _git(repo, "push", "origin", "main")
            (sw / "testapp.yml").write_text("name: TestApp\nversion: 2.0\n")

            fi = FleetImporter.FleetImporter()
            committed = fi._commit_and_push(
                str(repo),
                "autopkg/testapp-2.0",
                "TestApp",
                "2.0",
                "../lib/macos/software/testapp.yml",
                team,
                github_token="ghs_example_minted",
                using_github_app=True,
                github_host=github_host,
                bot_slug=BOT_SLUG,
                bot_user_id=BOT_USER_ID,
            )
            self.assertTrue(committed)
            return _git(
                remote,
                "log",
                "-1",
                "--format=%an <%ae>|%cn <%ce>",
                "autopkg/testapp-2.0",
            ).stdout.strip()


if __name__ == "__main__":
    unittest.main()
