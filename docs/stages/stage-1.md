# Stage 1: Baseline

## What changed

The first working system, and the first measurement of it.

- One FastAPI app instance (`uvicorn`, 1 worker) talking to Postgres through an
  asyncpg pool. No cache, no nginx. Every redirect is one `SELECT` on `links`.
- A container for the app (`Dockerfile`, Compose service `app` on host port
  8080) and a k6 Compose service (profile `loadtest`).
- The load-test harness: `scripts/seed.py` (1M links via `COPY`),
  `loadtest/redirect_mix.js` (k6 script), `scripts/loadtest.sh` (resets,
  runs, records).
- `docker/uvicorn-log.json`, so uvicorn's own startup lines are JSON like
  every other log line (without it, two plain-text lines appear before the
  app's logging is configured).

## Why

Every later stage is judged against this one. "Redis cut Postgres calls by X"
means nothing without the number it was cut from, so the baseline is
measured with the same script, the same seed and the same VM that Stages 2 to 5
will use. The load parameters are frozen here (see *Tuning* below) and are
not changed afterwards.

## How to reproduce

```bash
docker-compose up -d postgres
scripts/loadtest.sh 1 baseline
```

`scripts/loadtest.sh` does the whole sequence: starts Postgres, runs
migrations, seeds 1,000,000 links (`uv run python scripts/seed.py --count
1000000 --expired 0 --codes-out loadtest/data/codes.txt`), recreates `app` with
`LOG_REQUESTS=false LOG_LEVEL=warning`, resets `pg_stat_statements`, runs k6
(15s warm-up, then 60s measured, 25 VUs), and writes
`docs/results/stage-1/baseline-{k6.json,pg.txt,stats.txt,env.txt}`.

The tuning runs: `VUS=<n> scripts/loadtest.sh 1 tune-vus<n>`.

Logging for the runs: `LOG_REQUESTS=false`, `LOG_LEVEL=warning` (so writing
log lines isn't part of what is measured). VM: colima, 4 CPUs, 6 GiB memory
(`docs/results/stage-1/baseline-env.txt`). The Stage 1 baseline ran at git
`c2abda0-dirty`, i.e. on top of commit `c2abda0` with this task's files
uncommitted; the commit that contains them is tagged `stage-1`.

## Results

Baseline (`docs/results/stage-1/baseline-k6.json`, `baseline-pg.txt`), measure
window only (60s, after 15s warm-up), 25 VUs:

| Metric | Value |
|---|---|
| RPS | 7,053 (423,200 requests / 60s) |
| Latency p50 | 3.33 ms |
| Latency p95 | 4.77 ms |
| Latency p99 | 6.07 ms |
| Latency avg / max | 3.52 ms / 55.66 ms |
| Error rate (`http_req_failed`) | 0.00% (0 of 423,200) |
| Checks passed | 100% |
| Postgres calls, redirect `SELECT` | 528,604 over the whole run (warm-up + measure), mean 0.006 ms |
| Postgres calls, create `INSERT` | 5,374 over the whole run, mean 0.019 ms |
| k6 requests, whole run | 533,978 (= 528,604 + 5,374) |
| VM | colima, 4 CPUs, 6 GiB |
| Logging | `LOG_REQUESTS=false`, `LOG_LEVEL=warning` |

How to read the RPS row: the `rate` that k6 exports for
`http_reqs{scenario:measure}` (5,642) is the count divided by the *whole* test
time (75s), not by the 60s the scenario ran. The table's RPS is
`count / 60`, taken from the same file. Use that for every stage.

Postgres calls are for the whole run because `pg_stat_statements` is reset
once before k6 starts, so the warm-up is included. The check that matters is
the sum: redirect `SELECT` calls plus `INSERT` calls equal k6's total request
count exactly, so every request (known code, unknown code or create) costs
exactly one statement, and nothing else is hitting the table.

Container CPU during the measure window (`baseline-stats.txt`, three samples):

| Container | CPU % samples |
|---|---|
| app | 103.8 / 102.3 / 102.8 |
| postgres | 31.0 / 27.0 / 30.0 |
| k6 | 41.8 / 136.9 / 41.2 |

### Tuning (why 25 VUs, 60s, 15s)

Six runs of the same script at increasing VUs (`tune-vus*` files in
`docs/results/stage-1/`). The plan's rule was: take the highest VUS where
k6's own CPU stays under about 50% of one core and the error rate is 0. RPS
here is `count / 60`; CPU columns are the three `docker stats` samples.

| VUS | RPS | p50 ms | p95 ms | p99 ms | Errors | k6 CPU % | app CPU % |
|---|---|---|---|---|---|---|---|
| 5 | 6,333 | 0.74 | 0.90 | 1.33 | 0.00% | 36.45 / 38.34 / 38.46 | 104.28 / 103.80 / 104.64 |
| 10 | 6,263 | 1.46 | 2.08 | 3.58 | 0.00% | 42.05 / 40.90 / 45.31 | 103.52 / 104.10 / 102.63 |
| 25 | 6,590 | 3.48 | 5.45 | 8.02 | 0.00% | 46.67 / 41.00 / 46.03 | 102.69 / 100.82 / 102.85 |
| 50 | 6,643 | 3.53 | 25.70 | 46.10 | 0.00% | 39.56 / 40.93 / 129.66 | 101.72 / 104.96 / 102.38 |
| 100 | 6,473 | 3.66 | 72.01 | 132.06 | 0.00% | 39.24 / 39.68 / 95.11 | 100.65 / 102.08 / 99.21 |
| 200 | 6,180 | 3.79 | 168.66 | 312.36 | 0.00% | 36.14 / 37.65 / 41.35 | 102.25 / 100.29 / 101.00 |

The 50%-of-a-core rule does not discriminate between these runs. k6 CPU
spikes appear at several VUS (one sample of 129.66% at 50 VUs, 95.11% at 100
VUs) and the frozen baseline itself had a 136.90% sample, so a strict reading
would reject the baseline's own settings. Meanwhile RPS is flat from 5 to 200
VUs (6,180 to 6,643) because the single app worker is saturated (about 100%
CPU in every run), and 0 errors occurred in all six runs. So the choice rests
on something else: 25 VUs keeps the app saturated while queueing stays modest
(p99 8.02 ms, against 46 ms at 50 VUs and 312 ms at 200). Its k6 samples
were also all under 50% (46.67 / 41.00 / 46.03), but so were those at 5, 10
and 200 VUs, so that is not what picked it. DURATION (60s) and WARMUP (15s)
are the plan's defaults and were not tuned. The frozen values are the
defaults in `scripts/loadtest.sh`.

## What the numbers say

- **The app is the bottleneck, not the load generator.** The app container sits
  at about 100% CPU, the whole of one core, at every VUS from 5 up. Postgres
  uses about 30% of a core and k6 about 40% (one sample in each run of 50, 100
  and the baseline is higher, up to 137%; k6 is multi-threaded and the VM has 4
  cores, so this was not limiting, but it is the number to watch in later
  stages). Together the three use under 3 of the VM's 4 cores.
- **Throughput stops growing at 5 VUs (about 6,300 RPS); everything after that
  is queueing.** In a closed-loop test, latency is roughly VUS divided by RPS:
  25 / 6,590 is 3.8 ms, matching the 3.48 ms p50 at 25 VUs. So latency can
  only be compared between stages at the same VUS, and RPS is the capacity
  measure. With 25 VUs the p99 is about 2x the p50 (6.07 vs 3.33 ms); with 200
  it is about 80x.
- **The database itself is fast.** The redirect `SELECT` has a mean execution
  time of 0.006 ms for a primary-key-like lookup on a unique index in a
  1M-row table. At 7,053 RPS and one saturated core, the app spends roughly
  140 microseconds of CPU per request; Python, FastAPI and asyncpg are where
  the time goes. Stage 2 (a cache) removes the `SELECT`, but not the HTTP and
  framework cost, so expect a smaller gain than the call count suggests.
- **Four more statements per request show up in `pg.txt`.** `RESET ALL`,
  `CLOSE ALL`, `SELECT pg_advisory_unlock_all()` and `UNLISTEN *` each have
  533,958 calls (within 20 of the request count: one set per request). That is asyncpg's pool resetting a
  connection each time it is released; it is not application SQL. A cache hit
  that never borrows a connection avoids these too.
- **Run-to-run noise is real.** Same settings, 25 VUs: 6,590 RPS in the tuning
  run, 7,053 in the baseline (7% apart). A Stage 2 gain smaller than about 10%
  can't be told apart from noise with one run each.
- **Zero errors, 100% of checks passing**, in every run, including 200 VUs.
