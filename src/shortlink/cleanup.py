"""Batched expiry cleanup worker: `python -m shortlink.cleanup`.

Deleting expired links is reclaiming work, never a correctness requirement:
reads already check `expires_at`, so cleanup only frees space and aliases.

Batches keep a large cleanup from holding locks on many rows at once, and
`SKIP LOCKED` lets several workers run at the same time without deleting the
same row twice.
"""

import asyncio
import contextlib
import logging
import signal
import time

import asyncpg
from redis.asyncio import Redis

from shortlink import __version__
from shortlink.cache import LinkCache
from shortlink.config import Settings
from shortlink.db import create_pool
from shortlink.logging import configure_logging, log_event

BATCH_SIZE = 1000

# Spec §Stage 5: the subquery passes over rows other workers hold, in expiry
# order so the oldest go first.
DELETE_BATCH = """
DELETE FROM links
WHERE id IN (
    SELECT id FROM links
    WHERE expires_at < now()
    ORDER BY expires_at
    LIMIT $1
    FOR UPDATE SKIP LOCKED)
RETURNING code
"""

logger = logging.getLogger("shortlink.cleanup")


async def run_batch(pool: asyncpg.Pool, cache: LinkCache, batch_size: int = BATCH_SIZE) -> int:
    """Delete one batch of expired links, evict their cache keys, return the count."""
    started = time.perf_counter()
    rows = await pool.fetch(DELETE_BATCH, batch_size)
    if not rows:
        return 0
    codes = [row["code"] for row in rows]
    await cache.delete(*codes)
    log_event(
        logger,
        logging.INFO,
        "cleanup_batch",
        deleted=len(codes),
        duration_ms=(time.perf_counter() - started) * 1000,
    )
    return len(codes)


async def drain(pool: asyncpg.Pool, cache: LinkCache, batch_size: int = BATCH_SIZE) -> int:
    """Keep deleting full batches; return how many links this call removed."""
    total = 0
    while True:
        deleted = await run_batch(pool, cache, batch_size)
        total += deleted
        if deleted < batch_size:
            return total


async def _connect(settings: Settings, interval_seconds: float) -> asyncpg.Pool:
    """Open the pool, retrying like a failed drain: Postgres may not be up yet."""
    while True:
        try:
            return await create_pool(settings)
        except Exception:  # noqa: BLE001 - an unreachable database must not end the worker
            log_event(logger, logging.ERROR, "cleanup_failed", exc_info=True)
            await asyncio.sleep(interval_seconds)


async def run_forever(settings: Settings, interval_seconds: float = 30.0) -> None:
    log_event(logger, logging.INFO, "startup", version=__version__)
    redis = Redis.from_url(settings.redis_url, socket_connect_timeout=0.2, socket_timeout=0.2)
    cache = LinkCache(redis, settings.link_cache_ttl_seconds, settings.negative_cache_ttl_seconds)
    pool: asyncpg.Pool | None = None
    try:
        pool = await _connect(settings, interval_seconds)
        while True:
            try:
                await drain(pool, cache)
            except Exception:  # noqa: BLE001 - a failed drain must not end the loop
                log_event(logger, logging.ERROR, "cleanup_failed", exc_info=True)
            await asyncio.sleep(interval_seconds)
    finally:
        await redis.aclose()
        if pool is not None:
            await pool.close()
        log_event(logger, logging.INFO, "shutdown", version=__version__)


async def _run_until_terminated(settings: Settings) -> None:
    # As a container's PID 1, Python ignores SIGTERM unless it installs a
    # handler, so `docker-compose stop` would wait out its timeout and SIGKILL
    # the worker without a `shutdown` line. Cancelling runs the `finally` above.
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await run_forever(settings)


def main() -> None:
    settings = Settings.from_env()
    configure_logging("cleanup", settings.log_level)
    asyncio.run(_run_until_terminated(settings))


if __name__ == "__main__":
    main()
