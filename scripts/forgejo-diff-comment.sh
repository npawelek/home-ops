#!/usr/bin/env bash
set -Eeuo pipefail

# Create or update one PR comment holding the flate diff.
# Usage: TOKEN=... API=<api>/repos/<owner>/<repo> PR=<number> forgejo-diff-comment.sh <diff file>

MARKER='<!-- flate-diff -->'

api() { curl -fsS -H "Authorization: token ${TOKEN}" -H 'Content-Type: application/json' "$@"; }

id="$(api "${API}/issues/${PR}/comments" \
  | jq -r --arg marker "${MARKER}" 'map(select(.body | startswith($marker))) | first | .id // empty')"

if [ ! -s "$1" ]; then
  [ -z "${id}" ] || api -X DELETE "${API}/issues/comments/${id}"
  exit 0
fi

body="$(
  printf '%s\n```diff\n' "${MARKER}"
  head -c 60000 "$1"
  [ "$(wc -c < "$1")" -le 60000 ] || printf '\n# ... truncated, full diff in the job log'
  printf '\n```\n'
)"

if [ -n "${id}" ]; then
  method=PATCH url="${API}/issues/comments/${id}"
else
  method=POST url="${API}/issues/${PR}/comments"
fi
jq -n --arg body "${body}" '{body: $body}' | api -X "${method}" --data @- "${url}" > /dev/null
