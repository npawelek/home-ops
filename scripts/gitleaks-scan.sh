#!/usr/bin/env bash
set -Eeuo pipefail

# Scan with .gitleaks.toml plus a rule for the private domain, which is taken from
# Forgejo's address so that it is not written in this repo.
# Usage: gitleaks-scan.sh           staged changes (pre-commit)
#        gitleaks-scan.sh <base>    commits since <base>, their messages and $PR_TITLE (CI)

root="$(git rev-parse --show-toplevel)"
url="${FORGEJO_URL:-$(git remote get-url forgejo)}"
host="${url#*://}"
host="${host#*@}"
host="${host%%[:/]*}"
domain="${host#*.}"
if [[ "${domain}" == "${host}" || "${domain}" != *.* || "${domain}" == *cluster.local ]]; then
  echo "No public domain in Forgejo's address"
  exit 2
fi

config="$(mktemp)"
trap 'rm -f "${config:?}"' EXIT
cat > "${config}" <<EOF
[extend]
path = "${root}/.gitleaks.toml"

[[rules]]
id = "private-domain"
description = "Private domain"
regex = '''(?i)${domain//./\\.}'''
EOF

args=(--config "${config}" --redact --verbose --no-banner --ignore-gitleaks-allow)
if [[ $# -eq 0 ]]; then
  gitleaks git --staged "${args[@]}" "${root}"
  exit
fi

git rev-parse --verify --quiet "$1^{commit}" > /dev/null || { echo "Unknown base $1"; exit 2; }
rc=0
gitleaks git "${args[@]}" --log-opts="$1..HEAD" "${root}" || rc=1
{
  echo "${PR_TITLE:-}"
  git log --format='%an <%ae>%n%cn <%ce>%n%B' --name-only "$1..HEAD"
} | gitleaks stdin "${args[@]}" || rc=1
exit "${rc}"
