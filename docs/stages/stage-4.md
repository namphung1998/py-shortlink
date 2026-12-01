# Stage 4: Horizontal scaling

## What changed

The commit tagged `stage-4` (Task 12) puts nginx in front of the app and lets
the app be scaled to several containers.

- `docker/nginx/nginx.conf`: `upstream app { server app:8000; keepalive 64; }`,
  listening on 8080, proxying with `proxy_http_version 1.1` and
  `proxy_set_header Connection ""` (the pair that keeps the upstream keepalive
  pool in use), plus `Host` and `X-Request-ID $request_id`. `access_log off`,
  because the load runs turn the app's own request log off for the same
  reason.
- `compose.yaml`: a new `nginx` service (`nginx:1.27`, `8080:8080`, mount of the
  config, `depends_on: app`), and `app` loses its `ports` — compose will not
  scale a service to N replicas while it holds a fixed host port. 8080 is still
  the public port; it is nginx's now.
- `scripts/loadtest.sh`: `REPLICAS` (default 1) and a `TARGET` default of
  `http://nginx:8080`; it scales `app` to `$REPLICAS`, then recreates nginx,
  then waits until *every* replica answers `/health`, then loads. `env.txt` now
  records `REPLICAS` and the number of running app containers.
- No application code changed. The redirect path, the cache, the id allocator
  and the logging are Stage 3's.

## Why

One uvicorn worker per container was a saturated core in Stages 1-3: the app
container sat at ~102% CPU and 6,784 RPS. The cheap way to use the other cores
is more containers of the same image behind a proxy. That is only sound because
nothing per-instance is shared state:

- ids come from `INCRBY` blocks in Redis (`IdAllocator`), so replicas hand out
  disjoint ranges by construction — Stage 3's payoff;
- the cache and the counter live in Redis, not in the process;
- Postgres is the source of truth, and migrations take a session advisory lock
  so concurrent startups serialise instead of racing;
- the app keeps no local files and no in-memory registry.

The new thing to get wrong is the proxy itself: nginx resolves `app` to a list
of IPs when it loads its config and never again, so the order (scale, then
recreate nginx) matters, and a single health check through the proxy only ever
reaches one replica.

## How to reproduce

```bash
docker-compose up -d postgres redis
REPLICAS=1 scripts/loadtest.sh 4 n1
REPLICAS=2 scripts/loadtest.sh 4 n2
REPLICAS=4 scripts/loadtest.sh 4 n4
TARGET=http://app:8000 REPLICAS=1 scripts/loadtest.sh 4 direct-n1
```

The fourth run is the same configuration as the first with the proxy taken out
of the path: k6 runs on the compose network, so it reaches a replica at
`app:8000` directly.

Frozen as in every stage: 25 VUs, 60 s measured after a 15 s warm-up, seed of
1,000,000 links and 0 expired, `LOG_REQUESTS=false`, `LOG_LEVEL=warning`, one
uvicorn worker per container. Same VM as Stages 1-3: colima, 4 CPUs, 6 GiB
(`*-env.txt`). VUS was not retuned even when k6 turned out to be expensive at
N=4.

The runs were at git `615bced-dirty`: Stage 3's commit plus this task's nginx
config, compose and harness changes (the commit that contains this note is the
one after). The laptop was on AC power with Low Power Mode off before each run
and after the last one (`power-and-pool-hand-recorded.txt`), as in Stages 1-3.

Two harness details worth knowing before re-running:

- `docker-compose up -d --force-recreate nginx` on its own is wrong: `app` is a
  dependency of `nginx`, compose applies the file's desired count to it, and the
  four replicas are reduced to one. The script passes `--no-deps`, which is what
  keeps the scale-up.
- The health wait asks each container directly
  (`docker exec <id> python -c "urllib.request.urlopen('http://127.0.0.1:8000/health')"`,
  the image has no curl) and only then curls `http://localhost:8080/health`
  through nginx, so it checks both that all N replicas are up and that the proxy
  path works.

## Results

All four runs: 0 failed requests, 100% of checks passing. RPS is `count / 60`
for the measure window only, as in `stage-1.md` (k6's own `rate` divides by the
whole 75 s). Numbers below are from `n1-k6.json`, `n2-k6.json`, `n4-k6.json`
and `direct-n1-k6.json`; latency in ms. `REPLICAS` and the number of app
containers running are in each `*-env.txt` (`n4-env.txt`: `REPLICAS: 4`,
`app containers running: 4`).

### RPS and latency vs N

| Run | Target | Replicas | Requests / 60 s | RPS | RPS / replica | p50 | p95 | p99 | avg / max | Errors |
|---|---|---|---|---|---|---|---|---|---|---|
| direct-n1 | `app:8000` | 1 | 346,651 | 5,777.5 | 5,777.5 | 3.24 | 7.85 | 11.91 | 4.29 / 97.92 | 0 |
| n1 | `nginx:8080` | 1 | 348,364 | 5,806.1 | 5,806.1 | 3.21 | 7.57 | 11.26 | 4.27 / 75.53 | 0 |
| n2 | `nginx:8080` | 2 | 443,860 | 7,397.7 | 3,698.8 | 2.37 | 8.00 | 16.70 | 3.31 / 129.59 | 0 |
| n4 | `nginx:8080` | 4 | 530,703 | 8,845.1 | 2,211.3 | 1.90 | 7.35 | 15.00 | 2.74 / 112.70 | 0 |

Scaling the app did not scale throughput: n1 → n2 is +27.4%, n2 → n4 is +19.6%,
n1 → n4 is +52.3%, where four replicas would be +300% if each replica kept its
n1 rate. Both jumps are far outside Stage 1's ~7% run-to-run spread, so they are
real changes, not noise. Why they are so much smaller than the replica count is
in "Where scaling flattens" below.

p50 falls with N — 3.21, 2.37, 1.90 — and that is the expected side effect of
the same 25 VUs being spread over more processes, not a faster per-request path:
each replica has fewer requests queued behind it. p99 does not follow a trend
(11.26, 16.70, 15.00): one run per N and no repeats in this session, so the tail
differences between N are not interpreted here, in either direction.

### Per-kind split

The create/redirect split exists from Stage 3 on. Stage 3's create p50 (7.57 ms)
is the only earlier per-kind number.

| Kind | Run | Requests / 60 s | RPS | p50 | p95 | p99 | avg / max |
|---|---|---|---|---|---|---|---|
| create | direct-n1 | 3,342 | 55.7 | 8.26 | 13.11 | 19.93 | 8.99 / 65.52 |
| create | n1 | 3,465 | 57.8 | 8.27 | 11.97 | 20.65 | 8.90 / 75.53 |
| create | n2 | 4,366 | 72.8 | 5.61 | 14.38 | 32.18 | 6.87 / 123.68 |
| create | n4 | 5,283 | 88.1 | 3.65 | 12.07 | 26.48 | 4.95 / 98.69 |
| redirect | direct-n1 | 343,309 | 5,721.8 | 3.23 | 7.63 | 11.66 | 4.24 / 97.92 |
| redirect | n1 | 344,899 | 5,748.3 | 3.20 | 7.34 | 11.04 | 4.22 / 73.15 |
| redirect | n2 | 439,494 | 7,324.9 | 2.36 | 7.88 | 16.53 | 3.27 / 129.59 |
| redirect | n4 | 525,420 | 8,757.0 | 1.89 | 7.30 | 14.85 | 2.72 / 112.70 |

Creates stay ~1% of the traffic in every run. The redirect bucket includes the
~1% unknown-code 404 probes, as in Stage 3.

### Container CPU

`docker stats --no-stream` three times inside the measure window, from
`*-stats.txt`. `app` is the sum of that run's replicas; the last column is the
sum of all containers (of the VM's 400%). Samples are taken one container at a
time, so the sums are approximate.

| Run | app (all replicas) | nginx | postgres | redis | k6 | sum |
|---|---|---|---|---|---|---|
| n1 | 96.44 / 102.92 / 101.49 | 10.83 / 12.54 / 11.44 | 11.96 / 11.89 / 7.75 | 9.77 / 8.99 / 8.82 | 117.46 / 40.40 / 35.45 | 246.5 / 176.7 / 165.0 |
| direct-n1 | 102.61 / 102.22 / 102.88 | 0.00 / 0.00 / 0.00 | 9.95 / 10.88 / 11.22 | 9.52 / 10.39 / 9.84 | 34.25 / 51.38 / 70.13 | 156.3 / 174.9 / 194.1 |
| n2 | 153.41 / 191.15 / 191.31 | 18.93 / 17.72 / 18.68 | 19.68 / 14.67 / 15.44 | 11.50 / 15.22 / 14.69 | 179.37 / 62.48 / 78.83 | 382.9 / 301.2 / 319.0 |
| n4 | 238.23 / 166.91 / 195.57 | 18.92 / 14.16 / 16.80 | 21.12 / 14.17 / 13.66 | 12.83 / 9.57 / 11.59 | 63.67 / 187.90 / 173.79 | 354.8 / 392.7 / 411.4 |

nginx never exceeded ~19% of one core, and its container's CPU is 0.00% in
`direct-n1` (nothing goes through it). postgres and redis stayed under ~21% and
~15% in every run, so neither was near a limit.

### Errors and side effects

- 0 of 348,364 (n1), 0 of 443,860 (n2), 0 of 530,703 (n4) and 0 of 346,651
  (direct-n1) requests failed; every 201 / 302 / 404 check passed. `*-k6.json`.
- Creates are one `INSERT` each and nothing retried: the `INSERT` call count
  equals the `create is 201` check count exactly in all four runs, whole run and
  warm-up included — n1 4,385 / 4,385, n2 5,787 / 5,787, n4 6,961 / 6,961,
  direct-n1 4,197 / 4,197 (`*-pg.txt` for the `INSERT`s, the `create is 201`
  check in each `*-k6.json`'s `root_group` for the creates). `INSERT` mean
  execution time is 0.023 ms at n1 and 0.042 ms at n4: it rises with concurrent
  writers, not with any app change.
- The id counter was reconciled exactly once per replica: `SELECT coalesce(max(id),
  $1) FROM links` has 1 call in `n1-pg.txt` and `direct-n1-pg.txt`, 2 in
  `n2-pg.txt` and 4 in `n4-pg.txt`. Each replica lazily reconciles once on its
  first create, then reserves blocks; no replica fought another for ids.
- Cache behaviour is Stage 3's: redirect `SELECT`s are 126,362 of 440,517
  requests (28.7%) at n1 and 178,555 of 705,057 (25.3%) at n4. The miss fraction
  falls as requests rise because more of the Zipf draws repeat a code already
  seen this run, which is the same cold-start effect `stage-3.md` describes.
- `pg_stat_statements` is reset once, before k6 starts, so every count above
  includes the 15 s warm-up.
- The app wrote no `warning` or `error` line under load (`LOG_LEVEL=warning` in
  `*-env.txt`). The four runs' containers were replaced before their logs were
  copied, so that was checked on a re-run at the same settings:
  `applog-hand-recorded.txt` shows only uvicorn's two `info` startup lines for
  the whole run. Redis reports `total_error_replies` 24 in both 1-replica runs
  and 41 / 68 in n2 / n4 (`*-redis.txt`), and `INFO errorstats` after the last
  run shows the type is `ERR` (`power-and-pool-hand-recorded.txt`) — the same
  unexplained `ERR` Stage 3 saw, now visibly growing with request count; it is
  not attributed here either.

## The nginx hop

Two comparisons, and they must not be confused. The Change columns below are
computed from the unrounded values in the two JSON files and then rounded, so
they are not always what the rounded latency columns give: Stage 3's exact
percentiles are 2.894752 / 6.281568 / 7.616863 ms, n1's are 3.209642 / 7.571048
/ 11.255475 ms.

**Controlled, in this session: n1 vs direct-n1** (both 1 replica, both this
session, ~70 s apart, same seed and logging; the only difference is that one
goes through the proxy).

| Metric | direct-n1 | n1 | Change |
|---|---|---|---|
| RPS | 5,777.5 | 5,806.1 | +0.5% |
| p50 | 3.24 ms | 3.21 ms | -0.9% |
| p95 | 7.85 ms | 7.57 ms | -3.5% |
| p99 | 11.91 ms | 11.26 ms | -5.5% |
| avg | 4.29 ms | 4.27 ms | -0.5% |
| Errors | 0 | 0 | none |

Every difference is inside Stage 1's ~7% run-to-run spread: **the proxy adds no
measurable latency or throughput cost at this load**. That is expected from the
CPU numbers — the app was a saturated core in both runs, and nginx needed ~11-12%
of another core, about 22 µs of nginx CPU per proxied request (12.54% of a core
at 5,806 RPS; 17.72% at n2 is 24 µs, 14.16% at n4 is 16 µs — arithmetic on the
stats and k6 files). A hop that costs a fifth of a core per 10,000 requests has
room to be free while one app core is the limit. nginx ran a single worker
process (this config replaces the image's `/etc/nginx/nginx.conf`, so the
compiled default of one worker applies; one master and one worker in
`power-and-pool-hand-recorded.txt`), and at ≤19% of a core that worker had about
five times the headroom it needed.

**Cross-session: n1 vs Stage 3** (6,784 RPS, p50 2.89, p99 7.61 in
`docs/results/stage-3/counter-k6.json`).

| Metric | Stage 3 | n1 (this session) | Change |
|---|---|---|---|
| RPS | 6,784.1 | 5,806.1 | -14.4% |
| p50 | 2.89 ms | 3.21 ms | +10.9% |
| p95 | 6.28 ms | 7.57 ms | +20.5% |
| p99 | 7.61 ms | 11.26 ms | +47.8% |

This is **not** nginx's doing, and `direct-n1` is the evidence: with the proxy
out of the path the same session measured 5,777.5 RPS, i.e. the same number as
n1 to within 0.5%. The whole session ran ~14% below Stage 3 on identical
application code, on AC power with Low Power Mode off in both sessions and the
same 4-CPU VM. The per-request CPU is the one trace of it in these files: the
app used ~173 µs of CPU per request in this session (100.28% of a core over
5,806.1 RPS, mean of the three n1 samples) against ~152 µs in Stage 3 (103.20%
over 6,784.1). A 14% higher per-request cost predicts about 12% fewer requests
per core, which is the size of the gap. What made the same code cost 14% more
CPU per request here is **not identified by these files**; it is a property of
the session, not of this commit. The consequence for reading this note: use
in-session comparisons (n1 / n2 / n4 / direct-n1) for Stage 4's claims, and
treat n1-vs-Stage 3 as a cross-session number with an unexplained offset.

## Pool sizing

Each replica's `asyncpg` pool is `min_size=1, max_size=10`
(`shortlink.config.Settings` defaults; read back from a running container in
`power-and-pool-hand-recorded.txt`):

| Consumer | Connections |
|---|---|
| 4 app replicas × `DB_POOL_MAX=10` | 40 |
| `python -m shortlink.migrate` one-off container | 1 |
| Stage 5 cleanup process (planned, 2 replicas' worth of headroom) | 2 |
| `psql` checks, `pg_stat_statements` queries, the test suite | ~5 |
| **worst case** | **48** |

Postgres has `max_connections=100` and `superuser_reserved_connections=3`, so 97
are available to the `shortlink` role (which is the bootstrap superuser here
anyway). 48 leaves about half the server unused, which is why 4 is the largest
replica count this stage measured; the same arithmetic runs out at 9 replicas
(90 + 8 = 98 of the 97 available).

At rest with 4 idle replicas, `pg_stat_activity` shows 5 `shortlink` backends
(one per replica at `min_size=1`, plus the psql session), because asyncpg only
opens connections on demand. During the n4 run the redirect `SELECT` averaged
0.016 ms, so 8,757 redirects/s needs well under one connection's worth of
concurrency; the 40 is a bound, not an observation.

## Replicas and migrations

Every replica runs `shortlink.migrate.migrate` in its lifespan, and with
`--scale app=4` four of them start at once. The session advisory lock in
`migrate()` is what keeps that safe: one applies, the others wait and then find
`schema_migrations` complete. Two pieces of evidence:

- **Pending migrations, four concurrent starts** (fresh database
  `shortlink_migcheck`, four `docker-compose run` containers of the app image
  started in parallel):
  `migration_applied` appears **2 times, not 8** — both files, both logged by
  one instance (`7fe3bd5bee37`) — while all four instances logged `startup`,
  the other three 45-106 ms after the second `migration_applied` line, i.e.
  after waiting for the lock. Raw lines and counts in
  `migrate-check-hand-recorded.txt`.
- **The load runs themselves**: their scale-ups start on an already-migrated
  database, so there is nothing to apply; a scale-to-4 start with logging at
  `info` logged 4 `startup` and 0 `migration_applied`
  (`rr-check-hand-recorded.txt`), and `n4-pg.txt` shows exactly 4
  `coalesce(max(id))` reconciles — one per replica, no duplicates.

`test_concurrent_migrate_applies_once` pins the same behaviour in the test
suite.

## Round-robin and request IDs

With `app` scaled to 3 and nginx recreated after it, 30 curls to
`localhost:8080/health` all returned 200 and split exactly 10 / 10 / 10 across
three `instance` values (`5b2d326e2279`, `eb6f591f0511`, `ec14570f36ae`), and all
30 `http_request` lines carried a 32-character `request_id` — nginx's
`$request_id`, not the app's 16-hex fallback. Commands and output in
`rr-check-hand-recorded.txt`; a response header from the same session:
`x-request-id: 533dd514691c1779faa0efaf2491a975`.

The load runs show the same distribution without reading logs: in `n4-stats.txt`
all four replicas have near-identical network I/O in every sample (e.g.
65.7 MB in / 74.4-74.5 MB out for each) and CPU within a few points of each
other.

One consequence for logging: nginx always sets `X-Request-ID`, so from this
stage the app's own "use the incoming header" path receives nginx's 32-hex id
and a client-supplied one is replaced. The 16-hex fallback now only applies to
requests that reach a replica directly (tests, the `direct-n1` run).

## Where scaling flattens, and why

The VM has 4 CPUs (`*-env.txt`, `colima list`: aarch64, 4 CPUs, 6 GiB). The
load generator runs inside it. The CPU table above is the whole story:

- **N=1**: the app is one saturated core (~102%) and the rest of the VM is idle
  in two of three samples (sum 165-247%). The app is the bottleneck, exactly as
  in Stages 1-3.
- **N=2**: both replicas sit at ~94-98% in two of three samples, so the app is
  still the bottleneck — but the first sample sums to 382.9% of the 400%
  available, because k6 spiked to 179%. There is no headroom left to be found
  by adding a third replica.
- **N=4**: the four replicas together use only 167-238% (41-61% each), while k6
  uses 174-188% in two of the three samples: **k6 is the largest single
  consumer**, and the sample sums (354.8 / 392.7 / 411.4) are at or past the
  VM's 400%. Adding replicas stopped adding capacity because there is no CPU
  left to give them; the app is no longer the limit at 8,845 RPS.

So the flattening point is the 4-CPU VM, shared with the generator, not the
application: 8,845 RPS is what 4 app containers plus k6 plus postgres, redis and
nginx fit into 4 cores. postgres (≤21%), redis (≤15%) and nginx (≤19%) are
nowhere near limits; the split at N=4 is roughly app 2.0 cores, k6 1.8 cores,
everything else 0.4.

Two caveats about the generator, both visible in `*-stats.txt`:

- k6's CPU is spiky (35-79% in the samples where it is not the limit, 174-188%
at N=4) and its memory **grows inside every run**: 1.37 → 2.26 GiB at n1,
  1.84 → 2.93 GiB at n2, 2.21 → 4.02 GiB at n4 (k6's container limit is
  5.77 GiB). Its per-request CPU cost therefore rises with N — about 70 µs at
  n1 (40.40% at 5,806 RPS) against ~212 µs at n4 (187.90% at 8,845). What k6 is
  holding in memory is not
  identified by these files; the reason it matters is that at N=4 the run is
  measuring "app + a load generator that is itself near its limit" rather than
  the app alone, so 8,845 RPS is a **floor** for four replicas, not a ceiling.
- The one high sample per run (117.46% at n1, 179.37% at n2, 187.90% at n4) is
  in the first or second sample of its measure window — the same one-sample
  spike Stage 3 saw (101.26%). VUS, DURATION and WARMUP were left at
  25 / 60s / 15s regardless.

## Surprises, stated plainly

1. Four replicas bought +52% throughput, not +300%. The app was never the
   limit at N=4 — the 4-CPU VM was, with k6 as its largest tenant. A reader who
   expects "4 replicas ≈ 4× RPS" should look at the CPU sums, not the RPS
   column.
2. This session ran ~14% below Stage 3 on the same application code, with the
   proxy contributing nothing (`direct-n1` ≈ `n1`). Stage 4's numbers are
   comparable with each other, not with Stage 3's, except through
   `direct-n1`. The cause of the session offset is not identified; the
   per-request app CPU (173 µs vs 152 µs) is the only trace of it in the
   committed files.
3. nginx cost ~20 µs of its own CPU per request and no measurable latency. The
   intuition that "a proxy hop adds latency" is not what these runs show at a
   load where one app core is the bottleneck.
4. `docker-compose up -d --force-recreate nginx` silently rescales `app` back to
   1, because `app` is nginx's dependency. The harness needs `--no-deps`; the
   first attempt at this stage's scale-up produced one replica and no error.

## What this means for later stages

The service can now use more than one core, and the measurement ceiling has
moved from the app to the machine: the generator and the app compete for the
same 4 CPUs, so more replicas cannot be measured on this VM, and comparing
across sessions needs the in-session direct-to-app control. On the correctness
side, nothing per-instance is shared state — ids are block-allocated in Redis,
cache and counter live there, migrations serialise on an advisory lock — which
is what Stage 5's cleanup process can rely on when it runs as yet another
client.
