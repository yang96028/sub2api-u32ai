#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../../.."
site=${1:?expected u32ai or x32ai}
image=${2:?expected local image ID}
[[ $# == 2 && "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2

migration_ids=(
  394_u32_routing_repair.sql
  397_u32_preserve_user_traffic.sql
  400_compat_u32_request_diagnostics.sql
  400_restore_u32_request_diagnostics.sql
  404_u32_user_usage_history.sql
  405_u32_dashboard_usage_cover_notx.sql
)
case "$site" in
  u32ai) expected_site_migrations=4; expected_routing=t; copied_flag=0 ;;
  x32ai) expected_site_migrations=0; expected_routing=f; copied_flag=1 ;;
  *) exit 2 ;;
esac

network="private-smoke-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
app="$network-app"
pg="$network-pg"
redis="$network-redis"
created_network=0
cleanup() {
  if (( created_network )); then
    docker rm -fv "$app" "$pg" "$redis" >/dev/null 2>&1 || true
    docker network rm "$network" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
fail() { echo "Smoke [$site]: $*" >&2; exit 1; }
expect() { [[ "$1" == "$2" ]] || fail "$3: expected [$2], got [$1]"; }
psql_fixture() {
  docker exec -i "$pg" psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres "$@"
}
query() { psql_fixture -Atqc "$1"; }
wait_for() {
  local tries=$1; shift
  local i
  for ((i=0; i<tries; i++)); do
    if "$@"; then return 0; fi
    sleep 2
  done
  return 1
}
pg_ready() { docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres -d postgres >/dev/null 2>&1; }
redis_ready() { [[ $(docker exec "$redis" redis-cli ping 2>/dev/null) == PONG ]]; }
app_healthy() { docker exec "$app" wget -q -T 3 -O /dev/null http://127.0.0.1:8080/health 2>/dev/null; }
app_exited() { [[ $(docker inspect -f '{{.State.Status}}' "$app") == exited ]]; }
app_settled() { app_healthy || app_exited; }

# Pull dependencies outside the isolated network; runtime containers have no
# published ports, host data mounts, or external network connectivity.
docker network create --internal "$network" >/dev/null
created_network=1
docker run -d --name "$pg" --network "$network" --tmpfs /var/lib/postgresql \
  -e POSTGRES_PASSWORD=smoke-only postgres:18-alpine >/dev/null
docker run -d --name "$redis" --network "$network" redis:7-alpine >/dev/null
wait_for 60 pg_ready || { docker logs --tail 80 "$pg" >&2; fail 'Postgres not ready'; }
wait_for 30 redis_ready || { docker logs --tail 80 "$redis" >&2; fail 'Redis not ready'; }

start_app() {
  local archive=$1 migration_mode=${2:-apply}
  docker run -d --name "$app" --network "$network" \
    -e AUTO_SETUP=true -e SETUP_MIGRATION_TIMEOUT_SECONDS=150 -e "DATABASE_MIGRATION_MODE=$migration_mode" \
    -e DATABASE_HOST="$pg" -e DATABASE_USER=postgres -e DATABASE_PASSWORD=smoke-only \
    -e DATABASE_DBNAME=postgres -e DATABASE_SSLMODE=disable -e REDIS_HOST="$redis" \
    -e ADMIN_EMAIL=admin@smoke.invalid -e 'ADMIN_PASSWORD=Smoke-fixture-only-2026!' \
    -e SITE_U32_ARCHIVE_OWNER_EMAIL=archive-owner@smoke.invalid \
    -e "SITE_U32_LEGACY_ARCHIVE=$archive" -e "SITE_U32_ROUTING_PILOT=$copied_flag" \
    "$image" >/dev/null
}
wait_healthy() {
  if ! wait_for 120 app_settled || ! app_healthy; then
    docker logs --tail 100 "$app" >&2
    fail 'candidate did not reach normal health endpoint'
  fi
}
expect_startup_rejection() {
  local message=$1
  if ! wait_for 60 app_exited; then
    docker logs --tail 100 "$app" >&2
    fail "expected startup rejection: $message"
  fi
  [[ $(docker inspect -f '{{.State.ExitCode}}' "$app") != 0 ]] || fail 'startup rejection exited zero'
  local logs
  logs=$(docker logs "$app" 2>&1)
  [[ "$logs" == *"$message"* ]] || { printf '%s\n' "$logs" >&2; fail "wrong startup failure: $message"; }
}

check_migration_plan() {
  local name present want checksum count=0
  for name in "${migration_ids[@]}"; do
    want=0
    if [[ "$site" == u32ai && "$name" != 397_* && "$name" != 404_* ]]; then want=1; fi
    present=$(query "SELECT count(*) FROM schema_migrations WHERE filename='$name'")
    expect "$present" "$want" "$name applied"
    if (( want )); then
      checksum=$(python3 -c 'import hashlib, sys; from pathlib import Path; print(hashlib.sha256(Path(sys.argv[1]).read_bytes().strip()).hexdigest())' "backend/migrations/$name")
      expect "$(query "SELECT checksum FROM schema_migrations WHERE filename='$name'")" "$checksum" "$name recorded checksum"
    fi
    count=$((count + present))
  done
  expect "$count" "$expected_site_migrations" 'number of site-only migrations'
  expect "$(query "SELECT count(*) FROM schema_migrations WHERE filename IN ('001_init.sql','398_drop_user_traffic.sql')")" 2 'shared migration records'
  expect "$(query "SELECT to_regclass('public.u32_routing_scope') IS NOT NULL")" "$expected_routing" 'U32 routing table'
  expect "$(query "SELECT to_regclass('public.u32_usage_history') IS NOT NULL")" f 'archive table without a valid owner'
  expect "$(query "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid='public.usage_logs'::regclass AND tgname='u32_copy_usage_history')")" f 'archive trigger without a valid owner'
}

migration_identity() {
  query "SELECT filename, checksum, applied_at FROM schema_migrations ORDER BY filename"
}

printf 'Smoke [%s]: fresh install and synthetic user/group ID 29\n' "$site"
start_app "$copied_flag"
wait_healthy
check_migration_plan
psql_fixture -q < deploy/private-release/smoke/seed.sql
python3 deploy/private-release/smoke/assert_usage.py "$app" collision@smoke.invalid 11 9001
python3 deploy/private-release/smoke/assert_usage.py "$app" control@smoke.invalid 13 9002
original_identity=$(migration_identity)

printf 'Smoke [%s]: recreate candidate on existing fixture database\n' "$site"
docker rm -fv "$app" >/dev/null
start_app "$copied_flag"
wait_healthy
check_migration_plan
expect "$(migration_identity)" "$original_identity" 'applied migration identities changed on restart'
python3 deploy/private-release/smoke/assert_usage.py "$app" collision@smoke.invalid 11 9001
query 'DELETE FROM usage_logs WHERE id = 9001' >/dev/null
python3 deploy/private-release/smoke/assert_usage.py "$app" collision@smoke.invalid 0
python3 deploy/private-release/smoke/assert_usage.py "$app" control@smoke.invalid 13 9002
docker rm -fv "$app" >/dev/null

if [[ "$site" == u32ai ]]; then
  printf 'Smoke [%s]: archive opt-in rejects mismatching user ID 29\n' "$site"
  start_app 1
  expect_startup_rejection 'legacy archive owner does not match'
  check_migration_plan
  expect "$(migration_identity)" "$original_identity" 'archive rejection changed migration history'
  docker rm -fv "$app" >/dev/null

  printf 'Smoke [%s]: retain authorized synthetic archive owner records after deletion and restart\n' "$site"
  # This is the designated identity on the disposable fixture, not production data.
  owner='archive-owner@smoke.invalid'
  query "UPDATE users SET email='$owner' WHERE id=29" >/dev/null
  query "INSERT INTO usage_logs (id,user_id,api_key_id,account_id,group_id,request_id,model,input_tokens) VALUES (9001,29,9001,9001,29,'smoke-collision','gpt-6.2-sol',11)" >/dev/null
  start_app 1
  wait_healthy
  expect "$(query "SELECT count(*) FROM schema_migrations WHERE filename IN ('397_u32_preserve_user_traffic.sql','404_u32_user_usage_history.sql')")" 2 'archive migration count'
  query 'DELETE FROM usage_logs WHERE id = 9001' >/dev/null
  python3 deploy/private-release/smoke/assert_usage.py "$app" "$owner" 11 9001
  python3 deploy/private-release/smoke/assert_usage.py "$app" control@smoke.invalid 13 9002
  archive_identity=$(migration_identity)
  docker rm -fv "$app" >/dev/null
  start_app 1 validate
  wait_healthy
  expect "$(migration_identity)" "$archive_identity" 'archive migration identities changed on restart'
  python3 deploy/private-release/smoke/assert_usage.py "$app" "$owner" 11 9001
  docker rm -fv "$app" >/dev/null
  copied_flag=1
fi

printf 'Smoke [%s]: reject an altered checksum on the disposable database\n' "$site"
checksum_migration=001_init.sql
if [[ "$site" == u32ai ]]; then checksum_migration=394_u32_routing_repair.sql; fi
# Mutate only a sandbox row created by the app above. No new migration rows are faked.
query "UPDATE schema_migrations SET checksum=repeat('0', 64) WHERE filename='$checksum_migration'" >/dev/null
start_app "$copied_flag"
expect_startup_rejection "migration $checksum_migration checksum mismatch"
expect "$(query "SELECT checksum=repeat('0', 64) FROM schema_migrations WHERE filename='$checksum_migration'")" t 'rejected checksum was rewritten'
printf 'Smoke [%s]: all fixture checks passed\n' "$site"
