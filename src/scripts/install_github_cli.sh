#!/bin/bash
# Installs the GitHub CLI from the cli/cli release assets.
#
# When GITHUB_TOKEN is set (post_pr_comment and get_pr_info already require it),
# the asset is downloaded through the GitHub API with that token. Anonymous
# github.com downloads share one rate limit across every job leaving CircleCI's
# egress IPs, and get throttled.
set -eo pipefail

if command -v gh >/dev/null 2>&1; then
  echo "GH CLI is already installed: $(gh --version | head -n 1)"
  exit 0
fi

if [[ $EUID == 0 ]]; then SUDO=""; else SUDO="sudo"; fi

VERSION="${PARAM_GH_CLI_VERSION#v}"

case "$(uname -s)/$(uname -m)" in
  Linux/x86_64) ASSET="gh_${VERSION}_linux_amd64.tar.gz" ;;
  Linux/aarch64 | Linux/arm64) ASSET="gh_${VERSION}_linux_arm64.tar.gz" ;;
  Darwin/x86_64) ASSET="gh_${VERSION}_macOS_amd64.zip" ;;
  Darwin/arm64) ASSET="gh_${VERSION}_macOS_arm64.zip" ;;
  *)
    echo "This platform is not supported: $(uname -a)"
    exit 1
    ;;
esac

# --fail, so that an error page is reported as an error instead of being saved as the archive.
# The retry loop does not rely on --retry-all-errors, which older curl versions lack.
fetch() {
  local attempt
  for attempt in 1 2 3 4 5; do
    if curl --fail --silent --show-error --location "$@"; then
      return 0
    fi
    if [[ $attempt -lt 5 ]]; then
      echo "Download attempt ${attempt} failed, retrying in $((attempt * 5))s" >&2
      sleep $((attempt * 5))
    fi
  done
  echo "Download failed after ${attempt} attempts" >&2
  return 1
}

WORKDIR=$(mktemp -d)
trap 'rm -rf "$WORKDIR"' EXIT
ARCHIVE="${WORKDIR}/${ASSET}"

echo "Installing the GitHub CLI v${VERSION} (${ASSET})"
if [[ -n "${GITHUB_TOKEN:-}" ]] && command -v jq >/dev/null 2>&1; then
  ASSET_URL=$(
    fetch \
      -H "Authorization: Bearer ${GITHUB_TOKEN}" \
      -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/cli/cli/releases/tags/v${VERSION}" |
      jq -r --arg name "$ASSET" '.assets[] | select(.name == $name) | .url'
  )
  if [[ -z "$ASSET_URL" ]]; then
    echo "Release v${VERSION} of cli/cli has no asset named ${ASSET}"
    exit 1
  fi
  fetch \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/octet-stream" \
    -o "$ARCHIVE" "$ASSET_URL"
else
  echo "GITHUB_TOKEN or jq is not available, downloading anonymously from github.com"
  fetch -o "$ARCHIVE" "https://github.com/cli/cli/releases/download/v${VERSION}/${ASSET}"
fi

case "$ASSET" in
  *.tar.gz) tar -xzf "$ARCHIVE" -C "$WORKDIR" ;;
  *.zip) unzip -q "$ARCHIVE" -d "$WORKDIR" ;;
esac
ASSET_DIR="${ASSET%.tar.gz}"
ASSET_DIR="${ASSET_DIR%.zip}"
$SUDO install -m 0755 "${WORKDIR}/${ASSET_DIR}/bin/gh" /usr/local/bin/gh

echo "GH CLI installed: $(command -v gh)"
gh --version
