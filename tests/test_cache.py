import dataclasses
import json
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis

from shortlink.cache import LinkCache
from shortlink.links import Link

INSERT_LINK = "INSERT INTO links (id, code, long_url, expires_at) VALUES ($1, $2, $3, $4)"


def log_lines(capsys) -> list[dict]:
    return [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]


async def create(client, **body) -> str:
    response = await client.post("/api/urls", json={"url": "https://example.com/x", **body})
    assert response.status_code == 201
    return response.json()["code"]


async def test_miss_then_hit_skips_db(client, redis, pool):
    code = await create(client)
    assert (await client.get(f"/{code}")).status_code == 302
    assert await redis.exists(f"link:{code}") == 1
    await pool.execute("TRUNCATE links")
    r = await client.get(f"/{code}")
    assert r.status_code == 302
    assert r.headers["location"] == "https://example.com/x"


async def test_cache_ttl_capped_by_expiry(client, redis, pool):
    expires_at = datetime.now(UTC) + timedelta(seconds=30)
    await pool.execute(INSERT_LINK, 1, "ttl0001", "https://example.com/t", expires_at)
    assert (await client.get("/ttl0001")).status_code == 302
    assert 1 <= await redis.ttl("link:ttl0001") <= 30


async def test_cache_ttl_default(client, redis):
    code = await create(client)
    await client.get(f"/{code}")
    assert 86000 < await redis.ttl(f"link:{code}") <= 86400


async def test_cached_entry_rechecked_for_expiry(client, redis):
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    value = json.dumps({"url": "https://example.com/s", "expires_at": past})
    await redis.set("link:stale01", value)
    r = await client.get("/stale01")
    assert r.status_code == 410
    assert r.json() == {"detail": "link expired"}


async def test_expired_db_link_410_and_not_cached(client, redis, pool):
    past = datetime.now(UTC) - timedelta(minutes=1)
    await pool.execute(INSERT_LINK, 1, "gone001", "https://example.com/g", past)
    assert (await client.get("/gone001")).status_code == 410
    assert await redis.exists("link:gone001") == 0


async def test_unknown_code_tombstoned(client, redis):
    assert (await client.get("/nope123")).status_code == 404
    assert await redis.get("link:nope123") == b"__missing__"
    assert 0 < await redis.ttl("link:nope123") <= 60


async def test_tombstone_answers_404_without_db(client, redis, pool):
    assert (await client.get("/late001")).status_code == 404
    await pool.execute(INSERT_LINK, 1, "late001", "https://example.com/l", None)
    assert (await client.get("/late001")).status_code == 404


async def test_create_clears_tombstone(client, redis):
    assert (await client.get("/fresh01")).status_code == 404
    assert await create(client, alias="fresh01") == "fresh01"
    r = await client.get("/fresh01")
    assert r.status_code == 302
    assert r.headers["location"] == "https://example.com/x"


async def test_cache_hit_and_miss_logged_at_debug(settings, client_for, capsys):
    debug_settings = dataclasses.replace(settings, log_level="debug")
    async with client_for(debug_settings) as debug_client:
        code = await create(debug_client)
        capsys.readouterr()
        await debug_client.get(f"/{code}")
        await debug_client.get(f"/{code}")
    events = [(line["event"], line["code"]) for line in log_lines(capsys) if "code" in line]
    assert ("cache_miss", code) in events
    assert ("cache_hit", code) in events


async def test_redirect_works_when_redis_down(client_redis_down, pool, capsys):
    await pool.execute(INSERT_LINK, 1, "down001", "https://example.com/x", None)
    capsys.readouterr()
    r = await client_redis_down.get("/down001")
    assert r.status_code == 302
    assert r.headers["location"] == "https://example.com/x"
    unavailable = [line for line in log_lines(capsys) if line["event"] == "cache_unavailable"]
    assert {line["op"] for line in unavailable} == {"get", "set"}
    assert all(line["level"] == "warning" and line["request_id"] for line in unavailable)
    assert all(line["exc_type"] for line in unavailable)


async def test_create_succeeds_when_redis_down(
    client, app, settings, unreachable_redis_url, capsys
):
    # The allocator uses the app's own (live) Redis; only the cache points at a dead one.
    broken = Redis.from_url(unreachable_redis_url, socket_connect_timeout=0.2, socket_timeout=0.2)
    app.state.cache = LinkCache(
        broken, settings.link_cache_ttl_seconds, settings.negative_cache_ttl_seconds
    )
    try:
        capsys.readouterr()
        r = await client.post("/api/urls", json={"url": "https://example.com/x"})
        assert r.status_code == 201
        unavailable = [line for line in log_lines(capsys) if line["event"] == "cache_unavailable"]
        assert [line["op"] for line in unavailable] == ["delete"]
    finally:
        await broken.aclose()


async def test_health_requires_redis(client_redis_down, capsys):
    r = await client_redis_down.get("/health")
    assert r.status_code == 503
    assert r.json() == {"status": "redis unavailable"}
    unavailable = [line for line in log_lines(capsys) if line["event"] == "cache_unavailable"]
    assert [line["op"] for line in unavailable] == ["ping"]


def make_link(code: str, expires_at: datetime | None) -> Link:
    return Link(
        id=1,
        code=code,
        long_url="https://example.com/u",
        is_custom=False,
        created_at=datetime.now(UTC),
        expires_at=expires_at,
    )


async def test_link_cache_round_trip(link_cache):
    expires_at = datetime.now(UTC) + timedelta(hours=1)
    await link_cache.set(make_link("rt00001", expires_at))
    assert await link_cache.get("rt00001") == ("https://example.com/u", expires_at)
    await link_cache.set(make_link("rt00002", None))
    assert await link_cache.get("rt00002") == ("https://example.com/u", None)
    assert await link_cache.get("rt00003") is None


async def test_link_cache_set_missing_and_delete(link_cache):
    await link_cache.set_missing("gap0001")
    assert await link_cache.get("gap0001") == "missing"
    await link_cache.delete("gap0001", "never01")
    assert await link_cache.get("gap0001") is None


async def test_link_cache_skips_already_expired_link(link_cache, redis):
    await link_cache.set(make_link("old0001", datetime.now(UTC) - timedelta(seconds=1)))
    assert await redis.exists("link:old0001") == 0


async def test_link_cache_degrades_when_redis_unreachable(unreachable_redis_url, capsys):
    broken = Redis.from_url(unreachable_redis_url, socket_connect_timeout=0.2, socket_timeout=0.2)
    cache = LinkCache(broken, 60, 60)
    try:
        assert await cache.get("any0001") is None
        await cache.set(make_link("any0001", None))
        await cache.set_missing("any0002")
        await cache.delete("any0001", "any0002")
    finally:
        await broken.aclose()
    unavailable = [line for line in log_lines(capsys) if line["event"] == "cache_unavailable"]
    assert [line["op"] for line in unavailable] == ["get", "set", "set_missing", "delete"]
