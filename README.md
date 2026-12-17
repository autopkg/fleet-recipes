# fleet-recipes

A community-maintained repo of AutoPkg recipes for uploading macOS installer packages to Fleet. Contributions are welcome!

## Getting started

Run `autopkg repo-add fleet-recipes` to add this repo.

Already using these recipes? See the [changelog](CHANGELOG.md) for what's changed and anything you need to do after updating.

> **New to AutoPkg with Fleet?** See Fleet's official guide [Using AutoPkg with Fleet](https://fleetdm.com/guides/autopkg-with-fleet) for an end-to-end walkthrough of the workflow these recipes are built around, or watch the 15-minute conference talk [AutoPkg and Fleet](https://youtu.be/kOwkn6D4d90) (MDOYUL 2026).

### Recipe Dependencies

Fleet recipes depend on parent recipes from other AutoPkg repositories. See [PARENT_RECIPE_DEPENDENCIES.md](PARENT_RECIPE_DEPENDENCIES.md) for the complete list of required repositories and setup instructions.

## Overview

FleetImporter extends AutoPkg to integrate with Fleet's software management. Recipes use a **combined format** that supports both deployment modes in a single file:

- **[Direct mode](#direct-mode)**: Upload packages directly to Fleet via API
- **[GitOps mode](#gitops-mode)**: Upload to S3 and create pull requests for Git-based configuration management

Mode is controlled by the `GITOPS_MODE` input variable (default: `false`). Users can switch modes via recipe overrides without maintaining separate recipe files.

## Requirements

- **Python 3.9+**: Required by FleetImporter processor
- **AutoPkg 2.3+**: Required for recipe execution
- **Fleet 4.74.0+**: Required for direct mode. Fleet 5 is supported.
- **boto3 1.18.0+**: Required for GitOps mode S3 operations (optional for direct mode)
  - Must be installed manually into AutoPkg's Python environment:
    ```bash
    /Library/AutoPkg/Python3/Python.framework/Versions/Current/bin/python3 -m pip install boto3>=1.18.0
    ```
  - Direct mode uses only native Python libraries (no external dependencies)

## Recipe variables

FleetImporter recipes support the following variables. Configuration can be set via AutoPkg preferences or recipe overrides.

| Variable | Direct Mode | GitOps Mode | Default | Description |
|----------|-------------|-------------|---------|-------------|
| **Mode Control** | | | | |
| `GITOPS_MODE` | Optional | Required | `false` | Set to `true` to enable GitOps mode |
| **Package Information** | | | | |
| `pkg_path` | Required | Required | - | Path to the .pkg file (typically from parent recipe) |
| `software_title` | Required | Required | - | Software display name |
| `version` | Required | Required | - | Software version (typically from parent recipe) |
| `display_name` | Optional | Optional | `software_title` | Custom display name for the software package in Fleet |
| **Fleet API (Direct Mode)** | | | | |
| `FLEET_API_BASE` | Required | Not used | - | Fleet server URL (e.g., `https://fleet.example.com`) |
| `FLEET_API_TOKEN` | Required | Not used | - | Fleet API authentication token |
| `FLEET_ID` | Required | Not used | - | Fleet to upload packages to (0 is Unassigned). Set it in AutoPkg preferences, or in an override's Input to pick a fleet for one recipe. Replaces `FLEET_TEAM_ID`, which still works for now |
| **AWS S3 (GitOps Mode)** | | | | |
| `AWS_S3_BUCKET` | Not used | Required | - | S3 bucket name for package storage |
| `AWS_CLOUDFRONT_DOMAIN` | Not used | Required | - | CloudFront domain for package URLs |
| `AWS_ACCESS_KEY_ID` | Not used | Optional | - | AWS access key (can use `~/.aws/credentials` instead) |
| `AWS_SECRET_ACCESS_KEY` | Not used | Optional | - | AWS secret key (can use `~/.aws/credentials` instead) |
| `AWS_DEFAULT_REGION` | Not used | Required | `us-east-1` | AWS region for S3 operations |
| **GitOps Repository** | | | | |
| `FLEET_GITOPS_REPO_URL` | Not used | Required | - | Git repository URL for Fleet configuration |
| `FLEET_GITOPS_GITHUB_TOKEN` | Not used | Required *or* App auth | - | GitHub personal access token. Required unless the three `FLEET_GITOPS_GITHUB_APP_*` inputs below are set (see [GitHub authentication](#github-authentication)) |
| `FLEET_GITOPS_GITHUB_APP_ID` | Not used | Required *or* PAT | - | GitHub App ID (numeric). When set alongside the installation ID and private key path, FleetImporter mints a short-lived installation token so PRs are authored by the App's bot identity instead of a human user |
| `FLEET_GITOPS_GITHUB_APP_INSTALLATION_ID` | Not used | Required *or* PAT | - | GitHub App installation ID (numeric). Found at the URL of the App's installation on the org/repo |
| `FLEET_GITOPS_GITHUB_APP_PRIVATE_KEY_PATH` | Not used | Required *or* PAT | - | Filesystem path to the GitHub App's private key in PEM format (chmod 600). Never logged; passed to `openssl` via `-sign` |
| `FLEET_GITOPS_GITHUB_APP_BOT_SLUG` | Not used | Required with App auth | - | The GitHub App's slug; the bot login is `<slug>[bot]` (e.g. `my-fleet-app` for `my-fleet-app[bot]`). Used for the commit author label |
| `FLEET_GITOPS_GITHUB_APP_BOT_USER_ID` | Not used | Required with App auth | - | Numeric user ID of the App's bot account — **a different integer from the App ID**. Required for the noreply email so commits link to the bot's GitHub profile (see [GitHub authentication](#github-authentication)) |
| `FLEET_GITOPS_SOFTWARE_DIR` | Not used | Optional | `platforms/macos/software` | Directory for software YAML files in GitOps repo |
| `FLEET_GITOPS_SCRIPTS_DIR` | Not used | Optional | `platforms/macos/scripts` | Directory for install/uninstall/post-install scripts and pre-install queries in GitOps repo |
| `FLEET_GITOPS_ICONS_DIR` | Not used | Optional | `platforms/all/icons` | Directory for software icons in GitOps repo |
| `FLEET_GITOPS_POLICIES_DIR` | Not used | Optional | `platforms/macos/policies` | Directory for auto-update and install policy YAML files in GitOps repo |
| `FLEET_GITOPS_FLEET_YAML_PATH` | Not used | Optional | `fleets/workstations.yml` | Path to the fleet YAML file in the GitOps repo. Replaces `FLEET_GITOPS_TEAM_YAML_PATH`, which still works for now |
| **Software Configuration** | | | | |
| `self_service` | Optional | Optional | `true` | Show software in Fleet Desktop |
| `automatic_install` | Optional | Optional | `false` | Install on Macs in scope that don't have the software. Direct mode: Fleet adds an "[Install software]" policy when the title is first created. GitOps mode: FleetImporter writes that policy to `FLEET_GITOPS_POLICIES_DIR` |
| `setup_experience` | Not supported | Optional | `false` | Install on new Macs during setup (Fleet's setup experience). In direct mode, choose setup software in Fleet under Controls > Setup experience |
| `categories` | Optional | Optional | `[]` | Categories for self-service (Browsers, Communication, Developer tools, Productivity) |
| `labels_include_any` | Optional | Optional | `[]` | Only install on devices with these labels |
| `labels_exclude_any` | Optional | Optional | `[]` | Exclude devices with these labels |
| `labels_include_all` | Optional | Optional | `[]` | Only install on devices with all of these labels (Fleet 4.84+). Set only one of the three label settings |
| `icon` | Optional | Optional | - | Path to PNG icon (square, 120-1024px, max 100KB). Auto-extracts from app bundle if not provided |
| `install_script` | Optional | Optional | - | Custom installation script |
| `uninstall_script` | Optional | Optional | - | Custom uninstall script |
| `pre_install_query` | Optional | Optional | - | osquery to run before install |
| `post_install_script` | Optional | Optional | - | Script to run after install |
| **Auto-Update Policies** | | | | |
| `automatic_update` | Optional | Optional | `false` | Create/update policies for automatic version detection and installation |
| `auto_update_policy_query` | Optional | Optional | Auto-generated | Custom osquery for version detection (uses `%VERSION%` placeholder). Auto-generates from bundle ID if not provided |
| `AUTO_UPDATE_POLICY_NAME` | Optional | Optional | `autopkg-auto-update-%NAME%` | Policy name template (%NAME% replaced with slugified software title) |
| **GitOps-Specific Options** | | | | |
| `s3_retention_versions` | Not used | Optional | `0` | Number of old package versions to retain in S3 (0 = no pruning) |
| `github_repo_base_branch` | Not used | Optional | `main` | Base branch of GitOps repository used as destination for pull requests. |


## Processor Output Variables

The FleetImporter processor additionally outputs variables, which can be used by other processors in a recipe. They are documented below:

| Variable | Direct Mode | GitOps Mode | Description                                                                                                                                                                                                         |
|----------|-------------|-------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `fleet_title_id` | Yes | No          | The title ID of the created/updated Fleet software.                                                                                                                                                                 |
| `fleet_installer_id` | Yes | No          | The installer ID of the created/updated Fleet software.                                                                                                                                                             |
| `hash_sha256` | Yes | Yes         | The SHA-256 of the package (from Fleet's response in direct mode, computed locally or from S3 in GitOps mode)                                                                                                       |
| `cloudfront_url` | No | Yes         | The CloudFront URL for the uploaded package.                                                                                                                                                                        |
| `pull_request_url` | No | Yes         | The URL of the created pull request.                                                                                                                                                                                |
| `git_branch` | No | Yes         | The name of the Git branch created for the above pull request.                                                                                                                                                      |
| `fleet_importer_summary_result` | Yes | Yes         | An AutoPkg summary object that AutoPkg will put in the run summary. This displays in the CLI output of the AutoPkg run, and is additionally put in the file created when a recipe is run with `--report-plist` set. |
| `fleet_importer_warning_summary_result` | Yes | No          | An AutoPkg summary object listing software titles with packages to review in Fleet. It appears in the run summary and in `--report-plist` files, and is only set when there's something to do. |
| `fleet_importer_category_warning_summary_result` | Yes | No          | An AutoPkg summary object listing categories Fleet didn't save because it has no category by that name in the fleet, for example one that was renamed or deleted. It appears in the run summary and in `--report-plist` files, and is only set when a category is dropped. |
| `fleet_importer_policy_warning_summary_result` | Yes | No          | An AutoPkg summary object naming an old global auto-update policy to delete in Fleet. It appears in the run summary and in `--report-plist` files, and is only set when one is found (`FLEET_ID` = 0 with `automatic_update`). |
| `fleet_importer_deprecation_summary_result` | Yes | Yes         | An AutoPkg summary object listing deprecated settings the recipe still uses, such as `FLEET_TEAM_ID`, and what to rename them to. It appears in the run summary and in `--report-plist` files, and is only set when one is in use. |

---

## Direct mode

Upload packages directly to your Fleet server. This is the **default mode** for all recipes.

### Running recipes in direct mode

```bash
# Set required configuration
defaults write com.github.autopkg FLEET_API_BASE "https://fleet.example.com"
defaults write com.github.autopkg FLEET_API_TOKEN "your-fleet-api-token"
defaults write com.github.autopkg FLEET_ID "1"

# Run any recipe (defaults to direct mode)
autopkg run VendorName/SoftwareName.fleet.recipe.yaml
```

---

## GitOps mode

Upload packages to S3 and create GitOps pull requests for Fleet configuration management.

> **Note:** GitOps mode requires you to provide your own S3 bucket and CloudFront distribution. When Fleet operates in GitOps mode, it deletes any packages not defined in the YAML files during sync ([fleetdm/fleet#34137](https://github.com/fleetdm/fleet/issues/34137)). By hosting packages externally and using pull requests, you can stage updates and merge them at your own pace.

### Switching to GitOps mode

**Prerequisites:**
1. Install boto3 into AutoPkg's Python environment (required for S3 operations):
   ```bash
   /Library/AutoPkg/Python3/Python.framework/Versions/Current/bin/python3 -m pip install boto3>=1.18.0
   ```

2. Create a recipe override and set `GITOPS_MODE: true`:
   ```bash
   # Create an override
   autopkg make-override VendorName/SoftwareName.fleet.recipe.yaml

   # Edit the override to set GITOPS_MODE: true
   # Then run it
   autopkg run SoftwareName.fleet.recipe.yaml
   ```

### Required infrastructure

- AWS S3 bucket for package storage
- CloudFront distribution pointing to the S3 bucket
- AWS credentials with the following IAM permissions:
  - `s3:HeadObject`
  - `s3:PutObject`
  - `s3:GetObject`
  - `s3:ListObjectsV2`
  - `s3:DeleteObject`
  - `cloudfront:ListDistributions`
  - `cloudfront:CreateInvalidation`

### Required configuration

Set via AutoPkg preferences. The S3/CloudFront/repo lines are always required; pick **one** of the two GitHub auth blocks below.

```bash
# Always required
defaults write com.github.autopkg AWS_S3_BUCKET "my-fleet-packages"
defaults write com.github.autopkg AWS_CLOUDFRONT_DOMAIN "cdn.example.com"
defaults write com.github.autopkg AWS_ACCESS_KEY_ID "your-access-key"
defaults write com.github.autopkg AWS_SECRET_ACCESS_KEY "your-secret-key"
defaults write com.github.autopkg AWS_DEFAULT_REGION "us-east-1"
defaults write com.github.autopkg FLEET_GITOPS_REPO_URL "https://github.com/org/fleet-gitops.git"

# Option A: GitHub App — PRs are authored by the App's bot
defaults write com.github.autopkg FLEET_GITOPS_GITHUB_APP_ID "<app-id>"
defaults write com.github.autopkg FLEET_GITOPS_GITHUB_APP_INSTALLATION_ID "<installation-id>"
defaults write com.github.autopkg FLEET_GITOPS_GITHUB_APP_PRIVATE_KEY_PATH "/path/to/github-app-private-key.pem"
defaults write com.github.autopkg FLEET_GITOPS_GITHUB_APP_BOT_SLUG "<app-slug>"
defaults write com.github.autopkg FLEET_GITOPS_GITHUB_APP_BOT_USER_ID "<bot-user-id>"

# Option B: personal access token — PRs are authored by the PAT owner
defaults write com.github.autopkg FLEET_GITOPS_GITHUB_TOKEN "your-github-token"
```

When a package is re-uploaded to S3 (e.g. when the vendor publishes a corrected build under the same version number), FleetImporter automatically looks up the CloudFront distribution ID from `AWS_CLOUDFRONT_DOMAIN` and issues a cache invalidation. Without the CloudFront permissions above, a warning is emitted and Fleet's GitOps job may fail with a hash mismatch.

If both Option A and Option B are configured, **App auth wins**: FleetImporter mints an installation token and the PAT is ignored. On each run the processor logs which mode is active (`Using GitHub App authentication ...` or `Using PAT authentication ...`), and emits a `WARNING:` if only one or two of the three `FLEET_GITOPS_GITHUB_APP_*` inputs are set so the silent fallback to PAT is visible.

### GitHub authentication

FleetImporter supports two ways to authenticate against the GitOps repository for clone, push, and PR creation. **GitHub App auth is recommended** because PRs are authored by the App's bot identity (`<app-slug>[bot]`) rather than the human running AutoPkg.

#### Option A: GitHub App

1. **Create a GitHub App** on the GitHub instance hosting your GitOps repo (github.com or your GitHub Enterprise server). Permissions required:
   - **Contents: Read and write**
   - **Pull requests: Read and write**
   - **Metadata: Read** (auto-included)
2. **Install the App** on the org or specifically on your GitOps repository.
3. **Generate a private key** (PEM format) from the App's settings page and place it on the AutoPkg runner, readable only by the user that runs AutoPkg. Run this as that user:
   ```bash
   install -m 600 downloaded-key.pem /path/to/github-app-private-key.pem
   ```
   The key must be unencrypted. FleetImporter signs with `openssl` non-interactively, so it can't prompt for a passphrase. The key GitHub generates is unencrypted.
4. **Record the App ID** (from the App's settings page) and the **Installation ID** (visible in the URL of the App's installation page, e.g., `.../installations/<installation-id>`).
5. **Record the bot's slug and user ID.** The bot's login is `<app-slug>[bot]`. The slug is the App's URL-safe name (e.g. an App named "My Fleet App" is typically `my-fleet-app`). The bot's **user ID** is a separate numeric value from the App ID — look it up via:
   ```bash
   # github.com:
   curl -s https://api.github.com/users/<slug>%5Bbot%5D | jq '.id'
   # GitHub Enterprise:
   curl -s https://<host>/api/v3/users/<slug>%5Bbot%5D | jq '.id'
   ```
   Both are required so commits made by the App link back to the bot's profile in the GitHub UI (the noreply email format is `<user_id>+<login>@users.noreply.github.com`, or `users.noreply.<hostname>` on GitHub Enterprise Server).
6. **Configure AutoPkg** with the five values shown in Option A above.
7. **Map the values in each recipe override.** The stock recipes pass only `github_token` to FleetImporter, so `defaults write` alone doesn't reach the processor. Add these keys to the `Input` of each override that should use App auth:
   ```yaml
   Input:
     github_app_id: "%FLEET_GITOPS_GITHUB_APP_ID%"
     github_app_installation_id: "%FLEET_GITOPS_GITHUB_APP_INSTALLATION_ID%"
     github_app_private_key_path: "%FLEET_GITOPS_GITHUB_APP_PRIVATE_KEY_PATH%"
     github_app_bot_slug: "%FLEET_GITOPS_GITHUB_APP_BOT_SLUG%"
     github_app_bot_user_id: "%FLEET_GITOPS_GITHUB_APP_BOT_USER_ID%"
   ```
   If a preference isn't set, AutoPkg leaves the `%...%` placeholder as is, and FleetImporter treats it as unset. An override with these keys therefore still uses the PAT on a host that has no App preferences.

Requirements: `openssl` must be on `PATH` (default on macOS) — FleetImporter shells out to it to sign the JWT used to mint installation tokens. Git 2.31 or later is required: FleetImporter turns off git credential helpers such as `osxkeychain` for its own git commands, so a saved login or an expired token from an earlier run can't replace the current token.

GitHub Enterprise Server is supported. The API base is derived from `FLEET_GITOPS_REPO_URL`: `https://api.github.com` for github.com repos, and `https://<host>/api/v3` for any other host (e.g. `https://github.example.com/org/fleet-gitops.git`). Installation tokens are minted against that host, so no extra configuration is needed.

#### Option B: Personal access token

`FLEET_GITOPS_GITHUB_TOKEN` must be able to create branches, push commits, and open pull requests in your GitOps repository.

- **Fine-grained personal access token (recommended):**
  - Repository access: select your GitOps repository
  - Repository permissions:
    - **Contents: Read and write**
    - **Pull requests: Read and write**
- **Classic personal access token:**
  - **`repo`** scope (for private repositories)
  - **`public_repo`** scope can be used if the GitOps repository is public

PRs created via this path are authored by the user who owns the PAT.

### GitOps workflow

1. Package is uploaded to S3
2. CloudFront URL is generated
3. Software YAML is created in the GitOps repo, along with any companion files it references (scripts/queries in `FLEET_GITOPS_SCRIPTS_DIR`, icon in `FLEET_GITOPS_ICONS_DIR`, auto-update policy in `FLEET_GITOPS_POLICIES_DIR`)
4. Pull request is opened for review

If the GitOps repository already contains exactly these files for this version (for example, the version was imported on an earlier run), FleetImporter logs that it is already up to date and skips the commit, push, and pull request. The run succeeds and `pull_request_url` is empty.

---

## Automatic icon extraction

FleetImporter automatically extracts and uploads application icons from `.pkg` files without requiring manual icon files:

- **Automatic extraction**: Finds the `.app` bundle in the package, extracts the icon from `Info.plist`, and converts it to PNG format
- **Size optimization**: Automatically compresses icons that exceed Fleet's 100 KB limit by resizing to 512px, 256px, or 128px
- **Format conversion**: Converts macOS `.icns` files to PNG format using the built-in `sips` tool
- **Fallback**: If extraction fails, continues without an icon (or uses manual `icon` path if provided)
- **Override**: Specify `icon: path/to/icon.png` in your recipe to use a custom icon instead of auto-extraction

---

## Custom scripts

FleetImporter supports custom install, uninstall, and post-install scripts. Scripts can be provided as **inline content** or as **file paths**.

### Inline scripts

Provide the script content directly in the recipe:

```yaml
Input:
  UNINSTALL_SCRIPT: |
    #!/bin/bash
    rm -rf "/Applications/MyApp.app"
    rm -rf "$HOME/Library/Application Support/MyApp"
```

### Script files

Reference a script file stored alongside the recipe:

```yaml
Input:
  UNINSTALL_SCRIPT: uninstall-myapp.sh
```

FleetImporter distinguishes a path from inline content automatically: a value containing a newline or starting with a `#!` shebang is treated as an inline script body, while a single-line value is treated as a path and its file is read (relative paths resolve against the recipe directory). A single-line value ending in `.sh`, `.ps1`, or `.sql` that doesn't exist on disk is reported as a missing file. This means inline scripts that contain slashes (e.g. `/usr/sbin/chown`) are no longer mistaken for paths.

**Benefits of script files:**
- Keeps recipes clean and readable
- Makes scripts easier to maintain and test independently
- Supports syntax highlighting in editors
- Enables script reuse across multiple recipes

### Using scripts with overrides

When creating AutoPkg overrides with `autopkg make-override`, script file references continue to work because:

1. **Script files stay with the original recipe** - The override only changes Input values, not companion files
2. **Paths resolve to the original recipe directory** - AutoPkg's `RECIPE_DIR` always points to the original recipe location
3. **You can override with custom scripts** by:
   - Providing inline script content in your override
   - Specifying an absolute path to your own script file
   - Copying the script to your override directory and using a relative path

**Example override customization:**

```yaml
Input:
  # Option 1: Use inline script
  UNINSTALL_SCRIPT: |
    #!/bin/bash
    echo "Custom uninstall logic"
  
  # Option 2: Use absolute path to custom script
  UNINSTALL_SCRIPT: /path/to/my-custom-uninstall.sh
  
  # Option 3: Default - uses original recipe's script file
  UNINSTALL_SCRIPT: uninstall-myapp.sh
```

### Supported script parameters

All three script parameters support both inline and file path modes:

- `install_script`: Custom installation script
- `uninstall_script`: Custom uninstall script
- `post_install_script`: Script to run after installation

The `pre_install_query` parameter (osquery condition) is resolved the same way — provide the query inline or as a path to a file.

### How scripts are delivered

Regardless of how you provide a script, FleetImporter always resolves it to its content first, then delivers it according to the mode:

- **Direct mode**: the script content is uploaded inline to Fleet's API.
- **GitOps mode**: the content is written to a file in `FLEET_GITOPS_SCRIPTS_DIR` (default `platforms/macos/scripts`, e.g. `myapp-postinstall.sh`) and the package YAML references it by relative path. Fleet's GitOps spec requires `install_script.path` / `post_install_script.path` / etc. to point to a file in the repo, so inline content is never embedded directly into the package YAML.

---

## Auto-update policy automation

FleetImporter can automatically create Fleet policies that detect outdated software versions and trigger automatic updates via policy automation. When enabled, a policy is created for each software package that:

1. **Detects outdated versions**: Uses osquery to find hosts running any version except the latest
2. **Triggers installation**: Automatically installs the updated package when policy fails

### Enabling auto-update policies

Auto-update policies are **disabled by default** for backward compatibility. Enable them via recipe overrides:

```bash
# Enable in a recipe override (per-recipe control)
autopkg make-override VendorName/SoftwareName.fleet.recipe.yaml
# Edit the override to set automatic_update: true
autopkg run SoftwareName.fleet.recipe.yaml
```

### How it works

When `automatic_update` is set to `true`, FleetImporter:

1. **Builds version query**: Creates an osquery SQL query to detect outdated versions using one of two modes:

   **Automatic Bundle ID Mode** (Recommended):
   If no custom query is provided, the processor automatically:
   - Extracts the bundle identifier from the `.pkg` file
   - Generates a default query using the `apps` table with `!=` comparison
   - Works for most standard macOS applications
   - Requires no manual configuration

   **Custom Query Mode** (Advanced use cases):
   Define `auto_update_policy_query` in your recipe with a `%VERSION%` placeholder:
   ```yaml
   auto_update_policy_query: |
     SELECT 1 WHERE NOT EXISTS (
       SELECT 1 FROM apps WHERE bundle_identifier = 'com.github.GitHubClient' AND bundle_short_version != '%VERSION%'
     );
   ```
   The `%VERSION%` placeholder is replaced with the actual version at runtime. Use custom queries for:
   - Non-standard bundle ID detection
   - Windows registry-based detection
   - Linux package managers
   - Custom osquery tables or complex version logic

2. **Creates policy** (Direct mode): Uses Fleet API to create or update a policy with:
   - Descriptive name (e.g., `autopkg-auto-update-github-desktop`)
   - Version detection query (custom or auto-generated)
   - Link to install package automatically on policy failure
   - Platform targeting (macOS only)

3. **Creates policy YAML** (GitOps mode): Writes a policy definition to `platforms/macos/policies/` (as a list, per Fleet's GitOps schema), references the package by its `hash_sha256` in `install_software`, and wires a `path:` reference to the policy into the same fleet YAML that defines the package (required for Fleet to honor the `install_software` automation)

### Policy naming

Policy names are generated from the `AUTO_UPDATE_POLICY_NAME` template:

- **Default template**: `autopkg-auto-update-%NAME%`
- **%NAME% placeholder**: Replaced with slugified software title
- **Slugification**: Converts to lowercase, removes special characters, replaces spaces with hyphens
- **Customization**: Override `AUTO_UPDATE_POLICY_NAME` in your recipe to use a different naming pattern

Examples:
- `GitHub Desktop` → `autopkg-auto-update-github-desktop`
- `Visual Studio Code` → `autopkg-auto-update-visual-studio-code`
- `1Password 8` → `autopkg-auto-update-1password-8`

### SQL injection prevention

All bundle identifiers and versions are automatically escaped to prevent SQL injection:

- Single quotes are doubled: `com.o'reilly.app` → `com.o''reilly.app`
- Query remains safe even with malicious input
- Tested against common injection patterns (OR clauses, UNION, DROP TABLE, etc.)

### Important considerations

1. **Query modes**: 
   - **Custom queries** (via `auto_update_policy_query`) give full control and support any osquery table
   - **Automatic mode** extracts CFBundleIdentifier from `.pkg` files and works for standard macOS apps
   - If automatic extraction fails and no custom query is provided, policy creation is skipped with a warning

2. **Version comparison**: Uses exact version matching with `!=` comparison. Policies pass when no apps exist with incorrect versions (app not installed OR all instances have correct version). Policies fail when any app instance has a version that doesn't match the required version.

3. **Policy cleanup**: Policies are NOT automatically deleted when software is removed. You should manually delete outdated policies or implement cleanup automation.

4. **Error handling**: Policy creation failures are logged as warnings and don't block package uploads. Check AutoPkg output for any policy-related errors.

5. **Policy scope**:
   - Direct mode: Creates the policy in the fleet set by `FLEET_ID`, the same fleet the package is uploaded to. `FLEET_ID` = 0 is the Unassigned fleet (previously "No team"); FleetImporter never creates global policies, because Fleet only attaches the install automation to a policy in the same fleet as the package. If you're upgrading from a version that used global policies for `FLEET_ID` = 0, AutoPkg's run summary names the old global policy until you delete it. See the [changelog](CHANGELOG.md)
   - GitOps mode: Policy scope determined by GitOps repository structure

6. **Idempotency**: Existing policies with the same name are updated (not duplicated) when recipes run again

### Replacing packages in direct mode

When a recipe produces a new version, FleetImporter replaces the existing package instead of adding another one. Fleet 4.90 and later allow several packages per software title, so on those versions FleetImporter:

- Replaces the package that has the same `labels_include_any` / `labels_exclude_any` / `labels_include_all` as the recipe. Packages with different labels are left alone, so you can keep separate variants (for example, Intel and Apple silicon). If both variants use `automatic_update`, give each recipe its own `auto_update_policy_name`, or they'll overwrite each other's policy.
- Adds a separate package if no package has the recipe's labels. If you changed a recipe's labels, delete the old package in Fleet.
- Replaces the first-added package if several have the same labels. Earlier FleetImporter versions added a package for every new version on Fleet 4.90+, so some titles may have leftovers.

In the last two cases, AutoPkg's run summary lists the packages to review. Leftovers are listed on every run until you delete them in Fleet.

---

## Troubleshooting

### Common issues

**AutoPkg not found**
- Ensure AutoPkg is installed: `autopkg version`
- Download from [AutoPkg releases](https://github.com/autopkg/autopkg/releases/latest) if needed

**Recipe execution fails**
- Verify environment variables are set correctly
- Check AutoPkg recipe dependencies: `autopkg list-repos`
- Run with verbose output: `autopkg run -v YourRecipe.recipe.yaml`

**Fleet API authentication errors**
- Verify `FLEET_API_BASE` URL is correct and accessible
- Check that `FLEET_API_TOKEN` has software management permissions
- Ensure the fleet set by `FLEET_ID` exists and is accessible with your token

**HTTP 422, 404, or 410 errors from Fleet in direct mode**
- FleetImporter picks Fleet 4 or Fleet 5 API routes from the server version. Check the `Detected Fleet version` line in the output
- `Warning: Could not determine Fleet server version` means FleetImporter fell back to the Fleet 4 routes, which a Fleet 5 server rejects (usually with HTTP 422). Check that `FLEET_API_BASE` is reachable and that `/api/v1/fleet/version` responds with your token
- Snapshot builds (`0.0.0-SNAPSHOT`) are treated as Fleet 5. Snapshots built before Fleet 5 aren't supported; upgrade the server or run a release build

**GitOps mode issues**
- Verify AWS credentials are configured
- Check S3 bucket permissions for upload/delete operations
- Ensure your GitHub credential has the required permissions:
  - **PAT:** `Contents: Read and write`, `Pull requests: Read and write` (fine-grained), or `repo` scope (classic)
  - **GitHub App:** `Contents: Read and write`, `Pull requests: Read and write`, and the App must be installed on the GitOps repository
- Verify GitOps repository URL and paths are correct
- Look for the per-run auth-mode line in the output (`Using GitHub App authentication ...` or `Using PAT authentication ...`) to confirm which credential is being used. A `WARNING: Partial GitHub App configuration detected` line means one or two of the three `FLEET_GITOPS_GITHUB_APP_*` inputs are set but not all three — set all three (or none) to fix.

**Package upload failures**
- Check package file exists and is readable
- Verify package is a valid macOS installer (.pkg)
- Ensure sufficient disk space and network connectivity

### Debug commands

```bash
# Check AutoPkg installation
autopkg version

# List installed repos
autopkg list-repos

# Validate recipe syntax
autopkg verify YourRecipe.recipe.yaml

# Run with maximum verbosity
autopkg run -vvv YourRecipe.recipe.yaml

# Run style guide compliance tests
python3 tests/test_style_guide_compliance.py
```

---

## Getting help

- Ask questions in the [#autopkg channel](https://macadmins.slack.com/archives/C056155B4) on MacAdmins Slack
- Open an [issue](https://github.com/autopkg/fleet-recipes/issues) for bugs or feature requests
- See [CONTRIBUTING.md](CONTRIBUTING.md) for contribution guidelines

---

## License

See [LICENSE](LICENSE) file.
