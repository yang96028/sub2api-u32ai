#!/usr/bin/env bash
set -euo pipefail
: "${PACKAGE_AUDIT_TOKEN:?Configure a read-only credential that can verify package visibility}"
repo=$GITHUB_REPOSITORY
case "$SITE:$repo:$IMAGE" in
  u32ai:yang96028/sub2api-u32ai:ghcr.io/yang96028/sub2api-u32ai) expected_visibility=public ;;
  u32ai:yang96028/sub2api-u32ai-private:ghcr.io/yang96028/sub2api-u32ai|x32ai:yang96028/sub2api-x32ai-private:ghcr.io/yang96028/sub2api-x32ai) expected_visibility=private ;;
  *) exit 2 ;;
esac
[[ $(gh api "repos/$repo" --jq .visibility) == "$expected_visibility" ]]
# Do not depend on the workflow's package token being able to inspect user packages.
package="/users/yang96028/packages/container/sub2api-$SITE"
# A successful authenticated inventory, not a 404, distinguishes creation
# from an inaccessible catalog. First publication requires explicit dispatch.
packages=$(GH_TOKEN="$PACKAGE_AUDIT_TOKEN" gh api --paginate '/user/packages?package_type=container&visibility=private&per_page=100' --jq ".[] | select(.name == \"sub2api-$SITE\") | .visibility")
if [[ "$packages" == private ]]; then
  [[ $(GH_TOKEN="$PACKAGE_AUDIT_TOKEN" gh api "$package" --jq .visibility) == private ]]
  existing_package=1
else
  # A public source workflow must never create or inherit a new package.
  # An operator must provision an independent private package and grant this
  # repository Actions write access without changing the package's visibility.
  [[ "$expected_visibility" == private && -z "$packages" && "${ALLOW_FIRST_PACKAGE:-false}" == true ]]
  [[ $(GH_TOKEN="$PACKAGE_AUDIT_TOKEN" gh api /user --jq .login) == yang96028 ]]
  # Check public visibility separately; never publish to an existing public name.
  public=$(GH_TOKEN="$PACKAGE_AUDIT_TOKEN" gh api --paginate '/user/packages?package_type=container&visibility=public&per_page=100' --jq ".[] | select(.name == \"sub2api-$SITE\") | .name")
  [[ -z "$public" ]]
  existing_package=0
fi
if [[ "${1:-}" == --preflight-only ]]; then
  echo 'Registry privacy preflight passed.'
  exit 0
fi
[[ $# == 0 ]] || exit 2
# Confirm API access first; a failed lookup is not proof a tag is absent.
gh api --paginate "repos/$repo/releases?per_page=100" --jq '.[].tag_name' > known-releases
if grep -Fxq "$VERSION" known-releases; then echo 'Release already exists; no overwrite' >&2; exit 1; fi
# A stale tag could make a newly created Release point to a different commit.
# Never reuse existing tag objects, including stale drafts cleaned manually.
gh api --paginate "repos/$repo/git/matching-refs/tags/$VERSION" --jq '.[].ref' > known-tag-refs
if grep -Fxq "refs/tags/$VERSION" known-tag-refs; then echo 'Git tag already exists; no overwrite' >&2; exit 1; fi
printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
trap 'docker logout ghcr.io >/dev/null 2>&1 || true' EXIT
# Fail closed if an existing private package cannot be inspected.
if [[ "$existing_package" == 1 ]]; then
  GH_TOKEN="$PACKAGE_AUDIT_TOKEN" gh api --paginate "$package/versions?per_page=100" --jq '.[].metadata.container.tags[]' > known-image-tags
  if grep -Fxq "$VERSION" known-image-tags; then echo 'Image tag already exists; no overwrite' >&2; exit 1; fi
fi
docker tag private-site-candidate "$IMAGE:$VERSION"
docker push "$IMAGE:$VERSION"
digest=$(docker image inspect "$IMAGE:$VERSION" --format '{{range .RepoDigests}}{{println .}}{{end}}' | sed -n "s|^$IMAGE@||p")
[[ $(GH_TOKEN="$PACKAGE_AUDIT_TOKEN" gh api "$package" --jq .visibility) == private ]]
python3 deploy/private-release/release.py manifest "$digest" > release-manifest.json
# Prove read-only consumers can resolve the exact published manifest rather
# than only testing the publisher's credentials or trusting the mutable tag.
registry_check=$(mktemp -d)
trap 'docker logout ghcr.io >/dev/null 2>&1 || true; rm -f -- "$registry_check/config.json"; rmdir -- "$registry_check" || true' EXIT
printf '%s' "$PACKAGE_AUDIT_TOKEN" | docker --config "$registry_check" login ghcr.io -u yang96028 --password-stdin
docker --config "$registry_check" manifest inspect "$IMAGE@$digest" >/dev/null
[[ "$GITHUB_SHA" == "$(git rev-parse HEAD)" ]]
# Attach all assets before exposing a formal release. Any earlier failure leaves
# no formal update; stale draft/tag/package artifacts require operator review.
gh release create "$VERSION" release-manifest.json --repo "$repo" --target "$GITHUB_SHA" --draft \
  --title "$VERSION" --notes "$SITE release. The container image requires authorized registry access. Review the database policy before deployment."
gh release edit "$VERSION" --repo "$repo" --draft=false
