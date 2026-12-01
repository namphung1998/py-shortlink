import pytest

from shortlink.config import Settings

SETTINGS_ENV_VARS = [
    "DATABASE_URL",
    "REDIS_URL",
    "BASE_URL",
    "DB_POOL_MIN",
    "DB_POOL_MAX",
    "LOG_LEVEL",
    "LOG_REQUESTS",
    "LINK_CACHE_TTL_SECONDS",
    "NEGATIVE_CACHE_TTL_SECONDS",
    "ID_BLOCK_SIZE",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in SETTINGS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_defaults():
    settings = Settings.from_env()
    assert settings == Settings(
        database_url="postgresql://shortlink:shortlink@localhost:5432/shortlink",
        redis_url="redis://localhost:6379/0",
        base_url="http://localhost:8080",
        db_pool_min=1,
        db_pool_max=10,
        log_level="info",
        log_requests=True,
        link_cache_ttl_seconds=86400,
        negative_cache_ttl_seconds=60,
        id_block_size=1000,
    )


def test_env_override(monkeypatch):
    monkeypatch.setenv("LOG_REQUESTS", "false")
    monkeypatch.setenv("DB_POOL_MAX", "7")
    settings = Settings.from_env()
    assert settings.log_requests is False
    assert settings.db_pool_max == 7
