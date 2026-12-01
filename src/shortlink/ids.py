"""Block-allocated link ids: a Redis counter, reconciled against Postgres.

Each process reserves a block with one `INCRBY`, then hands ids out locally, so
the create path costs one Redis round trip per block, not per link. Blocks are
disjoint across processes by construction, which is what lets Stage 4 scale out.

Redis is the only copy of the counter while it runs. If Redis loses it (restart
without AOF, failover), the counter could fall behind `max(id)` and reissue ids.
`reconcile_counter` raises it back to `max(id)` with a compare-and-set, and the
`links_pkey` retry in `create_link` re-runs it after a collision. The check is
lazy — before the first block and after a pkey collision — never at startup, so
the app still starts and serves redirects while Redis is down.
"""

import asyncio
import logging

import asyncpg
from redis.asyncio import Redis

from shortlink.logging import log_event

COUNTER_KEY = "shortlink:id_counter"

MAX_ID_SQL = "SELECT coalesce(max(id), 0) FROM links"

# Compare-and-set: never lower the counter. Returns {old, new}.
RECONCILE_SCRIPT = """
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local target = tonumber(ARGV[1])
if cur < target then redis.call('SET', KEYS[1], target) end
return {cur, math.max(cur, target)}
"""

logger = logging.getLogger("shortlink.ids")


async def reconcile_counter(redis: Redis, pool: asyncpg.Pool) -> None:
    max_id = await pool.fetchval(MAX_ID_SQL)
    old_value, new_value = await redis.eval(RECONCILE_SCRIPT, 1, COUNTER_KEY, max_id)
    if new_value > old_value:
        log_event(
            logger,
            logging.WARNING,
            "id_counter_reconciled",
            old_value=old_value,
            new_value=new_value,
        )


class IdAllocator:
    def __init__(self, redis: Redis, pool: asyncpg.Pool, block_size: int) -> None:
        self.redis = redis
        self.pool = pool
        self.block_size = block_size
        self._next = 1
        self._end = 0
        self._reconciled = False
        self._lock = asyncio.Lock()

    async def next_id(self) -> int:
        async with self._lock:
            if self._next > self._end:
                await self._reserve_block()
            next_id = self._next
            self._next += 1
            return next_id

    def invalidate(self) -> None:
        """Discard the rest of the block; the next `next_id` reconciles and reserves.

        Called after a `links_pkey` collision, which means the counter was behind
        the table. Exhausting the block forces `_reserve_block` to reconcile first,
        so the next block starts above `max(id)`.
        """
        self._next = self._end + 1
        self._reconciled = False

    async def _reserve_block(self) -> None:
        if not self._reconciled:
            await reconcile_counter(self.redis, self.pool)
            self._reconciled = True
        end = await self.redis.incrby(COUNTER_KEY, self.block_size)
        self._next = end - self.block_size + 1
        self._end = end
        log_event(
            logger,
            logging.DEBUG,
            "id_block_reserved",
            block_start=self._next,
            block_size=self.block_size,
        )
