#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
site=${1:?site required}
sha=${2:?SHA required}
[[ "$site" =~ ^(u32ai|x32ai)$ && "$sha" =~ ^[0-9a-f]{40}$ && "$GITHUB_ACTIONS" == true ]] || exit 2
project="site-updater-lab-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
root=$(sudo mktemp -d /root/site-updater-ci.XXXXXXXX)
registry_container="$project-registry"
base_ref=''
proxy_pid=''
cleanup() {
  if [[ -n "$base_ref" ]]; then
    sudo env SITE_IMAGE="$base_ref" docker compose --project-directory "$root" -p "$project" --env-file "$root/empty.env" -f "$root/compose.yml" down --volumes || true
  fi
  docker rm -fv "$registry_container" >/dev/null 2>&1 || true
  if [[ -n "$proxy_pid" ]]; then sudo kill "$proxy_pid" 2>/dev/null || true; fi
  [[ "$root" =~ ^/root/site-updater-ci\.[A-Za-z0-9]+$ ]] && sudo rm -rf -- "$root"
}
trap cleanup EXIT
sudo install -m 700 -d "$root/backups" "$root/docker-config"
sudo install -m 600 /dev/null "$root/empty.env"
# A bind mount retains docker.sock's group-write permissions. Use a root-only
# local relay on this ephemeral runner instead of changing the runner socket.
command -v socat >/dev/null || (sudo apt-get update -qq && sudo apt-get install -y -qq socat)
sudo sh -c 'umask 077; echo $$ > "$1/relay.pid"; exec socat "UNIX-LISTEN:$1/docker.sock,fork,mode=0600" UNIX-CONNECT:/var/run/docker.sock' sh "$root" &
for n in {1..30}; do sudo test -S "$root/docker.sock" && break; sleep 1; done
proxy_pid=$(sudo cat "$root/relay.pid")
sudo test -S "$root/docker.sock"
docker run -d --name "$registry_container" -p 127.0.0.1::5000 registry:2 >/dev/null
registry=$(docker port "$registry_container" 5000/tcp)
[[ "$registry" =~ ^127\.0\.0\.1:[0-9]+$ ]]
for n in {1..30}; do curl --silent --fail "http://$registry/v2/" >/dev/null && break; sleep 1; done
repo="$registry/sub2api-$site"
push_pin() {
  local name=$1 tag=$2
  docker tag "$name" "$repo:$tag"
  docker push "$repo:$tag" >&2
  docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$repo:$tag" | grep -F "${repo}@sha256:"
}
base_ref=$(push_pin private-site-candidate baseline)
docker build --build-arg "SITE_PROFILE=$site" --build-arg "VERSION=v2.26.0-$site.2" --build-arg "COMMIT=$sha" \
  --build-arg FRONTEND_NODE_HEAP_MB=4096 --build-arg GOPROXY=https://proxy.golang.org,direct \
  --build-arg GOSUMDB=sum.golang.org -t updater-ci-target .
target_ref=$(push_pin updater-ci-target target)
[[ "$base_ref" != "$target_ref" ]]
docker pull postgres:18-alpine
docker pull redis:7-alpine
postgres=$(docker image inspect --format '{{index .RepoDigests 0}}' postgres:18-alpine)
redis=$(docker image inspect --format '{{index .RepoDigests 0}}' redis:7-alpine)
sudo tee "$root/compose.yml" >/dev/null <<EOF
services:
  postgres:
    image: $postgres
    environment:
      POSTGRES_PASSWORD: fixture-only
    healthcheck:
      test: [CMD, pg_isready, -h, 127.0.0.1, -U, postgres]
      interval: 2s
      timeout: 2s
      retries: 30
  redis:
    image: $redis
    healthcheck:
      test: [CMD, redis-cli, ping]
      interval: 2s
      timeout: 2s
      retries: 30
  sub2api:
    image: \${SITE_IMAGE:?required}
    depends_on:
      postgres: {condition: service_healthy}
      redis: {condition: service_healthy}
    environment:
      AUTO_SETUP: 'true'
      SETUP_MIGRATION_TIMEOUT_SECONDS: '150'
      DATABASE_HOST: postgres
      DATABASE_PORT: '5432'
      DATABASE_USER: postgres
      DATABASE_PASSWORD: fixture-only
      DATABASE_DBNAME: postgres
      DATABASE_SSLMODE: disable
      REDIS_HOST: redis
      ADMIN_EMAIL: admin@fixture.invalid
      ADMIN_PASSWORD: Synthetic-Fixture-Only-2026!
networks:
  default:
    internal: true
EOF
sudo env SITE_IMAGE="$base_ref" docker compose --project-directory "$root" -p "$project" --env-file "$root/empty.env" -f "$root/compose.yml" up --detach --wait --wait-timeout 240 --pull never
sudo python3 -B deploy/site-updater/ci_compose_rehearsal.py "$site" "$project" "$sha" "$registry" \
  "${base_ref#*@}" "${target_ref#*@}" "$root" "$(readlink -f "$(command -v docker)")"
