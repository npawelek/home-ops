---
name: pr-supply-chain-review
description: Full supply-chain review of one or more Renovate PRs. Enumerates every commit between the old and new version, checks who wrote and signed them, reads every change to CI, build, dependency and opaque files, greps the code diff for new network, exec and credential capabilities, and verifies the release artifact's provenance. Use when pr-upgrade-validation's triage escalates a component, for every Jellyfin plugin bump, or on demand for any PR.
argument-hint: <PR#> [PR#...] (e.g. 1389 or 2316 2317 2318)
allowed-tools: Bash, Read, WebFetch
---

# Skill: PR Supply-Chain Review

Release notes say what the maintainers meant to ship. This skill checks what was actually shipped,
who shipped it, and how the artifact was built. The arguments are PR numbers. If no argument was
given, ask the user which PR to review.

Breaking changes, release notes and merge order are `pr-upgrade-validation`'s job. This skill
reports supply-chain findings only.

---

## Step 0 — Components

```bash
mise x -- gh pr view <PR#> --json title,body,files
mise x -- gh pr diff <PR#>
```
Build one entry per changed package: `{pr, name, source_repo, old_version, new_version, old_digest,
new_digest, file_path}`. Take the source repo from the `([source](https://redirect.github.com/<owner>/<repo>))`
link in the PR body table, or infer it from the image path (`ghcr.io/<owner>/<repo>`, Docker Hub
`<owner>/<image>`).

App-specific rules:
- Jellyfin plugins (`custom.jellyfin-plugin` datasource, `renovate/jellyfin-plugins` branch,
  `kubernetes/apps/media/jellyfin/app/resources/plugins.txt`) → read `references/jellyfin-plugins.md`
  and apply it on top of the steps below.

## Step 1 — Triage

Run `references/triage.md` (T1–T3) for every component. Its signals count here too.

## Step 2 — Enumerate every commit

Never sample: list every commit between the old version and the new one. Work in a blobless clone in
the scratchpad whenever the compare API truncates (`ahead_by` > 250, or exactly 250 commits or 300
files) or Steps 3–4 need `git log`/`git diff`:
```bash
git clone --quiet --filter=blob:none --no-checkout https://github.com/<owner>/<repo> <scratch>/<repo>
```
```bash
mise x -- gh api "repos/<owner>/<repo>/compare/<old_tag>...<new_tag>" \
  --jq '.commits[] | [.sha[0:10], (.author.login // .commit.author.email), (.committer.login // .commit.committer.email), .commit.verification.verified, (.commit.message | split("\n")[0])] | @tsv'
```
```bash
git -C <scratch>/<repo> log --no-merges --format='%h %ae | %ce | sig=%G? | %s' <old_tag>..<new_tag>
```

## Step 3 — Who wrote it

```bash
git -C <scratch>/<repo> log --format='%ae' --since='<old_tag date minus 12 months>' <old_tag> | sort -u > <scratch>/prior-authors
git -C <scratch>/<repo> log --no-merges --format='%ae' <old_tag>..<new_tag> | sort -u | comm -23 - <scratch>/prior-authors
```
- First-time authors whose commits change shipped code (not docs or tests).
- Commits with no associated PR (`mise x -- gh api repos/<owner>/<repo>/commits/<sha>/pulls --jq length`
  is 0) that touch code, build, or release paths. Check this for every such commit in small or
  single-maintainer repos (triage T2).
- Unverified commits (`sig=N`, `verified=false`) in a repo whose earlier history is signed.
- New maintainers or org members who publish releases.

## Step 4 — What changed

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

**Depth:**
- Read the full diff of every commit for small or single-maintainer projects, and for anything
  that runs with access to credentials or the cluster: plugins, operators, CI actions, and init
  containers that fetch code.
- For large org-maintained projects (more than ~200 commits), Steps 2–3 still cover every commit.
  Read in full every commit that Steps 3–4 flag, and every commit that touches build, release, or
  dependency paths.
- Either way, the report states how many commits were in range and how many were read in full.

---

## Signals

In addition to the triage signals:

**Supply-chain HIGH** (recommendation is DO NOT MERGE until each one is explained):
- Opaque binaries or obfuscated code were added
- A new network, exec, or credential capability has no explanation in a commit message or linked PR

**Supply-chain MEDIUM:**
- A first-time author changes shipped code
- Changes to CI workflows or build scripts, or new dependencies
- A commit with no PR touches build or release paths in a small or single-maintainer repo

Verdict per component:
- `🔴 HIGH` — any HIGH signal
- `🟡 MEDIUM` — any MEDIUM signal, or a step could not be completed
- `🟢 LOW` — no signals

---

## Report

Output markdown directly in chat. Do not write it to a file unless asked.

```
## PR Supply-Chain Review: <PR title, or a group name when there are several PRs>

| PR | Component | Old | New | Commits (read in full) | Verdict |
|----|-----------|-----|-----|------------------------|---------|
| #<n> | <name> | <old> | <new> | <n> (<k>) | 🟢 LOW |

### <Component Name>: `<old>` → `<new>`

- Range: ahead <n> / behind <m>; tag on default branch ✓/✗; owner <full_name> (<User/Organization>)
- Authors: <list>; first-time: <list> / none; unsigned: <list> / none; no-PR commits on build paths: <list> / none
- Build, release and dependency changes: [file — summary] / None
- Capability changes (network, exec, credentials, binaries): [commit — what — explained?] / None
- Artifact: uploader <x> (previous <y>), digest matches PR ✓/✗, re-uploaded ✓/✗, CI run for tag ✓/✗/n/a, attestation ✓/✗/n/a, compromise reports none / [links]
- Verdict: 🟢 LOW / 🟡 MEDIUM / 🔴 HIGH — [signals]
- Recommendation: NO SUPPLY-CHAIN OBJECTION / REVIEW REQUIRED / DO NOT MERGE
```

---

## Error handling

- If `gh pr diff` returns nothing: the PR may have been merged or the branch deleted. Report this
  and stop for that PR.
- If the GitHub API returns 404 for a repo: try `<owner>/<repo>-packaging` or `<owner>/<image>`,
  then WebFetch the project's releases page.
- If a step cannot be completed for a component (no source repo, no tags, artifact not
  downloadable), say which steps were skipped and why, and mark the component at least 🟡 MEDIUM.
