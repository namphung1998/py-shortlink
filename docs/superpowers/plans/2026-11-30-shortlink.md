# py-shortlink Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A URL shortener built in five stages, where each stage adds one scale technique and measures what it buys with a before/after load test.

**Architecture:** Stateless FastAPI app over Postgres (the source of truth). Then a Redis read-through cache (Stage 2), Redis block-allocated IDs encoded as scrambled base62 (Stage 3), N replicas behind nginx (Stage 4), and a batched expiry-cleanup worker (Stage 5). Everything runs under `docker-compose` on one laptop. k6 measures each stage against the previous one.

**Tech Stack:** Python 3.13 (uv), FastAPI, uvicorn, asyncpg (plain SQL), redis-py asyncio, Postgres 17, Redis 7, nginx, k6 (`grafana/k6`), pytest + pytest-asyncio + httpx + asgi-lifespan, ruff.

**Spec:** `docs/superpowers/specs/2026-11-30-shortlink-design.md`. Read it before any task. This plan cites it as "spec §Section".

## Global Constraints

- Python **3.13** managed by `uv` (`uv python pin 3.13`). System Python 3.9 is never used.
- Compose command is **`docker-compose`** (the standalone binary on this machine; the `docker compose` plugin isn't installed).
- Runtime deps only: `fastapi`, `uvicorn[standard]`, `asyncpg`, `redis`. Dev deps: `pytest`, `pytest-asyncio`, `httpx`, `asgi-lifespan`, `ruff`. **No ORM, no Alembic, no pydantic-settings, no logging library.**
- Base62 alphabet, in this exact order: `0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz`. Generated codes are exactly **7** characters.
- Alias: `re.fullmatch(r"[A-Za-z0-9_-]{6,7}", alias)`. Use `fullmatch`, never `match` with `$` (`$` matches before a trailing newline). Reserved, compared case-insensitively: `health`, `metrics`. Aliases are case-sensitive.
- URL: absolute, scheme `http` or `https`, non-empty host, at most **2048** chars. Store exactly as submitted (no normalization, so not pydantic `HttpUrl`).
- `expires_at`: timezone-aware (pydantic `AwareDatetime`) and in the future. Stored and returned in UTC.
- Redirects are **302**, never 301. Status codes: 201 create, 409 alias taken, 422 validation, 404 unknown, 410 expired, 503 can't allocate a code.
- `BASE_URL` default `http://localhost:8080`. `short_url = f"{BASE_URL}/{code}"`.
- **Never log long URLs.** Log format, fields, levels, event names, and request IDs are exactly spec §Logging.
- **Exactly one commit per task** (the owner's choice, replacing the spec's "one commit per stage"). Each task's final step makes that commit using the format in **Commit messages** below. The last task of each stage also runs `git tag stage-N`. `git diff stage-1 stage-2` shows a whole stage. Fix-ups found in review are amended into the task's commit (`git commit --amend`), never left as extra commits.
- Every task keeps all earlier tests passing: `uv run pytest` green before each commit. `uv run ruff check . && uv run ruff format --check .` clean.

## Commit messages

The owner is building this **to learn**. Each commit message is a guide to
reviewing that commit. Format (wrap at 72 columns):

```
<type>: <subject from the task's commit step>

Stage N, Task M. <One or two sentences: what this commit adds and why
it exists in the staged design.>

How to review:
1. Read <file> first: <why this file is the entry point; often the tests,
   because they state the behavior>.
2. Then <file>: <what to look at, e.g. "the retry loop in create_link">.
   (3-5 steps, in reading order, naming real files and functions.)

What to notice:
- <The one or two ideas this commit demonstrates, and the trap it avoids,
  e.g. "insert-then-catch instead of check-then-insert: why the latter
  races".>

Questions to answer yourself:
- <2-3 questions whose answers are in the code or the spec, e.g. "What
  does a client see if two requests claim the same alias at once?">

Try it:
- <Exact commands: the tests, a curl, docker-compose logs | jq ...>
- <One experiment: change or break something on purpose and predict
  what fails, e.g. "swap fullmatch for match and run test_models.py">
```

For measurement tasks, replace "How to review" with **How to read the
results**: which files in `docs/results/stage-N/` to open, which numbers to
compare against which earlier stage, and what would count as surprising.
The stage note's headline numbers go in the body.

Every file, function, test, and command named in the message must exist in
the commit. The task reviewer checks this.

## Prerequisites (before Task 1)

- `colima list` shows the Docker VM's CPUs and memory. **Every stage note records them.** Load tests compare only runs on the same VM size. The owner decides the VM size before Stage 1's baseline run and keeps it fixed for all stages.
- Tests need Postgres (and Redis from Task 7): `docker-compose up -d postgres` (and later `redis`).

## Review Focus

1. **Replicas starting at once both run migrations** (Stage 4 `--scale app=4`). Expect exactly one to apply them and the rest to wait. Pinned by `test_concurrent_migrate_applies_once` (Task 2).
2. **Odd paths hit the redirect route** (`/favicon.ico`, `/abc!`, `/a%20b`, a 200-char path). Expect 404, never 500 or a DB error. Pinned by `test_odd_paths_404` (Task 5).
3. **Hostile or borderline URLs** (`javascript:alert(1)`, `ftp://x`, `http://` with no host, 2049 chars, leading/trailing whitespace). Expect 422. Exactly 2048 chars is accepted. Pinned by `test_url_validation_edges` (Task 3).
4. **Redis down while creating** (Stage 2 cache delete fails). Expect the create to still return 201 and log `cache_unavailable`. Pinned by `test_create_succeeds_when_redis_down` (Task 7).
5. **`expires_at` with a non-UTC offset** (`2030-01-01T05:00:00+05:00`). Expect it stored as the same instant and returned as `2030-01-01T00:00:00Z`. Pinned by `test_expires_at_offset_normalized_to_utc` (Task 4).

---

## File Structure

```
pyproject.toml, uv.lock, .python-version, Dockerfile, compose.yaml, .dockerignore
docker/postgres/init.sql          creates shortlink + shortlink_test DBs, pg_stat_statements
docker/nginx/nginx.conf           (Stage 4)
migrations/001_create_links.sql
migrations/002_app_assigned_ids.sql   (Stage 3)
src/shortlink/__init__.py         __version__
src/shortlink/config.py           Settings
src/shortlink/logging.py          JSON formatter, configure_logging, request_id_var, log_event
src/shortlink/db.py               create_pool
src/shortlink/migrate.py          migrate(); `python -m shortlink.migrate`
src/shortlink/codes.py            random_code; (Stage 3) encode/decode base62, scramble/unscramble
src/shortlink/models.py           CreateLinkRequest, LinkResponse
src/shortlink/links.py            Link, create_link, get_link, errors
src/shortlink/cache.py            LinkCache (Stage 2)
src/shortlink/ids.py              IdAllocator, reconcile_counter (Stage 3)
src/shortlink/app.py              create_app, routes, middleware, lifespan
src/shortlink/cleanup.py          run_batch, run_forever; `python -m shortlink.cleanup` (Stage 5)
scripts/seed.py, scripts/loadtest.sh, scripts/collision_trend.py (Stage 3)
loadtest/redirect_mix.js, loadtest/data/ (gitignored codes file)
tests/conftest.py, tests/test_*.py
docs/stages/stage-N.md, docs/results/stage-N/
```

---

## Stage 1: Baseline

### Task 1: Project scaffold, settings, JSON logging

**Files:**
- Create: `pyproject.toml`, `.python-version`, `.gitignore`, `src/shortlink/__init__.py`, `src/shortlink/config.py`, `src/shortlink/logging.py`
- Test: `tests/test_logging.py`, `tests/test_config.py`

**Interfaces:**
- Produces:
  - `Settings` (frozen dataclass): `database_url: str`, `redis_url: str`, `base_url: str`, `db_pool_min: int`, `db_pool_max: int`, `log_level: str`, `log_requests: bool`, `link_cache_ttl_seconds: int`, `negative_cache_ttl_seconds: int`, `id_block_size: int`. `Settings.from_env() -> Settings`. Env names are the upper-case field names. Defaults: `postgresql://shortlink:shortlink@localhost:5432/shortlink`, `redis://localhost:6379/0`, `http://localhost:8080`, `1`, `10`, `info`, `true`, `86400`, `60`, `1000`.
  - `configure_logging(service: str, level: str) -> None`
  - `request_id_var: ContextVar[str | None]` (default `None`)
  - `log_event(logger: logging.Logger, level: int, event: str, **fields) -> None`. All structured logging goes through this.

- [ ] **Step 1:** `uv init --package --name shortlink --python 3.13 .`, then `uv python pin 3.13`. Add the deps from Global Constraints. In `[tool.pytest.ini_options]` set `asyncio_mode = "auto"`, `testpaths = ["tests"]`. In `[tool.ruff]` set `line-length = 100`. `.gitignore`: `.venv/`, `__pycache__/`, `loadtest/data/`.
- [ ] **Step 2: Write failing tests** in `tests/test_logging.py` (use `capsys` after `configure_logging("app", "info")`):

```python
def test_line_is_json_with_fixed_field_order(capsys):
    log_event(logging.getLogger("shortlink.test"), logging.INFO, "startup", version="0.1.0")
    line = capsys.readouterr().out.strip().splitlines()[-1]
    rec = json.loads(line)
    assert list(rec)[:6] == ["ts", "level", "event", "service", "instance", "logger"]
    assert rec["level"] == "info" and rec["event"] == "startup" and rec["service"] == "app"
    assert rec["instance"] == socket.gethostname() and rec["version"] == "0.1.0"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", rec["ts"])

def test_request_id_added_from_contextvar(capsys):  # set request_id_var to "abc123"; line has "request_id": "abc123"
def test_no_request_id_field_when_unset(capsys):    # "request_id" not in rec
def test_exception_adds_exc_type_and_exc(capsys):   # inside except ValueError: log_event(..., exc_info=True) -> rec["exc_type"] == "ValueError", "Traceback" in rec["exc"]
def test_debug_suppressed_at_info(capsys):          # debug event produces no output
def test_uvicorn_logger_uses_json(capsys):          # logging.getLogger("uvicorn.error").warning("x") -> parses as JSON, rec["logger"] == "uvicorn.error"
```

  In `tests/test_config.py`: `test_defaults` (with no env set, values match the defaults above) and `test_env_override` (`monkeypatch.setenv("LOG_REQUESTS", "false")` gives `False`; `"DB_POOL_MAX"="7"` gives `7`).
- [ ] **Step 3:** Run `uv run pytest tests/test_logging.py tests/test_config.py -v`. Expected: FAIL (ImportError).
- [ ] **Step 4:** Implement. `JsonFormatter.format` builds a dict in the field order, then `request_id` if set, then the event fields, then `exc_type`/`exc`. Serialize with `json.dumps(..., separators=(",", ":"), default=str)`. `log_event` passes fields through `extra={"event": event, "fields": fields}`. For records not made by `log_event` (third-party loggers), `event` = `"log"` and the message goes in a `message` field. `configure_logging` replaces root handlers with one stdout handler that looks up `sys.stdout` **at emit time** (a `StreamHandler` subclass with a `stream` property), so pytest's `capsys` captures lines however early logging was configured. It points `uvicorn`, `uvicorn.error`, and `asyncpg` at the root, and disables `uvicorn.access` (`propagate=False`, `disabled=True`).
- [ ] **Step 5:** Run the tests. Expected: PASS. Run `uv run ruff check . && uv run ruff format --check .`. Expected: clean.
- [ ] **Step 6:** Commit (`git add -A`) with subject `feat: project scaffold, settings, JSON logging` (format: Commit messages)

### Task 2: Postgres, migrations with advisory lock, pool

**Files:**
- Create: `compose.yaml` (service `postgres` only), `docker/postgres/init.sql`, `migrations/001_create_links.sql`, `src/shortlink/db.py`, `src/shortlink/migrate.py`, `tests/conftest.py`
- Test: `tests/test_migrate.py`

**Interfaces:**
- Consumes: `Settings`, `log_event`
- Produces:
  - `async def create_pool(settings: Settings) -> asyncpg.Pool`
  - `async def migrate(dsn: str, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]`, which returns the filenames applied in this call. `python -m shortlink.migrate` runs it with `Settings.from_env().database_url`.
  - conftest fixtures: `settings` (Settings pointing at `shortlink_test`, `REDIS_URL=redis://localhost:6379/15`), `pool` (migrated, function-scoped), autouse `clean_db` (`TRUNCATE links`)

- [ ] **Step 1:** `compose.yaml` service `postgres`: image `postgres:17`, env user/password/db `shortlink`, port `5432:5432`, command `postgres -c shared_preload_libraries=pg_stat_statements -c log_lock_waits=on`, mount `./docker/postgres/init.sql` to `/docker-entrypoint-initdb.d/`, healthcheck `pg_isready -U shortlink`. `init.sql` creates database `shortlink_test`, and runs `CREATE EXTENSION IF NOT EXISTS pg_stat_statements` in both databases.
- [ ] **Step 2:** `migrations/001_create_links.sql` is spec §Data model with `id BIGSERIAL PRIMARY KEY`.
- [ ] **Step 3: Write failing tests:**

```python
async def test_migrate_applies_then_is_idempotent(fresh_db_dsn):
    assert await migrate(fresh_db_dsn) == ["001_create_links.sql"]
    assert await migrate(fresh_db_dsn) == []

async def test_concurrent_migrate_applies_once(fresh_db_dsn):
    results = await asyncio.gather(*(migrate(fresh_db_dsn) for _ in range(4)))
    assert sorted(len(r) for r in results) == [0, 0, 0, 1]

async def test_links_table_shape(pool):  # code UNIQUE constraint named links_code_key; partial index links_expires_at_idx exists
```

  `fresh_db_dsn` fixture: drops and recreates a scratch database `shortlink_migrate_test` through the `postgres` maintenance DB, and yields its DSN.
- [ ] **Step 4:** Run `docker-compose up -d postgres && uv run pytest tests/test_migrate.py -v`. Expected: FAIL.
- [ ] **Step 5:** Implement `migrate`. Open one connection and take `pg_advisory_lock(7262001)`. Create `schema_migrations(filename TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())`. Apply the unapplied `*.sql` files in sorted order, each in its own transaction together with its `schema_migrations` insert. Unlock in `finally`. Log `migration_applied` (info, field `filename`); add that event to spec §Logging's table. `create_pool` uses `asyncpg.create_pool(dsn, min_size, max_size)`.
- [ ] **Step 6:** Run the tests. Expected: PASS.
- [ ] **Step 7:** Commit with subject `feat: postgres, migrations with advisory lock` (format: Commit messages)

### Task 3: Validation, request model, random codes

**Files:**
- Create: `src/shortlink/codes.py`, `src/shortlink/models.py`
- Test: `tests/test_codes.py`, `tests/test_models.py`

**Interfaces:**
- Produces:
  - `BASE62_ALPHABET: str`, `CODE_LENGTH = 7`, `random_code() -> str` (uses `secrets.choice`)
  - `CreateLinkRequest(BaseModel)`: `url: str`, `alias: str | None = None`, `expires_at: AwareDatetime | None = None`. Validators enforce Global Constraints. `expires_at` is converted to UTC, and must be `> datetime.now(UTC)`.
  - `LinkResponse(BaseModel)`: `code: str`, `short_url: str`, `url: str`, `expires_at: datetime | None`. Serialized `expires_at` is `YYYY-MM-DDTHH:MM:SSZ` (UTC, `Z` suffix).

- [ ] **Step 1: Write failing tests:**

```python
def test_random_code_shape():  # 1000 codes: all len 7, all chars in BASE62_ALPHABET, > 990 distinct
@pytest.mark.parametrize("alias", ["abcdef", "abc-DE_", "1234567"])
def test_alias_accepted(alias): ...
@pytest.mark.parametrize("alias", ["abcde", "abcdefgh", "abc def", "abcdé1", "abcdef\n", "HEALTH", "metrics"])
def test_alias_rejected(alias):  # pytest.raises(ValidationError)
def test_url_validation_edges():
    ok = ["https://example.com", "http://example.com/" + "a" * (2048 - 19)]   # exactly 2048 chars
    bad = ["javascript:alert(1)", "ftp://x.com", "http://", "example.com",
           "http://example.com/" + "a" * (2049 - 19), " https://example.com", "https://example.com "]
    # each ok constructs; each bad raises ValidationError
def test_url_stored_verbatim():          # "https://Example.com/a?b=1#c" unchanged
def test_naive_expires_at_rejected():    # "2030-01-01T00:00:00" -> ValidationError
def test_past_expires_at_rejected():     # "2000-01-01T00:00:00Z" -> ValidationError
def test_expires_at_converted_to_utc():  # "2030-01-01T05:00:00+05:00" -> == datetime(2030,1,1,tzinfo=UTC), tzinfo is UTC
```

- [ ] **Step 2:** Run `uv run pytest tests/test_codes.py tests/test_models.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Check the URL with `urllib.parse.urlsplit`: `scheme in {"http","https"}`, `netloc` non-empty, `len <= 2048`, `url == url.strip()`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit with subject `feat: request validation and random codes` (format: Commit messages)

### Task 4: Create endpoint, app factory, request middleware

**Files:**
- Create: `src/shortlink/links.py`, `src/shortlink/app.py`
- Modify: `tests/conftest.py` (add `client` fixture)
- Test: `tests/test_create.py`, `tests/test_middleware.py`

**Interfaces:**
- Consumes: `Settings`, `create_pool`, `migrate`, `CreateLinkRequest`, `LinkResponse`, `random_code`, `log_event`, `request_id_var`
- Produces:
  - `@dataclass(frozen=True) Link`: `id: int`, `code: str`, `long_url: str`, `is_custom: bool`, `created_at: datetime`, `expires_at: datetime | None`
  - `class AliasTaken(Exception)`, `class CodeAllocationFailed(Exception)`
  - `async def create_link(pool: asyncpg.Pool, req: CreateLinkRequest) -> Link`. Generated path: up to **5** attempts with `random_code()`; on `asyncpg.UniqueViolationError` log `code_collision_retry` (warning, `attempt`) and retry; after 5, raise `CodeAllocationFailed`. Alias path: one insert; `UniqueViolationError` raises `AliasTaken`.
  - `async def get_link(pool: asyncpg.Pool, code: str) -> Link | None`
  - `def create_app(settings: Settings | None = None) -> FastAPI`. The lifespan runs `configure_logging("app", ...)` and `migrate`, creates the pool on `app.state.pool`, and logs `startup`/`shutdown` with `version=__version__`.
  - conftest `client` fixture: `create_app(settings)` inside `asgi_lifespan.LifespanManager`, then `httpx.AsyncClient(transport=ASGITransport(app), base_url="http://test")`

- [ ] **Step 1: Write failing tests** (`tests/test_create.py`):

```python
async def test_create_generated(client):
    r = await client.post("/api/urls", json={"url": "https://example.com/x"})
    assert r.status_code == 201
    b = r.json()
    assert len(b["code"]) == 7 and b["short_url"] == f"http://localhost:8080/{b['code']}"
    assert b["url"] == "https://example.com/x" and b["expires_at"] is None

async def test_create_with_alias(client):                 # alias "my-link" -> 201, code == "my-link"
async def test_alias_conflict_409(client):                # same alias twice -> 201 then 409 {"detail": "alias already in use"}
async def test_alias_is_case_sensitive(client):           # "abcdef" and "ABCDEF" both 201
async def test_same_url_twice_gives_two_codes(client):
async def test_validation_422(client):                    # {"url": "ftp://x"} -> 422
async def test_expires_at_offset_normalized_to_utc(client):
    r = await client.post("/api/urls", json={"url": "https://e.com", "expires_at": "2030-01-01T05:00:00+05:00"})
    assert r.json()["expires_at"] == "2030-01-01T00:00:00Z"
async def test_concurrent_same_alias_one_wins(client):
    rs = await asyncio.gather(*(client.post("/api/urls", json={"url": "https://e.com", "alias": "race01"}) for _ in range(20)))
    assert sorted(r.status_code for r in rs) == [201] + [409] * 19
async def test_collision_retries_then_503(client, monkeypatch):
    # monkeypatch shortlink.links.random_code to always return "AAAAAAA"; first create 201, second 503
    # {"detail": "could not allocate a short code"}
async def test_link_created_log_has_no_long_url(client, capsys):
    # create "https://secret.example/token=abc"; the link_created line has code/is_custom/has_expiry; "secret.example" appears in no output line
```

  `tests/test_middleware.py`:

```python
async def test_generates_request_id_header(client):       # response X-Request-ID matches [0-9a-f]{16}
async def test_echoes_incoming_request_id(client):        # send X-Request-ID: "abc"; response has "abc"; the http_request log line has request_id "abc"
async def test_http_request_log_fields(client, capsys):   # method, path, status, duration_ms (float), request_id
async def test_log_requests_false_suppresses(...):        # settings with log_requests=False -> no http_request line
```

- [ ] **Step 2:** Run `uv run pytest tests/test_create.py tests/test_middleware.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Routes: `POST /api/urls`, and map `AliasTaken`→409, `CodeAllocationFailed`→503. The middleware sets `request_id_var` (incoming header or `secrets.token_hex(8)`), times the request with `time.perf_counter`, logs `http_request` when `log_requests` is true, and sets the response header. Unhandled exceptions log `unhandled_error` and return 500. Log `alias_conflict` and `link_created` per spec §Logging.
- [ ] **Step 4:** Run `uv run pytest -v`. Expected: all PASS.
- [ ] **Step 5:** Commit with subject `feat: create endpoint, request logging middleware` (format: Commit messages)

### Task 5: Redirect and health

**Files:**
- Modify: `src/shortlink/app.py`
- Test: `tests/test_redirect.py`

**Interfaces:**
- Consumes: `get_link`, `create_link`
- Produces: `GET /{code}` and `GET /health`. Register `/health` and `/api/*` before `/{code}`.

- [ ] **Step 1: Write failing tests:**

```python
async def test_redirect_302(client):
    code = (await client.post("/api/urls", json={"url": "https://example.com/x"})).json()["code"]
    r = await client.get(f"/{code}")
    assert r.status_code == 302 and r.headers["location"] == "https://example.com/x"

async def test_unknown_404(client):
async def test_expired_410(client, pool):
    # INSERT directly: code "exp0001", expires_at = now() - interval '1 minute'; GET /exp0001 -> 410 {"detail": "link expired"}
async def test_not_yet_expired_302(client, pool):  # direct insert, expires_at = now() + interval '1 hour' -> 302
@pytest.mark.parametrize("path", ["/favicon.ico", "/abc!", "/a%20b", "/" + "x" * 200])
async def test_odd_paths_404(client, path):        # 404
async def test_health_200(client):                 # {"status": "ok"}
async def test_health_503_when_db_down(client, app):  # await app.state.pool.close(); GET /health -> 503 {"status": "db unavailable"}
# (expose the app as an `app` fixture alongside `client`). At startup an unreachable DB fails the lifespan: migrate needs it.
```

- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement. Return `RedirectResponse(url, status_code=302)`. Compare expiry as `link.expires_at <= datetime.now(UTC)` → 410 `{"detail": "link expired"}`. Health runs `SELECT 1`.
- [ ] **Step 4:** Run `uv run pytest -v`. Expected: all PASS.
- [ ] **Step 5:** Commit with subject `feat: redirect and health endpoints` (format: Commit messages)

### Task 6: Container, load-test harness, Stage 1 baseline

**Files:**
- Create: `Dockerfile`, `.dockerignore`, `scripts/seed.py`, `loadtest/redirect_mix.js`, `scripts/loadtest.sh`, `docs/stages/stage-1.md`, `docs/results/stage-1/`
- Modify: `compose.yaml` (add `app`, `k6`)

**Interfaces:**
- Produces:
  - `uv run python scripts/seed.py --count 1000000 --expired 0 --codes-out loadtest/data/codes.txt`. It truncates `links`, inserts rows with **explicit ids 1..N** through `copy_records_to_table`, and sets `links_id_seq` to `max(id)` if the sequence exists (skip after Task 10). Codes are unique random 7-char base62. `--expired M` adds M extra rows with `expires_at` in the past, which aren't written to the codes file. The codes file has one code per line, shuffled.
  - `scripts/loadtest.sh <stage> [label]`, with env `TARGET` (default `http://app:8000`), `VUS` (50), `DURATION` (60s), `WARMUP` (15s), `DURING_CMD` and `DURING_DELAY` (optional, for Stage 5). Writes `docs/results/stage-<stage>/<label>-{k6.json,pg.txt,redis.txt,env.txt}`.

- [ ] **Step 1:** `Dockerfile`: `python:3.13-slim`, `COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv`, `WORKDIR /app`, `uv sync --frozen --no-dev`, `ENV PATH="/app/.venv/bin:$PATH"` (so `python -m shortlink.*` uses the project env). Default command `uvicorn shortlink.app:create_app --factory --host 0.0.0.0 --port 8000 --workers 1`. Compose `app`: build `.`, env `DATABASE_URL=postgresql://shortlink:shortlink@postgres:5432/shortlink`, `LOG_REQUESTS`, `LOG_LEVEL` passed through from the host env, ports `8080:8000`, `depends_on` postgres healthy. Compose `k6`: image `grafana/k6`, profile `loadtest`, volumes `./loadtest:/loadtest`, `./docs/results:/results`.
- [ ] **Step 2:** Run `docker-compose up -d --build app && curl -s -XPOST localhost:8080/api/urls -H 'content-type: application/json' -d '{"url":"https://example.com"}'`. Expected: 201 JSON. `curl -si localhost:8080/<code>` gives `302`.
- [ ] **Step 3:** `loadtest/redirect_mix.js`:
  - `options`: `maxRedirects: 0`; `summaryTrendStats: ["avg","p(50)","p(95)","p(99)","max"]`.
  - Two `constant-vus` scenarios on the same `exec`: `warmup` (duration `WARMUP`) and `measure` (`startTime: WARMUP`, duration `DURATION`).
  - `thresholds` declare `http_req_duration{scenario:measure}`, `http_req_failed{scenario:measure}`, and `http_reqs{scenario:measure}` with always-true limits. That makes the summary export include measure-only submetrics.
  - Codes are loaded with `SharedArray` from `/loadtest/data/codes.txt`.
  - Each iteration: with probability `1/101` POST a new URL; otherwise with probability `0.01` GET a random 7-char code (unknown); otherwise GET `codes[rank]`. `rank = Math.floor(Math.exp(Math.random() * Math.log(N + 1))) - 1` (log-uniform ≈ Zipf, s = 1).
  - `check` statuses: 302 for known, 404 for unknown, 201 for create.
- [ ] **Step 4:** `scripts/loadtest.sh` runs these steps in order:
  1. `docker-compose up -d postgres` (+ redis when present).
  2. `docker-compose run --rm app python -m shortlink.migrate`.
  3. Seed from the host, using the `shortlink` DB.
  4. `LOG_REQUESTS=false LOG_LEVEL=warning docker-compose up -d --force-recreate app`, then wait for `/health`.
  5. `SELECT pg_stat_statements_reset()`, and `CONFIG RESETSTAT` when redis is present.
  6. `docker-compose run --rm k6 run --summary-export /results/stage-N/<label>-k6.json -e TARGET=... /loadtest/redirect_mix.js`, running `DURING_CMD` in the background after `DURING_DELAY` if set.
  7. Dump the top 10 rows of `pg_stat_statements` (`calls, mean_exec_time, query`) to `pg.txt`, `INFO stats` to `redis.txt` when present, and `colima list`, VUS, DURATION, WARMUP, `LOG_*`, and the git SHA to `env.txt`.
- [ ] **Step 5: Tune once.** Run `scripts/loadtest.sh 1 tune` at increasing `VUS`. Pick the highest VUS where k6's own CPU (`docker stats` during the run) stays under about 50% of one core and the error rate is 0. **Freeze** VUS, DURATION, and WARMUP as the defaults in `loadtest.sh`, and record why in `stage-1.md`.
- [ ] **Step 6:** Run `scripts/loadtest.sh 1 baseline`. Expected: `docs/results/stage-1/baseline-k6.json` exists, `http_req_failed{scenario:measure}` rate is 0, and `pg.txt` shows the redirect `SELECT` with calls ≈ redirect count.
- [ ] **Step 7:** Write `docs/stages/stage-1.md` with the sections every stage note uses: *What changed*, *Why*, *How to reproduce* (exact commands), *Results* (table: RPS, p50/p95/p99, error rate, Postgres calls for the redirect query, VM size), *What the numbers say*.
- [ ] **Step 8:** Commit `feat: container, load-test harness, stage 1 baseline` (format: Commit messages) and run `git tag stage-1`.

---

## Stage 2: Redis read-through cache

### Task 7: LinkCache and cached redirect path

**Files:**
- Create: `src/shortlink/cache.py`
- Modify: `src/shortlink/app.py`, `compose.yaml` (add `redis`), `tests/conftest.py` (fixtures `redis` (db 15, autouse `FLUSHDB`), `link_cache` (a `LinkCache` over it, TTLs from settings), `client_redis_down` (`client` with `redis_url="redis://localhost:6390/0"`))
- Test: `tests/test_cache.py`

**Interfaces:**
- Consumes: `Link`, `get_link`, `log_event`
- Produces:
  - `CacheEntry = tuple[str, datetime | None]` (long URL, expires_at)
  - `class LinkCache`: `__init__(self, redis: redis.asyncio.Redis, ttl_seconds: int, negative_ttl_seconds: int)`
    - `async get(code) -> CacheEntry | Literal["missing"] | None`. `None` means a cache miss *or* Redis error.
    - `async set(link: Link) -> None`. TTL = `min(ttl_seconds, expires_at − now)`; skip if ≤ 0.
    - `async set_missing(code) -> None`
    - `async delete(*codes) -> None`
    - Every method catches `redis.exceptions.RedisError` and `OSError`, logs `cache_unavailable` (warning, `op`, `exc_type`), and degrades (get→`None`, others no-op).
  - Key `link:{code}`. Value JSON `{"url": ..., "expires_at": "<iso>" | null}`. Tombstone value `"__missing__"`.
  - Redis client: `redis.asyncio.Redis.from_url(url, socket_connect_timeout=0.2, socket_timeout=0.2)` on `app.state.redis`.

- [ ] **Step 1:** Compose `redis`: image `redis:7`, command `redis-server --appendonly yes --appendfsync everysec`, port `6379:6379`, healthcheck `redis-cli ping`. Add `REDIS_URL=redis://redis:6379/0` to `app`.
- [ ] **Step 2: Write failing tests:**

```python
async def test_miss_then_hit_skips_db(client, redis, pool):
    # create; GET once (miss, fills cache); TRUNCATE links; GET again -> still 302 (served from cache)
async def test_cache_ttl_capped_by_expiry(client, redis, pool):
    # direct insert expires_at = now()+30s; GET; redis.ttl("link:<code>") in (1..30)
async def test_cache_ttl_default(client, redis):          # no expiry -> ttl in (86000..86400]
async def test_cached_entry_rechecked_for_expiry(client, redis):
    # redis.set("link:stale01", json with url and expires_at in the past) ; GET /stale01 -> 410
async def test_unknown_code_tombstoned(client, redis):    # GET /nope123 -> 404; redis.get("link:nope123") == b"__missing__"; ttl <= 60
async def test_create_clears_tombstone(client, redis):    # GET /fresh01 -> 404; create alias "fresh01"; GET -> 302
async def test_redirect_works_when_redis_down(client_redis_down):   # settings.redis_url = "redis://localhost:6390/0" -> create 201, GET 302, a cache_unavailable line logged
async def test_create_succeeds_when_redis_down(client_redis_down, capsys):  # 201 and cache_unavailable logged with op "delete"
async def test_health_requires_redis(client_redis_down):  # /health -> 503 {"status": "redis unavailable"}
```

- [ ] **Step 3:** Run `docker-compose up -d redis && uv run pytest tests/test_cache.py -v`. Expected: FAIL.
- [ ] **Step 4:** Implement. Redirect: `cache.get` → on hit, check expiry → 302/410; on `"missing"` → 404; on `None` → `get_link` → `cache.set(link)` (if not expired) or `cache.set_missing(code)` → respond. Log `cache_hit`/`cache_miss` (debug). Create: after the insert, `await cache.delete(code)`. `/health`: `SELECT 1` plus `PING`.
- [ ] **Step 5:** Run `uv run pytest -v`. Expected: all PASS.
- [ ] **Step 6:** Commit with subject `feat: redis read-through cache with negative caching` (format: Commit messages)

### Task 8: Stage 2 measurement

**Files:** Create `docs/stages/stage-2.md`, `docs/results/stage-2/`

- [ ] **Step 1:** Run `scripts/loadtest.sh 2 cache` with the frozen parameters. Expected: error rate 0. `redis.txt` shows `keyspace_hits` well above `keyspace_misses`. `pg.txt` shows redirect `SELECT` calls far below Stage 1's.
- [ ] **Step 2:** Write `stage-2.md` with the same sections. Results compare against `docs/results/stage-1/baseline-*`: RPS, p50/p95/p99, redirect-query calls, hit ratio = hits / (hits + misses).
- [ ] **Step 3:** Commit `docs: stage 2 measurements` (format: Commit messages, results variant) and run `git tag stage-2`.

---

## Stage 3: Counter-based codes

### Task 9: Base62 and scramble

**Files:**
- Modify: `src/shortlink/codes.py`
- Test: `tests/test_codes.py`

**Interfaces:**
- Produces: `CODE_SPACE = 62 ** 7` (3_521_614_606_208), `SCRAMBLE_A: int`, `SCRAMBLE_B: int`, `encode_base62(n: int) -> str` (left-padded with `"0"` to 7; `ValueError` if `n < 0` or `n >= CODE_SPACE`), `decode_base62(s: str) -> int`, `scramble(n: int) -> int` = `(A*n + B) % CODE_SPACE`, `unscramble(n: int) -> int` (uses `pow(A, -1, CODE_SPACE)`), `code_for_id(n: int) -> str` = `encode_base62(scramble(n))`

- [ ] **Step 1: Write failing tests:**

```python
def test_encode_known_values():
    assert encode_base62(0) == "0000000" and encode_base62(61) == "000000z"
    assert encode_base62(62) == "0000010" and encode_base62(CODE_SPACE - 1) == "zzzzzzz"
def test_encode_out_of_range():           # -1 and CODE_SPACE raise ValueError
def test_roundtrip_base62():              # for n in sample (0, 1, 61, 62, 10**9, CODE_SPACE-1) + 1000 random: decode(encode(n)) == n
def test_scramble_constants_valid():      # math.gcd(SCRAMBLE_A, CODE_SPACE) == 1; 0 <= SCRAMBLE_B < CODE_SPACE
def test_scramble_roundtrip():            # unscramble(scramble(n)) == n over the same sample
def test_scramble_no_collisions_on_range():   # len({scramble(n) for n in range(1, 100_001)}) == 100_000
def test_consecutive_ids_dont_look_sequential():  # code_for_id(1..20): no two share a 5-char prefix
```

- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement. Choose `SCRAMBLE_A` as a large odd number not divisible by 31, and `SCRAMBLE_B` any value in range. Add a comment saying this hides ordering but isn't cryptographic (spec §Stage 3).
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit with subject `feat: base62 encoding and affine scramble` (format: Commit messages)

### Task 10: ID allocator, counter reconcile, switch create path

**Files:**
- Create: `src/shortlink/ids.py`, `migrations/002_app_assigned_ids.sql`, `scripts/collision_trend.py`
- Modify: `src/shortlink/links.py`, `src/shortlink/app.py`, `scripts/seed.py` (skip the sequence when absent)
- Test: `tests/test_ids.py`, `tests/test_create.py`

**Interfaces:**
- Consumes: `code_for_id`, `Settings.id_block_size`, `log_event`
- Produces:
  - `COUNTER_KEY = "shortlink:id_counter"`
  - `class IdAllocator`: `__init__(self, redis, pool, block_size: int)`, `async next_id() -> int`, `invalidate() -> None`. An `asyncio.Lock` guards `(next, end, reconciled)`. When the block is exhausted: if not `reconciled`, `await reconcile_counter(redis, pool)` and set it. Then `end = await redis.incrby(COUNTER_KEY, block_size)`, `next = end - block_size + 1`, and log `id_block_reserved` (debug, `block_start`, `block_size`). `invalidate()` discards the current block and clears `reconciled`. Redis errors propagate. **Reconcile is lazy, not in the lifespan**, so the app still starts (and redirects) with Redis down.
  - `async def reconcile_counter(redis, pool) -> None`. Runs this script with `ARGV[1] = SELECT coalesce(max(id), 0) FROM links`, and logs `id_counter_reconciled` (warning, `old_value`, `new_value`) when raised:

```lua
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local target = tonumber(ARGV[1])
if cur < target then redis.call('SET', KEYS[1], target) end
return {cur, math.max(cur, target)}
```

  - `create_link(pool, req, allocator: IdAllocator) -> Link`. Every insert (generated and alias) takes `id = await allocator.next_id()`. Generated: `code = code_for_id(id)`. Branch on `UniqueViolationError.constraint_name`: `links_code_key` on the generated path → take the next id (log `code_collision_retry`); `links_code_key` on the alias path → `AliasTaken`; `links_pkey` → `allocator.invalidate()` then take the next id (the counter was behind the table, e.g. Redis lost data; this re-reconciles). Up to 5 attempts, then `CodeAllocationFailed`. `random_code` stays in `codes.py` (the seed uses it) but the create path no longer uses it. Allocator Redis errors → `CodeAllocationFailed` → 503.

- [ ] **Step 1:** `002_app_assigned_ids.sql`: `ALTER TABLE links ALTER COLUMN id DROP DEFAULT; DROP SEQUENCE IF EXISTS links_id_seq;`
- [ ] **Step 2: Write failing tests:**

```python
async def test_blocks_are_disjoint_across_allocators(redis):
    a, b = IdAllocator(redis, 10), IdAllocator(redis, 10)
    ids = [await a.next_id() for _ in range(15)] + [await b.next_id() for _ in range(15)]
    assert len(set(ids)) == 30
async def test_concurrent_next_id_unique(redis):      # 500 gathered next_id() on one allocator (block 50) -> 500 distinct
async def test_reconcile_raises_low_counter(redis, pool):   # insert row id 5000; SET counter 10; reconcile -> GET == 5000; warning logged
async def test_reconcile_keeps_higher_counter(redis, pool): # counter 9000, max id 5000 -> stays 9000, no warning
async def test_concurrent_generated_creates_unique(client):     # 200 gathered creates -> 200 x 201, 200 distinct codes
async def test_generated_code_skips_existing_alias(client, redis):
    await redis.set(COUNTER_KEY, 41_000)                    # the next block starts at 41_001
    taken = code_for_id(41_002)                             # the alias path consumes id 41_001
    assert (await client.post("/api/urls", json={"url": "https://e.com", "alias": taken})).status_code == 201
    r = await client.post("/api/urls", json={"url": "https://e.com"})
    assert r.status_code == 201 and r.json()["code"] != taken
async def test_create_503_when_redis_down(client_redis_down, pool):   # app starts; generated create -> 503; a directly inserted row still redirects 302
async def test_pkey_collision_triggers_reconcile(client, redis, pool):
    # SET counter 41_000 (reconcile keeps it: table empty) ; create once (reserves block 41_001..42_000)
    # INSERT rows with ids 41_002..43_000 directly ; SET counter 0 (simulated Redis loss)
    # next create -> 201, its row id > 43_000 ; an id_counter_reconciled warning is logged
```

  `client` builds a fresh app per test, so the allocator starts with no block. Existing Stage 1 tests stay unchanged, except `test_collision_retries_then_503`: now monkeypatch `shortlink.links.code_for_id` to return a constant.
- [ ] **Step 3:** Run the tests. Expected: FAIL.
- [ ] **Step 4:** Implement. Put the allocator on `app.state.allocator`.
- [ ] **Step 5:** Run `uv run pytest -v`. Expected: all PASS.
- [ ] **Step 6:** `scripts/collision_trend.py` prints a table for n in 10M, 1B, 100B, 1T, 3T: collision probability `p = n / CODE_SPACE` and expected attempts `1 / (1 - p)` for random codes. Counter codes always take 1 attempt. Run `uv run python scripts/collision_trend.py`. Expected: 100B ≈ 2.8% / 1.03 attempts, and 3T ≈ 85% / 6.8 attempts.
- [ ] **Step 7:** Commit with subject `feat: block-allocated counter ids with scrambled base62 codes` (format: Commit messages)

### Task 11: Stage 3 measurement

- [ ] **Step 1:** Run `scripts/loadtest.sh 3 counter`. Expected: error rate 0.
- [ ] **Step 2:** Write `docs/stages/stage-3.md`. Compare create-path latency against Stage 2: k6 `http_req_duration` filtered to POSTs. Tag requests with `{ kind: "create" }` / `{ kind: "redirect" }` in `redirect_mix.js` (add the tag and matching thresholds now, and note in stage-3.md that earlier stages' JSON lacks the split). Include the `collision_trend.py` table, the Redis-down trade-off, and the "not cryptographic" note.
- [ ] **Step 3:** Commit `docs: stage 3 measurements` (format: Commit messages, results variant) and run `git tag stage-3`.

---

## Stage 4: Horizontal scaling

### Task 12: nginx, replicas, measurement

**Files:**
- Create: `docker/nginx/nginx.conf`, `docs/stages/stage-4.md`, `docs/results/stage-4/`
- Modify: `compose.yaml`, `scripts/loadtest.sh`

- [ ] **Step 1:** `nginx.conf`: `upstream app { server app:8000; keepalive 64; }`, `listen 8080`, `proxy_pass http://app`, `proxy_http_version 1.1`, `proxy_set_header Connection ""`, `proxy_set_header X-Request-ID $request_id`, `proxy_set_header Host $host`. Compose: add `nginx` (image `nginx:1.27`, port `8080:8080`, depends on app), and **remove** `ports` from `app` so it can scale. nginx resolves `app` to all replica IPs only at start, so **`loadtest.sh` must start nginx after scaling** (`docker-compose up -d --scale app=$REPLICAS app && docker-compose up -d --force-recreate nginx`). Add `REPLICAS` (default 1) to `loadtest.sh`, and change the default `TARGET` to `http://nginx:8080`.
- [ ] **Step 2:** Pool sizing: `DB_POOL_MAX=10` per replica. 4 replicas × 10 + cleanup 2 + tests/psql headroom < Postgres default `max_connections` 100. Write the arithmetic in `stage-4.md`.
- [ ] **Step 3: Verify round-robin and request IDs.** Run `docker-compose up -d --scale app=3 app && docker-compose up -d --force-recreate nginx`, then 30 × `curl -s -o /dev/null localhost:8080/health`, then `docker-compose logs app | grep '^.*{' | sed 's/^[^{]*//' | jq -r 'select(.event=="http_request") | .instance' | sort | uniq -c`. Expected: 3 instances, about 10 each. Every line's `request_id` is 32 hex chars (nginx `$request_id`).
- [ ] **Step 4:** Run `REPLICAS=1 scripts/loadtest.sh 4 n1`, then `n2`, then `n4`. Expected: error rate 0 for each. Also re-run Stage 3 (`n1`) through nginx so the nginx hop itself is measured.
- [ ] **Step 5:** Write `stage-4.md`: RPS and p99 vs N, the nginx overhead (n1 vs Stage 3), where scaling flattens and why (`docker stats` CPU for k6/postgres/redis/app during n4, VM CPUs from `env.txt`).
- [ ] **Step 6:** Commit `feat: nginx load balancing across app replicas` (format: Commit messages, with both "How to review" and "How to read the results") and run `git tag stage-4`.

---

## Stage 5: Expiry cleanup

### Task 13: Cleanup worker

**Files:**
- Create: `src/shortlink/cleanup.py`
- Modify: `compose.yaml` (service `cleanup`: same build, command `python -m shortlink.cleanup`, `DB_POOL_MAX=2`)
- Test: `tests/test_cleanup.py`

**Interfaces:**
- Consumes: `create_pool`, `LinkCache`, `configure_logging`, `log_event`
- Produces:
  - `async def run_batch(pool, cache: LinkCache, batch_size: int = 1000) -> int`: the spec §Stage 5 `DELETE … FOR UPDATE SKIP LOCKED … RETURNING code`, then `cache.delete(*codes)` when any were deleted, logs `cleanup_batch` (`deleted`, `duration_ms`) **only when `deleted > 0`** (keeps idle logs quiet), returns the count
  - `async def drain(pool, cache, batch_size: int = 1000) -> int`: repeats `run_batch` while it returns `batch_size`, and returns the total
  - `async def run_forever(settings: Settings, interval_seconds: float = 30) -> None`: `drain`, then sleep, in a loop. `__main__` runs `configure_logging("cleanup", ...)` and `run_forever`.

- [ ] **Step 1: Write failing tests:**

```python
async def test_run_batch_deletes_only_expired(pool, link_cache):
    # insert 3 expired (expires_at < now()), 2 future, 2 no-expiry -> run_batch == 3; 4 rows remain
async def test_run_batch_evicts_cache(pool, link_cache, redis):   # expired row with link:<code> cached -> key gone after
async def test_batch_size_respected(pool, link_cache):            # 25 expired, batch_size=10 -> run_batch == 10; drain == 15 after
async def test_two_workers_no_double_delete(pool, link_cache):    # 50 expired; gather(drain(...), drain(...)) totals 50
async def test_expired_alias_free_after_cleanup(client, pool, link_cache):
    # direct insert alias "oldone1" expired; create alias "oldone1" -> 409; drain; create -> 201; GET -> 302
async def test_expired_returns_404_after_cleanup(client, pool, link_cache):  # 410 before drain, 404 after
```

- [ ] **Step 2:** Run the tests. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `uv run pytest -v`. Expected: all PASS. Run `docker-compose up -d --build cleanup && docker-compose logs cleanup`. Expected: a `startup` line from `service: "cleanup"` and no `error` lines.
- [ ] **Step 5:** Commit with subject `feat: batched expiry cleanup worker` (format: Commit messages)

### Task 14: Stage 5 measurement

- [ ] **Step 1: Big delete.** With `docker-compose stop cleanup`, run `scripts/loadtest.sh` with seed `--expired 2000000` (add a `SEED_EXPIRED` env to `loadtest.sh`), `DURING_DELAY=20`, and `DURING_CMD='docker-compose exec -T postgres psql -U shortlink -c "DELETE FROM links WHERE expires_at < now()"'`, label `bigdelete`.
- [ ] **Step 2: Batched.** The same seed, with `DURING_CMD='docker-compose up -d cleanup'`, label `batched`.
- [ ] **Step 3:** For each run, record redirect p99 and max, create p99, how long the delete took (psql `\timing` / sum of `cleanup_batch.duration_ms`), WAL bytes (`SELECT wal_bytes FROM pg_stat_wal` before and after, in `loadtest.sh` when `DURING_CMD` is set), and the count of `still waiting for` lines in `docker-compose logs postgres`. Postgres reads don't block on deletes (MVCC), so lock waits may be near zero. **Report what you observe, whatever it is.** The note explains which costs batching actually reduced on this machine.
- [ ] **Step 4:** Write `docs/stages/stage-5.md`.
- [ ] **Step 5:** Commit `docs: stage 5 measurements` (format: Commit messages, results variant) and run `git tag stage-5`.
