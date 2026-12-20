---
name: pr-upgrade-validation
description: Validate one or more Renovate PRs for breaking changes across the upgrade chain. Parses the diff and PR body, fetches release notes for all intermediate versions, runs a quick supply-chain triage (ancestry and artifact provenance), detects breaking change signals, and produces a structured risk report with an order of operations covering pre-merge actions, merge sequence across all PRs, and post-merge actions. Flags components that need the full pr-supply-chain-review.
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

### 3d. Supply-chain triage (every component)

Read `../pr-supply-chain-review/references/triage.md` and run T1–T3 for every component, including
patch and digest bumps. Record its signals, and whether its escalation rule makes the full review
required for the component.

Do not run the full review here. Commit-by-commit authorship and diff reading belong to the
`pr-supply-chain-review` skill, which the user runs separately. If the user says it has already
run for this PR, use its verdicts instead of the triage.

---

## Stage 4 — Detect breaking change signals

For each component, scan the collected release notes and values diff for these signals:

**Automatic HIGH risk escalation (regardless of semver bump type):**
- Text contains: `breaking change`, `breaking:`, `BREAKING`, `action required`, `migration required`, `must migrate`, `incompatible change`
- Database schema migration is mentioned (e.g. `schema migration`, `db migration`, `run migration`)
- An existing HelmRelease `values:` key was removed or renamed in the chart values diff

**Supply-chain signals:** use the HIGH and MEDIUM lists in the triage file (Stage 3d). A triage
HIGH means DO NOT MERGE until each one is explained.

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
- PRs that edit the same file: Renovate only updates PRs on Saturdays, so it does not rebase them after a merge.
  Use `task gh:merge -- <n> <n>`: it merges in order and replays a conflicting PR's own line changes
  onto `main` at the same version. Do not tick the rebase box; that can pull in a newer version.
  Non-overlapping hunks merge cleanly on GitHub.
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

**Supply-chain triage:**
- Range: ahead <n> / behind <m>; tag on default branch ✓/✗; owner <full_name> (<User/Organization>)
- Artifact: uploader <x> (previous <y>), digest matches PR ✓/✗, re-uploaded ✓/✗, CI run for tag ✓/✗/n/a, attestation ✓/✗/n/a
- Signals: none / [signals]
- Full review: required — [reason] / optional (triage only) / done — [verdict]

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
2. Merge #<n> … (`task gh:merge` handles a conflict, if it touches the same file)

**Post-merge**
1. [action or verification] — [command / what to look for]
```

The Order of Operations section covers every PR in scope, including PRs whose order doesn't matter.
List those PRs too, and say that their order doesn't matter.

If a component has no release notes available from any source, say so explicitly and mark it
🟡 MEDIUM as a conservative default (unknown risk ≠ no risk).

A component whose full supply-chain review is required but not yet done is never SAFE TO MERGE.
Its recommendation is REVIEW REQUIRED, with "run `pr-supply-chain-review <PR#>`" as an action item.
End the report with one line listing the PRs that need it, or "Full supply-chain review: not required".

---

## Error handling

- If `gh pr diff` returns nothing: the PR may have been merged or the branch deleted. Report this and stop.
  With several PRs, stop only for that PR. Leave it out of the merge sequence and say so. If it had
  already merged, treat its new version as the current state when ordering the others.
- If the GitHub API returns 404 for a repo: try the fallback names from Stage 3b, then WebFetch.
- If a list from the compare API has exactly 250 commits or 300 files, treat it as truncated and use the blobless clone (Stage 3b Step 3).
- If `helm show values` fails for a version: the chart may not be available in the OCI registry for that version. Note it and skip the values diff for that component.
- If the PR is not a Renovate PR (no package table in body): describe the diff changes found and note that automated release note fetching requires a Renovate-formatted PR body.
- If the PRs in scope contain more than 10 components in total: summarize the table first, then ask the user which components they want deep analysis on before proceeding with Stages 3–5. The Stage 3d triage still runs for every component.
- If the Stage 3d triage cannot be completed for a component (no source repo, no tags, artifact not downloadable), say which checks were skipped and why, and mark the component at least 🟡 MEDIUM. A skipped check does not make the full review required.
