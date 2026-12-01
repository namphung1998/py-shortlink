import dataclasses
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import pytest
from asgi_lifespan import LifespanManager
from redis.asyncio import Redis

from shortlink.app import create_app
from shortlink.cache import LinkCache
from shortlink.config import Settings
from shortlink.db import create_pool
from shortlink.migrate import migrate

TEST_DATABASE_URL = "postgresql://shortlink:shortlink@localhost:5432/shortlink_test"
TEST_REDIS_URL = "redis://localhost:6379/15"
SCRATCH_DATABASE = "shortlink_migrate_test"
UNREACHABLE_REDIS_URL = "redis://localhost:6390/0"

# Fixtures that talk to the `links` table. A test using any of them starts on a migrated, empty table.
# The app behind them also talks to Redis, so those tests start with an empty Redis db 15 too.
DATABASE_FIXTURES = {"pool", "app", "client", "client_for", "client_redis_down"}
# Fixtures that talk to Redis only. Tests using one start with an empty Redis db 15.
REDIS_FIXTURES = {"redis", "link_cache"}


def dsn_for_database(dsn: str, database: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{database}"))


@pytest.fixture
def settings() -> Settings:
    return dataclasses.replace(
        Settings.from_env(), database_url=TEST_DATABASE_URL, redis_url=TEST_REDIS_URL
    )


@pytest.fixture(autouse=True)
async def clean_db(request, settings):
    """Reset state for tests that use a DATABASE_FIXTURES or REDIS_FIXTURES fixture.

    Opt-in by fixture name, so tests that need no services never connect to any.
    DATABASE_FIXTURES: migrate and empty `links`, and FLUSHDB Redis db 15 (cached
    entries and tombstones would otherwise leak between tests).
    REDIS_FIXTURES: FLUSHDB only.
    """
    uses_database = not DATABASE_FIXTURES.isdisjoint(request.fixturenames)
    uses_redis = uses_database or not REDIS_FIXTURES.isdisjoint(request.fixturenames)
    if uses_database:
        await migrate(settings.database_url)
        connection = await asyncpg.connect(settings.database_url)
        try:
            await connection.execute("TRUNCATE links")
        finally:
            await connection.close()
    if uses_redis:
        flusher = Redis.from_url(settings.redis_url)
        try:
            await flusher.flushdb()
        finally:
            await flusher.aclose()


@pytest.fixture
async def pool(settings, clean_db):
    pool = await create_pool(settings)
    yield pool
    await pool.close()


@pytest.fixture
def unreachable_redis_url() -> str:
    return UNREACHABLE_REDIS_URL


@pytest.fixture
async def redis(settings, clean_db):
    """A client on Redis db 15, the same db the app under test uses."""
    client = Redis.from_url(settings.redis_url)
    yield client
    await client.aclose()


@pytest.fixture
def link_cache(redis, settings) -> LinkCache:
    return LinkCache(redis, settings.link_cache_ttl_seconds, settings.negative_cache_ttl_seconds)


@pytest.fixture
async def fresh_db_dsn(settings):
    """A scratch database with no tables, created through the `postgres` maintenance DB."""
    admin = await asyncpg.connect(dsn_for_database(settings.database_url, "postgres"))
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH_DATABASE} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {SCRATCH_DATABASE}")
    finally:
        await admin.close()
    return dsn_for_database(settings.database_url, SCRATCH_DATABASE)


@asynccontextmanager
async def running_app(settings: Settings):
    """A fresh app with startup and shutdown run."""
    app = create_app(settings)
    async with LifespanManager(app):
        yield app


@asynccontextmanager
async def running_client(settings: Settings):
    """An HTTP client talking to a fresh app, with startup and shutdown run."""
    async with running_app(settings) as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
            yield http_client


@pytest.fixture
async def app(settings, clean_db):
    async with running_app(settings) as running:
        yield running


@pytest.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


@pytest.fixture
def client_for(clean_db):
    """`running_client`, for tests that need settings other than the defaults."""
    return running_client


@pytest.fixture
async def client_redis_down(settings, clean_db):
    """`client` against an app whose Redis URL points at a port nothing listens on."""
    async with running_client(
        dataclasses.replace(settings, redis_url=UNREACHABLE_REDIS_URL)
    ) as http_client:
        yield http_client
