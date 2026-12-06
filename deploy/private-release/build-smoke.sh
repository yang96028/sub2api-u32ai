#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
version=$1
repo=$2
sha=$3
case "$repo" in
  sub2api-u32ai|sub2api-u32ai-private) site=u32ai ;;
  sub2api-x32ai-private) site=x32ai ;;
  *) exit 2 ;;
esac

# Test the same immutable local image ID that the next workflow step publishes.
docker build --label "org.opencontainers.image.source=https://github.com/${GITHUB_REPOSITORY:-yang96028/$repo}" \
  --build-arg "SITE_PROFILE=$site" --build-arg "VERSION=$version" --build-arg "COMMIT=$sha" \
  --build-arg FRONTEND_NODE_HEAP_MB=4096 --build-arg GOPROXY=https://proxy.golang.org,direct --build-arg GOSUMDB=sum.golang.org -t private-site-candidate .
image=$(docker image inspect -f '{{.Id}}' private-site-candidate)
docker run --rm --network none --entrypoint /app/sub2api "$image" -version 2>&1 | grep -F "Sub2API $version (commit: $sha,"
bash deploy/private-release/smoke/run.sh "$site" "$image"
[[ $(docker image inspect -f '{{.Id}}' private-site-candidate) == "$image" ]]
