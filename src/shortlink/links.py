"""Link storage: plain SQL against the `links` table.

Both create paths insert and catch the unique violation, rather than checking
first and inserting after: a check-then-insert lets two requests both pass the
check, and the loser then fails anyway.

From Stage 3 the id is app-assigned by `IdAllocator`, and a generated code is
derived from that id, so the app knows the code before it touches Postgres.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

import asyncpg
from redis.exceptions import RedisError

from shortlink.codes import code_for_id
from shortlink.ids import IdAllocator
from shortlink.logging import log_event
from shortlink.models import CreateLinkRequest

MAX_CODE_ATTEMPTS = 5

logger = logging.getLogger("shortlink.links")

INSERT_LINK = (
    "INSERT INTO links (id, code, long_url, is_custom, expires_at) "
    "VALUES ($1, $2, $3, $4, $5) "
    "RETURNING id, code, long_url, is_custom, created_at, expires_at"
)
SELECT_LINK = (
    "SELECT id, code, long_url, is_custom, created_at, expires_at FROM links WHERE code = $1"
)


@dataclass(frozen=True)
class Link:
    id: int
    code: str
    long_url: str
    is_custom: bool
    created_at: datetime
    expires_at: datetime | None


class AliasTaken(Exception):
    pass


class CodeAllocationFailed(Exception):
    pass


def _link_from_row(row: asyncpg.Record) -> Link:
    return Link(**dict(row))


async def create_link(pool: asyncpg.Pool, req: CreateLinkRequest, allocator: IdAllocator) -> Link:
    is_custom = req.alias is not None
    for attempt in range(1, MAX_CODE_ATTEMPTS + 1):
        try:
            link_id = await allocator.next_id()
        except (RedisError, OSError) as error:
            # Redis is where ids come from; without it this request cannot create.
            raise CodeAllocationFailed("redis unavailable for id allocation") from error
        code = req.alias if is_custom else code_for_id(link_id)
        try:
            row = await pool.fetchrow(
                INSERT_LINK, link_id, code, req.url, is_custom, req.expires_at
            )
        except asyncpg.UniqueViolationError as error:
            if error.constraint_name == "links_code_key":
                if is_custom:
                    log_event(logger, logging.INFO, "alias_conflict", code=code)
                    raise AliasTaken(code) from None
                # A generated code equals an existing 7-char alias: take the next id.
                log_event(logger, logging.WARNING, "code_collision_retry", attempt=attempt)
                continue
            if error.constraint_name == "links_pkey":
                # The counter was behind the table: re-reconcile and reserve again.
                allocator.invalidate()
                continue
            raise
        link = _link_from_row(row)
        log_event(
            logger,
            logging.INFO,
            "link_created",
            code=link.code,
            is_custom=link.is_custom,
            has_expiry=link.expires_at is not None,
        )
        return link
    raise CodeAllocationFailed(f"no free code after {MAX_CODE_ATTEMPTS} attempts")


async def get_link(pool: asyncpg.Pool, code: str) -> Link | None:
    row = await pool.fetchrow(SELECT_LINK, code)
    return None if row is None else _link_from_row(row)
