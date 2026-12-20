#!/usr/bin/env bash
# Merge PRs in order. A conflicting Renovate PR has its own line changes replayed onto main first.
# Usage: gh-merge.sh rebase|squash|merge PR...
set -uo pipefail

method="$1"
shift
tmp="$(mktemp -d)"
trap 'rm -rf "${tmp}"' EXIT

pr_field() { gh pr view "$1" --json "$2" --jq "$3"; }

LATEST_CHECKS='[.statusCheckRollup[]
  | {k: "\(.workflowName // "")/\(.name // .context)",
     t: ((.startedAt // "") | if . == "" or startswith("0001") then "~" else . end),
     c: (if (.conclusion // "") != "" then .conclusion else (.state // "PENDING") end)}]
  | group_by(.k) | map(max_by(.t).c)'

checks_passed() {
  [ "$(pr_field "$1" statusCheckRollup "${LATEST_CHECKS} | length > 0 and all(IN(\"SUCCESS\", \"SKIPPED\", \"NEUTRAL\"))")" = "true" ]
}

# Blank separators keep edits to neighbouring lines from touching, so only same-line edits conflict
spread() { git show "$1" | awk '{ print; print "" }'; }

changed_lines() { git diff --no-ext-diff --no-color --no-renames -U0 "$1" "$2" | grep -E '^[-+]'; }

replay() {
  local main="$1" head="$2" base author email date path meta mode blob tree
  base="$(git merge-base "${main}" "${head}")" || return 1
  if [ "$(git rev-list --count "${base}..${head}")" != 1 ]; then
    echo "not a single commit" >&2
    return 1
  fi
  author="$(git show -s --format=%an "${head}")"
  email="$(git show -s --format=%ae "${head}")"
  date="$(git show -s --format=%aI "${head}")"
  case "${author}" in
    *'[bot]') ;;
    *) echo "not a bot commit" >&2; return 1 ;;
  esac
  if git diff --no-renames --raw "${base}" "${head}" | awk '{ if ($5 != "M" || ":" $2 != $1) bad = 1 } END { exit !bad }'; then
    echo "adds, deletes or changes the mode of a file" >&2
    return 1
  fi
  if grep -q '^-' < <(git diff --no-renames --numstat "${base}" "${head}"); then
    echo "changes a binary file" >&2
    return 1
  fi
  if grep -qE '^@@ -[0-9]+,0 ' < <(git diff --no-ext-diff --no-color --no-renames -U0 "${base}" "${head}"); then
    echo "only adds lines in places" >&2
    return 1
  fi

  export GIT_INDEX_FILE="${tmp}/index"
  rm -f "${GIT_INDEX_FILE}"
  git read-tree "${main}" || return 1
  while IFS= read -r -d '' path; do
    meta="$(git ls-tree "${main}" -- ":(top,literal)${path}")"
    mode="${meta%% *}"
    if [ -z "${mode}" ]; then
      echo "${path} is gone from main" >&2
      return 1
    fi
    spread "${main}:${path}" >"${tmp}/main" || return 1
    spread "${base}:${path}" >"${tmp}/base" || return 1
    spread "${head}:${path}" >"${tmp}/head" || return 1
    if ! git merge-file -q -p "${tmp}/main" "${tmp}/base" "${tmp}/head" >"${tmp}/merged"; then
      echo "${path}: the same line changed on main" >&2
      return 1
    fi
    blob="$(awk 'NR % 2' "${tmp}/merged" | git hash-object -w --stdin)" || return 1
    git update-index --cacheinfo "${mode},${blob},${path}" || return 1
  done < <(git diff --no-renames --name-only -z "${base}" "${head}")
  tree="$(git write-tree)" || return 1

  if [ "$(changed_lines "${base}" "${head}")" != "$(changed_lines "${main}" "${tree}")" ]; then
    echo "replayed change differs from the PR" >&2
    return 1
  fi
  git show -s --format=%B "${head}" \
    | GIT_AUTHOR_NAME="${author}" GIT_AUTHOR_EMAIL="${email}" GIT_AUTHOR_DATE="${date}" \
      GIT_COMMITTER_NAME="${author}" GIT_COMMITTER_EMAIL="${email}" \
      git commit-tree "${tree}" -p "${main}"
}

# GitHub recomputes mergeability after every push to main or the branch
wait_mergeable() {
  local pr="$1" head="$2" state
  for _ in $(seq 30); do
    state="$(pr_field "${pr}" headRefOid,mergeable '"\(.headRefOid) \(.mergeable)"')"
    [ "${state}" = "${head} MERGEABLE" ] && return 0
    sleep 2
  done
  echo "GitHub reports: ${state}" >&2
  return 1
}

merge_pr() {
  local pr="$1" info branch head base fork main new
  info="$(pr_field "${pr}" headRefName,headRefOid,baseRefName,isCrossRepository \
    '[.headRefName, .headRefOid, .baseRefName, .isCrossRepository] | @tsv')" || return 1
  IFS=$'\t' read -r branch head base fork <<<"${info}"
  git fetch -q origin "refs/heads/${base}" || return 1
  main="$(git rev-parse FETCH_HEAD)"
  git fetch -q origin "refs/pull/${pr}/head" || return 1

  if ! git merge-tree --write-tree "${main}" "${head}" >/dev/null; then
    if [ "${fork}" = true ]; then
      echo "conflicts, and comes from a fork" >&2
      return 1
    fi
    if ! checks_passed "${pr}"; then
      echo "conflicts, and its checks have not passed" >&2
      return 1
    fi
    new="$(replay "${main}" "${head}")" || return 1
    git push -q --force-with-lease="refs/heads/${branch}:${head}" origin "${new}:refs/heads/${branch}" || return 1
    echo "conflict resolved: replayed the same change onto ${base}"
    head="${new}"
  fi
  wait_mergeable "${pr}" "${head}" || return 1
  gh pr merge "${pr}" "--${method}" --delete-branch --match-head-commit "${head}"
}

failed=""
for pr in "$@"; do
  echo "==> #${pr}: $(pr_field "${pr}" title .title)"
  merge_pr "${pr}" || failed="${failed} ${pr}"
done
if [ -n "${failed}" ]; then
  echo "Not merged:${failed}"
  exit 1
fi
