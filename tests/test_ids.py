import asyncio
import json

import pytest

from shortlink.codes import code_for_id
from shortlink.ids import COUNTER_KEY, IdAllocator, reconcile_counter
from shortlink.logging import configure_logging

INSERT_LINK = "INSERT INTO links (id, code, long_url) VALUES ($1, $2, 'https://example.com/x')"


@pytest.fixture(autouse=True)
def configured():
    configure_logging("app", "info")


def log_lines(capsys, event: str) -> list[dict]:
    lines = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    return [line for line in lines if line["event"] == event]


async def test_blocks_are_disjoint_across_allocators(redis, pool):
    a, b = IdAllocator(redis, pool, 10), IdAllocator(redis, pool, 10)
    ids = [await a.next_id() for _ in range(15)] + [await b.next_id() for _ in range(15)]
    assert len(set(ids)) == 30


async def test_concurrent_next_id_unique(redis, pool):
    allocator = IdAllocator(redis, pool, 50)
    ids = await asyncio.gather(*(allocator.next_id() for _ in range(500)))
    assert len(set(ids)) == 500


async def test_reconcile_raises_low_counter(redis, pool, capsys):
    await pool.execute(INSERT_LINK, 5000, code_for_id(5000))
    await redis.set(COUNTER_KEY, 10)
    capsys.readouterr()

    await reconcile_counter(redis, pool)

    assert await redis.get(COUNTER_KEY) == b"5000"
    (line,) = log_lines(capsys, "id_counter_reconciled")
    assert line["level"] == "warning"
    assert line["old_value"] == 10 and line["new_value"] == 5000


async def test_reconcile_keeps_higher_counter(redis, pool, capsys):
    await pool.execute(INSERT_LINK, 5000, code_for_id(5000))
    await redis.set(COUNTER_KEY, 9000)
    capsys.readouterr()

    await reconcile_counter(redis, pool)

    assert await redis.get(COUNTER_KEY) == b"9000"
    assert log_lines(capsys, "id_counter_reconciled") == []
