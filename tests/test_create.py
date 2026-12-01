import asyncio
import json

import asyncpg

from shortlink import links
from shortlink.codes import code_for_id
from shortlink.ids import COUNTER_KEY, IdAllocator

URL = "https://example.com/x"
INSERT_LINK = "INSERT INTO links (id, code, long_url) VALUES ($1, $2, 'https://example.com/x')"


def log_lines(capsys, event: str) -> list[dict]:
    lines = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    return [line for line in lines if line["event"] == event]


async def test_create_generated(client):
    r = await client.post("/api/urls", json={"url": URL})
    assert r.status_code == 201
    b = r.json()
    assert len(b["code"]) == 7 and b["short_url"] == f"http://localhost:8080/{b['code']}"
    assert b["url"] == URL and b["expires_at"] is None


async def test_create_with_alias(client):
    r = await client.post("/api/urls", json={"url": URL, "alias": "my-link"})
    assert r.status_code == 201
    assert r.json()["code"] == "my-link"
    assert r.json()["short_url"] == "http://localhost:8080/my-link"


async def test_alias_conflict_409(client):
    first = await client.post("/api/urls", json={"url": URL, "alias": "my-link"})
    second = await client.post("/api/urls", json={"url": "https://other.com", "alias": "my-link"})
    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json() == {"detail": "alias already in use"}


async def test_alias_is_case_sensitive(client):
    lower = await client.post("/api/urls", json={"url": URL, "alias": "abcdef"})
    upper = await client.post("/api/urls", json={"url": URL, "alias": "ABCDEF"})
    assert lower.status_code == 201
    assert upper.status_code == 201


async def test_same_url_twice_gives_two_codes(client):
    first = await client.post("/api/urls", json={"url": URL})
    second = await client.post("/api/urls", json={"url": URL})
    assert first.status_code == second.status_code == 201
    assert first.json()["code"] != second.json()["code"]


async def test_validation_422(client):
    r = await client.post("/api/urls", json={"url": "ftp://x"})
    assert r.status_code == 422


async def test_expires_at_offset_normalized_to_utc(client):
    r = await client.post(
        "/api/urls", json={"url": "https://e.com", "expires_at": "2030-01-01T05:00:00+05:00"}
    )
    assert r.status_code == 201
    assert r.json()["expires_at"] == "2030-01-01T00:00:00Z"


async def test_concurrent_same_alias_one_wins(client):
    rs = await asyncio.gather(
        *(
            client.post("/api/urls", json={"url": "https://e.com", "alias": "race01"})
            for _ in range(20)
        )
    )
    assert sorted(r.status_code for r in rs) == [201] + [409] * 19


async def test_collision_retries_then_503(client, monkeypatch):
    monkeypatch.setattr(links, "code_for_id", lambda _: "AAAAAAA")
    first = await client.post("/api/urls", json={"url": URL})
    second = await client.post("/api/urls", json={"url": "https://other.com"})
    assert first.status_code == 201
    assert second.status_code == 503
    assert second.json() == {"detail": "could not allocate a short code"}


async def test_collision_retry_is_logged_five_times(client, monkeypatch, capsys):
    monkeypatch.setattr(links, "code_for_id", lambda _: "AAAAAAA")
    await client.post("/api/urls", json={"url": URL})
    capsys.readouterr()
    await client.post("/api/urls", json={"url": "https://other.com"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    retries = [line for line in lines if line["event"] == "code_collision_retry"]
    assert [line["attempt"] for line in retries] == [1, 2, 3, 4, 5]
    assert all(line["level"] == "warning" and "request_id" in line for line in retries)


async def test_alias_conflict_is_logged(client, capsys):
    await client.post("/api/urls", json={"url": URL, "alias": "my-link"})
    capsys.readouterr()
    await client.post("/api/urls", json={"url": URL, "alias": "my-link"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    conflict = next(line for line in lines if line["event"] == "alias_conflict")
    assert conflict["code"] == "my-link" and conflict["level"] == "info"
    assert conflict["request_id"]


async def test_link_created_log_has_no_long_url(client, capsys):
    capsys.readouterr()
    r = await client.post("/api/urls", json={"url": "https://secret.example/token=abc"})
    out = capsys.readouterr().out
    assert "secret.example" not in out
    lines = [json.loads(line) for line in out.splitlines()]
    created = next(line for line in lines if line["event"] == "link_created")
    assert created["code"] == r.json()["code"]
    assert created["is_custom"] is False and created["has_expiry"] is False
    assert created["request_id"]


async def test_get_link_returns_stored_link_or_none(pool, redis):
    allocator = IdAllocator(redis, pool, 10)
    created = await links.create_link(
        pool, links.CreateLinkRequest(url=URL, alias="my-link"), allocator
    )
    assert created.is_custom is True and created.long_url == URL
    assert await links.get_link(pool, "my-link") == created
    assert await links.get_link(pool, "nope123") is None


async def test_concurrent_generated_creates_unique(client):
    responses = await asyncio.gather(
        *(client.post("/api/urls", json={"url": URL}) for _ in range(200))
    )
    assert all(response.status_code == 201 for response in responses)
    codes = [response.json()["code"] for response in responses]
    assert len(set(codes)) == 200


async def test_generated_code_skips_existing_alias(client, redis, capsys):
    await redis.set(COUNTER_KEY, 41_000)  # the next block starts at 41_001
    taken = code_for_id(41_002)  # the alias path consumes id 41_001
    alias = await client.post("/api/urls", json={"url": "https://e.com", "alias": taken})
    assert alias.status_code == 201
    capsys.readouterr()

    generated = await client.post("/api/urls", json={"url": "https://e.com"})

    assert generated.status_code == 201
    assert generated.json()["code"] != taken
    (retry,) = log_lines(capsys, "code_collision_retry")
    assert retry["attempt"] == 1


async def test_create_503_when_redis_down(client_redis_down, pool):
    r = await client_redis_down.post("/api/urls", json={"url": URL})
    assert r.status_code == 503
    assert r.json() == {"detail": "could not allocate a short code"}

    # The app still starts and redirects with Redis down: no reconcile in the lifespan.
    await pool.execute(INSERT_LINK, 1, "down001")
    redirect = await client_redis_down.get("/down001")
    assert redirect.status_code == 302


async def test_pkey_collision_triggers_reconcile(client, redis, pool, capsys):
    await redis.set(COUNTER_KEY, 41_000)  # reconcile keeps it: the table is empty
    first = await client.post("/api/urls", json={"url": URL})
    assert first.status_code == 201
    # Rows past the block the first create reserved, as if Redis had lost the counter.
    await pool.execute(
        "INSERT INTO links (id, code, long_url) "
        "SELECT id, 'x' || id, 'https://e.com/x' FROM generate_series(41_002, 43_000) AS id"
    )
    await redis.set(COUNTER_KEY, 0)
    capsys.readouterr()

    r = await client.post("/api/urls", json={"url": URL})

    assert r.status_code == 201
    new_id = await pool.fetchval("SELECT id FROM links WHERE code = $1", r.json()["code"])
    assert new_id > 43_000
    (line,) = log_lines(capsys, "id_counter_reconciled")
    assert line["level"] == "warning"
    assert line["old_value"] == 0 and line["new_value"] == 43_000


async def test_database_is_empty_at_test_start(settings, client):
    connection = await asyncpg.connect(settings.database_url)
    try:
        assert await connection.fetchval("SELECT count(*) FROM links") == 0
    finally:
        await connection.close()
