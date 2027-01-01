#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

response="$(jq -n --arg name "${HOSTNAME}" '{name: $name, ephemeral: true}' \
  | curl -fsS --retry 5 -X POST \
      -H "Authorization: token $(cat /registration/token)" \
      -H 'Content-Type: application/json' \
      --data @- "${FORGEJO_URL}/api/v1/repos/${FORGEJO_REPO}/actions/runners")"

jq -er .uuid <<<"${response}" > /runner/uuid
jq -er .token <<<"${response}" > /runner/token
