# Stage 2: Redis read-through cache

## What changed

Commit `8059e5d` (Task 7) added the cache. This note measures it.

- `src/shortlink/cache.py`: `LinkCache`. The redirect route does `GET link:{code}`
  first; on a miss it queries Postgres and writes the result back (24h TTL, or
  less if the link expires sooner). Unknown codes get a 60s tombstone. Creating
  a link deletes `link:{code}` after the insert. Redis errors fall back to
  Postgres.
- A `redis` service in `compose.yaml`; `/health` also pings Redis.
- Nothing else changed in the app. The harness is the Stage 1 harness: it now
  also records `INFO stats` from Redis (`cache-redis.txt`) and the Redis
  container's CPU.

## Why

Stage 1 sent every redirect to Postgres. Reads are about 99% of the traffic and
the answer for a given code never changes, so a cache can in principle take
most of that load off the database. This stage checks how much it actually
takes off, and what that buys in throughput and latency.

## How to reproduce

```bash
docker-compose up -d postgres redis
scripts/loadtest.sh 2 cache
```

Same frozen parameters as Stage 1 (25 VUs, 60s measured after a 15s warm-up),
same seed (1,000,000 links, 0 expired), same logging (`LOG_REQUESTS=false`,
`LOG_LEVEL=warning`), same VM (colima, 4 CPUs, 6 GiB;
`docs/results/stage-2/cache-env.txt`). The run was at git `8059e5d`
(clean tree). Redis is cold at the start: the harness seeds new random codes
each run, and `CONFIG RESETSTAT` zeroes the counters but not the keys.

One extra file, `cache-redis-extra.txt`, holds `DBSIZE` and `INFO commandstats`.
The harness does not record those; I read them by hand after the run.

## Results

Stage 2 (`docs/results/stage-2/cache-k6.json`, `cache-pg.txt`, `cache-redis.txt`)
against Stage 1 (`docs/results/stage-1/baseline-*`). Measure window only
(60s after the warm-up), 25 VUs; RPS is `count / 60`, as in `stage-1.md`.

| Metric | Stage 1 | Stage 2 | Change |
|---|---|---|---|
| RPS | 7,053 (423,200 / 60s) | 6,736 (404,184 / 60s) | -4.5% |
| Latency p50 | 3.33 ms | 2.92 ms | -12.4% |
| Latency p95 | 4.77 ms | 6.29 ms | +31.8% |
| Latency p99 | 6.07 ms | 7.58 ms | +24.9% |
| Latency avg / max | 3.52 / 55.66 ms | 3.69 / 74.17 ms | avg +4.9% |
| Error rate (`http_req_failed`) | 0.00% (0 of 423,200) | 0.00% (0 of 404,184) | none |
| Checks passed | 100% | 100% | none |
| Redirect `SELECT` calls, whole run | 528,604 | 139,225 | -73.7% |
| Redirect `SELECT` calls per k6 request | 528,604 / 533,978 = 99.0% | 139,225 / 500,038 = 27.8% | |
| Create `INSERT` calls, whole run | 5,374 | 5,018 | |
| k6 requests, whole run | 533,978 | 500,038 | |
| Cache hit ratio | n/a | 71.9% (355,795 / 495,020) | |

Postgres counts include the 15s warm-up (`pg_stat_statements` is reset once,
before k6 starts), and the two runs sent different numbers of requests. The
"per k6 request" row is the fair comparison of the two call counts.

Container CPU during the measure window (`*-stats.txt`, three samples each):

| Container | Stage 1 CPU % | Stage 2 CPU % |
|---|---|---|
| app | 103.83 / 102.34 / 102.77 | 102.42 / 103.27 / 101.51 |
| postgres | 31.01 / 27.01 / 30.03 | 9.10 / 11.70 / 7.27 |
| redis | n/a | 9.17 / 9.52 / 9.22 |
| k6 | 41.77 / 136.90 / 41.19 | 32.95 / 32.76 / 30.41 |

## What the numbers say

- **The cache removed most Postgres reads, and did not make the service
  faster.** Redirect `SELECT` calls fell 73.7% (99.0% of requests to 27.8%),
  and Postgres CPU fell from about 30% of a core to about 9%. But RPS went
  from 7,053 to 6,736 (-4.5%). Stage 1 saw 6,590 vs 7,053 at identical
  settings (7% apart), so a 4.5% drop is within noise: the honest reading is
  "no measurable throughput change", not "slower" and certainly not "faster".
- **Why: the app is still the bottleneck.** The app container is at about
  102% CPU in all three samples, the same as Stage 1. Throughput of a
  saturated single worker is set by CPU per request: about 1 core / 7,053 =
  142 us in Stage 1, 1 core / 6,736 = 148 us now (both derived from the
  tables above). The likely reading: the 0.006 ms query taken off 72% of
  requests saved less than the Redis round trip and JSON handling that
  replaced it, plus the extra `GET` and `SET` on the 28% of requests that
  missed. That is an inference from the totals. The database was never the limit,
  which is what the Stage 1 note predicted ("expect a smaller gain than the call count suggests"). I did not
  profile the app, so the split of those 148 us between Redis client, JSON
  and the rest is not measured here.
- **k6 was not the bottleneck.** k6 used about 31-33% of a core, below Stage
  1's 41% (its 137% sample in Stage 1 did not recur). The app, not the load
  generator, is the one at a full core. The extra Redis load is also small:
  about 9% of a core.
- **Latency: p50 probably a little better; p95/p99 moved up but not
  distinguishably from noise.** Against the baseline, p50 fell 12.4% (3.33 to
  2.92 ms), p95 rose 31.8% and p99 24.9%. Stage 1 already shows how far two
  runs at identical settings spread (`baseline-k6.json` vs
  `docs/results/stage-1/tune-vus25-k6.json`, both 25 VUs): p50 3.33 vs 3.48
  ms, p95 4.77 vs 5.46 ms (+14%), p99 6.07 vs 8.02 ms (+32%). Against that
  second Stage 1 run, Stage 2 is p50 -16% (2.92 vs 3.48), p95 +15% (6.29 vs
  5.46) and p99 -5% (7.58 vs 8.02). So p99 sits inside Stage 1's own
  range (between its two runs), but p95 does not: 6.29 ms is above both
  Stage 1 runs, 15% over the higher one. With one run per stage the honest
  reading is: p50 is probably a little better (it is lower than both Stage 1
  runs), the p99 change cannot be told apart from noise, and the p95 rise is
  either a real shift or noise wider than two runs can show. A possible mechanism for a wider tail is that
  requests now come in two kinds, hits (one Redis `GET`) and misses (`GET` +
  Postgres + `SET`); I did not test it, for example by timing hits and misses
  separately, and the data above does not require it.
- **The hit ratio is set by the workload, not by the cache.** 71.9% looks low
  for "a cache". `cache-redis-extra.txt` shows 495,020 `GET`s (= hits +
  misses, exactly) and 139,225 `SET`s (one per miss). Nothing was evicted
  (`evicted_keys:0`) and the 24h TTL is longer than the run, so almost every miss
  was the first time that code was seen (16 tombstones expired mid-run:
  `expired_keys:16`). The script draws 1,000,000 codes with a
  log-uniform popularity, so there is a long tail of codes asked for once. A
  cache that starts empty misses once per distinct code, so the ratio is fixed
  by how many distinct codes 495,020 draws touch (139,225 here), not by the
  cache. Run longer and the ratio would climb; the 60s window plus 15s
  warm-up is mostly measuring the fill. Also: about 1% of reads (per the k6
  script) are random unknown codes, nearly all distinct, so they are misses
  that write a tombstone and are never hit again. Tombstone hits would count
  as `keyspace_hits` too; here they are too rare to matter.
- **Creates still cost one write each, plus a `DEL`.** `INSERT` calls: 5,018;
  Redis `DEL` calls: 5,018 (`cache-redis-extra.txt`), one per create.
- **The extra `RESET ALL`, `CLOSE ALL`, `pg_advisory_unlock_all()` and
  `UNLISTEN *` statements** fell with the redirect calls (144,243 each, vs
  533,958). They run once per borrowed pooled connection, so a cache hit
  that never touches Postgres avoids them. They sum to 139,225 + 5,018 =
  144,243 exactly.
- **Zero errors, 100% of checks passing**, and nothing above `info` in the app
  log. Redis reports `total_error_replies:24` in `cache-redis.txt`
  (`errorstat_ERR:count=24` in `cache-redis-extra.txt`). I did not identify
  the source. `failed_calls` is 0 for `GET`, `SET` and `DEL` in
  `cache-redis-extra.txt`, so none of those failed. The count equals the 24
  `hello` calls in `cache-redis-extra.txt`, but `hello` also shows
  `failed_calls=0`, so that match is not evidence of the source. It is not
  explained here.

## Surprises, stated plainly

1. The cache did not move RPS. A reader expecting "Redis made it 3x faster"
   will not find that in these files.
2. p95 and p99 moved up against the baseline (+31.8%, +24.9%). p99 stays
   inside Stage 1's own range (its two 25-VU runs were 6.07 and 8.02 ms);
   p95 is above both Stage 1 runs (4.77 and 5.46 ms), so two runs cannot
   say whether it is a real shift. Not a demonstrated regression, and not
   ruled out either.
3. The hit ratio is only 71.9%, and that is the cold-start ceiling for this
   workload, not a sign of a broken cache.

What this means for later stages: the app's one core is the limit, so the
next gain is more cores (Stage 4 replicas), not more caching. A cache pays off
in Postgres load (-73.7% calls, about -20 points of CPU), which matters when the
database, not the app, is the limit.
