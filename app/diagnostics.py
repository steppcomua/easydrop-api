from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from psycopg import Error
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from .logs import event


Level = Literal["info", "warning", "error"]
Source = Literal["api", "worker", "queue", "admin"]


@asynccontextmanager
async def read_transaction(pool):
    async with pool.connection() as conn:
        await conn.execute("SET TRANSACTION READ ONLY")
        await conn.execute("SET LOCAL statement_timeout = '5s'")
        yield conn


async def record_diagnostic(pool, *, source: Source, level: Level, kind: str,
                            request_id=None, order_id=None, store_id=None, crm_account_id=None,
                            **details) -> None:
    try:
        async with pool.connection(timeout=1) as conn:
            await conn.execute("SET LOCAL statement_timeout = '1s'")
            await conn.execute(
                """INSERT INTO integration_logs (source, level, kind, request_id, order_id, store_id, crm_account_id, detail)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (source, level, kind, request_id, order_id, store_id, crm_account_id, Jsonb(details)),
            )
    except (Error, PoolTimeout) as exc:
        event("diagnostic_write_failed", request_id=request_id, order_id=order_id, cause=type(exc).__name__)


async def search_events(conn, *, query: str = "", level: Level | None = None, source: Source | None = None,
                        store_id: str | None = None, crm_account_id: str | None = None,
                        failures: bool = False, hours: int = 168, limit: int = 50, offset: int = 0) -> list[dict]:
    return await (await conn.execute(
        """SELECT event_id, created_at, source, level, kind, request_id, order_id, store_id,
                  crm_account_id, external_order_id, queue_job_id, detail
           FROM diagnostic_events
           WHERE created_at >= now() - make_interval(hours => %(hours)s)
             AND (%(level)s::text IS NULL OR level = %(level)s)
             AND (%(source)s::text IS NULL OR source = %(source)s)
             AND (%(store)s::text IS NULL OR store_id = %(store)s)
             AND (%(account)s::text IS NULL OR crm_account_id = %(account)s)
             AND (NOT %(failures)s OR level IN ('warning', 'error'))
             AND (%(query)s = '' OR strpos(lower(concat_ws(' ', kind, request_id, order_id, store_id,
                  crm_account_id, external_order_id, queue_job_id, detail::text)), lower(%(query)s)) > 0)
           ORDER BY created_at DESC, event_id DESC LIMIT %(limit)s OFFSET %(offset)s""",
        {"hours": hours, "level": level, "source": source, "store": store_id, "account": crm_account_id,
         "failures": failures, "query": query.strip(), "limit": limit, "offset": offset},
    )).fetchall()


async def queue_health(conn) -> dict:
    workers = await (await conn.execute("""
        SELECT count(*) FILTER (WHERE last_heartbeat >= now() - interval '45 seconds') AS active,
               max(last_heartbeat) AS latest
        FROM procrastinate_workers
    """)).fetchone()
    queues = await (await conn.execute("""
        SELECT j.queue_name AS name,
               count(*) FILTER (WHERE j.status = 'todo' AND coalesce(j.scheduled_at, now()) <= now()) AS ready,
               count(*) FILTER (WHERE j.status = 'todo' AND j.scheduled_at > now()) AS delayed,
               count(*) FILTER (WHERE j.status = 'doing') AS running,
               count(*) FILTER (WHERE j.status = 'failed') AS failed,
               count(*) FILTER (WHERE j.status = 'succeeded') AS succeeded,
               min(o.created_at) FILTER (WHERE j.status = 'todo' AND coalesce(j.scheduled_at, now()) <= now()) AS oldest_ready_at
        FROM procrastinate_jobs j LEFT JOIN orders o ON o.queue_job_id = j.id
        GROUP BY j.queue_name ORDER BY j.queue_name
    """)).fetchall()
    return {"database": "ok", "workers": workers, "queues": queues}


async def order_timeline(conn, identifier: str, store_id: str | None = None) -> dict:
    try:
        order_key = UUID(identifier)
    except ValueError:
        order_key = None
    rows = await (await conn.execute(
        """SELECT o.id, o.external_order_id, o.store_id, o.crm_account_id, o.request_id, o.queue_job_id,
                  o.status, o.created_at, o.updated_at, j.status AS queue_status, j.attempts,
                  o.result - 'message' AS result
             FROM orders o LEFT JOIN procrastinate_jobs j ON j.id = o.queue_job_id
            WHERE (%s::text IS NULL OR o.store_id = %s) AND (o.id = %s OR o.external_order_id = %s)
            ORDER BY (o.id = %s) DESC NULLS LAST, o.created_at DESC LIMIT 11""",
        (store_id, store_id, order_key, identifier, order_key),
    )).fetchall()
    if not rows:
        return {"status": "not_found"}
    if len(rows) > 1 and rows[0]["id"] != order_key:
        return {"status": "ambiguous", "matches": [
            {key: row[key] for key in ("id", "store_id", "external_order_id")} for row in rows[:10]
        ], "has_more": len(rows) > 10}
    order = rows[0]
    timeline = await (await conn.execute(
        """SELECT event_id, created_at, source, level, kind, detail
           FROM diagnostic_events WHERE order_id = %s AND kind <> 'http_request'
           ORDER BY created_at DESC, event_id DESC LIMIT 51""", (order["id"],),
    )).fetchall()
    return {"status": "found", "order": order, "events": timeline[:50][::-1], "has_older_events": len(timeline) > 50}
