#!/usr/bin/env bash
set -euo pipefail

mapfile -t assets <<< "$NIGHTLY_ASSETS"
for asset in "${assets[@]}"; do
    if [[ ! -f "$asset" || ! -s "$asset" ]]; then
        printf 'Missing or empty Nightly asset: %s\n' "$asset" >&2
        exit 1
    fi
done

tag=latest
ref="refs/tags/$tag"
existing_sha=$(gh api "repos/$GH_REPO/git/matching-refs/tags/$tag" \
    --jq ".[] | select(.ref == \"$ref\") | .object.sha")
if [[ -z "$existing_sha" ]]; then
    gh api --silent --method POST "repos/$GH_REPO/git/refs" \
        -f "ref=$ref" -f "sha=$GITHUB_SHA"
elif [[ "$existing_sha" != "$GITHUB_SHA" ]]; then
    gh api --silent --method PATCH "repos/$GH_REPO/git/$ref" \
        -f "sha=$GITHUB_SHA" -F force=true
fi

if gh release view "$tag" > /dev/null 2>&1; then
    gh release upload "$tag" "${assets[@]}" --clobber
    gh release edit "$tag" --draft=false --prerelease --latest=false \
        --title 'Nightly build' --notes "$NIGHTLY_NOTES"
else
    gh release create "$tag" "${assets[@]}" --verify-tag --prerelease --latest=false \
        --title 'Nightly build' --notes "$NIGHTLY_NOTES"
fi
