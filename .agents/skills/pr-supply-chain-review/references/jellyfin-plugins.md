# Jellyfin plugins — supply-chain rules

Read this when a PR changes `kubernetes/apps/media/jellyfin/app/resources/plugins.txt` (branch
`renovate/jellyfin-plugins`). ABI compatibility, the smoke-test check and merge order are in
`pr-upgrade-validation`'s `references/jellyfin-plugins.md`.

Plugins load into the Jellyfin process. They can read the database, API keys, the LDAP bind
password (`plugins/configurations/LDAP-Auth.xml`) and the media library, and they reach the
internet through the proxy. Each line of `plugins.txt` is `<name> <repo> <tag> <asset> <sha256>`;
the sha256 is GitHub's digest of the release `.zip` asset.

## Rules

1. **Full depth for every plugin.** Read the full diff of every commit in range, not just the
   flagged ones. Plugins are small repos that run with credentials. For `jellyfin/*` repos, commits
   from Renovate or Dependabot still count: check the dependency they change.
2. **Re-uploaded asset.** A line whose tag is unchanged but whose sha256 changed is a re-uploaded
   asset: Supply-chain HIGH.
3. **Standing risk, rechecked on every bump.** `danieladov/jellyfin-plugin-mergeversions` and
   `n00bcodr/JellyfinTweaks` have no release CI. Each maintainer builds the zips and uploads them
   from their own account, so nothing ties a zip to the tagged source. Report it each time. If the
   uploader ever changes, escalate.
4. **Jellyfin Tweaks browser script.** It serves a script that runs in every user's browser
   session, so read every change to `applyTweaks.js`, `configPage.html` and the injection code
   (`ScriptInjectionStartupFilter`, `TransformationPatches`, `InjectScript`) in full. Script that
   reads tokens or sends requests to another origin is Supply-chain HIGH.
5. **Zip contents.** In a new, empty scratch directory:
   ```bash
   curl -fsSL -o new.zip "https://github.com/<repo>/releases/download/<new_tag>/<asset>"
   curl -fsSL -o old.zip "https://github.com/<repo>/releases/download/<old_tag>/<old_asset>"
   shasum -a 256 new.zip    # must equal the PR's new sha256
   diff <(unzip -Z1 old.zip | sort) <(unzip -Z1 new.zip | sort)
   ```
   In `<asset>`, `%v` is the tag with any `<line>/` prefix and leading `v` removed. A DLL that is
   new in the zip is a new bundled dependency, so trace it to a commit that adds the package. Never
   load or run the DLLs.

## New plugin or plugin repository

A plugin being added gets this review over the whole repository, not just a range. Check: who
maintains it, whether CI builds the release, and what the plugin reads and sends out. A new entry in
`repositories.txt` gets the same scrutiny as its plugins, though Jellyfin only reads it.
