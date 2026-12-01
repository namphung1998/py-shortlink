"""Redis read-through cache for links.

Every method degrades instead of raising: a cache problem must never fail a
request. `get` answers `None` (the caller falls back to Postgres), and the
write methods do nothing.
"""

import json
import logging
from datetime import UTC, datetime
from typing import Literal

from redis.asyncio import Redis
from redis.exceptions import RedisError

from shortlink.links import Link
from shortlink.logging import log_event

CacheEntry = tuple[str, datetime | None]

MISSING_TOMBSTONE = b"__missing__"

logger = logging.getLogger("shortlink.cache")


def _key(code: str) -> str:
    return f"link:{code}"


class LinkCache:
    def __init__(self, redis: Redis, ttl_seconds: int, negative_ttl_seconds: int) -> None:
        self.redis = redis
        self.ttl_seconds = ttl_seconds
        self.negative_ttl_seconds = negative_ttl_seconds

    async def get(self, code: str) -> CacheEntry | Literal["missing"] | None:
        """The cached entry, `"missing"` for a tombstone, `None` for a miss or Redis error."""
        try:
            raw = await self.redis.get(_key(code))
        except (RedisError, OSError) as exc:
            self._log_unavailable("get", exc)
            return None
        if raw is None:
            return None
        if raw == MISSING_TOMBSTONE:
            return "missing"
        value = json.loads(raw)
        expires_at = value["expires_at"]
        return value["url"], None if expires_at is None else datetime.fromisoformat(expires_at)

    async def set(self, link: Link) -> None:
        ttl = self.ttl_seconds
        if link.expires_at is not None:
            remaining = int((link.expires_at - datetime.now(UTC)).total_seconds())
            ttl = min(ttl, remaining)
        if ttl <= 0:
            return
        value = json.dumps(
            {
                "url": link.long_url,
                "expires_at": None if link.expires_at is None else link.expires_at.isoformat(),
            }
        )
        try:
            await self.redis.set(_key(link.code), value, ex=ttl)
        except (RedisError, OSError) as exc:
            self._log_unavailable("set", exc)

    async def set_missing(self, code: str) -> None:
        try:
            await self.redis.set(_key(code), MISSING_TOMBSTONE, ex=self.negative_ttl_seconds)
        except (RedisError, OSError) as exc:
            self._log_unavailable("set_missing", exc)

    async def delete(self, *codes: str) -> None:
        try:
            await self.redis.delete(*(_key(code) for code in codes))
        except (RedisError, OSError) as exc:
            self._log_unavailable("delete", exc)

    @staticmethod
    def _log_unavailable(op: str, exc: Exception) -> None:
        log_event(logger, logging.WARNING, "cache_unavailable", op=op, exc_type=type(exc).__name__)
