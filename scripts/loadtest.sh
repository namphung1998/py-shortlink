#!/usr/bin/env bash
# Usage: scripts/loadtest.sh <stage> [label]
#
# Resets the world, runs k6 with fixed parameters and writes
# docs/results/stage-<stage>/<label>-{k6.json,pg.txt,redis.txt,env.txt,stats.txt}.
#
# Env: TARGET (default http://nginx:8080; pass http://app:8000 to skip the
# proxy), REPLICAS (default 1, number of `app` containers behind nginx),
# HEALTH_URL (default http://localhost:8080/health), SEED_COUNT (default
# 1000000), VUS (25), DURATION (60s), WARMUP (15s): these three are frozen for
# all stages (why: docs/stages/stage-1.md); DURATION and WARMUP take whole
# seconds like 60s.
# DURING_CMD and DURING_DELAY (optional: run DURING_CMD DURING_DELAY seconds
# after k6 starts, e.g. to kill a replica or run cleanup under load).
set -euo pipefail

STAGE="${1:?usage: scripts/loadtest.sh <stage> [label]}"
LABEL="${2:-run}"

TARGET="${TARGET:-http://nginx:8080}"
REPLICAS="${REPLICAS:-1}"
VUS="${VUS:-25}"
DURATION="${DURATION:-60s}"
WARMUP="${WARMUP:-15s}"
HEALTH_URL="${HEALTH_URL:-http://localhost:8080/health}"
SEED_COUNT="${SEED_COUNT:-1000000}"
DURING_DELAY="${DURING_DELAY:-0}"

cd "$(dirname "$0")/.."
RESULTS="docs/results/stage-${STAGE}"
mkdir -p "$RESULTS"
PREFIX="$RESULTS/$LABEL"

seconds() { echo "${1%s}"; }

has_service() { docker-compose config --services | grep -qx "$1"; }
psql_shortlink() { docker-compose exec -T postgres psql -U shortlink -d shortlink "$@"; }

# 1. Infrastructure
SERVICES=(postgres)
has_service redis && SERVICES+=(redis)
docker-compose up -d "${SERVICES[@]}"

# 2. Schema. Build first: `run` and `up` reuse an existing image, so without
# this a later stage would load-test a stale one.
docker-compose build app
docker-compose run --rm app python -m shortlink.migrate

# 3. Same seed every run (from the host, into the `shortlink` DB)
uv run python scripts/seed.py --count "$SEED_COUNT" --expired 0 --codes-out loadtest/data/codes.txt

# 3a. Drop the app's cache entries: seeding truncates and regenerates the
# codes, so `link:*` keys (and tombstones) from an earlier run are stale and
# would be served or counted as hits. UNLINK, driven by non-blocking SCAN,
# never touches `shortlink:id_counter`, which Stage 3 depends on (FLUSHDB would
# wipe it).
if has_service redis; then
  docker-compose exec -T redis sh -c \
    "redis-cli --scan --pattern 'link:*' | xargs -r -n 100 redis-cli UNLINK" >/dev/null
fi

# 4. The app under test, with request logging off (logging must not be what we measure)
export LOG_REQUESTS=false LOG_LEVEL=warning
docker-compose up -d --build --force-recreate --scale app="$REPLICAS" app
# nginx resolved `app` to one IP when it started and never re-resolves it, so a
# replica it did not see at load time gets no traffic: (re)create it after the
# app is scaled, never before. Both `up` calls together are the scaling step.
# `--no-deps` is what keeps `app` scaled: `up` would otherwise apply the compose
# file's desired count (1) to the dependency and drop the extra replicas.
docker-compose up -d --force-recreate --no-deps nginx

# One curl through nginx reaches exactly one replica, so wait until every
# replica is up: `docker-compose ps -q app` lists the containers, and each is
# asked directly (the image has no curl, hence urllib inside the container).
wait_for_replicas() {
  local running healthy id
  for _ in $(seq 1 60); do
    running=0
    healthy=0
    for id in $(docker-compose ps -q app); do
      running=$((running + 1))
      docker exec "$id" python -c \
        'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/health")' \
        >/dev/null 2>&1 && healthy=$((healthy + 1))
    done
    [[ "$running" -eq "$REPLICAS" && "$healthy" -eq "$REPLICAS" ]] && return 0
    sleep 1
  done
  echo "wanted $REPLICAS healthy app replicas, saw $healthy of $running" >&2
  return 1
}
wait_for_replicas
# ... and the nginx -> app hop, which the per-container check above bypasses.
curl -fs "$HEALTH_URL" >/dev/null || { echo "app never became healthy" >&2; exit 1; }

# 5. Reset counters
psql_shortlink -c "SELECT pg_stat_statements_reset()" >/dev/null
has_service redis && docker-compose exec -T redis redis-cli CONFIG RESETSTAT >/dev/null

# 6. Load. Background jobs: sample container CPU mid-measure, optional DURING_CMD.
WARMUP_S=$(seconds "$WARMUP")
DURATION_S=$(seconds "$DURATION")
PROJECT="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' \
  "$(docker-compose ps -q postgres)")"
: > "$PREFIX-stats.txt"
(
  # Three container CPU samples inside the measure window (1/4, 1/2, 3/4).
  # `docker ps` is re-run each time because the k6 container's name is random.
  for quarter in 1 2 3; do
    sleep $(( quarter == 1 ? WARMUP_S + DURATION_S / 4 : DURATION_S / 4 ))
    {
      echo "sample at $(date -u +%H:%M:%S)"
      # shellcheck disable=SC2046
      docker stats --no-stream $(docker ps -q --filter "label=com.docker.compose.project=$PROJECT")
      echo
    } >> "$PREFIX-stats.txt"
  done
) &
STATS_PID=$!
DURING_PID=""
if [[ -n "${DURING_CMD:-}" ]]; then
  ( sleep "$DURING_DELAY"; bash -c "$DURING_CMD" ) &
  DURING_PID=$!
fi

docker-compose run --rm k6 run \
  --summary-export "/results/stage-${STAGE}/${LABEL}-k6.json" \
  -e TARGET="$TARGET" -e VUS="$VUS" -e DURATION="$DURATION" -e WARMUP="$WARMUP" \
  /loadtest/redirect_mix.js

wait "$STATS_PID"
[[ -z "$DURING_PID" ]] || wait "$DURING_PID"

# 7. Evidence
psql_shortlink -c "SELECT calls, round(mean_exec_time::numeric, 3) AS mean_exec_ms, query
  FROM pg_stat_statements
  WHERE dbid = (SELECT oid FROM pg_database WHERE datname = 'shortlink')
  ORDER BY calls DESC LIMIT 10" > "$PREFIX-pg.txt"
if has_service redis; then
  docker-compose exec -T redis redis-cli INFO stats > "$PREFIX-redis.txt"
fi
{
  echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "git: $(git describe --always --dirty)"
  echo "stage: $STAGE"
  echo "label: $LABEL"
  echo "TARGET: $TARGET"
  echo "REPLICAS: $REPLICAS"
  echo "app containers running: $(docker-compose ps -q app | wc -l | tr -d ' ')"
  echo "VUS: $VUS"
  echo "DURATION: $DURATION"
  echo "WARMUP: $WARMUP"
  echo "SEED_COUNT: $SEED_COUNT"
  echo "LOG_REQUESTS: $LOG_REQUESTS"
  echo "LOG_LEVEL: $LOG_LEVEL"
  echo "DURING_CMD: ${DURING_CMD:-}"
  echo
  colima list
} > "$PREFIX-env.txt"

echo "results: $PREFIX-*"
