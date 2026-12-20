"""
One-time startup migrations.

Each migration runs once per database, in list order, and is recorded in ``app_migrations``. Every
app worker calls :func:`run_startup_migrations` at startup (gunicorn starts several at once); a
Postgres advisory lock lets one worker run a migration while the others wait, then find it recorded
and skip it.

A migration runs in one transaction together with its record: it either applies fully and is
recorded, or not at all and runs again at the next startup. A ``required`` migration stops startup
when it fails (the app can't work without it); any other failure is logged and startup continues.

To run a migration again, delete its row from ``app_migrations`` and restart.
"""

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, Sequence

from sqlalchemy import Column, DateTime, MetaData, String, Table, func, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logger import log_event

logger = logging.getLogger(__name__)

# Fixed key for pg_advisory_xact_lock: serialises startup migrations across workers and instances.
MIGRATION_LOCK_KEY = 74_100_001

# Kept out of Base.metadata: this table is created here, not by create_all.
app_migrations = Table(
    "app_migrations",
    MetaData(),
    Column("name", String(100), primary_key=True),
    Column("applied_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("details", JSONB),
)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS app_migrations (
    name        VARCHAR(100) PRIMARY KEY,
    applied_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    details     JSONB
)
"""


@dataclass(frozen=True)
class Migration:
    name: str
    run: Callable[[AsyncSession], Awaitable[Optional[Dict[str, Any]]]]
    """Does the work in the given session without committing; returns details to record (or None)."""
    required: bool = False


async def _apply(session: AsyncSession, migration: Migration) -> bool:
    """Runs one migration unless it is recorded. Returns True when it ran."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
    await session.execute(text(_CREATE_TABLE))
    done = await session.scalar(select(app_migrations.c.name).where(app_migrations.c.name == migration.name))
    if done is not None:
        await session.rollback()
        return False
    details = await migration.run(session)
    await session.execute(insert(app_migrations).values(name=migration.name, details=details))
    await session.commit()
    return True


async def run_startup_migrations(
    session_factory: async_sessionmaker[AsyncSession], migrations: Sequence[Migration]
) -> None:
    for migration in migrations:
        async with session_factory() as session:
            try:
                ran = await _apply(session, migration)
            except Exception as exc:
                await session.rollback()
                logger.error(
                    f"Startup migration {migration.name} failed and was rolled back; it runs again at the next startup",
                    exc_info=True,
                    extra={"extra_data": {"event": "migration.failed", "migration": migration.name, "error": str(exc)}},
                )
                if migration.required:
                    raise
                continue
        if ran:
            log_event(logger, "migration.applied", f"Startup migration {migration.name} applied", migration=migration.name)
