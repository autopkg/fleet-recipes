# Changelog

Changes to FleetImporter that affect how your recipes run, newest first. If an entry has an **Action needed** section, read it before or soon after you update.

Updating changes the FleetImporter processor, so overrides with trust info will fail verification until you update it. Review what changed, then update each override:

```bash
autopkg verify-trust-info -vv YourRecipe.fleet
autopkg update-trust-info YourRecipe.fleet
```

## 2026-12-16

### GitOps mode can sign in as a GitHub App

In GitOps mode, FleetImporter can now use a GitHub App instead of a personal access token (PAT). With a PAT, every pull request and commit belongs to the person who owns the token, and runs break when that person leaves or the token expires. With an App, they belong to the App's bot account, such as `my-fleet-app[bot]`. Each run creates a token that expires after an hour.

To use an App, set these five values and map them in the `Input` of each override that should use it:

| Setting | What it is |
|---|---|
| `FLEET_GITOPS_GITHUB_APP_ID` | The App ID |
| `FLEET_GITOPS_GITHUB_APP_INSTALLATION_ID` | The installation ID |
| `FLEET_GITOPS_GITHUB_APP_PRIVATE_KEY_PATH` | Path to the App's private key (`.pem` file) |
| `FLEET_GITOPS_GITHUB_APP_BOT_SLUG` | The App's slug. The bot's login is `<slug>[bot]`. |
| `FLEET_GITOPS_GITHUB_APP_BOT_USER_ID` | The bot account's user ID, which isn't the App ID |

The README's "GitHub authentication" section covers creating the App, its permissions and finding the bot's user ID. GitHub Enterprise Server works too.

When the App ID, installation ID and key path are all set, FleetImporter uses the App even if `FLEET_GITOPS_GITHUB_TOKEN` is also set. If only one or two are set, it logs a warning and uses the PAT. Each run logs which one it used.

Other changes, for PAT users too:

- FleetImporter no longer writes your token to a temporary file on disk during git commands.
- FleetImporter ignores git's saved logins, such as ones in the macOS keychain, for its own git commands. Before, git could use an old token or someone's personal login instead of the one for the run. This needs git 2.31 or later. The git that comes with current macOS is newer.
- If neither a PAT nor an App is set up, FleetImporter now stops with a clear error before cloning, instead of failing at the git login.

Nothing changes if you keep using a PAT.

## 2026-12-15

### `automatic_install` in GitOps mode now installs on Macs that are missing the app

In GitOps mode, `automatic_install: true` used to add `setup_experience: true` to the fleet YAML. That only installs the app on new Macs during setup, not on Macs you already have. In direct mode, the same setting makes Fleet install the app on every Mac in scope that doesn't have it.

GitOps mode now does what direct mode does. It writes an install policy, `[Install software] <name> (pkg)`, to `<slug>-install.yml` in `FLEET_GITOPS_POLICIES_DIR` and adds it to the fleet YAML. It's the same policy Fleet creates in direct mode. Fleet only installs it on Macs the package's labels include. If FleetImporter can't read a bundle ID from the package, it skips the policy and logs a warning.

To install during setup, use the new `setup_experience` setting (GitOps mode only).

**Action needed** (GitOps mode, only if an override sets `automatic_install: true`):

- If you meant "install on every Mac that doesn't have it", there's nothing to do. Your next run adds the install policy.
- If you only meant "install during setup", change the override to `setup_experience: true` and `automatic_install: false`.

FleetImporter doesn't remove `setup_experience: true` from entries it already wrote, so apps keep installing during setup until you delete that line from the fleet YAML.

This release also fixes a GitOps crash when the fleet YAML has no `software:` section, or an empty one.

### New `labels_include_all` setting

`labels_include_all` makes a package available only on Macs that have every listed label. It needs Fleet 4.84 or later. In direct mode, FleetImporter stops with an error on older servers, which would otherwise ignore the setting and offer the package to every Mac. Fleet allows only one kind of label list per package, so set only one of `labels_include_any`, `labels_exclude_any` and `labels_include_all`.

In GitOps mode, when an override switches from one kind of label list to another, FleetImporter now removes the old one from the fleet YAML. Before, both stayed, and Fleet rejected the entry. Labels you set by hand in the fleet YAML still stay when the recipe sets none.

### Warning when Fleet doesn't save a category (direct mode)

Fleet skips a category it can't match to one in the fleet, without an error. That happens if someone renamed or deleted the category in Fleet, or if the name is one of the newer built-in categories (Security, Utilities, Support) on an older Fleet server such as 4.74, which doesn't have them. The package then just doesn't show up under that category in Fleet Desktop.

FleetImporter now checks which categories Fleet saved. If any were dropped, AutoPkg's run summary lists them under "The following software titles have categories Fleet didn't save". To fix it, add the category in Fleet or change the name in your override.

Plain names such as `Productivity` still match Fleet's built-in emoji categories, such as `🖥️ Productivity`. In GitOps mode, Fleet only checks categories when it applies the repo, so FleetImporter can't check them.

### `FLEET_TEAM_ID` is now `FLEET_ID`

Fleet 5 calls teams "fleets", so two settings have new names:

| Old name | New name |
|---|---|
| `FLEET_TEAM_ID` | `FLEET_ID` |
| `FLEET_GITOPS_TEAM_YAML_PATH` | `FLEET_GITOPS_FLEET_YAML_PATH` |

The old names still work. Until you rename them, AutoPkg's run summary lists them for each recipe. Recipes no longer set either value, so FleetImporter reads them straight from your AutoPkg preferences or overrides. `FLEET_GITOPS_FLEET_YAML_PATH` now works as a preference too; before, the recipes' default took priority.

**Action needed** (whenever you're ready, but do both steps before your next AutoPkg run):

1. Rename the preference:

   ```bash
   defaults write com.github.autopkg FLEET_ID "$(defaults read com.github.autopkg FLEET_TEAM_ID)"
   defaults delete com.github.autopkg FLEET_TEAM_ID
   ```

2. In overrides that set `FLEET_TEAM_ID` or `FLEET_GITOPS_TEAM_YAML_PATH`, rename them. Overrides made with `autopkg make-override` include `FLEET_GITOPS_TEAM_YAML_PATH: fleets/workstations.yml`; delete that line unless you changed it.

If the old and new names give different values, FleetImporter stops with an error instead of guessing which fleet to use. For example, if `FLEET_ID` is set in your preferences but an override still sets `FLEET_TEAM_ID` to pick a different fleet for one recipe, that recipe stops until you rename it in the override.

If you write your own recipes with FleetImporter, the processor arguments `team_id` and `gitops_team_yaml_path` are now `fleet_id` and `gitops_fleet_yaml_path`. The old ones still work, with the same warning.

### Fleet 5 support (direct mode)

FleetImporter now detects your Fleet server's version and uses the Fleet 5 API on Fleet 5, which renamed teams to fleets. Fleet 4.74 is still the minimum.

**Action needed**

- **Update these recipes before you upgrade your server to Fleet 5.** Earlier FleetImporter versions don't work with Fleet 5 in direct mode.
- Your settings keep working. See the entry above for the new name of `FLEET_TEAM_ID`.
- If the version check fails, FleetImporter assumes Fleet 4.74 and says so in its output. See [Troubleshooting](README.md#troubleshooting).

GitOps mode isn't affected.

### `FLEET_ID` = 0 now targets the Unassigned fleet (direct mode)

In earlier versions, direct mode with `FLEET_TEAM_ID` = 0 (now `FLEET_ID`) created and updated the auto-update policy as a **global** ("All fleets") policy. It now creates it in the **Unassigned** fleet (previously "No team"), the same fleet the package is uploaded to. Fleet only attaches the install automation to a policy in the package's fleet, so the global policy never installed the update.

After updating, the next run creates a new policy in Unassigned and stops updating the old global one. The old policy stays at the last version it checked for and keeps reporting hosts as failing. Until you delete it, AutoPkg's run summary names it each time the recipe runs.

**Action needed** if you used fleet ID 0 with `automatic_update` enabled:

1. Run your recipes once so FleetImporter creates the new policies in Unassigned.
2. In Fleet, select **All fleets**, go to **Policies**, and delete the old global FleetImporter policies listed in the run summary (named `autopkg-auto-update-<software>` by default, or by your `AUTO_UPDATE_POLICY_NAME` template). FleetImporter never deletes them for you.

Nothing changes for any other fleet.

### New versions replace the old package again (direct mode, Fleet 4.90+)

Fleet 4.90 and later let a software title hold several packages. On those versions, FleetImporter added a package for every new version instead of replacing the old one, and auto-update policies could keep installing the oldest one. New versions now replace the existing package, and policies install the version the recipe just imported.

GitOps mode and servers older than Fleet 4.90 aren't affected.

**Action needed**

- **Delete leftover packages.** If a title still has extra packages, AutoPkg's run summary lists them each time the recipe runs. Delete the ones you don't need in Fleet. FleetImporter never deletes them for you.
- **On Fleet 4.90.x, upgrade to 4.91 or later.** Policies can't target a specific package until 4.91, so they install the title's first-added one.

**Also changed**

- Only a package with the same labels as the recipe is replaced. If you change a recipe's labels, the next version is added as a separate package, and the run summary reminds you to delete the old one.
- New output variables: `fleet_importer_warning_summary_result` for packages and `fleet_importer_policy_warning_summary_result` for old global policies. AutoPkg includes them in the run summary and in `--report-plist` reports. If your Slack or email reporting reads `fleet_importer_summary_result`, add these too.
