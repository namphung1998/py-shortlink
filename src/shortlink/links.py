"""Link storage: plain SQL against the `links` table.

Both create paths insert and catch the unique violation, rather than checking
first and inserting after: a check-then-insert lets two requests both pass the
check, and the loser then fails anyway.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

import asyncpg

from shortlink.codes import random_code
from shortlink.logging import log_event
from shortlink.models import CreateLinkRequest

MAX_CODE_ATTEMPTS = 5

logger = logging.getLogger("shortlink.links")

INSERT_LINK = (
    "INSERT INTO links (code, long_url, is_custom, expires_at) VALUES ($1, $2, $3, $4) "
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


async def create_link(pool: asyncpg.Pool, req: CreateLinkRequest) -> Link:
    if req.alias is not None:
        try:
            row = await pool.fetchrow(INSERT_LINK, req.alias, req.url, True, req.expires_at)
        except asyncpg.UniqueViolationError:
            log_event(logger, logging.INFO, "alias_conflict", code=req.alias)
            raise AliasTaken(req.alias) from None
        link = _link_from_row(row)
    else:
        link = await _insert_with_random_code(pool, req)
    log_event(
        logger,
        logging.INFO,
        "link_created",
        code=link.code,
        is_custom=link.is_custom,
        has_expiry=link.expires_at is not None,
    )
    return link


async def _insert_with_random_code(pool: asyncpg.Pool, req: CreateLinkRequest) -> Link:
    for attempt in range(1, MAX_CODE_ATTEMPTS + 1):
        try:
            row = await pool.fetchrow(INSERT_LINK, random_code(), req.url, False, req.expires_at)
        except asyncpg.UniqueViolationError:
            log_event(logger, logging.WARNING, "code_collision_retry", attempt=attempt)
            continue
        return _link_from_row(row)
    raise CodeAllocationFailed(f"no free code after {MAX_CODE_ATTEMPTS} attempts")


async def get_link(pool: asyncpg.Pool, code: str) -> Link | None:
    row = await pool.fetchrow(SELECT_LINK, code)
    return None if row is None else _link_from_row(row)
