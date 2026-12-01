import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str
    base_url: str
    db_pool_min: int
    db_pool_max: int
    log_level: str
    log_requests: bool
    link_cache_ttl_seconds: int
    negative_cache_ttl_seconds: int
    id_block_size: int

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        return cls(
            database_url=env(
                "DATABASE_URL", "postgresql://shortlink:shortlink@localhost:5432/shortlink"
            ),
            redis_url=env("REDIS_URL", "redis://localhost:6379/0"),
            base_url=env("BASE_URL", "http://localhost:8080"),
            db_pool_min=int(env("DB_POOL_MIN", "1")),
            db_pool_max=int(env("DB_POOL_MAX", "10")),
            log_level=env("LOG_LEVEL", "info"),
            log_requests=_env_bool("LOG_REQUESTS", True),
            link_cache_ttl_seconds=int(env("LINK_CACHE_TTL_SECONDS", "86400")),
            negative_cache_ttl_seconds=int(env("NEGATIVE_CACHE_TTL_SECONDS", "60")),
            id_block_size=int(env("ID_BLOCK_SIZE", "1000")),
        )
