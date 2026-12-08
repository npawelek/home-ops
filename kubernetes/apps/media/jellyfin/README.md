# Jellyfin

## Plugins

Plugins are declared in [`app/resources/plugins.txt`](app/resources/plugins.txt), one per line: `<name> <repo> <tag> <asset> <sha256>`. In `<asset>`, `%v` is the tag with any `<line>/` prefix and leading `v` removed.

On every pod start, the `install-plugins` init container does the following:

- installs each listed GitHub release zip after checking its sha256
- sets `autoUpdate` to false in each plugin's `meta.json`
- deletes any plugin directory not listed (plugin settings in `plugins/configurations/` are kept)
- empties the plugin repositories in `system.xml`
- writes an empty trigger list for the "Update Plugins" scheduled task, so it never runs, even on a boot where a Jellyfin migration re-adds a repository

Installing or updating plugins from the UI is therefore not possible, and anything left over from it is removed on the next start.

- **Update:** Renovate opens one `renovate/jellyfin-plugins` PR with the new tag and sha256. It waits 3 days after a release and never automerges. Validate it with the `pr-upgrade-validation` skill, which reviews every commit and the release artifact.
- **Add:** append a line. Take the sha256 from the release asset:
  `gh api repos/<repo>/releases/tags/<tag> --jq '.assets[] | select(.name|endswith(".zip")) | "\(.name) \(.digest)"'`.
  If the tags aren't `vN` or `X.Y.Z`, add a `versioning` rule for the repo in `.renovaterc.json5`.
- **Remove:** delete the line.
- **CI:** the `Jellyfin Plugins` workflow runs on any PR touching `app/`. It installs the list with the real installer, boots the exact server image twice, and fails unless every plugin is `Active`. It also fails if Jellyfin changed the plugin directories, brought the repositories back, reset `autoUpdate`, or gave the plugin update task a trigger. The repositories and the task are checked through Jellyfin's API. Server PRs and plugin PRs both have to pass it.
- **Server `major.minor` upgrade:** fix the plugins the check reports in the same PR, so they land together. For plugins that ship one zip per ABI (n00bcodr's), change the zip name and the `_12.0` token in the `custom.jellyfin-plugin` transform in `.renovaterc.json5`. Details are in `.agents/skills/pr-upgrade-validation/references/jellyfin-plugins.md`.
