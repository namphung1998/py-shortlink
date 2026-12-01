import asyncio

import asyncpg

from shortlink.migrate import migrate


async def test_migrate_applies_then_is_idempotent(fresh_db_dsn):
    assert await migrate(fresh_db_dsn) == [
        "001_create_links.sql",
        "002_app_assigned_ids.sql",
    ]
    assert await migrate(fresh_db_dsn) == []


async def test_concurrent_migrate_applies_once(fresh_db_dsn):
    results = await asyncio.gather(*(migrate(fresh_db_dsn) for _ in range(4)))
    applied = [result for result in results if result]
    assert applied == [["001_create_links.sql", "002_app_assigned_ids.sql"]]


async def test_links_table_shape(pool):
    unique_constraints = await pool.fetch(
        "SELECT conname FROM pg_constraint WHERE conrelid = 'links'::regclass AND contype = 'u'"
    )
    assert [row["conname"] for row in unique_constraints] == ["links_code_key"]

    index = await pool.fetchrow(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'links' AND indexname = $1",
        "links_expires_at_idx",
    )
    assert index is not None
    assert "WHERE (expires_at IS NOT NULL)" in index["indexdef"]

    # From migration 002 the id is app-assigned, so it has no default and no sequence.
    assert (
        await pool.fetchval(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'links' AND column_name = 'id'"
        )
        is None
    )

    await pool.execute("INSERT INTO links (id, code, long_url) VALUES (1, 'abcdefg', 'http://x')")
    try:
        await pool.execute(
            "INSERT INTO links (id, code, long_url) VALUES (2, 'abcdefg', 'http://y')"
        )
    except asyncpg.UniqueViolationError as error:
        assert error.constraint_name == "links_code_key"
    else:
        raise AssertionError("duplicate code was accepted")
