#!/usr/bin/env bash
# Only the gated release workflow calls this publisher. Keep stable tags out of it.
set -euo pipefail

fail() {
  printf '::error::%s\n' "$*" >&2
  exit 1
}

[[ "$GITHUB_EVENT_NAME" == push && "$GITHUB_REF" == refs/heads/develop &&
   "$GITHUB_REPOSITORY" == Serph91P/StreamVault ]] || fail 'Expected a trusted develop push.'
[[ "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ && "$GITHUB_RUN_NUMBER" =~ ^[1-9][0-9]*$ ]] ||
  fail 'Invalid develop release identity.'

# This channel starts after v2.27.10-dev. The workflow run number is monotonic
# and does not change on re-run. The -auto-dev marker also keeps these tags
# out of the existing stable version calculation without altering it.
version="2.28.${GITHUB_RUN_NUMBER}-auto-dev"
tag="v$version"

current_refs() {
  local refs tip
  refs=$(git ls-remote --refs origin refs/heads/develop "refs/tags/$tag") ||
    fail 'Cannot read develop and release-tag refs from origin.'
  tip=$(awk '$2 == "refs/heads/develop" { print $1 }' <<< "$refs")
  [[ "$tip" == "$GITHUB_SHA" ]] ||
    fail "Develop no longer points at $GITHUB_SHA; refusing stale publication."
  printf '%s\n' "$refs"
}

ready_to_publish() {
  local refs existing_sha published
  refs=$(current_refs) || return 1
  existing_sha=$(awk -v ref="refs/tags/$tag" '$2 == ref { print $1 }' <<< "$refs")
  if [[ -z "$existing_sha" ]]; then
    printf 'true\n'
    return
  fi
  [[ "$existing_sha" == "$GITHUB_SHA" ]] || fail "$tag already points at another object."
  published=$(gh release view "$tag" --repo "$GITHUB_REPOSITORY" \
    --json isDraft,isPrerelease --jq '.isPrerelease and (.isDraft | not)') ||
    fail "$tag exists without a verifiable published prerelease."
  [[ "$published" == true ]] || fail "$tag does not identify a published prerelease."
  printf '%s is already published at %s.\n' "$tag" "$GITHUB_SHA" >&2
  printf 'false\n'
}

case "$1" in
  version)
    printf 'version=%s\nis_prerelease=true\nrelease_tag=%s\n' "$version" "$tag" >> "$GITHUB_OUTPUT"
    ;;
  guard)
    publish=$(ready_to_publish)
    printf 'publish=%s\n' "$publish" >> "$GITHUB_OUTPUT"
    ;;
  push)
    publish=$(ready_to_publish)
    [[ "$publish" == true ]] || exit 0
    # The local image was already loaded and scanned. Finish versioned pushes
    # to both registries before moving any rolling alias.
    for suffix in "$version" "sha-$GITHUB_SHA" dev develop; do
      for image in ghcr.io/serph91p/streamvault frequency2098/streamvault; do
        current_refs >/dev/null
        docker push "$image:$suffix"
      done
    done
    ;;
  release)
    publish=$(ready_to_publish)
    [[ "$publish" == true ]] || exit 0
    gh release create "$tag" --target "$GITHUB_SHA" --prerelease --latest=false \
      --repo "$GITHUB_REPOSITORY" --title "Development Build $version" --notes-file release_notes.md
    ;;
  *) fail 'Unknown develop release operation.' ;;
esac
