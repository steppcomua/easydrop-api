import hashlib
from pathlib import Path
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .config import settings


MIGRATIONS = (
    (1, "schema.sql"),
    (2, "diagnostics.sql"),
    (3, "connection_settings.sql"),
    (4, "crm_credentials.sql"),
    (5, "fulfillment.sql"),
    (6, "crm_sync.sql"),
    (7, "crm_cancellations.sql"),
)

pool = AsyncConnectionPool(
    conninfo=settings().database_url.get_secret_value(),
    kwargs={"row_factory": dict_row}, min_size=1, max_size=8, timeout=6, open=False,
)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def migrate(queue_sql: str) -> None:
    async with pool.connection() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(846482139)")
        await conn.execute("CREATE TABLE IF NOT EXISTS easydrop_migrations (version int PRIMARY KEY)")
        applied = {row["version"] for row in await (await conn.execute("SELECT version FROM easydrop_migrations")).fetchall()}
        if 1 not in applied:
            queue_present = await (await conn.execute("SELECT to_regclass('procrastinate_jobs') AS name")).fetchone()
            if queue_present["name"] is None:
                await conn.execute(queue_sql, prepare=False)
        for version, filename in MIGRATIONS:
            if version not in applied:
                await conn.execute(Path(__file__).with_name(filename).read_text(encoding="utf-8"), prepare=False)
                await conn.execute("INSERT INTO easydrop_migrations (version) VALUES (%s)", (version,))


async def schema_ready(conn) -> bool:
    row = await (await conn.execute("""
        SELECT to_regclass('procrastinate_jobs') IS NOT NULL AND (
            SELECT count(*) FROM easydrop_migrations WHERE version = ANY(%s)
        ) = %s AS ready
    """, ([version for version, _ in MIGRATIONS], len(MIGRATIONS)))).fetchone()
    return row["ready"]


async def add_event(conn, order_id: UUID, kind: str, **detail) -> None:
    await conn.execute(
        "INSERT INTO order_events (order_id, kind, detail) VALUES (%s, %s, %s)",
        (order_id, kind, Jsonb(detail)),
    )


async def audit(conn, actor: str, action: str, entity_id: str) -> None:
    await conn.execute(
        "INSERT INTO admin_audit (actor, action, entity_id) VALUES (%s, %s, %s)",
        (actor, action, entity_id),
    )
