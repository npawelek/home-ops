#!/usr/bin/env bash
set -Eeuo pipefail

# Make the given tools available at the versions in .mise.toml. The ci-runner image has
# them built in, so this only downloads a tool whose version there is different.
# Usage: ci-tools.sh <flate|flux-schema|gitleaks|pre-commit|shellcheck|sops>...

bin="${RUNNER_TEMP:?}/bin"
mkdir -p "${bin}"
echo "${bin}" >> "${GITHUB_PATH:?}"

case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
esac

wanted() {
  local key
  case "$1" in
    flate) key=github:home-operations/flate ;;
    flux-schema) key=github:fluxcd/flux-schema ;;
    gitleaks) key=aqua:gitleaks/gitleaks ;;
    pre-commit) key=aqua:pre-commit ;;
    shellcheck) key=aqua:koalaman/shellcheck ;;
    sops) key=aqua:getsops/sops ;;
    *) echo "Unknown tool $1" >&2; return 1 ;;
  esac
  key="${key}" yq -p toml -oy -e '.tools[strenv(key)]' .mise.toml
}

installed() {
  case "$1" in
    gitleaks) gitleaks version ;;
    sops) sops --version --disable-version-check ;;
    *) "$1" --version ;;
  esac 2> /dev/null || true
}

# fetch <owner/repo> <tag> <file> <checksum file>
fetch() {
  local url="https://github.com/$1/releases/download/$2"
  curl -fsSLO "${url}/$3"
  # A checksum file covers either one file, without needing its name, or the whole release
  curl -fsSL "${url}/$4" | awk -v f="$3" '$2 == f || NF == 1 {print $1 "  " f}' | sha256sum -c -
}

download() {
  local v="$2" file
  case "$1" in
    flate)
      file="flate_${v}_linux_${arch}.tar.gz"
      fetch home-operations/flate "v${v}" "${file}" "${file}.sha256"
      tar xzf "${file}" -C "${bin}" flate
      ;;
    flux-schema)
      file="flux-schema_${v}_linux_${arch}.tar.gz"
      fetch fluxcd/flux-schema "v${v}" "${file}" "flux-schema_${v}_checksums.txt"
      tar xzf "${file}" -C "${bin}" flux-schema
      ;;
    gitleaks)
      file="gitleaks_${v}_linux_${arch/amd64/x64}.tar.gz"
      fetch gitleaks/gitleaks "v${v}" "${file}" "gitleaks_${v}_checksums.txt"
      tar xzf "${file}" -C "${bin}" gitleaks
      ;;
    pre-commit)
      python3 -m venv "${RUNNER_TEMP}/pre-commit"
      "${RUNNER_TEMP}/pre-commit/bin/pip" install --quiet "pre-commit==${v}"
      ln -sf "${RUNNER_TEMP}/pre-commit/bin/pre-commit" "${bin}/pre-commit"
      ;;
    shellcheck)
      # No checksum file is published
      file="shellcheck-v${v}.linux.$(uname -m).tar.gz"
      curl -fsSLO "https://github.com/koalaman/shellcheck/releases/download/v${v}/${file}"
      tar xzf "${file}" -C "${bin}" --strip-components=1 "shellcheck-v${v}/shellcheck"
      ;;
    sops)
      file="sops-v${v}.linux.${arch}"
      fetch getsops/sops "v${v}" "${file}" "sops-v${v}.checksums.txt"
      install -m 755 "${file}" "${bin}/sops"
      ;;
  esac
}

for tool in "$@"; do
  version="$(wanted "${tool}")"
  if installed "${tool}" | grep -wF "${version}" > /dev/null; then
    echo "${tool} ${version}: built in"
    continue
  fi
  echo "${tool} ${version}: downloading"
  dir="$(mktemp -d)"
  (cd "${dir}" && download "${tool}" "${version}")
  rm -rf "${dir:?}"
done
