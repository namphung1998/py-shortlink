# py-shortlink: Design

Date: 2026-11-30
Status: Draft, awaiting approval

## Intent

A URL-shortening service in Python, built **for learning** how such a service
handles scale. It is built in **stages**. Each stage adds one scale technique
and **measures what that technique buys** with a before/after load test on the
same machine. The point is to *see* the effect of each idea (cache hit rates,
database load dropping, throughput rising with replicas), not just to read that
it should happen.

The finished repo should let its owner walk through each stage, explain why it
exists, and show the numbers that justify it.

## Functional requirements (from the owner)

1. Submit a long URL and receive a shortened URL.
2. Optionally specify a custom alias (e.g. `short.ly/my-custom-alias`).
3. Optionally specify an expiration date.
4. Visiting the short URL redirects to the original URL.

## Goals

- All four functional requirements working and tested from Stage 1 onward.
- Each scale technique isolated in its own stage, so each one is easy to
  understand on its own.
- Every stage produces a written note: what changed, why, and the
  measured before/after results.
- The whole system runs on one laptop with `docker compose`.

## Non-goals

- Real production deployment, cloud infrastructure, or Kubernetes.
- Authentication, user accounts, link ownership.
- Editing or deleting links through the API.
- Click analytics or counting.
- Rate limiting or abuse/malware URL screening.
- Meeting the "1B links / 100M daily users" figures for real. Those are design
  targets that inform choices, not numbers we reproduce.

## Anti-goals (would make this a failure even if it works)

- **Unmeasured claims.** A stage that adds a technique without showing its
  effect in numbers misses the point of the project.
- **Opaque layers.** Abstractions (ORMs, frameworks-on-frameworks) that hide
  the queries or cache calls being measured.
- **Benchmarking the benchmark.** Load tests whose bottleneck is the load
  generator or the redirect target rather than the service.
- **Stages that blur together.** A stage that changes several things at once,
  so its results can't be attributed.

## Constraints

- Single laptop (macOS, Apple Silicon). The load generator and the system share
  CPU, so **absolute numbers are meaningless; only same-machine before/after
  comparisons count.**
- System Python is 3.9.6. The project uses **Python 3.13 managed by `uv`**.
- Docker is required (Compose for Postgres, Redis, nginx, app replicas, k6).

## Approaches considered

**How the learning is structured** (decided by the owner):

| Approach | Trade-off |
|---|---|
| A. Build the finished system; owner studies it | Fastest to a complete result, but learning is by reading only. |
| **B. Staged build, measured per stage** (chosen) | Each idea is small and its effect is visible in numbers. More total work than A. |
| C. Owner writes code against per-stage specs and tests | Most hands-on, slowest. Same stages could be reused later. |

The owner chose **B**.

**Stack** (proposed by the assistant, approved by the owner):

| Choice | Picked | Alternatives and why not |
|---|---|---|
| Web framework | **FastAPI (async)** | Flask/gunicorn (sync) is simpler but hides the I/O-bound concurrency behavior worth learning. |
| Storage | **Postgres** | SQLite can't be shared by multiple app replicas (Stage 4). |
| Cache / counter | **Redis** | Memcached has no atomic `INCRBY` for the Stage 3 counter. |
| Load balancer | **nginx** | Traefik/HAProxy work too; nginx is the most commonly seen. |
| Orchestration | **Docker Compose** | Kubernetes would mostly teach Kubernetes. |
| Load testing | **k6** | Locust keeps everything in Python, but a Python load generator saturates laptop CPU before the service does (anti-goal: benchmarking the benchmark). |

## Architecture by end of Stage 5

```
            k6 (load)        browser / curl
                 \              /
                  v            v
                 nginx :8080 (round-robin)
                 /     |      \
              app     app     app      (FastAPI, stateless, N replicas)
               |  \    |    /  |
               |   Redis       |       cache (link:{code}) + ID counter
               |               |
               +---- Postgres -+       source of truth
                        ^
                        |
                  cleanup worker       batched expiry deletes + cache eviction
```

## API

### `POST /api/urls`

Request body (JSON):

```json
{ "url": "https://example.com/some/long/path",
  "alias": "my-custom-alias",          // optional
  "expires_at": "2026-12-31T00:00:00Z" // optional, ISO-8601
}
```

Responses:

- `201 Created`: `{ "code": "...", "short_url": "http://localhost:8080/...", "url": "...", "expires_at": "..." | null }`
- `409 Conflict`: alias already in use.
- `422 Unprocessable Entity`: validation failure (see rules).

Validation rules:

- `url`: absolute `http` or `https` URL, at most 2048 characters.
- `alias`: matches `^[A-Za-z0-9_-]{6,7}$` (6 or 7 characters, set by the owner).
  It must not be a reserved word: `health`, `metrics`. Compare
  case-insensitively. Other routes (`api`, `docs`, `redoc`, `openapi.json`)
  can't clash because the length rule already rules them out. Aliases
  themselves are case-sensitive.
- `expires_at`: timezone-aware and in the future. A naive timestamp is rejected
  with 422, not guessed. Stored in UTC.

The same long URL submitted twice yields **two different codes**. There is no
deduplication, because two submissions may differ in alias or expiry.

### `GET /{code}`

- `302 Found` with `Location: <long url>` if the link exists and hasn't expired.
- `404 Not Found` if the link doesn't exist.
- `410 Gone` if the link has expired but hasn't been cleaned up yet. After
  cleanup it returns 404.

**Why 302, not 301:** browsers cache 301s indefinitely. That would break
expiration (a cached 301 keeps redirecting after expiry) and send load tests
around the server.

### `GET /health`

Returns `200` once Postgres (and Redis, from Stage 2 on) are reachable.
Compose healthchecks and the load-test script use it.

## Data model (Postgres)

```sql
CREATE TABLE links (
    id          BIGINT PRIMARY KEY,          -- bigserial in Stage 1; app-assigned from Stage 3
    code        TEXT NOT NULL UNIQUE,        -- generated code OR custom alias (one namespace)
    long_url    TEXT NOT NULL,
    is_custom   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NULL
);
CREATE INDEX links_expires_at_idx ON links (expires_at) WHERE expires_at IS NOT NULL;
```

Generated codes and custom aliases share **one `code` column with one UNIQUE
constraint**. The database is the final arbiter of collisions in every stage.

Extension: `pg_stat_statements` is enabled for measurement.

## Stages

Each stage is one commit, tagged `stage-1` … `stage-5`, with a note at
`docs/stages/stage-N.md` containing: what changed, why, how to reproduce the
measurement, and the before/after results table.

### Stage 1: Baseline

- One FastAPI app instance, Postgres, no cache. No nginx yet: the app listens
  on `:8080` directly.
- All four functional requirements, the API above, and the validation rules.
- **Code generation: random.** 7 characters drawn uniformly from base62
  (`0-9A-Za-z`) using `secrets`. Insert, and on a UNIQUE violation retry with a
  fresh code, up to 5 attempts, then 503. 62^7 ≈ 3.5 trillion codes.
- **Custom alias:** insert directly. A UNIQUE violation returns 409. There is
  no check-then-insert, because that would race.
- **Expiry on read:** the redirect query returns `expires_at`, and the app
  compares it to the current UTC time to choose 302 or 410.
- Tests (see Testing) and the load-test harness (see Measurement). The Stage 1
  measurement is the baseline for every later comparison.

### Stage 2: Redis read-through cache

- Redirect path: `GET link:{code}` from Redis. On a hit, use it. On a miss,
  query Postgres and write to Redis.
- Cached value: long URL plus `expires_at`, in a compact format such as JSON.
  Even on a cache hit the app **re-checks `expires_at`**, so a hit never
  serves an expired link.
- TTL = `min(24h, expires_at − now)`. Links without expiry get 24h.
- **Negative caching:** unknown codes are cached as a tombstone for 60s, so
  scans for nonexistent codes don't hammer Postgres. Creating a link
  **deletes `link:{code}`** after the insert commits, so a tombstone can't
  hide a newly created alias.
- **Redis failure:** cache errors are logged, and the request falls back to
  Postgres. Redirects keep working without the cache.
- Measure: Postgres query count on the redirect path, cache hit ratio
  (Redis `INFO stats`), and redirect latency p50/p95/p99, all against Stage 1.

### Stage 3: Counter-based code generation

- Each app instance reserves a **block of IDs** with `INCRBY shortlink:id_counter 1000`
  and hands them out locally (an `asyncio.Lock` protects the in-process block).
  When the block runs out, it reserves another.
- `id` → **scramble** → **base62**, left-padded to 7 characters. The scramble is
  a reversible bijection over `[0, 62^7)` so sequential IDs don't produce
  guessable sequential codes. Use an affine map
  `(a·id + b) mod 62^7` with `a` coprime to 62^7 (not divisible by 2 or 31).
  The design note must say plainly that this **hides ordering but is not
  cryptographic**. A Feistel cipher would be the stronger alternative.
- The `id` column becomes app-assigned: the counter value, not `bigserial`.
- **Collision with a custom alias:** a generated code can equal an existing
  7-character alias. The UNIQUE constraint catches this, and the app takes the
  next ID. It's rare and correct. It also shows why the database stays the
  final arbiter.
- **Counter durability:** if Redis loses the counter, it would reissue IDs.
  Before an instance reserves its first block, and again after any
  primary-key collision, it checks the counter: if the counter is below
  `max(id)` in Postgres, raise it to `max(id)` atomically (small Lua script,
  compare-and-set). The check runs lazily, not at startup, so an instance
  still starts and serves redirects while Redis is down. Redis runs with
  AOF (`appendfsync everysec`). Any leftover duplicates are caught by the
  UNIQUE constraint.
- **Redis down:** creates fail with 503 once the local block runs out.
  Redirects still work (Stage 2 fallback). This is an accepted trade-off and
  goes in the note.
- Measure: create-path latency and retries, compared with Stage 2. Also show
  how the random approach's collision retries grow as the table fills: a small
  script or calculation at, say, 10M / 1B / 100B links. Use whichever is
  clearer; the note must show the trend.

### Stage 4: Horizontal scaling

- Add nginx on `:8080`, round-robin to `app` replicas. The replica count comes
  from `docker compose up --scale app=N`.
- One uvicorn worker per container, so "replicas" maps cleanly to processes.
- Size each instance's Postgres connection pool so that N replicas × pool
  stays under Postgres `max_connections`. Document the numbers.
- Nothing per-instance may affect correctness. Each instance's ID block is
  disjoint by construction, which is the point.
- Measure: throughput and latency at N = 1, 2, 4 (adjust to what the laptop
  sustains). Note where scaling flattens and why (CPU shared with k6,
  Postgres, Redis).

### Stage 5: Expiry cleanup

- A separate `cleanup` service in Compose: built from the same Dockerfile
  (its own image tag), different entrypoint.
  It loops every 30s:

  ```sql
  DELETE FROM links
  WHERE id IN (
      SELECT id FROM links
      WHERE expires_at < now()
      ORDER BY expires_at
      LIMIT 1000
      FOR UPDATE SKIP LOCKED)
  RETURNING code;
  ```

  Then it `DEL`s the returned codes' cache keys. It repeats while batches come
  back full and sleeps when they don't.
- `SKIP LOCKED` makes running two cleanup workers safe.
- Correctness never depends on cleanup. Reads already check `expires_at`, so
  cleanup only reclaims space and frees aliases.
- **An expired alias stays reserved until cleanup deletes it.** Creating it
  before then returns 409. This keeps creation simple.
- Measure: seed a large batch of already-expired links. Compare one big
  `DELETE` with batched cleanup, looking at redirect p99 during the delete and
  lock waits. This shows why the batching exists.

## Measurement

- **k6** runs as a Compose service (`grafana/k6` image) on the same Docker
  network, so it doesn't need a local install.
- **k6 must not follow redirects** (`redirects: 0`). The 302 itself is the
  measured response. Following it would load-test whatever site the long URL
  points to.
- **Seed data:** a seed script inserts a fixed dataset, default 1M links,
  configurable, via `COPY` for speed. The same seed is reused across stages.
- **Traffic shape:** redirect-heavy mix, about 100 reads per write. Redirect
  targets follow a **skewed (Zipf-like) popularity distribution**, because cache
  effectiveness depends on hot keys, and uniform access would understate it.
  Include a small share of unknown codes (about 1%) so negative caching has
  something to do.
- **Recorded per run:** RPS, p50/p95/p99 latency, error rate (k6 summary);
  Postgres calls per statement (`pg_stat_statements`, reset before each run);
  Redis hit/miss counts (from Stage 2).
- A script (`make loadtest` or `scripts/loadtest.sh`) resets stats, runs k6
  with fixed parameters, and writes a results file to `docs/results/stage-N/`.
- Before every run: same seed, warm-up period excluded from results, Docker
  resource limits unchanged.

## Testing

- `pytest` with `httpx.AsyncClient` against the app, using **real Postgres and
  Redis** from Compose (not mocks: the behavior under test lives in them).
- Unit tests for pure pieces: base62 encode/decode, the scramble bijection
  (round-trip, and no collisions over a sample range), and validation rules.
- Behavior tests per requirement: create, alias, alias conflict (409),
  reserved alias, expiry (302 before, 410 after), unknown (404), naive
  timestamp rejected, 302 not 301.
- Concurrency tests: many concurrent creates with the same alias give exactly
  one 201 and the rest 409. From Stage 3, concurrent generated creates are all
  unique.
- Each stage's commit keeps every earlier test passing.

## Logging

Every process (`app`, `cleanup`, scripts) logs the same way, so the logs from
all containers can be read together with `docker compose logs | jq`.

**Format:** one JSON object per line on stdout. No log files, no
human-readable mode: use `jq` to read the logs. Implemented with stdlib
`logging` and a small JSON formatter in `src/shortlink/logging.py`. No extra
dependency. Configured once at startup through `configure_logging()`.
uvicorn's and asyncpg's loggers go through the same formatter. uvicorn's own
access log is turned off, because the app writes its own request log.

**Fields on every line, in this order:**

| Field | Example | Notes |
|---|---|---|
| `ts` | `"2026-11-30T15:41:02.123Z"` | UTC, RFC 3339, milliseconds |
| `level` | `"info"` | lowercase: `debug`, `info`, `warning`, `error` |
| `event` | `"link_created"` | snake_case name from the table below; a fixed name, not a sentence |
| `service` | `"app"` | `app`, `cleanup`, or the script name |
| `instance` | `"3f2a9c1d7b0e"` | hostname (the container ID); shows round-robin in Stage 4 |
| `logger` | `"shortlink.redirect"` | Python logger name |

After these come the event's own fields, flat with no nesting, also snake_case.
Durations are `duration_ms` (a float). Exceptions add `exc_type` and
`exc` (the traceback as one string).

Example:

```json
{"ts":"2026-11-30T15:41:02.123Z","level":"info","event":"http_request","service":"app","instance":"3f2a9c1d7b0e","logger":"shortlink.http","request_id":"b1c4e0d2a9f84e1f","method":"GET","path":"/aZ3kQ9x","status":302,"duration_ms":1.84}
```

**Levels:**

- `debug`: per-request internals (cache hit or miss, block reservations).
  Off by default.
- `info`: startup and shutdown, request log lines, links created, cleanup
  batches.
- `warning`: degraded but still working. Redis unavailable so the request
  fell back to Postgres, a code-collision retry, counter reconcile raised the
  counter.
- `error`: a request failed because of a server-side fault (5xx), or an
  unexpected exception.

**Event names** (add new ones in the same style and list them here):

| Event | Level | Extra fields |
|---|---|---|
| `startup` / `shutdown` | info | `version` |
| `http_request` | info | `request_id`, `method`, `path`, `status`, `duration_ms` |
| `link_created` | info | `request_id`, `code`, `is_custom`, `has_expiry` |
| `alias_conflict` | info | `request_id`, `code` |
| `code_collision_retry` | warning | `request_id`, `attempt` |
| `cache_hit` / `cache_miss` | debug | `request_id`, `code` |
| `cache_unavailable` | warning | `request_id`, `op`, `exc_type` |
| `id_block_reserved` | debug | `block_start`, `block_size` |
| `id_counter_reconciled` | warning | `old_value`, `new_value` |
| `cleanup_batch` | info | `deleted`, `duration_ms` |
| `cleanup_failed` | error | `exc_type`, `exc` |
| `migration_applied` | info | `filename` |
| `seed_complete` | info | `rows`, `expired`, `duration_ms` |
| `unhandled_error` | error | `request_id`, `exc_type`, `exc` |
| `health_db_unavailable` | error | `request_id`, `exc_type`, `exc` |

**Request IDs:** use the incoming `X-Request-ID` header if there is one. nginx
sets it from Stage 4 on. Otherwise generate 16 hex characters. Return it in
the `X-Request-ID` response header and put it on every log line written while
handling that request (through a `contextvars.ContextVar`, not by passing it
around).

**Never log long URLs.** They can contain tokens and personal data. Log the
`code` instead.

**Configuration:** `LOG_LEVEL` (default `info`) and `LOG_REQUESTS` (default
`true`). The load-test script sets `LOG_REQUESTS=false` and
`LOG_LEVEL=warning`, so writing log lines doesn't use up the CPU being
measured. That keeps load tests from measuring the logging instead of the
service. Record both values in each stage note.

## Project layout and conventions (assistant's calls)

- `uv`-managed project, `pyproject.toml`, `src/shortlink/` package.
- **asyncpg with plain SQL**, no ORM, so queries match what
  `pg_stat_statements` shows (anti-goal: opaque layers).
- **Plain SQL migration files**, applied in order by a small startup script
  that records applied files. Alembic is extra surface with no learning
  payoff here.
- Configuration through environment variables: `DATABASE_URL`, `REDIS_URL`,
  `BASE_URL` (default `http://localhost:8080`), pool sizes, cache TTLs.
- `ruff` for lint and format.

## Calls made by the assistant (owner may override)

1. No deduplication of identical long URLs.
2. Alias rules: `[A-Za-z0-9_-]`, case-sensitive, reserved words `health`
   and `metrics`. (The 6–7 character length was set by the owner.)
3. Naive `expires_at` rejected rather than assumed UTC.
4. Expired-but-uncleaned links return 410. After cleanup they return 404.
5. An expired alias stays reserved until cleanup removes it.
6. Negative caching for 60s, with cache delete on create.
7. Affine scramble (simple, explainable, not cryptographic) rather than Feistel.
8. Counter durability through AOF plus a lazy reconcile against `max(id)`
   (before the first block and after a pkey collision, not at startup).
9. asyncpg plus plain SQL. Plain SQL migrations instead of Alembic.
10. Load test: 1M seeded links, about 100:1 read/write, Zipf-like popularity,
    about 1% unknown codes.
11. Logging: JSON lines on stdout with fixed fields and event names, request
    IDs, no long URLs in logs, and request logging turned off during load
    tests.

## Left to the builder

- Exact module structure inside `src/shortlink/`.
- k6 script details: virtual user counts, durations, ramp shape. Pick values
  the laptop sustains without k6 itself saturating, and keep them fixed
  across stages.
- Exact pool sizes, Docker resource limits, and the Zipf exponent. Record
  them in the stage notes.
- The affine constants `a` and `b`, as long as `a` is coprime to 62^7.
