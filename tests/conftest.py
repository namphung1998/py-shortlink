import dataclasses
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import pytest
from asgi_lifespan import LifespanManager

from shortlink.app import create_app
from shortlink.config import Settings
from shortlink.db import create_pool
from shortlink.migrate import migrate

TEST_DATABASE_URL = "postgresql://shortlink:shortlink@localhost:5432/shortlink_test"
TEST_REDIS_URL = "redis://localhost:6379/15"
SCRATCH_DATABASE = "shortlink_migrate_test"

# Fixtures that talk to the `links` table. A test using any of them starts on a migrated, empty table.
DATABASE_FIXTURES = {"pool", "app", "client", "client_for"}


def dsn_for_database(dsn: str, database: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{database}"))


@pytest.fixture
def settings() -> Settings:
    return dataclasses.replace(
        Settings.from_env(), database_url=TEST_DATABASE_URL, redis_url=TEST_REDIS_URL
    )


@pytest.fixture(autouse=True)
async def clean_db(request, settings):
    """Migrate and empty `links` for tests that use a DATABASE_FIXTURES fixture."""
    if DATABASE_FIXTURES.isdisjoint(request.fixturenames):
        return
    await migrate(settings.database_url)
    connection = await asyncpg.connect(settings.database_url)
    try:
        await connection.execute("TRUNCATE links")
    finally:
        await connection.close()


@pytest.fixture
async def pool(settings, clean_db):
    pool = await create_pool(settings)
    yield pool
    await pool.close()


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
