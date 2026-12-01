# Stage 3: Counter-based code generation

## What changed

Commit `4e964d1` (Task 10) replaced random codes with codes derived from a
Redis counter. This note measures that change; the commit that contains it
also makes two harness fixes that the measurement needs.

- `src/shortlink/ids.py`: `IdAllocator` reserves a block of ids with one
  `INCRBY shortlink:id_counter 1000` and hands them out locally under an
  `asyncio.Lock`. `reconcile_counter` raises the counter to `max(id)` when it
  has fallen behind, and `create_link` calls `invalidate()` after a
  `links_pkey` collision so the next block reconciles first.
- `src/shortlink/codes.py`: `scramble` and `encode_base62` turn an id into the
  7-character code — an affine map over `[0, 62^7)`, then base62.
- `migrations/002_app_assigned_ids.sql`: `id` is app-assigned; the `bigserial`
  default and its sequence are gone.
- `scripts/collision_trend.py`: the collision arithmetic behind the table
  below.
- `scripts/loadtest.sh` deletes the app's `link:*` keys after seeding
  (`UNLINK`, driven by non-blocking `SCAN`; never `FLUSHDB`, which would also
  drop `shortlink:id_counter`). Seeding truncates the table and regenerates
  every code, so cache entries and tombstones from an earlier run are stale.
- `loadtest/redirect_mix.js` tags each request `kind: "create"` or
  `kind: "redirect"` and declares always-true thresholds on the tagged
  submetrics, so the summary export carries per-kind numbers. **The Stage 1
  and Stage 2 JSON files hold only the combined `http_req_duration`; they
  cannot be split retroactively.**

## Why

Stage 2 created a link by drawing a random 7-character code and inserting it.
That is correct — the UNIQUE constraint is the final arbiter — but as the
table fills, each insert is more likely to hit a taken code and retry. Stage 3
derives the code from an id instead, so a create knows its code before it
touches Postgres and never retries against the random population. The cost is
a new dependency: ids come from Redis, so a create needs Redis while a
redirect does not. This stage measures what that buys on the create path, and
shows what the random approach's retries would grow into.

## How to reproduce

```bash
docker-compose up -d postgres redis
scripts/loadtest.sh 3 counter
```

Same frozen parameters as Stages 1 and 2 (25 VUs, 60s measured after a 15s
warm-up), same seed (1,000,000 links, 0 expired), same logging
(`LOG_REQUESTS=false`, `LOG_LEVEL=warning`), same VM (colima, 4 CPUs, 6 GiB;
`counter-env.txt`). The run was at git `4e964d1-dirty` (clean tree apart from
this commit's harness and note changes). The laptop was on AC power and
charging with Low Power Mode off at run time (`counter-extra.txt` records
`pmset -g batt` and the AC-Power section of `pmset -g custom` before and
after), which is the power state Stages 1 and 2 ran in.

One extra file, `counter-extra.txt`, holds the power state, `INFO
commandstats`, the counter value and `max(id)`; the harness does not record
those. I read them by hand around the run.

Measurement hygiene: an earlier attempt at this run happened while the laptop
was on battery with Low Power Mode on, and it produced about half the
throughput and double the latency, with every container's CPU per request
roughly doubled — a host power-state effect, not a code change (the redirect
path is unchanged since Stage 2). Those files were replaced by the run below
and are not committed; the point of keeping this sentence is that a laptop
load test is only comparable when the host's power state matches, on top of
the same VM size.

## Results

Stage 3 (`counter-k6.json`, `counter-pg.txt`, `counter-redis.txt`) against
Stage 2 (`docs/results/stage-2/cache-*`). Measure window only (60s after the
warm-up), 25 VUs; RPS is `count / 60`, as in `stage-1.md`.

| Metric | Stage 2 | Stage 3 | Change |
|---|---|---|---|
| RPS | 6,736 (404,184 / 60s) | 6,784 (407,049 / 60s) | +0.7% |
| Latency p50 | 2.92 ms | 2.89 ms | -1.0% |
| Latency p95 | 6.29 ms | 6.28 ms | -0.2% |
| Latency p99 | 7.58 ms | 7.61 ms | +0.4% |
| Latency avg / max | 3.69 / 74.17 ms | 3.65 / 53.68 ms | avg -1.1% |
| Error rate (`http_req_failed`) | 0.00% (0 of 404,184) | 0.00% (0 of 407,049) | none |
| Checks passed | 100% | 100% | none |
| Redirect `SELECT` calls, whole run | 139,225 | 139,055 | |
| Redirect `SELECT` calls per k6 request | 139,225 / 500,038 = 27.8% | 139,055 / 502,006 = 27.7% | |
| Create `INSERT` calls, whole run | 5,018 | 5,089 | |
| k6 requests, whole run | 500,038 | 502,006 | |
| Cache hit ratio | 71.9% (355,795 / 495,020) | 72.0% (357,863 / 496,918) | |

The per-kind split exists only for Stage 3 (`counter-k6.json`; k6's own
`rate` for a submetric divides by the whole 75s, so the RPS column is
`count / 60`):

| Kind | Requests / 60s | RPS | p50 | p95 | p99 | avg / max | Errors |
|---|---|---|---|---|---|---|---|
| create | 4,141 | 69.0 | 7.57 ms | 8.78 ms | 11.49 ms | 7.71 / 27.57 ms | 0 |
| redirect | 402,908 | 6,715.1 | 2.89 ms | 6.19 ms | 7.01 ms | 3.62 / 53.68 ms | 0 |

Postgres counts include the 15s warm-up (`pg_stat_statements` is reset once,
before k6 starts), as in earlier stages.

Container CPU during the measure window (`counter-stats.txt`, three samples):

| Container | Stage 2 CPU % | Stage 3 CPU % |
|---|---|---|
| app | 102.42 / 103.27 / 101.51 | 102.83 / 103.82 / 102.96 |
| postgres | 9.10 / 11.70 / 7.27 | 11.14 / 8.43 / 9.31 |
| redis | 9.17 / 9.52 / 9.22 | 8.51 / 8.78 / 8.71 |
| k6 | 32.95 / 32.76 / 30.41 | 101.26 / 35.23 / 36.47 |

## What the numbers say

- **Nothing moved, and nothing should have: the app is still one saturated
  core and creates are 1% of the traffic.** The app container is at ~103% CPU
  in all three samples, as in Stages 1 and 2. At 6,784 RPS that is about
  1 core / 6,784 = 147 us of app CPU per request, against 148 us in Stage 2 —
  the same per-request cost. RPS is +0.7%, p50 -1.0%, p95 -0.2%, p99 +0.4%
  against Stage 2. Stage 1's two 25-VU runs were 7% apart (6,590 vs 7,053
  RPS), so every one of these changes is **within noise**; the honest reading
  is "no measurable change", not "faster" or "slower". That is expected: the
  redirect path is untouched, and the create path is ~1% of requests, so even
  a large create-path change could not move the combined numbers by more than
  the noise.
- **k6 was not the bottleneck, but watch the spike.** Its three samples are
  101.26%, 35.23% and 36.47%; the first (start of the measure window) is above
  the "under ~50% of one core" rule from `stage-1.md`, and Stage 1 saw the
  same kind of one-sample spike (136.90% in its baseline). The total of all
  four containers is about 220% of the VM's 400% at that sample, and RPS sits
  at Stage 2's level, so the load generator did not limit the run. VUS,
  DURATION and WARMUP are frozen and were not changed in response.
- **The per-kind split is the first create-latency measurement, and it cannot
  be compared with Stage 2.** A create's p50 is 7.57 ms against a redirect's
  2.89 ms — about 2.6x — with p95 8.78 vs 6.19 and p99 11.49 vs 7.01. Stage
  2's JSON has one combined `http_req_duration` and ~99% of its requests were
  redirects, so its p50 of 2.92 ms is a redirect number and no create latency
  can be recovered from it. There is therefore no Stage 2 create latency to
  compare these numbers to; this split is the baseline for Stage 4.
- **What a create costs is visible only on the database side, and it is
  unchanged.** `INSERT` mean execution time is 0.016 ms, exactly Stage 2's
  0.016 ms, on a table of 1,005,089 rows. The `INSERT`s and the cache `DEL`s
  both number 5,089, so every create wrote once and deleted one key.
  Why a create takes ~4.7 ms more than a redirect is not identified by these
  files: the SQL itself executes in 0.016 ms, and the remaining candidates are
  the write's commit/WAL flush, the JSON body and response, and the cache
  `DEL`. That list is an inference from the shape of the code, not a
  measurement — the k6 and `pg_stat_statements` files do not time the app's
  own awaits.
- **Zero retries, and at this table size random codes also needed none.**
  `counter-extra.txt` shows no `code_collision_retry` event in the whole run
  and no `id_counter_reconciled` warning (the counter was already above
  `max(id)` from the discarded attempt). `scripts/collision_trend.py` prints:

  | links | collision p | random attempts | counter attempts |
  |---|---|---|---|
  | 10M | 0.00% | 1.00 | 1.00 |
  | 1B | 0.03% | 1.00 | 1.00 |
  | 100B | 2.84% | 1.03 | 1.00 |
  | 1T | 28.40% | 1.40 | 1.00 |
  | 3T | 85.19% | 6.75 | 1.00 |

  At the 1M links this harness seeds, the collision probability is about
  0.00003%, so the expected attempts are 1.00 either way: Stage 2's 5,018
  `INSERT`s for ~5,000 creates are one per create too. The counter's saving is
  headroom, not a measured win — it becomes measurable as the code space
  fills, at 1.03 attempts for 100B links and 6.75 for 3T. The retry path
  itself is pinned by `test_collision_retries_then_503` and
  `test_pkey_collision_triggers_reconcile`.
- **Blocks are reserved once per 1,000 creates.** `counter-extra.txt`:
  `INCRBY` calls 6, `EVAL` (the lazy reconcile check) 1, `SET` 139,055 (one
  per cache miss), `DEL` 5,089 (one per create). After the run the counter is
  1,009,000 and `max(id)` is 1,008,089: 1,000,000 seeded rows, then creates
  took ids 1,003,001-1,008,089 from six blocks starting at the discarded
  run's 1,003,000. Six `INCRBY`s for 5,089 creates, and no per-create Redis
  round trip for the id.
- **The cache behaves as in Stage 2.** Hit ratio 72.0% against 71.9%;
  `GET` calls equal hits + misses exactly (496,918 = 357,863 + 139,055) and
  `SET` calls equal misses (139,055), so every miss was a first sighting
  written back. 10 tombstones expired during the run (`expired_keys:10`),
  nothing was evicted, and the ratio is still the cold-start fill of a
  workload whose codes are redrawn every run, not a property of the cache.
- **The pool-reset statements still track the database work.** `RESET ALL`,
  `CLOSE ALL`, `SELECT pg_advisory_unlock_all()` and `UNLISTEN *` each have
  144,145 calls = 139,055 redirect `SELECT`s + 5,089 `INSERT`s + the one
  `SELECT coalesce(max(id), 0)` from the reconcile. A cache hit that never
  borrows a connection avoids them, as in Stage 2.
- **Zero errors, 100% of checks passing.** 0 of 4,141 creates and 0 of
  402,908 redirects failed; all 201 / 302 / 404 checks passed; the app log has
  nothing above `info` for the whole run (`counter-extra.txt`). Redis reports
  `total_error_replies:24` in `counter-redis.txt`, the same count Stage 2 saw
  and could not explain; it is not attributed here either.

## Redis-down trade-off

The counter lives only in Redis. If Redis is unreachable, a create answers
503 as soon as it needs a new block — including the very first block — while
redirects keep working through the Stage 2 fallback. That is the accepted
trade of this design: ids must be unique, and asking Postgres for an id per
create would put back the write path Stage 1 showed was not the bottleneck.
The lazy reconcile is what keeps the app starting: it runs before the first
block, never in the lifespan. `test_create_503_when_redis_down` pins the 503
plus a working redirect, `test_redirect_works_when_redis_down` pins the
fallback, and `test_create_succeeds_when_redis_down` pins the narrower case
where only the cache's `DEL` fails (the allocator still has ids in its block,
so the create still returns 201). No load run exercised this — the harness
can run a `DURING_CMD` under load, but none was used here — so this is a
design and test claim, not a measured one.

## Not cryptographic

The affine scramble `(a*id + b) mod 62^7` is a bijection, so codes are unique
and sequential ids land far apart: consecutive ids produce
unrelated-looking codes, and nothing about a code reveals how many links
exist or in what order they were made. It is **not** encryption. Two known
(id, code) pairs are enough to solve for `a` and `b` and decode every other
code, so this hides ordering from casual inspection, not from an attacker who
can create two links. A keyed Feistel network over the id would be the
stronger alternative (spec §Stage 3); it was not needed to meet this stage's
goals.

## Surprises, stated plainly

1. The combined numbers did not move measurably (RPS +0.7%, all latency
   percentiles within ~1% of Stage 2, all within Stage 1's 7% run-to-run
   spread). A reader
   expecting a create-path win in the headline numbers will not find one, and
   should not: creates are 1% of the traffic.
2. The first create-latency split shows a create at ~2.6x a redirect. Expected
   in kind — a write costs more than a cached read — but this is the first
   time it is measured, and the files do not attribute the difference.
3. The collision table says the retry saving is zero at 1M links. The
   counter's benefit is at 100B+ links, where random codes start needing 1.03
   to 6.75 attempts and the counter still needs one.

What this means for later stages: creation no longer depends on luck or on a
database sequence, and each instance hands out a disjoint id block, so Stage 4
can add replicas without a coordination step per request. The cost to watch is
the Redis dependency on the create path (503 when Redis is down and a block
is needed), which is why the counter has AOF and a lazy reconcile.
