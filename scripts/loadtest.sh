#!/usr/bin/env bash
# Usage: scripts/loadtest.sh <stage> [label]
#
# Resets the world, runs k6 with fixed parameters and writes
# docs/results/stage-<stage>/<label>-{k6.json,pg.txt,redis.txt,env.txt,stats.txt},
# plus, when DURING_CMD is set, <label>-during.txt and <label>-postgres-log.txt.
#
# Env: TARGET (default http://nginx:8080; pass http://app:8000 to skip the
# proxy), REPLICAS (default 1, number of `app` containers behind nginx),
# HEALTH_URL (default http://localhost:8080/health), SEED_COUNT (default
# 1000000), SEED_EXPIRED (default 0: extra rows whose expires_at is already
# past; they are not in the codes file), VUS (25), DURATION (60s), WARMUP (15s):
# these three are frozen for all stages (why: docs/stages/stage-1.md); DURATION
# and WARMUP take whole seconds like 60s.
# DURING_CMD and DURING_DELAY (optional: run DURING_CMD DURING_DELAY seconds
# after k6 starts, e.g. to kill a replica or run cleanup under load).
# DURING_DELAY counts from k6's start and includes the warm-up: with the default
# WARMUP=15s and DURING_DELAY=20 the command fires 5s into the measured window.
# When DURING_CMD is set, the run also writes <label>-during.txt (WAL bytes and
# the expired-row count just before DURING_CMD, its output, its exit status, and
# the same measurements after the run), <label>-postgres-log.txt (postgres's log
# since k6 started, for `still waiting for` lock-wait lines) and, if the compose
# file has a `cleanup` service, <label>-cleanup-log.txt and <label>-cleanup.txt
# (the worker's log since k6 started, and the per-batch totals from it).
#
# Host requirements: docker-compose (with `logs --since`), uv, curl, and jq
# (jq sums the cleanup worker's batches when DURING_CMD is set).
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
SEED_EXPIRED="${SEED_EXPIRED:-0}"
DURING_DELAY="${DURING_DELAY:-0}"

cd "$(dirname "$0")/.."
RESULTS="docs/results/stage-${STAGE}"
mkdir -p "$RESULTS"
PREFIX="$RESULTS/$LABEL"

seconds() { echo "${1%s}"; }

# The service list is read once. Every `docker-compose config` is a CLI run, and
# a single one of them failing used to make one step (the Redis counter reset)
# skip silently while the rest of the run went ahead: the first batched run at
# Stage 5 shipped the previous run's Redis counters for exactly that reason.
SERVICE_LIST="$(docker-compose config --services)"
has_service() { grep -qx "$1" <<<"$SERVICE_LIST"; }
psql_shortlink() { docker-compose exec -T postgres psql -U shortlink -d shortlink "$@"; }
wal_bytes() { psql_shortlink -tAc "SELECT wal_bytes FROM pg_stat_wal"; }
expired_rows() { psql_shortlink -tAc "SELECT count(*) FROM links WHERE expires_at < now()"; }

# 1. Infrastructure
SERVICES=(postgres)
has_service redis && SERVICES+=(redis)
docker-compose up -d "${SERVICES[@]}"

# 2. Schema. Build first: `run` and `up` reuse an existing image, so without
# this a later stage would load-test a stale one. The cleanup worker has its own
# service, built from the same Dockerfile under its own image tag, so a run that
# starts it (DURING_CMD) would otherwise start whatever image an earlier task
# left behind.
docker-compose build app
has_service cleanup && docker-compose build cleanup
docker-compose run --rm app python -m shortlink.migrate

# 2a. Stop the cleanup worker before seeding, when the compose file has one. A
# worker running through the seed would delete the seeded expired rows before
# the run starts; a run that measures expiry deletes needs them still there.
# The worker handles SIGTERM, so this takes well under a second (Stage 5's runs
# predate the handler and waited ~10s for compose's stop timeout).
if has_service cleanup; then
  docker-compose stop cleanup >/dev/null
fi

# 3. Same seed every run (from the host, into the `shortlink` DB)
uv run python scripts/seed.py --count "$SEED_COUNT" --expired "$SEED_EXPIRED" \
  --codes-out loadtest/data/codes.txt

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
# Retried: every replica can answer on its own while nginx still has to accept
# the connection, and one shot here has no second chance to catch that.
upstream_ok=0
for _ in $(seq 1 10); do
  if curl -fs "$HEALTH_URL" >/dev/null 2>&1; then
    upstream_ok=1
    break
  fi
  sleep 1
done
if [[ "$upstream_ok" -ne 1 ]]; then
  echo "$HEALTH_URL never answered after wait_for_replicas" >&2
  exit 1
fi

# 5. Reset counters. The Redis reset is checked, not assumed: a reset that does
# not take effect leaves an earlier run's counters in this run's *-redis.txt,
# which is not visible from the numbers themselves.
psql_shortlink -c "SELECT pg_stat_statements_reset()" >/dev/null
if has_service redis; then
  docker-compose exec -T redis redis-cli CONFIG RESETSTAT >/dev/null
  hits="$(docker-compose exec -T redis redis-cli --raw INFO stats \
    | grep '^keyspace_hits:' | cut -d: -f2 | tr -d '\r')"
  if [[ "$hits" != "0" ]]; then
    echo "redis CONFIG RESETSTAT did not take effect (keyspace_hits=$hits)" >&2
    exit 1
  fi
fi

# 6. Load. Background jobs: sample container CPU mid-measure, optional DURING_CMD.
WARMUP_S=$(seconds "$WARMUP")
DURATION_S=$(seconds "$DURATION")
PROJECT="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' \
  "$(docker-compose ps -q postgres)")"
RUN_START="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
: > "$PREFIX-stats.txt"

STATS_PID=""
DURING_PID=""
stats_status=""
during_status=""
# If the script exits early (k6 fails, Ctrl-C) the jobs below must not keep
# writing into the result files. Killing a job's subshell is enough: its command
# only starts after the `sleep`, so a killed subshell never runs DURING_CMD.
kill_background_jobs() {
  local pid
  for pid in "$STATS_PID" "$DURING_PID"; do
    if [[ -n "$pid" ]]; then
      # Under `set -e` a failed kill (job already gone) would end the trap
      # before the next job is killed.
      kill "$pid" 2>/dev/null || true
    fi
  done
  return 0
}
trap kill_background_jobs EXIT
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
if [[ -n "${DURING_CMD:-}" ]]; then
  : > "$PREFIX-during.txt"
  (
    sleep "$DURING_DELAY"
    {
      echo "--- $DURING_DELAY s after k6 started, at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
      echo "expired rows: $(expired_rows)"
      echo "wal_bytes: $(wal_bytes)"
      echo "--- DURING_CMD: $DURING_CMD"
    } >> "$PREFIX-during.txt"
    # A failing DURING_CMD is a result to record (its status goes to env.txt),
    # never a reason to lose the run's other files.
    if bash -c "$DURING_CMD" >> "$PREFIX-during.txt" 2>&1; then
      during_status=0
    else
      during_status=$?
    fi
    echo "--- DURING_CMD exited with status $during_status at $(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      >> "$PREFIX-during.txt"
    exit "$during_status"
  ) &
  DURING_PID=$!
fi

docker-compose run --rm k6 run \
  --summary-export "/results/stage-${STAGE}/${LABEL}-k6.json" \
  -e TARGET="$TARGET" -e VUS="$VUS" -e DURATION="$DURATION" -e WARMUP="$WARMUP" \
  /loadtest/redirect_mix.js

# `docker stats` exits 1 when a container it was given exits during the call
# (the k6 container does, at the end of the window, and it prints nothing).
# Record that rather than lose every file below it: the sample is simply
# missing from <label>-stats.txt.
if wait "$STATS_PID"; then
  stats_status=0
else
  stats_status=$?
fi
STATS_PID=""
if [[ -n "$DURING_PID" ]]; then
  if wait "$DURING_PID"; then
    during_status=0
  else
    during_status=$?
  fi
  DURING_PID=""
fi

# 7. Evidence
psql_shortlink -c "SELECT calls, round(mean_exec_time::numeric, 3) AS mean_exec_ms, query
  FROM pg_stat_statements
  WHERE dbid = (SELECT oid FROM pg_database WHERE datname = 'shortlink')
  ORDER BY calls DESC LIMIT 10" > "$PREFIX-pg.txt"
if has_service redis; then
  docker-compose exec -T redis redis-cli INFO stats > "$PREFIX-redis.txt"
fi
if [[ -n "${DURING_CMD:-}" ]]; then
  # This run's slice of the postgres log only: `--since` is k6's start, so
  # nothing an earlier run logged is counted. It still includes the warm-up.
  docker-compose logs --no-color --since "$RUN_START" postgres > "$PREFIX-postgres-log.txt" 2>&1 || true
  lock_waits="$(grep -c 'still waiting for' "$PREFIX-postgres-log.txt" || true)"
  {
    echo "--- after the run, at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "expired rows: $(expired_rows)"
    echo "wal_bytes: $(wal_bytes)"
    echo "still waiting for lines since k6 started: ${lock_waits:-0}"
  } >> "$PREFIX-during.txt"
  if has_service cleanup; then
    docker-compose logs --no-color --since "$RUN_START" cleanup > "$PREFIX-cleanup-log.txt" 2>&1 || true
    # The worker logs one cleanup_batch per batch; this is their sum, so the
    # delete cost is one file, not 2,000 log lines the reader must add up. The
    # raw lines stay in <label>-cleanup-log.txt.
    {
      sed -n 's/^[^{]*//p' "$PREFIX-cleanup-log.txt" \
        | grep -F '"event":"cleanup_batch"' || true
    } | jq -s '{batches: length,
               deleted: (map(.deleted) | add),
               duration_ms: (map(.duration_ms) | add),
               first_ts: (map(.ts) | min),
               last_ts: (map(.ts) | max)}' > "$PREFIX-cleanup.txt"
  fi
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
  echo "SEED_EXPIRED: $SEED_EXPIRED"
  echo "LOG_REQUESTS: $LOG_REQUESTS"
  echo "LOG_LEVEL: $LOG_LEVEL"
  echo "DURING_CMD: ${DURING_CMD:-}"
  echo "DURING_DELAY: $DURING_DELAY"
  echo "DURING_EXIT: $during_status"
  echo "STATS_EXIT: $stats_status"
  echo
  colima list
} > "$PREFIX-env.txt"

echo "results: $PREFIX-*"
