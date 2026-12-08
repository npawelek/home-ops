---
name: pr-upgrade-validation
description: Validate one or more Renovate PRs for breaking changes and supply-chain risk across the upgrade chain. Parses the diff and PR body, fetches release notes for all intermediate versions, reviews every commit and the release artifact's provenance, detects breaking change signals, and produces a structured risk report with an order of operations covering pre-merge actions, merge sequence across all PRs, and post-merge actions.
argument-hint: <PR#> [PR#...] (e.g. 1389 or 2316 2317 2318)
allowed-tools: Bash, Read, WebFetch
---

# Skill: PR Upgrade Validation

Validate one or more Renovate PRs for breaking changes before merging. The arguments are PR numbers.
If no argument was given, ask the user which PR to validate.

With several PRs, run Stages 1–5 for each one, then build a single order of operations (Stage 6)
and one report (Stage 7) that covers all of them. Never report on the PRs one at a time: PRs that
touch the same app, chart, operator or file depend on each other, and the order they merge in matters.

---

## Stage 1 — Collect PR data

Run both commands in parallel:

```bash
mise x -- gh pr view <PR#> --json title,body,files
```
```bash
mise x -- gh pr diff <PR#>
```

From the PR body, extract:
- **Package table**: each row gives package name, update type (`major`/`minor`/`patch`/`digest`), and version range (`old → new`)
- **Source URLs**: look for `([source](https://redirect.github.com/<owner>/<repo>))` links in the table — these are the GitHub repos
- **Embedded release notes**: present inside `<details>` blocks under `### Release Notes` — copy them verbatim for Step 3

From the diff, extract for each changed file:
- File path and type (HelmRelease, OCIRepository, HelmRepository, ConfigMap, etc.)
- Removed line (`-`) and added line (`+`) for any `tag:`, `version:`, or `ref:` fields
- The repository/chart name associated with each version change

Build a component list: one entry per changed package with `{pr, name, source_repo, old_version, new_version, update_type, file_path, file_type}`.

With several PRs, group components that share an app directory (`kubernetes/apps/<ns>/<app>/`), a
file, or an owner/operand relationship (chart → operator image → workloads the operator manages).
Each group gets its own merge sequence in Stage 6.

---

## Stage 2 — Classify each component

For each component, determine:

**Bump type risk baseline:**
- `major` → HIGH risk baseline regardless of notes
- `minor` → MEDIUM risk baseline
- `patch` / `digest` → LOW risk baseline
- Exception: a Kubernetes minor (`kubernetesVersion` in `talos/topf.yaml`) is a lifecycle upgrade.
  Renovate labels it `minor`, but it gets a HIGH baseline like a major.

**File type determines additional checks:**
- `HelmRelease` with image tag change → container image upgrade; fetch release notes only
- `OCIRepository` or `HelmRepository` with version change → Helm chart upgrade; fetch release notes AND run values diff (Stage 3b)
- `HelmRelease` with chart version change inline → treat as chart upgrade

**App-specific checks** (in addition to Stages 3–5):
- `nousresearch/hermes-agent` → read `references/hermes-agent.md` and run its procedure. Hermes
  upgrades change the agent's skills, toolsets and config schema, and release notes don't show that.
- `ghcr.io/siderolabs/kubelet` → read `references/kubernetes.md` and run its procedure. The
  siderolabs notes are empty, and the risk is in the upstream changelog, the Talos support bound,
  and whether every controller and CRD owner on the cluster supports the new minor.
- Jellyfin plugins (`custom.jellyfin-plugin` datasource, `renovate/jellyfin-plugins` branch,
  `kubernetes/apps/media/jellyfin/app/resources/plugins.txt`) and `jellyfin/jellyfin` image bumps →
  read `references/jellyfin-plugins.md` and run its procedure. Plugins run inside the Jellyfin
  process, and each one must match the server's plugin ABI.

---

## Stage 3 — Fetch release notes

### 3a. Use embedded notes first

If the PR body `### Release Notes` section contains notes for a component, use them directly.
Skip the GitHub API fetch for that component.

First check that the notes match the package and version. Renovate sometimes attaches the wrong
changelog. For example, for a Helm chart that lives in a separate charts repo, it may attach the
app repo's changelog for a same-numbered version from years earlier. If the version headings or
dates don't line up with the bump, discard the notes and fetch them as in 3b.

### 3b. GitHub API fetch (when notes are missing or incomplete)

Parse the source URL from the PR body table: `https://redirect.github.com/<owner>/<repo>` → `<owner>/<repo>`.

If no source URL is present, infer the GitHub repo from the GHCR image path:
- `ghcr.io/<owner>/<repo>` → try `<owner>/<repo>` as the GitHub repo
- Docker Hub `<owner>/<image>` → try `<owner>/<image>` as the GitHub repo

**Step 1 — Identify release tags in range (bodies stripped to keep output small):**
```bash
mise x -- gh api "repos/<owner>/<repo>/releases?per_page=100" \
  --jq '[.[] | {tag: .tag_name, prerelease: .prerelease}]'
```
Filter to tags between old_version and new_version (inclusive of new, exclusive of old).

**Step 2 — Fetch the full body for each relevant release individually:**

CRITICAL: Never rely on the body field from the list endpoint — it is frequently truncated when many releases are returned in one response. Always fetch each release you intend to scan by its specific tag:
```bash
mise x -- gh api "repos/<owner>/<repo>/releases/tags/<tag>" --jq '.body'
```
Do this for every release in the version range that could contain breaking changes. For a `major` bump, fetch every stable release (prerelease: false) in the range individually. For `minor`/`patch`, at minimum fetch the first and last stable release in range; fetch intermediate ones if the first pass reveals migration language.

If the GitHub repo lookup returns 404, try `<owner>/<repo>-packaging` or `<owner>/<image>` as fallbacks,
then fall back to WebFetch of the project's releases page or CHANGELOG.md.

**Step 3 — Size the window and scan the commit log when the notes don't cover it:**
```bash
mise x -- gh api "repos/<owner>/<repo>/compare/<old_tag>...<new_tag>?per_page=1" --jq '.ahead_by'
```
`ahead_by` is exact, but the compare API lists at most 250 commits and 300 files and does not say it
truncated. When `ahead_by` > 250, or the notes defer to a later release ("full notes ship with vX"),
scan the log from a blobless clone in the scratchpad instead:
```bash
git clone --quiet --filter=blob:none --no-checkout https://github.com/<owner>/<repo> <scratch>/<repo>
git -C <scratch>/<repo> log --oneline --no-merges <old_tag>..<new_tag> \
  | grep -iE 'break|migrat|deprecat|remov|rename|default|telemetry|privacy|security|cve'
git -C <scratch>/<repo> diff --name-status <old_tag> <new_tag> -- <paths this deployment uses>
```
Read the commits the grep surfaces; a signal found here counts the same as one in release notes.

### 3c. Helm chart values diff (for chart upgrades only)

For each OCIRepository or chart version bump, run:
```bash
mise x -- helm show values oci://<registry>/<chart> --version <old_version> 2>/dev/null > /tmp/helm-old.yaml
mise x -- helm show values oci://<registry>/<chart> --version <new_version> 2>/dev/null > /tmp/helm-new.yaml
diff /tmp/helm-old.yaml /tmp/helm-new.yaml
```

The chart OCI ref is in the OCIRepository manifest at `spec.url` + the version at `spec.ref.tag`.
Read the relevant `ocirepository.yaml` or `helmrepository.yaml` to get the full ref.

Flag any top-level keys or nested value paths that were **removed** or **renamed** — these will
break existing HelmRelease `values:` blocks that reference them.

### 3d. Supply-chain review (every component, every commit in range)

Release notes say what the maintainers meant to ship. This step checks what was actually shipped,
who shipped it, and how the artifact was built. Run it for every component, including patch and
digest bumps. Never sample: enumerate every commit between the old version and the new one.

Work in a blobless clone in the scratchpad (Stage 3b Step 3) whenever the compare API truncates
(`ahead_by` > 250) or Steps 2–3 need `git log`/`git diff`.

**Step 1 — Enumerate every commit:**
```bash
mise x -- gh api "repos/<owner>/<repo>/compare/<old_tag>...<new_tag>" \
  --jq '"ahead=\(.ahead_by) behind=\(.behind_by)", (.commits[] | [.sha[0:10], (.author.login // .commit.author.email), (.committer.login // .commit.committer.email), .commit.verification.verified, (.commit.message | split("\n")[0])] | @tsv)'
```
```bash
git -C <scratch>/<repo> log --no-merges --format='%h %ae | %ce | sig=%G? | %s' <old_tag>..<new_tag>
```
- `behind_by` > 0 means the new tag does not descend from the old one: history was rewritten, or the
  release was cut from another branch.
- Check that the tag commit is on the default branch:
  `gh api "repos/<owner>/<repo>/compare/<default_branch>...<new_tag>" --jq .status` must be
  `behind` or `identical`.
- Digest-only bump (same version, new digest): find out what changed. For a container image, compare
  the `org.opencontainers.image.revision` label of the old and new digest, and treat a new revision
  as a range from the old revision to the new one. For a release asset, the same tag now serves
  different bytes (see Step 4).

**Step 2 — Who wrote it:**
```bash
git -C <scratch>/<repo> log --format='%ae' --since='<old_tag date minus 12 months>' <old_tag> | sort -u > <scratch>/prior-authors
git -C <scratch>/<repo> log --no-merges --format='%ae' <old_tag>..<new_tag> | sort -u | comm -23 - <scratch>/prior-authors
```
- First-time authors whose commits change shipped code (not docs or tests).
- Commits with no associated PR (`gh api repos/<owner>/<repo>/commits/<sha>/pulls --jq length` is
  0) that touch code, build, or release paths. Check this for every such commit in small or
  single-maintainer repos.
- Unverified commits (`sig=N`, `verified=false`) in a repo whose earlier history is signed.
- Ownership changes: `gh api repos/<owner>/<repo> --jq .full_name`. If this differs from the PR's
  source URL, the repo was transferred or renamed. Also look for new maintainers or org members who
  publish releases.

**Step 3 — What changed:**
```bash
git -C <scratch>/<repo> diff --stat <old_tag> <new_tag>
git -C <scratch>/<repo> diff --name-status <old_tag> <new_tag> -- .github/ '*.csproj' '*.props' '*.targets' \
  build.yaml Dockerfile '*.sh' Makefile package.json '*lock*' go.mod go.sum 'requirements*.txt' \
  pyproject.toml setup.py
```
Read the full diff of every file in these classes:
- **CI, release workflows and build scripts:** who can publish, what gets uploaded, new secrets,
  `pull_request_target`, third-party actions not pinned to a SHA, steps that download and run code.
- **Dependency manifests and lockfiles:** new packages, changed registries or package sources,
  names one character off a popular package, unexplained major jumps.
- **Opaque content:** added `.dll`, `.so`, `.exe`, `.jar`, `.wasm` or archives, minified or bundled
  JS, and long base64 or hex strings.

Then grep the code diff for new capabilities:
```bash
git -C <scratch>/<repo> diff <old_tag> <new_tag> -- . ':!*.md' ':!*[Tt]est*' \
  | grep -nE '^\+.*(https?://|HttpClient|WebClient|Socket|Process\.Start|exec\(|eval\(|Assembly\.Load|FromBase64|GetEnvironmentVariable|os\.environ|child_process|subprocess|curl |wget )'
```
For each hit, decide whether the commit message or linked PR explains it. Outbound URLs and
domains must belong to the project or to the service the component integrates with.

**Step 4 — Artifact provenance.** The cluster runs the artifact, not the source.
```bash
mise x -- gh api "repos/<owner>/<repo>/releases/tags/<tag>" \
  --jq '{author: .author.login, immutable, created_at, published_at, assets: [.assets[] | {name, uploader: .uploader.login, digest, created_at, updated_at}]}'
```
Run it for the new and the previous release, and compare:
- The digest pinned in the PR equals the asset `digest` (or the image digest the registry serves).
- The uploader or publisher is the same identity as before (e.g. `github-actions[bot]` both times).
  A switch from CI to a human, or to a new account, is a signal.
- The asset's `updated_at` is not later than the release's `published_at`. A later value means the
  asset was re-uploaded after release.
- A CI run built the tagged commit:
  `gh run list -R <owner>/<repo> --commit <tag_sha> --json workflowName,event,conclusion`. If the
  project publishes attestations, run `gh attestation verify <file> -R <owner>/<repo>` on the
  downloaded artifact.
- The release is at least 3 days old. Search for compromise reports filed since the release:
  `gh search issues --repo <owner>/<repo> --created '>=<published_at date>' -- malware OR compromised OR backdoor OR hijack`.

Download artifacts into a new, empty scratch directory. Hash and list them, but never run them.

**Depth:**
- Read the full diff of every commit for small or single-maintainer projects, and for anything
  that runs with access to credentials or the cluster: plugins, operators, CI actions, and init
  containers that fetch code.
- For large org-maintained projects (more than ~200 commits), Steps 1–2 still cover every commit.
  Read in full every commit that Steps 2–3 flag, and every commit that touches build, release, or
  dependency paths.
- Either way, the report states how many commits were in range and how many were read in full.

---

## Stage 4 — Detect breaking change signals

For each component, scan the collected release notes and values diff for these signals:

**Automatic HIGH risk escalation (regardless of semver bump type):**
- Text contains: `breaking change`, `breaking:`, `BREAKING`, `action required`, `migration required`, `must migrate`, `incompatible change`
- Database schema migration is mentioned (e.g. `schema migration`, `db migration`, `run migration`)
- An existing HelmRelease `values:` key was removed or renamed in the chart values diff

**Supply-chain HIGH (from Stage 3d; recommendation is DO NOT MERGE until each one is explained):**
- Same version, different digest: a re-uploaded asset or a re-pushed tag
- The PR's pinned digest does not match the release asset or registry digest
- The new tag does not descend from the old one, or its commit is not on the default branch
- The release publisher or asset uploader changed (CI → human, or a new account), or an asset was re-uploaded after release
- The repo was transferred or changed owner within the range
- Opaque binaries or obfuscated code were added, or a new network, exec, or credential capability has no explanation in a commit message or linked PR
- Open compromise reports against the release

**Supply-chain MEDIUM:**
- A first-time author changes shipped code
- Changes to CI workflows or build scripts, or new dependencies
- A commit with no PR touches build or release paths in a small or single-maintainer repo
- An artifact built outside CI (a manual upload). If every previous release was also uploaded by
  hand, report it as a standing risk instead of a new signal.

**MEDIUM risk signals (note but do not escalate):**
- Text contains: `deprecated`, `removed`, `renamed`, `no longer supported`, `behavior change`
- A default value changed in the chart that the HelmRelease does not override
- Multiple minor versions skipped (gap > 5 releases)
- Large window regardless of semver: more than ~200 commits in range
- Release notes defer to a future release instead of describing this one

The last two require the Stage 3b Step 3 log scan. If the scan finds nothing, the bump-type baseline
stands; if it was skipped, the component is 🟡 MEDIUM (unknown risk ≠ no risk).

**LOW risk / informational:**
- Only bug fixes and enhancements
- `patch` or `digest` bump with no release notes body and a small window

**Do not assume date-encoded tags are nightlies.** Some projects (e.g. Jellyfin 12.x) embed a build
timestamp in their stable image tags (e.g. `12.1.20260915-010956`). If a tag looks date-encoded,
verify by checking the corresponding packaging/release repo: if the matching release is
`prerelease: false`, treat it as stable.

After scanning, set a final risk level per component:
- `🔴 HIGH` — major bump OR breaking change signal OR supply-chain HIGH signal detected
- `🟡 MEDIUM` — minor bump with deprecation signals, or large version gap
- `🟢 LOW` — patch/digest with no signals

---

## Stage 5 — Check the changed HelmRelease values

For any component where breaking change signals were found, read the corresponding HelmRelease YAML
file from the diff. Compare the `values:` block against:
- Removed/renamed chart keys (from Stage 3c)
- Any migration instructions found in release notes

Flag specific `values:` keys in the HelmRelease that need to be updated before merging.

For every breaking, deprecation or migration signal, check the live cluster (read-only,
`mise x -- kubectl …` or the flux-operator MCP) to see whether it applies here. Examples:
- an API version stops being served → the CRD's `status.storedVersions`, and every manifest in the repo using that version
- a feature or resource kind is dropped → whether any objects of that kind exist
- a database or format migration → the current schema/data version, and whether a backup exists

Turn each signal that applies into an **action**, and tag it with when it must happen:
- **pre-merge:** must be done before Flux applies the new version. Examples: a repo edit committed
  to the PR branch or merged first, a live migration, a backup or snapshot, scaling down a consumer.
- **post-merge:** must be done after the new version is running. Examples: a one-off migration
  Job, removing a deprecated CRD version or old resources, re-enabling something, cleaning up a
  leftover object.

Record signals that don't apply, and the evidence for that (e.g. `storedVersions=["v1beta1"]`), so
the report can show it was checked.

---

## Stage 6 — Order of operations

Build one sequence that covers every PR in scope: the pre-merge actions, the order to merge the
PRs, a verification gate after each merge, and the post-merge actions.

**Ordering rules within a group:**
1. After each merge, the cluster must be running a combination of versions the upstreams support.
   Choose the order that makes every intermediate state supported. If no such order exists, say the
   PRs must land together, either as one combined commit or merged back to back before Flux
   reconciles (`task reconcile` after the last one).
2. Components that provide something before components that use it:
   - CRDs and RBAC (usually the chart) before the controller image
   - the controller/operator before the workloads it manages (operands such as collectors and
     database clusters)
   - a database or storage server before an app that requires the newer server
   - an app that still supports the old server before the server is upgraded
3. When release notes state a minimum version of a dependency ("requires X ≥ N"), that dependency
   merges first.
4. Mark each ordering constraint as **required** or **preferred**, and give the reason. Required
   means the other order breaks something. Preferred means convention, or easier rollback.
   Confirm a constraint is required before calling it that: check whether the new version actually
   needs the thing, for example by reading the permission check or feature flag in the source.

**Between groups:** unrelated PRs can merge in any order. Still merge them one at a time, and put
any 🔴 HIGH PR on its own so that a failure can be traced to a single change.

**Mechanics:**
- PRs that edit the same file: after each merge, Renovate rebases the remaining PRs. Wait for the
  rebase and green checks before merging the next one. Non-overlapping hunks merge cleanly on GitHub.
- A verification gate between merges: the HelmRelease or Kustomization is Ready at the new version
  (`mise x -- flux get hr -n <ns>`), the pods are Ready, and there's a component-specific check
  (e.g. CRD served versions, the operand's version, the queue/replication resuming).
  Don't start the next merge until the gate passes.
- For each step, give the rollback: which PR to revert, and whether the revert is clean. A schema
  migration or CRD version change usually can't be undone by reverting; say so.

A single PR still gets a sequence, even a short one: pre-merge (or "none"), merge, gate, post-merge.

---

## Stage 7 — Produce the report

Output a structured markdown report directly in chat. Do not write it to a file unless asked.

### Report format

```
## PR Upgrade Validation: <PR title, or a group name when there are several PRs>

### Summary

| PR | Component | Old Version | New Version | Bump | Risk |
|----|-----------|-------------|-------------|------|------|
| #<n> | <name>  | <old>       | <new>       | MAJOR | 🔴 HIGH |

---

### <Component Name> — <Bump Type>: `<old>` → `<new>`

**Risk: 🔴 HIGH / 🟡 MEDIUM / 🟢 LOW**

**Source of notes:** Renovate PR body / GitHub releases API / Web fetch / None found

**Breaking change signals:**
- [list each signal found, with the quote or diff line that triggered it]
- None detected

**Helm values impact:** (chart upgrades only)
- Removed key: `controller.metrics.prometheusRule` — not used in this HelmRelease ✓
- Renamed key: `ingress.className` → `ingress.ingressClassName` — ⚠️ used in HelmRelease line 47

**Supply-chain review:** (<n> commits in range, <k> read in full)
- Range: ahead <n> / behind <m>; tag on default branch ✓/✗
- Authors: <list>; first-time: <list> / none
- Build, release and dependency changes: [file — summary] / None
- Capability changes (network, exec, credentials, binaries): [commit — what — explained?] / None
- Artifact: uploader <x> (previous <y>), digest matches PR ✓/✗, CI run for tag ✓/✗/n/a, attestation ✓/✗/n/a, age <d> days
- Verdict: no signals / [signals]

**Release notes summary:**
[2–4 sentence summary of what changed between the versions, focused on operational impact]

**Applicability checks:**
- [signal] — applies / does not apply: [evidence from the repo or live cluster]

**Required actions:**
- Pre-merge: [action] / None
- Post-merge: [action] / None

**Recommendation:**
- SAFE TO MERGE / REVIEW REQUIRED / DO NOT MERGE
- [specific action items if any, e.g. "Update values key X before merging", "Test DB migration in staging first"]

---

### Order of Operations

**Pre-merge**
1. [action] — [why] (or "None required")

**Merge sequence**
1. Merge #<n> (<component>) — [required/preferred: reason]
   - Gate: [checks that must pass before the next step]
   - Rollback: [revert #<n>; clean / not clean because …]
2. Merge #<n> … (after the Renovate rebase, if it touches the same file)

**Post-merge**
1. [action or verification] — [command / what to look for]
```

The Order of Operations section covers every PR in scope, including PRs whose order doesn't matter.
List those PRs too, and say that their order doesn't matter.

If a component has no release notes available from any source, say so explicitly and mark it
🟡 MEDIUM as a conservative default (unknown risk ≠ no risk).

---

## Error handling

- If `gh pr diff` returns nothing: the PR may have been merged or the branch deleted. Report this and stop.
  With several PRs, stop only for that PR. Leave it out of the merge sequence and say so. If it had
  already merged, treat its new version as the current state when ordering the others.
- If the GitHub API returns 404 for a repo: try the fallback names from Stage 3b, then WebFetch.
- If a list from the compare API has exactly 250 commits or 300 files, treat it as truncated and use the blobless clone (Stage 3b Step 3).
- If `helm show values` fails for a version: the chart may not be available in the OCI registry for that version. Note it and skip the values diff for that component.
- If the PR is not a Renovate PR (no package table in body): describe the diff changes found and note that automated release note fetching requires a Renovate-formatted PR body.
- If the PRs in scope contain more than 10 components in total: summarize the table first, then ask the user which components they want deep analysis on before proceeding with Stages 3–5. Stage 3d Steps 1 and 4 still run for every component.
- If Stage 3d cannot be completed for a component (no source repo, no tags, artifact not downloadable), say which steps were skipped and why, and mark the component at least 🟡 MEDIUM.
