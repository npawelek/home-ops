# Jellyfin

## Plugins

Plugins are declared in [`app/resources/plugins.txt`](app/resources/plugins.txt), one per line: `<name> <repo> <tag> <asset> <sha256>`. In `<asset>`, `%v` is the tag with any `<line>/` prefix and leading `v` removed.

On every pod start, the `install-plugins` init container does the following:

- installs each listed GitHub release zip after checking its sha256
- sets `autoUpdate` to false in each plugin's `meta.json`
- copies `app/resources/icons/<name>.png` into the plugin as `icon.png` and points `imagePath` at it. Release zips have no icon (Jellyfin used to download it from the repository). Plugins whose zip has no `meta.json` (Intro Skipper, Merge Versions, Jellyfin Tweaks) get theirs from the second start after an install, once Jellyfin has written one.
- deletes any plugin directory not listed (plugin settings in `plugins/configurations/` are kept)
- replaces the plugin repositories in `system.xml` with [`app/resources/repositories.txt`](app/resources/repositories.txt) (`<url> <name>`), so a repository added or removed in the UI is reset
- writes an empty trigger list for the "Update Plugins" scheduled task, so it never runs

The repositories only supply catalog data: the developer, repository and version list on a plugin's page. Nothing installs or updates from them, because the update task never runs and every `autoUpdate` is false. The catalog under "Available" still offers installs; don't use it, as the next start deletes whatever it installs.

- **Update:** Renovate opens one `renovate/jellyfin-plugins` PR with the new tag and sha256. It waits 3 days after a release and never automerges. Validate it with the `pr-upgrade-validation` skill, which reviews every commit and the release artifact.
- **Add:** append a line. Take the sha256 from the release asset:
  `gh api repos/<repo>/releases/tags/<tag> --jq '.assets[] | select(.name|endswith(".zip")) | "\(.name) \(.digest)"'`.
  If the tags aren't `vN` or `X.Y.Z`, add a `versioning` rule for the repo in `.renovaterc.json5`.
  If no repository in `repositories.txt` lists the plugin's GUID, add the one its README gives; CI fails without it.
  For an icon, add `app/resources/icons/<name>.png` (the repository manifest's `imageUrl`, or for a `jellyfin/*` plugin without one, `plugins/repository/` in `jellyfin/jellyfin-ux`; scaled to 640px wide). Session Cleaner has no upstream art, so its icon is made in the same style: Jellyfin's banner background, the Material Symbols Rounded `cleaning_services` glyph and Noto Sans ExtraBold. and list it in the `jellyfin-plugin-icons` generator in `app/kustomization.yaml`. Flux leaves `*.png` out of the Git artifact by default; `icons/.sourceignore` puts them back.
- **Remove:** delete the line, and its icon if it has one. Drop its repository if no other plugin uses it.
- **CI:** the `Jellyfin Plugins` workflow runs on any PR touching `app/`. It installs the list with the real installer, boots the exact server image twice, and fails unless every plugin is `Active`. It also fails if Jellyfin changed the plugin directories, reset `autoUpdate`, gave the plugin update task a trigger, or stopped serving an icon; if the repositories differ from `repositories.txt`; if a plugin is in none of them; or if a third installer pass would still change something. The repositories, packages and the task are checked through Jellyfin's API. Server PRs and plugin PRs both have to pass it.
- **Server `major.minor` upgrade:** fix the plugins the check reports in the same PR, so they land together. For plugins that ship one zip per ABI (n00bcodr's), change the zip name and the `_12.0` token in the `custom.jellyfin-plugin` transform in `.renovaterc.json5`. Details are in `.agents/skills/pr-upgrade-validation/references/jellyfin-plugins.md`.
