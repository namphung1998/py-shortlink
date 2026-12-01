"""Plain-SQL migrations: `migrations/*.sql`, applied in filename order, once each.

Every replica may run this at startup. A session-level advisory lock makes the
others wait, and they then find nothing left to apply.
"""

import asyncio
import logging
from pathlib import Path

import asyncpg

from shortlink.config import Settings
from shortlink.logging import configure_logging, log_event

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
MIGRATION_LOCK_ID = 7262001

logger = logging.getLogger("shortlink.migrate")


async def migrate(dsn: str, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply unapplied migrations and return the filenames applied in this call."""
    applied_now: list[str] = []
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_ID)
        try:
            await connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "filename TEXT PRIMARY KEY, "
                "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            already_applied = {
                row["filename"]
                for row in await connection.fetch("SELECT filename FROM schema_migrations")
            }
            for path in sorted(migrations_dir.glob("*.sql")):
                if path.name in already_applied:
                    continue
                async with connection.transaction():
                    await connection.execute(path.read_text())
                    await connection.execute(
                        "INSERT INTO schema_migrations (filename) VALUES ($1)", path.name
                    )
                applied_now.append(path.name)
                log_event(logger, logging.INFO, "migration_applied", filename=path.name)
        finally:
            await connection.execute("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK_ID)
    finally:
        await connection.close()
    return applied_now


def main() -> None:
    settings = Settings.from_env()
    configure_logging("migrate", settings.log_level)
    asyncio.run(migrate(settings.database_url))


if __name__ == "__main__":
    main()
