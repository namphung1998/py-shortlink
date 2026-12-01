"""Seed the `links` table with a fixed dataset for load tests.

    uv run python scripts/seed.py --count 1000000 --expired 0 --codes-out loadtest/data/codes.txt

Truncates `links`, then inserts rows with explicit ids 1..N through COPY
(`copy_records_to_table`). The codes file gets one code per line, shuffled,
for the k6 script to pick redirect targets from. `--expired M` adds M more
rows whose `expires_at` is in the past; their codes are not written to the file.
"""

import argparse
import asyncio
import logging
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg

from shortlink.codes import random_code
from shortlink.config import Settings
from shortlink.logging import configure_logging, log_event

logger = logging.getLogger("shortlink.seed")


def unique_codes(total: int) -> list[str]:
    codes: set[str] = set()
    while len(codes) < total:
        codes.add(random_code())
    return list(codes)


async def seed(database_url: str, count: int, expired: int, codes_out: Path) -> None:
    started = time.perf_counter()
    codes = unique_codes(count + expired)
    past = datetime.now(UTC) - timedelta(days=1)
    records = [
        (
            index,
            code,
            f"https://example.com/seed/{index}",
            past if index > count else None,
        )
        for index, code in enumerate(codes, start=1)
    ]
    connection = await asyncpg.connect(database_url)
    try:
        async with connection.transaction():
            await connection.execute("TRUNCATE links")
            await connection.copy_records_to_table(
                "links", records=records, columns=["id", "code", "long_url", "expires_at"]
            )
            # Explicit ids bypass the sequence; move it past them so later
            # inserts don't collide. Stage 3 drops the sequence, so skip then.
            sequence = await connection.fetchval("SELECT pg_get_serial_sequence('links', 'id')")
            if sequence is not None:
                await connection.execute("SELECT setval($1, (SELECT max(id) FROM links))", sequence)
        await connection.execute("ANALYZE links")
    finally:
        await connection.close()
    codes_out.parent.mkdir(parents=True, exist_ok=True)
    # Shuffle independently of the id order, so a code's popularity rank in
    # the k6 script (its line number) is unrelated to its row's position.
    shuffled = codes[:count]
    random.shuffle(shuffled)
    codes_out.write_text("\n".join(shuffled) + "\n")
    log_event(
        logger,
        logging.INFO,
        "seed_complete",
        rows=count + expired,
        expired=expired,
        duration_ms=(time.perf_counter() - started) * 1000,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=1_000_000)
    parser.add_argument("--expired", type=int, default=0)
    parser.add_argument("--codes-out", type=Path, default=Path("loadtest/data/codes.txt"))
    args = parser.parse_args()
    settings = Settings.from_env()
    configure_logging("seed", settings.log_level)
    asyncio.run(seed(settings.database_url, args.count, args.expired, args.codes_out))


if __name__ == "__main__":
    main()
