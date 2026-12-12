# Supply-chain triage

Cheap checks that catch a rewritten history, a re-pushed tag or a swapped artifact. Run them for
every component, including patch and digest bumps. Both `pr-upgrade-validation` (Stage 3d) and
`pr-supply-chain-review` (Step 1) run this file. A few API calls per component, small output; no
clone and no commit-by-commit reading.

## T1 — Range and ancestry

```bash
mise x -- gh api "repos/<owner>/<repo>/compare/<old_tag>...<new_tag>?per_page=1" \
  --jq '"ahead=\(.ahead_by) behind=\(.behind_by)"'
mise x -- gh api "repos/<owner>/<repo>/compare/<default_branch>...<new_tag>?per_page=1" --jq .status
```
- `behind` > 0 means the new tag does not descend from the old one: history was rewritten, or the
  release was cut from another branch.
- The second call must be `behind` or `identical`, meaning the tag commit is on the default branch.
- Digest-only bump (same version, new digest). What it means depends on what the digest pins:
  - **A git ref that follows a branch** (no version, e.g. `nixpkgs-firmware`): the digest is a
    commit, and the bump is a range from the old commit to the new one. Run the ancestry check on
    the two SHAs. Normal when the new commit descends from the old one and is on the branch.
  - **A container image with a floating tag** (`latest`, `rolling`, a major-only tag, a branch
    name): rebuilds are expected. Compare the `org.opencontainers.image.revision` label of the old
    and new digest, and treat a new revision as a range from the old revision to the new one.
  - **A release asset, or an image tag that names an exact version:** the same version now serves
    different bytes. This is the re-push signal below. For an image, compare the revision labels:
    the same revision means a rebuild of the same source (MEDIUM), a different one means the tag
    was moved (HIGH).

## T2 — Ownership and maintainer shape

```bash
mise x -- gh api "repos/<owner>/<repo>" --jq '{full_name, owner_type: .owner.type}'
mise x -- gh api "repos/<owner>/<repo>/compare/<old_tag>...<new_tag>" \
  --jq '[.commits[] | (.author.login // .commit.author.email)] | unique | length'
```
- `full_name` differs from the PR's source URL: the repo was transferred or renamed.
- The repo is **small or single-maintainer** when `owner_type` is `User` or the range has fewer
  than 3 distinct authors. This sets the depth of the full review. On its own it does not make the
  full review required.

## T3 — Artifact provenance

The cluster runs the artifact, not the source.
```bash
mise x -- gh api "repos/<owner>/<repo>/releases/tags/<tag>" \
  --jq '{author: .author.login, immutable, created_at, published_at, assets: [.assets[] | {name, uploader: .uploader.login, digest, created_at, updated_at}]}'
```
Run it for the new release, and list the publishers of the 5 releases before it:
```bash
mise x -- gh api "repos/<owner>/<repo>/releases?per_page=6" \
  --jq '.[] | {tag: .tag_name, author: .author.login, uploaders: ([.assets[].uploader.login] | unique)}'
```
Compare:
- The digest pinned in the PR equals the asset `digest` (or the image digest the registry serves).
- The publisher and asset uploader are identities seen in those 5 releases. Projects that rotate
  release managers are normal; an identity none of them used is the signal.
- The asset's `updated_at` is not later than the release's `published_at`. A later value means the
  asset was re-uploaded after release.
- A CI run built the tagged commit:
  `mise x -- gh run list -R <owner>/<repo> --commit <tag_sha> --json workflowName,event,conclusion`.
  If the project publishes attestations, run `mise x -- gh attestation verify <file> -R <owner>/<repo>`
  on the downloaded artifact.
- Search for compromise reports filed since the release:
  `mise x -- gh search issues --repo <owner>/<repo> --created '>=<published_at date>' -- malware OR compromised OR backdoor OR hijack`.

Download artifacts into a new, empty scratch directory. Hash and list them, but never run them.

## Signals

**Supply-chain HIGH** (recommendation is DO NOT MERGE until each one is explained):
- A release asset, or an image tag naming an exact version, was re-pushed with a different
  revision (T1). Branch-tracking refs and floating tags are not this signal.
- The PR's pinned digest does not match the release asset or registry digest
- The new tag or commit does not descend from the old one, or is not on the default branch
- The release publisher or asset uploader is an identity none of the previous 5 releases used, a
  CI-built project switched to a manual upload, or an asset was re-uploaded after release
- The repo was transferred or changed owner within the range
- Open compromise reports against the release

**Supply-chain MEDIUM** (reported; does not escalate):
- An exact-version image tag rebuilt from the same revision (T1)
- An artifact built outside CI (a manual upload). If the previous releases were also uploaded by
  hand, report it as a standing risk instead of a new signal.

## Escalation to the full review

The full review (`pr-supply-chain-review <PR#>`) is **required before merge** for a component only
when:
- a triage HIGH signal fired (the full review is how it gets explained), or
- it is a Jellyfin plugin (they run in-process with the server's credentials).

Nothing else escalates: not the bump type, the project's size, or what the component can access.
A MEDIUM signal or a check that could not run is reported, and the component is "triage only". The
full review is still available on demand for any PR.
