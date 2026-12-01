# Stage 5: Expiry cleanup

## What changed

Commit `f796f87` (Task 13) added the `cleanup` service: a second container
built from the app's Dockerfile, running `python -m shortlink.cleanup` instead
of uvicorn, deleting expired links in batches of 1,000
(`FOR UPDATE SKIP LOCKED`), evicting the deleted codes' cache keys, and looping
every 30 s. This note measures what that buys against one large `DELETE`. The
commit that contains it changes nothing in `src/` — only `scripts/loadtest.sh`,
because this is the first stage that uses `DURING_CMD` to do something whose
output and side effects the harness has to record:

- `SEED_EXPIRED` (default 0) is passed to `scripts/seed.py --expired`. The
  expired rows exist before the run starts and are not in k6's codes file.
- The harness stops the `cleanup` service before seeding, when the compose file
  has one: a worker running through the seed would delete the seeded expired
  rows before the run they were seeded for. In these runs that took ~10 s,
  because the worker had no SIGTERM handler and compose waited out its stop
  timeout (the handler was added after Stage 5; a stop now takes well under
  a second and logs `shutdown`).
- It builds the `cleanup` image alongside `app` (the same Dockerfile, a
  separate image tag and service, so a run that starts the worker must not
  start an image from an earlier task).
- With `DURING_CMD` set, `<label>-during.txt` gets: the expired-row count and
  `pg_stat_wal.wal_bytes` just before the command runs, the command's output,
  its exit status, and the same two numbers after the run.
  `<label>-postgres-log.txt` holds postgres's log since k6 started (where
  `still waiting for` lock-wait lines would be), and when a `cleanup` service
  exists, `<label>-cleanup-log.txt` and `<label>-cleanup.txt` hold the worker's
  log since k6 started and the totals derived from its `cleanup_batch` events.
- A failing `DURING_CMD` no longer ends the run before the files are written;
  its status goes into `env.txt` as `DURING_EXIT`. The CPU sampler gets the
  same treatment (`STATS_EXIT`), because `docker stats --no-stream` exits 1
  when a container it was given exits during the call, silently — which the k6
  container does at the end of every window.
- The nginx-path health check after `wait_for_replicas` is retried (10 tries,
  1 s apart) instead of one shot, and an EXIT trap kills the sampler and the
  `DURING_CMD` job if the script dies early.
- The service list is read once and the Redis `CONFIG RESETSTAT` is checked
  (`keyspace_hits` must come back 0). Both are responses to a bug this stage's
  first batched attempt hit; see "Surprises", item 4.

## Why

The spec expects one large `DELETE` to be the thing batching exists to avoid:
for its whole duration it holds row locks on every row it removes and writes
its WAL in one burst. The worker holds 1,000 rows for a few milliseconds and
repeats. Whether that difference is *visible* depends entirely on what else is
talking to the table, and Stage 4 already showed that on this VM the app's one
saturated core is the bottleneck while postgres sits at ~11% of a core
(`docs/stages/stage-4.md`). So the measurement is really: can a 2,000,000-row
delete be seen from the request path at all, and what does each shape cost in
delete time and WAL?

## How to reproduce

```bash
docker-compose up -d postgres redis
SEED_EXPIRED=2000000 DURING_DELAY=20 \
  DURING_CMD='docker-compose exec -T postgres psql -U shortlink -d shortlink -c "\timing" -c "DELETE FROM links WHERE expires_at < now()"' \
  scripts/loadtest.sh 5 bigdelete
SEED_EXPIRED=2000000 DURING_DELAY=20 \
  DURING_CMD='LOG_LEVEL=info docker-compose up -d --no-deps cleanup' \
  scripts/loadtest.sh 5 batched
```

Frozen as in every stage: 25 VUs, 60 s measured after a 15 s warm-up, seed of
1,000,000 live links plus `SEED_EXPIRED=2,000,000` already-expired ones,
`LOG_REQUESTS=false`, `LOG_LEVEL=warning`, one uvicorn worker per container.
`DURING_DELAY=20` counts from k6's start including the warm-up, so both
commands fire 5 s into the measured window.

`REPLICAS` stayed at the harness default of 1. Stage 4 measured four replicas
at 8,845 RPS with k6 using 174-188% of the VM's 400% — at that point the load
generator, not the database, sets the ceiling, and a delete's effect on the
request path would be masked by a different bottleneck. One replica keeps the
run asking the question this stage asks.

Two parts of the commands are not the brief's literal text, and both are load
bearing:

- `--no-deps` on `up -d cleanup`: `cleanup` depends on `app` in the compose
  file, so a plain `up -d cleanup` also applies the file's desired `app`
  count and recreates the app container (observed in Task 13), restarting the
  app mid-measurement. nginx resolved `app`'s address at load time, so it
  would also keep proxying to the old container.
- `LOG_LEVEL=info`: the harness exports `LOG_LEVEL=warning` for the app under
  test, and the compose `cleanup` service takes `${LOG_LEVEL:-info}`, so
  without the prefix the worker would start at `warning` and log no
  `cleanup_batch` lines at all (they are `info`). `--no-deps` means the app
  container is not touched, so it keeps `LOG_LEVEL=warning`.

The runs were at git `f796f87-dirty`: Stage 5's commit plus this task's harness
and note changes (the commit containing this note is the one after). The laptop
was on AC power with Low Power Mode off before each run and after the last one,
and the VM was colima at 4 CPUs / 6 GiB (`power-and-pool-hand-recorded.txt`,
also in every `*-env.txt`).

The first attempt at the `batched` run was discarded, not committed: its
`batched-redis.txt` turned out to hold both runs' Redis counters, because the
`CONFIG RESETSTAT` at the start of the run had silently not taken effect. The
harness now resolves the service list once and asserts the reset; the run was
repeated (20:00 rather than 19:54, same configuration, same seed) and only the
repeat's files are in this directory.

## Results

### The delete itself

| | bigdelete | batched |
|---|---|---|
| Statements | one `DELETE`, timed by psql `\timing` | 2,000 batches of 1,000 rows |
| Wall clock, delete | 850.838 ms | 6.381 s (first batch 19:59:37.928 → last 19:59:44.309) |
| Summed statement cost | 850.085 ms (1 `DELETE` call) | 6,255.805 ms over 2,000 `cleanup_batch` events |
| Longest single statement | 850.085 ms | 61.93 ms (batch p50 2.70 ms, min 2.14 ms) |
| `pg_stat_statements` mean | 850.085 ms | 1.458 ms over 2,002 `DELETE` calls |
| Rows deleted | 2,000,000 | 2,000,000 |
| `pg_stat_wal.wal_bytes`, before → after | 4,844,991,760 → 5,065,416,770 = 220,425,010 (210.2 MiB) | 7,370,698,604 → 7,858,515,728 = 487,817,124 (465.2 MiB) |
| WAL per deleted row | 110.2 B | 243.9 B |
| `still waiting for` lines | 0 | 0 |
| Expired rows after the run | 0 | 0 |

Sources: `bigdelete-during.txt`, `bigdelete-pg.txt`, `batched-during.txt`,
`batched-pg.txt`, `batched-cleanup.txt`, `batched-cleanup-log.txt`.

Three things about the columns. `duration_ms` in a `cleanup_batch` event covers
the batch's `DELETE` **and** the Redis `DEL` of its 1,000 codes, so 6.26 s is
not pure delete time; `pg_stat_statements` puts the statements themselves at
1.458 ms mean, against 3.128 ms mean per logged batch — about 1.7 ms of each
batch is the cache eviction and the round trip. And the 2,002 `DELETE` calls
are 2,000 that deleted 1,000 rows, the 2,001st that came back empty and ended
the drain, and the next 30 s poll. Finally, the WAL deltas are not
delete-only: each is measured over a ~57 s window that also contains the run's
creates (3,541 and 3,415 in the measure windows, from `*-k6.json`), whose WAL
is well under 1% of either delta — an estimate from the per-insert cost, not a
measurement — and `pg_stat_wal` is cluster-wide.

### Request path

| Run | Requests / 60 s | RPS | p50 | p95 | p99 | avg | max | Errors |
|---|---|---|---|---|---|---|---|---|
| bigdelete | 360,089 | 6,001.5 | 3.16 | 7.14 | 9.63 | 4.13 | 98.12 | 0 |
| batched | 350,019 | 5,833.7 | 3.22 | 7.39 | 9.99 | 4.25 | 89.87 | 0 |
| Change | -2.8% | -2.8% | +2.0% | +3.5% | +3.8% | +2.9% | -8.4% | none |

Latency in ms, from `bigdelete-k6.json` and `batched-k6.json` (`http_req_duration{scenario:measure}`).
RPS is `count / 60` as in every earlier stage; k6's own `rate` divides by the
whole 75 s.

Per kind (the create bucket is ~1% of requests in both runs; the redirect
bucket includes the ~1% unknown-code 404 probes):

| Kind | Run | Requests / 60 s | RPS | p50 | p95 | p99 | avg / max |
|---|---|---|---|---|---|---|---|
| create | bigdelete | 3,541 | 59.0 | 8.23 | 11.94 | 22.00 | 8.90 / 98.12 |
| create | batched | 3,415 | 56.9 | 8.42 | 11.13 | 17.87 | 8.95 / 89.87 |
| redirect | bigdelete | 356,548 | 5,942.5 | 3.15 | 6.98 | 9.35 | 4.09 / 63.96 |
| redirect | batched | 346,604 | 5,776.7 | 3.22 | 7.20 | 9.75 | 4.21 / 84.65 |

Create p99 is 18.8% lower in the batched run, redirect p99 4.3% higher and
redirect max 32.3% higher; none of the per-kind tail figures is interpreted
(see "What the numbers say").

### Container CPU

`docker stats --no-stream` three times inside the measure window, from
`bigdelete-stats.txt` and `batched-stats.txt`. Percent of one core.

| Run | app | nginx | postgres | redis | cleanup | k6 |
|---|---|---|---|---|---|---|
| bigdelete | 103.11 / 102.34 / 102.29 | 10.62 / 11.02 / 11.95 | 10.41 / 10.55 / 10.34 | 10.22 / 8.34 / 9.53 | stopped | 32.34 / 35.04 / 44.23 |
| batched | 102.85 / 102.65 / 103.30 | 11.26 / 11.06 / 11.52 | 10.93 / **24.32** / 11.65 | 8.88 / 10.45 / 8.87 | 0.00 / 0.00 / 0.00 | 34.03 / 36.44 / 34.12 |

cleanup's 0.00% is accurate but uninformative: the drain ran 19:59:37.9 to
19:59:44.3 and the first sample is at 19:59:47, so no sample caught the worker
working. postgres's 24.32% sample at 20:00:04 is the autovacuum of the dead
tuples the drain had just created, not the drain itself. The app is at ~103% of
one core in every sample of both runs, so the app is still the limit, and
postgres/redis/nginx have an order of magnitude of headroom.

### Errors and side effects

- 0 of 360,089 and 0 of 350,019 requests failed in the measure window
  (`http_req_failed{scenario:measure}` value 0 in both files). One
  `unknown is 404` check failed in the batched run's warm-up — 4,475 passes, 1
  fail in `batched-k6.json`'s `root_group` — and the bigdelete run had none.
  k6 does not record the status it got and the app logged nothing for that
  request — its log for the whole run, captured from the same container
  afterwards, is uvicorn's two `info` startup lines (`LOG_LEVEL` was `warning`;
  `power-and-pool-hand-recorded.txt`) — so whether that probe hit a live code
  (302) or an expired, not-yet-deleted row (410) is not identified by these
  files.
- Creates: `INSERT` mean execution time 0.085 ms (bigdelete) against 0.024 ms
  (batched), over 4,442 and 4,302 inserts that equal the `create is 201` check
  counts exactly. Reads: 128,703 and 126,732 `SELECT`s at 0.015 and 0.016 ms
  mean. `pg_stat_statements` is reset once before k6, so all of these include
  the 15 s warm-up.
- Redis: 318,796 hits / 128,703 misses (71.2%) in the bigdelete run and
  308,693 / 126,732 (70.9%) in the batched one, from `*-redis.txt`. The misses
  equal the redirect `SELECT` counts, i.e. every request that reached Postgres
  was a cache miss, as in Stages 3-4. `total_error_replies` is 24 and 25: the
  same unexplained `ERR` Stage 3 (24) and Stage 4 (24, 41, 68) saw, still
  unattributed.
- Cache eviction is inside the two numbers above: the bigdelete run has a
  `cleanup_batch` count of 0 (`bigdelete-cleanup.txt`, the worker was stopped
  for it), the batched run 2,000 batches of 1,000 codes each.
- Postgres's log slice is two lines per run, both checkpoints: one completing
  just after the delete (19:52:05.681, 8,768 buffers written, distance
  530,903 kB; 19:59:44.350, 2,334 buffers, distance 536,990 kB) and the next
  one starting (19:52:58.557 / 19:59:59.010). They cut the same 5-minute
  checkpoint cycle (`max_wal_size` 1 GB, `checkpoint_timeout` 5 min, from
  `power-and-pool-hand-recorded.txt`) at different points, so their buffer
  counts are not a comparison. There is no lock-wait line in either slice.

## What the numbers say

- **A 2,000,000-row `DELETE` on this machine takes 0.85 s** — about 2,350
  rows/ms, 220 MB of WAL, one statement (`bigdelete-during.txt`). It is 1.4% of
  the 60 s window it was fired into. That is the headline: the shape the
  batching exists to avoid is, at this size on this hardware, far too short to
  notice. The combined request-path percentiles are inside Stage 1's ~7%
  run-to-run spread — RPS -2.8%, p50 +2.0%, p95 +3.5%, p99 +3.8% — while the
  single-request maxima and the per-kind tails move further in both
  directions (combined max -8.4%, create p99 -18.8%, redirect max +32.3%)
  and, with one run each, are not interpreted.
- **Batching cost 7.4x the summed statement time (7.5x the wall clock) and 2.2x
  the WAL**: 6.26 s of summed batch time (6.38 s wall clock, so batching
  deleted about 313 rows/ms against 2,350 for one statement) and 465 MiB of
  WAL against 210 MiB. **Why per-row WAL doubles is an inference, not a
  measurement**: 2,000 transactions commit separately, and each batch
  re-touches the same index pages, so the page images that one statement
  writes once are written repeatedly, with full-page writes after each
  checkpoint adding to it. `pg_stat_wal` gives only the total.
- **Nothing waited, and the detector could not have seen a short wait.**
  `still waiting for` appears 0 times in both slices, and `log_lock_waits` is
  on. Two reasons: redirects take no row locks at all (MVCC), and the only
  writers were inserts of new rows plus the worker itself, which cannot
  conflict with the rows being deleted; and `log_lock_waits` only logs a wait
  longer than `deadlock_timeout`, 1 s, while the whole single `DELETE` took
  850.8 ms. So this session supports "no lock wait exceeded 1 s", not "no lock
  wait happened". The one trace of the delete on the write path is the create
  `INSERT`'s mean execution time, 0.085 ms against 0.024 ms: 0.061 ms on 1% of
  requests, invisible in the combined latency, and consistent with the single
  `DELETE` holding the right edge of the primary-key index — where new ids
  (3,000,001 and up) are appended, immediately above the expired ids it was
  removing — much longer than a 1,000-row batch does. That last sentence is an
  inference from the id ranges, not a measurement.
- **What batching reduced: the lock window, not the cost.** The longest single
  statement falls from 850.8 ms to 61.9 ms (13.7x), and the mean from 850.1 ms
  to 1.5 ms of server time, so 2,000,000 rows are never locked at once and
  1,000 are locked for a couple of milliseconds. What it did not reduce is
  anything in the request path that one run per configuration can separate from
  noise, and it made the delete work itself slower and more WAL-heavy. On this
  machine there was no contention for it to relieve: postgres at ~11% of a
  core, no logged lock waits, and the app pinned at ~103% — the app is the
  bottleneck, not the database, exactly as Stage 4 measured.
- **The comparison is same-session but not symmetric: the batched run's window
  contained an autovacuum.** `pg_stat_user_tables` shows `last_autovacuum`
  20:00:05, inside the batched run's window (19:59:32-20:00:32), and its middle
  postgres sample is 24.32% against 10.93% and 11.65% either side
  (`power-and-pool-hand-recorded.txt`, `batched-stats.txt`). The batched run
  therefore measured reads plus a drain plus a vacuum of the 2,000,000 dead
  tuples the drain had just made, while the bigdelete run measured reads plus
  its delete; the bigdelete run's three postgres samples are flat at ~10.4% but
  are 17 s apart, so its window cannot be shown to have been vacuum-free. That
  asymmetry points the same way as the numbers — the batched run is a couple of
  percent slower on every combined percentile — and it is small enough to be
  inside the noise band, which is why no direction is claimed.
- **The drain is much faster than the worker's 30 s cycle.** 2,000,000 rows
  drained in 6.4 s; the 2,001st batch came back empty and ended the drain, and
  the next poll 30 s later found nothing either (`batched-pg.txt`: 2,002
  `DELETE` calls, 2,000 of them logged with `deleted: 1000`). At this table
  size the worker has ~23 s of slack per cycle.

## Surprises, stated plainly

1. **0.85 s for 2,000,000 rows.** A delete this fast leaves almost nothing in a
   60 s window. Its cost is real, but it is not in the request path: it is the
   WAL the delete wrote (220 MB, measured) and the vacuum of the dead tuples it
   left, which is measurable only for the batched run — an autovacuum
   completing 20:00:05.98, ~22 s after that drain ended
   (`power-and-pool-hand-recorded.txt`). A checkpoint *did* complete 0.7 s
   after the single `DELETE`, but its own log line reports 27.7 s of write
   time (28.0 s total), i.e. it had been running ~27 s before the delete
   started, so that is
   the 5-minute cycle, not attribution. Anyone expecting "a big delete wrecks
   your p99" should read the rate first.
2. **Batching was slower, not faster.** 7.5x the wall clock (7.4x the summed
   statement time) and 2.2x the WAL for the same rows. The thing batching buys
   is the lock window (850.8 ms → 61.9 ms longest statement), and this workload
   had no one to wait on that window.
3. **One request in the batched run's warm-up got something other than 404**
   where the mix expects 404. The files do not say what, and the app logged
   nothing; the measure window itself had zero failures.
4. **A harness bug: the Redis counter reset silently did not happen** in the
   first batched attempt, so its `*-redis.txt` held both runs' counters — an
   arithmetic tell, `keyspace_misses` 257,899 exactly equal to the two runs'
   redirect `SELECT`s added together (128,703 + 129,196), and
   `total_connections_received` 1,403 against 63 in the previous run, i.e. the
   cache-drop's ~1,250 `redis-cli` connections counted on top of the earlier
   run's 63. The run was discarded and repeated. The harness now reads
   `docker-compose config --services` once and fails the run if `keyspace_hits`
   is not 0 after `CONFIG RESETSTAT`.
5. **`docker stats --no-stream` exits 1, printing nothing, when a container it
   was given exits during the call.** With `DURATION=60s` the third sample lands
   15 s before k6 stops, so no earlier stage hit it; the short smoke runs I used
   to exercise the harness died at the sampler until its exit status stopped
   being fatal.

## What this means for later stages

Batching's value is bounded by contention, and this stack has very little: the
worker deletes 2,000,000 rows in 6.4 s while nothing else writes to those rows.
The one writer the design already has that *would* touch them is an alias
reuse: an expired alias stays reserved until cleanup deletes it, so `POST` with
that alias is a 409 before the worker gets there and a 201 after. Exercising
that during a drain — or a table big enough that the delete spends seconds
inside the window, at the observed 0.43 s per million rows, tens of millions of
rows — is the measurement that would test the batching argument that this stage
could not.
