#!/usr/bin/env bash
set -Eeuo pipefail

exec /runner/forgejo-runner one-job --wait \
  --url "${FORGEJO_URL}" \
  --uuid "$(cat /runner/uuid)" \
  --token-url file:/runner/token \
  --label "${RUNNER_LABEL}:host"
