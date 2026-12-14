# Changelog

Changes to FleetImporter that affect how your recipes run, newest first. If an entry has an **Action needed** section, read it before or soon after you update.

Updating changes the FleetImporter processor, so overrides with trust info will fail verification until you update it. Review what changed, then update each override:

```bash
autopkg verify-trust-info -vv YourRecipe.fleet
autopkg update-trust-info YourRecipe.fleet
```

## Unreleased

### New versions replace the old package again (direct mode, Fleet 4.90+)

Fleet 4.90 and later let a software title hold several packages. On those versions, FleetImporter added a package for every new version instead of replacing the old one, and auto-update policies could keep installing the oldest one. New versions now replace the existing package, and policies install the version the recipe just imported.

GitOps mode and servers older than Fleet 4.90 aren't affected.

**Action needed**

- **Delete leftover packages.** If a title still has extra packages, AutoPkg's run summary lists them each time the recipe runs. Delete the ones you don't need in Fleet. FleetImporter never deletes them for you.
- **On Fleet 4.90.x, upgrade to 4.91 or later.** Policies can't target a specific package until 4.91, so they install the title's first-added one.

**Also changed**

- Only a package with the same labels as the recipe is replaced. If you change a recipe's labels, the next version is added as a separate package, and the run summary reminds you to delete the old one.
- New output variable: `fleet_importer_warning_summary_result`. AutoPkg includes it in the run summary and in `--report-plist` reports.
