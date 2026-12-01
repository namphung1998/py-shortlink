import asyncio
import dataclasses
import json
import os
import signal
import sys
from datetime import UTC, datetime, timedelta

import pytest

from shortlink.cleanup import drain, run_batch, run_forever
from shortlink.logging import configure_logging

URL = "https://example.com/x"
INSERT_LINK = "INSERT INTO links (id, code, long_url, expires_at) VALUES ($1, $2, $3, $4)"
INSERT_EXPIRED = """
INSERT INTO links (id, code, long_url, expires_at)
SELECT g, 'bulk' || lpad(g::text, 3, '0'), $1, now() - interval '1 minute'
FROM generate_series(1, $2) AS g
"""


@pytest.fixture(autouse=True)
def configured():
    configure_logging("cleanup", "info")


def read_lines(capsys) -> list[dict]:
    return [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]


def log_lines(lines: list[dict], event: str) -> list[dict]:
    return [line for line in lines if line["event"] == event]


async def test_run_batch_deletes_only_expired(pool, link_cache):
    expired = datetime.now(UTC) - timedelta(minutes=1)
    for link_id, (code, expires_at) in enumerate(
        [
            ("exp0001", expired),
            ("exp0002", expired),
            ("exp0003", expired),
            ("fut0001", datetime.now(UTC) + timedelta(hours=1)),
            ("fut0002", datetime.now(UTC) + timedelta(hours=1)),
            ("nev0001", None),
            ("nev0002", None),
        ],
        start=1,
    ):
        await pool.execute(INSERT_LINK, link_id, code, URL, expires_at)

    assert await run_batch(pool, link_cache) == 3
    assert await pool.fetchval("SELECT count(*) FROM links") == 4
    assert await pool.fetchval("SELECT count(*) FROM links WHERE expires_at < now()") == 0


async def test_cleanup_batch_logged_only_when_deleting(pool, link_cache, capsys):
    await pool.execute(INSERT_LINK, 1, "exp0001", URL, datetime.now(UTC) - timedelta(minutes=1))
    capsys.readouterr()

    await run_batch(pool, link_cache)

    (line,) = log_lines(read_lines(capsys), "cleanup_batch")
    assert line["level"] == "info"
    assert line["service"] == "cleanup"
    assert line["deleted"] == 1
    assert isinstance(line["duration_ms"], float)

    assert await run_batch(pool, link_cache) == 0
    assert log_lines(read_lines(capsys), "cleanup_batch") == []


async def test_run_batch_evicts_cache(pool, link_cache, redis):
    await pool.execute(INSERT_LINK, 1, "gone001", URL, datetime.now(UTC) - timedelta(minutes=1))
    await redis.set("link:gone001", json.dumps({"url": URL, "expires_at": None}))

    assert await run_batch(pool, link_cache) == 1
    assert await redis.exists("link:gone001") == 0


async def test_batch_size_respected(pool, link_cache):
    await pool.execute(INSERT_EXPIRED, URL, 25)

    assert await run_batch(pool, link_cache, batch_size=10) == 10
    assert await pool.fetchval("SELECT count(*) FROM links") == 15
    assert await drain(pool, link_cache, batch_size=10) == 15
    assert await pool.fetchval("SELECT count(*) FROM links") == 0


async def test_two_workers_no_double_delete(pool, link_cache):
    await pool.execute(INSERT_EXPIRED, URL, 50)

    totals = await asyncio.gather(drain(pool, link_cache), drain(pool, link_cache))

    assert sum(totals) == 50
    assert await pool.fetchval("SELECT count(*) FROM links") == 0


async def test_expired_alias_free_after_cleanup(client, pool, link_cache):
    await pool.execute(INSERT_LINK, 1, "oldone1", URL, datetime.now(UTC) - timedelta(minutes=1))
    taken = await client.post("/api/urls", json={"url": URL, "alias": "oldone1"})
    assert taken.status_code == 409

    assert await drain(pool, link_cache) == 1

    reused = await client.post(
        "/api/urls", json={"url": "https://other.example", "alias": "oldone1"}
    )
    assert reused.status_code == 201
    redirect = await client.get("/oldone1")
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "https://other.example"


async def test_expired_returns_404_after_cleanup(client, pool, link_cache):
    await pool.execute(INSERT_LINK, 1, "old0001", URL, datetime.now(UTC) - timedelta(minutes=1))
    assert (await client.get("/old0001")).status_code == 410

    assert await drain(pool, link_cache) == 1

    response = await client.get("/old0001")
    assert response.status_code == 404
    assert response.json() == {"detail": "link not found"}


async def test_run_forever_survives_failing_drain(settings, fresh_db_dsn, capsys):
    # The scratch database has no `links` table: every drain fails until cancelled.
    broken = dataclasses.replace(settings, database_url=fresh_db_dsn)
    task = asyncio.create_task(run_forever(broken, interval_seconds=0.01))
    await asyncio.sleep(0.2)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    lines = read_lines(capsys)
    assert len(log_lines(lines, "startup")) == 1
    failed = log_lines(lines, "cleanup_failed")
    assert len(failed) >= 2
    assert all(line["level"] == "error" for line in failed)
    assert all(line["exc_type"] == "UndefinedTableError" for line in failed)


async def test_run_forever_survives_unreachable_database(settings, capsys):
    # Nothing listens on this port: opening the pool fails until cancelled.
    down = dataclasses.replace(
        settings, database_url="postgresql://shortlink:shortlink@localhost:5499/shortlink"
    )
    task = asyncio.create_task(run_forever(down, interval_seconds=0.01))
    await asyncio.sleep(0.2)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    lines = read_lines(capsys)
    assert len(log_lines(lines, "startup")) == 1
    assert len(log_lines(lines, "cleanup_failed")) >= 2
    assert len(log_lines(lines, "shutdown")) == 1


async def test_sigterm_stops_worker_cleanly(settings, pool):
    env = {
        **os.environ,
        "DATABASE_URL": settings.database_url,
        "REDIS_URL": settings.redis_url,
        "LOG_LEVEL": "info",
    }
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "shortlink.cleanup", env=env, stdout=asyncio.subprocess.PIPE
    )
    try:
        first = json.loads(await asyncio.wait_for(worker.stdout.readline(), timeout=10))
        assert first["event"] == "startup"
        worker.send_signal(signal.SIGTERM)
        rest, _ = await asyncio.wait_for(worker.communicate(), timeout=5)
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()

    assert worker.returncode == 0
    events = [json.loads(line)["event"] for line in rest.decode().splitlines()]
    assert events[-1] == "shutdown"
