# Jellyfin plugins (`custom.jellyfin-plugin`) and Jellyfin server (`jellyfin/jellyfin`)

Read this when a PR changes `kubernetes/apps/media/jellyfin/app/resources/plugins.txt` (branch
`renovate/jellyfin-plugins`) or bumps the `jellyfin/jellyfin` image.

Plugins are declared in git. Each line of `plugins.txt` is `<name> <repo> <tag> <asset> <sha256>`.
On every pod start, the `install-plugins` init container (`resources/install-plugins.sh`) does the
following:
- downloads each release zip and checks its sha256
- installs it into `/config/plugins/<name>_<version>/`
- deletes every plugin directory not listed
- replaces `<PluginRepositories>` in `system.xml` with `resources/repositories.txt`. They only
  supply catalog data for the plugin pages (developer, repository, versions); nothing installs or
  updates from them
- sets `autoUpdate: false` in every `meta.json`, and writes `[]` to the plugin update task's trigger
  file (`config/ScheduledTasks/f9b057c0-54e9-e6da-ee4a-88ffd146a403.js`). The ID is the MD5 of the
  UTF-16 type name `Emby.Server.Implementations.ScheduledTasks.Tasks.PluginUpdateTask`.
- copies `resources/icons/<name>.png` to `icon.png` in the plugin directory and sets `imagePath`
  to it. A failed `server does not serve the <name> icon` check on a server bump means Jellyfin
  changed how `GetPluginImage` resolves `imagePath`.

A merged line therefore runs on the next pod start. Plugins load into the Jellyfin process. They
can read the database, API keys, the LDAP bind password (`plugins/configurations/LDAP-Auth.xml`)
and the media library, and they reach the internet through the proxy.

Renovate puts every plugin bump into one PR, because each bump restarts the same pod and all of them
share the server ABI. The digest Renovate pins is GitHub's sha256 of the release `.zip` asset.

## Procedure

1. **Parse the diff.** For each changed line, record repo, old and new tag, and old and new sha256.
   A line whose tag is unchanged but whose sha256 changed is a re-uploaded asset: Supply-chain HIGH.
2. **Stage 3d at full depth for every plugin.** Read the full diff of every commit in range, not just
   the flagged ones. Plugins are small repos that run with credentials. For `jellyfin/*` repos,
   commits from Renovate or Dependabot still count: check the dependency they change.
   Standing risk, and a fact to recheck on every bump: `danieladov/jellyfin-plugin-mergeversions`
   and `n00bcodr/JellyfinTweaks` have no release CI. Each maintainer builds the zips and uploads them
   from their own account, so nothing ties a zip to the tagged source. Report it each time. If the
   uploader ever changes, escalate. Jellyfin Tweaks also serves a script that runs in every user's
   browser session, so read every change to `applyTweaks.js`, `configPage.html` and the injection
   code (`ScriptInjectionStartupFilter`, `TransformationPatches`, `InjectScript`) in full. Script
   that reads tokens or sends requests to another origin is Supply-chain HIGH.
3. **Inspect the artifact.** In a new, empty scratch directory:
   ```bash
   curl -fsSL -o new.zip "https://github.com/<repo>/releases/download/<new_tag>/<asset>"
   curl -fsSL -o old.zip "https://github.com/<repo>/releases/download/<old_tag>/<old_asset>"
   shasum -a 256 new.zip    # must equal the PR's new sha256
   diff <(unzip -Z1 old.zip | sort) <(unzip -Z1 new.zip | sort)
   unzip -p new.zip meta.json | jq '{name, version, targetAbi}'
   ```
   In `<asset>`, `%v` is the tag with any `<line>/` prefix and leading `v` removed. A DLL that is new
   in the zip is a new bundled dependency, so trace it to a commit that adds the package. Never load
   or run the DLLs.
4. **ABI compatibility.** The **Jellyfin Plugins** check on the PR (`.github/workflows/jellyfin-plugins.yaml`)
   is the authority. It installs `plugins.txt` with the real installer, boots the exact server image
   from the HelmRelease twice, and fails unless every declared plugin is `Active`. It also fails if
   Jellyfin renamed, added or removed plugin directories, if `autoUpdate` is true, if the served
   repositories differ from `repositories.txt`, if a plugin's GUID is in none of them, or if a third
   installer pass would change what Jellyfin wrote. A red check means DO NOT MERGE. Read its log for the failing plugin.
   Explain the failure from the source too:
   - Read `targetAbi` from `meta.json` in the zip.
   - If the zip has no `meta.json` (Intro Skipper, Merge Versions, Jellyfin Tweaks), use the
     `Jellyfin.Controller` PackageReference version in the `.csproj` at the tag. Jellyfin writes its
     own version into their `meta.json`, so the installed value says nothing.
   - Don't trust `build.yaml` `targetAbi` or the tag prefix. Merge Versions' `build.yaml` says
     10.7.0, and Intro Skipper `12.0/v12.0.8.0` is built against 12.4.0.

   If `targetAbi` is above the server's `major.minor`, the PR cannot merge alone. Either it lands in
   the same commit as the server bump (Stage 6, "must land together"), or that plugin's line is
   reverted on the PR branch so the rest can merge. Name the plugin.
5. **Per-ABI zips.** Some plugins (n00bcodr's) attach one zip per server ABI to each release
   (`…_12.0.0.zip`, `…_10.11.0.zip`). The `custom.jellyfin-plugin` transform in `.renovaterc.json5`
   pins the zip whose name contains `_12.0`, and `plugins.txt` names that zip. If the pinned digest
   belongs to a different zip than the one named, the installer's sha256 check fails in CI.
6. **Intro Skipper line.** Its tags are `<line>/vX.Y.Z.W`, and Renovate stays on the current line.
   When the project starts a new line, Renovate proposes nothing. Moving to it is a manual edit.

## `jellyfin/jellyfin` image bump

Every server PR runs the Jellyfin Plugins check against the current `plugins.txt`. That covers the
plugins' load status, and also the installer's assumptions about this Jellyfin version: the
directory layout, `meta.json` fields, and the `system.xml` format. A green check on a patch bump
needs nothing more.

For a server bump that changes `major.minor`, or a red check:
- For each plugin that is not `Active`, find the newest release built for the new ABI (`.csproj` or
  `meta.json`, as in step 4).
- Edit `plugins.txt` on the server PR's branch so they land together. Take the tag and sha256 from
  the release asset `digest`. For per-ABI zips, change the zip name, and the `_12.0` token in the
  transform in `.renovaterc.json5`, to the new ABI. Each new plugin version still goes through
  steps 2–3.
- Re-run the check. Merge only when it is green.
- A check failure that isn't a plugin status (directories changed, repositories differ, third pass
  not idempotent, `autoUpdate` reset, the update task ID no longer resolves to `PluginUpdates`) means Jellyfin
  changed its plugin handling. Fix `install-plugins.sh` in the same PR.

### `major.minor` checklist

The smoke test proves that plugins load. It cannot prove they still work. Past releases broke
plugins in these ways, so for every `major.minor` bump read the release's "Plugin changes" /
"Developers" section and its blog post, and check each item:

- **Runtime retarget and interface breaks** (net5 in 10.7, net6 in 10.8, net8 in 10.9, net9 in 10.11,
  net10 in 12.0). Plugins built for the old runtime do not load; the smoke test catches this.
- **Changed interfaces that load but act differently.** For each interface listed as changed or
  removed, grep the source of every plugin in `plugins.txt` at its pinned tag. If a plugin uses it
  and was not rebuilt against the new server, treat it as broken. Examples:
  - 12.0 made alternate versions relational. Merge Versions works on alternate versions.
  - 12.0 changed `IAuthenticationProvider` and `IUserManager`. LDAP Authentication implements them.
  - 10.11 rejected raw SQL in favour of EF Core.
- **Features moving between core and plugins.** These moved out of core: TVDB (10.7), studio
  images (10.8), DLNA (10.9). ListenBrainz moved into core in 12.0, and Bookshelf was deprecated in
  12.0. A feature that moves out of core is gone until its plugin is added to `plugins.txt`,
  because the installer deletes anything installed from the UI. A feature that moves into core
  makes its plugin a duplicate, so remove the line.
- **Repository migrations.** 10.9 had one, and 10.11 had three (`AddDefaultPluginRepository`,
  `ReaddDefaultPluginRepository`, which re-adds the repo when the list is empty,
  `UpdateDefaultPluginRepository`). They run before the startup tasks on the upgrade boot. Nothing
  installs from their result, because the update task has no triggers and `autoUpdate` is false,
  and the installer restores `repositories.txt` on the next start. Grep the new release's
  `Jellyfin.Server/Migrations/Routines` for `PluginRepositor` and `ScheduledTask`. If a migration
  moves the official manifest URL, change it in `repositories.txt`; the package check fails while
  the old URL is dead.
- **Upstream's advice for majors.** 12.0 said: remove third-party plugins before migrating, and
  re-add them after their authors ship builds. The equivalent here is to delete the non-`jellyfin/*`
  lines on the server PR, then re-add them in later PRs once they pass review and the smoke test.
- **Irreversible database migrations** (10.11, 12.0). Reverting the image does not roll back. The
  pre-merge action is a backup of the `jellyfin-config` PVC. Rollback means restoring it.
- **12.x cadence.** Minors ship every few weeks and are mostly fixes, but plugins can require one
  (TMDb Box Sets v15 needs 12.1). A plugin PR that fails only on ABI goes after the server PR in
  Stage 6.

## Gates and rollback

- Gate: `mise x -- kubectl -n media logs sts/jellyfin -c install-plugins` shows `installed <name>`
  for each changed plugin and no `sha256 mismatch`. The pod is Ready. Each plugin's `meta.json` has
  `"status": "Active"`, not `NotSupported` or `Malfunctioned`:
  `mise x -- kubectl -n media exec sts/jellyfin -c app -- sh -c 'grep -H "\"status\"" /config/plugins/*/meta.json'`
- A sha256 mismatch fails the init container and leaves Jellyfin down. That outage is intended:
  do not hot-fix the hash. Find out why the bytes changed.
- Rollback: revert the PR. The init container reinstalls the previous pinned zip. Plugin
  configuration in `plugins/configurations/` stays as it is. A plugin that migrated its own data
  (its database under `/config/data`) may not read that data after a downgrade, so say so if the
  release notes mention a migration.

## Adding or removing a plugin

There is no UI path. Undeclared plugin directories are deleted on the next start. To add one, append
a line and take the sha256 from the release asset:
```bash
mise x -- gh api "repos/<repo>/releases/tags/<tag>" --jq '.assets[] | select(.name|endswith(".zip")) | "\(.name) \(.digest)"'
```
If the release has one zip per ABI, pin the zip for the current server line (step 5). A new plugin
gets the full Stage 3d review of the whole repository, not just a range. Check: who maintains it,
whether CI builds the release, and what the plugin reads and sends out. If the repo's tags don't
follow `vN` or `X.Y.Z`, add a `versioning` packageRule in `.renovaterc.json5`. Otherwise add the repo
to the `X.Y.Z or X.Y.Z.W` rule, so `loose` versioning applies. If no repository in
`repositories.txt` lists the plugin's GUID, add the one its README gives; the smoke test fails
without it. A new repository gets the same scrutiny as its plugins, though Jellyfin only reads it. To remove a plugin, delete its line.
Its configuration XML stays in `plugins/configurations/`. Icons are `resources/icons/<name>.png`,
listed in the `jellyfin-plugin-icons` generator. The smoke test fails on an icon with no plugin.
