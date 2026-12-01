# shortlink

A URL shortener built in five measured stages, to learn caching, ID
generation, horizontal scaling and expiry cleanup. Each stage is a git tag
and has a note in `docs/stages/` that explains what changed and what the
load test showed.

| Tag | Stage | Note |
|---|---|---|
| `stage-1` | FastAPI + Postgres baseline, random codes | `docs/stages/stage-1.md` |
| `stage-2` | Redis read-through cache with negative caching | `docs/stages/stage-2.md` |
| `stage-3` | Block-allocated counter ids, scrambled base62 codes | `docs/stages/stage-3.md` |
| `stage-4` | nginx in front of scaled app replicas | `docs/stages/stage-4.md` |
| `stage-5` | Batched expiry cleanup worker | `docs/stages/stage-5.md` |

`git diff stage-1 stage-2` shows one whole stage. The design is in
`docs/superpowers/specs/2026-11-30-shortlink-design.md`.

## Run it

Needs Docker with the standalone `docker-compose`, and `uv`.

```sh
docker-compose up -d --build          # postgres, redis, app, cleanup, nginx
curl -s localhost:8080/api/urls -H 'content-type: application/json' \
  -d '{"url": "https://example.com"}'
curl -si localhost:8080/<code>        # 302 to the long URL
```

## Test

```sh
docker-compose up -d postgres redis
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Load test

```sh
scripts/loadtest.sh <stage> <label>   # e.g. scripts/loadtest.sh 5 rerun
```

It seeds 1M links, runs k6 at fixed settings and writes
`docs/results/stage-<stage>/<label>-*`. See the header of
`scripts/loadtest.sh` for its options, and `docs/stages/stage-1.md` for why
the settings are frozen. Run it on AC power: a laptop on battery measured
about half the throughput (`docs/stages/stage-3.md`).
