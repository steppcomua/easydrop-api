"""Project-wide, read-only diagnostics over MCP stdio."""

import asyncio
from pathlib import Path
import sys
from typing import Annotated

from fastapi.encoders import jsonable_encoder
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from psycopg import Error
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .diagnostics import Level, Source, order_timeline, queue_health, read_transaction, search_events


class DiagnosticsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[1] / ".env", extra="ignore")

    database_url: SecretStr | None = None
    diagnostic_database_url: SecretStr | None = None


config = DiagnosticsSettings()
database_url = config.diagnostic_database_url or config.database_url
if database_url is None:
    raise SystemExit("Set DIAGNOSTIC_DATABASE_URL or DATABASE_URL for the project MCP server.")

pool = AsyncConnectionPool(
    conninfo=database_url.get_secret_value(),
    kwargs={"row_factory": dict_row, "options": "-c default_transaction_read_only=on"},
    min_size=0, max_size=3, timeout=3, open=False,
)
server = MCPServer(
    "integration-diagnostics", title="Журнал интеграции", version="0.1.0",
    instructions="Диагностика всей интеграции. Можно фильтровать события по магазину и аккаунту CRM.",
)
read_only = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
Hours = Annotated[int, Field(ge=1, le=720)]
Limit = Annotated[int, Field(ge=1, le=50)]
FilterText = Annotated[str, Field(max_length=160)]
OrderIdentifier = Annotated[str, Field(min_length=1, max_length=160)]


async def diagnose(function, *args, **kwargs) -> dict:
    try:
        async with read_transaction(pool) as conn:
            result = await function(conn, *args, **kwargs)
    except (Error, PoolTimeout) as exc:
        return {"status": "unavailable", "cause": type(exc).__name__}
    return jsonable_encoder({"events": result} if isinstance(result, list) else result)


@server.tool(annotations=read_only)
async def get_queue_status() -> dict:
    """Check workers and count ready, delayed, running, failed and completed jobs across the project."""
    return await diagnose(queue_health)


@server.tool(annotations=read_only)
async def search_logs(query: FilterText = "", level: Level | None = None, source: Source | None = None,
                      store_id: FilterText | None = None, crm_account_id: FilterText | None = None,
                      hours: Hours = 168, limit: Limit = 25) -> dict:
    """Find integration events by order number, request ID, event name, source or error code."""
    return await diagnose(search_events, query=query, level=level, source=source, store_id=store_id,
                          crm_account_id=crm_account_id, hours=hours, limit=limit)


@server.tool(annotations=read_only)
async def find_failures(query: FilterText = "", source: Source | None = None, store_id: FilterText | None = None,
                        crm_account_id: FilterText | None = None, hours: Hours = 24, limit: Limit = 25) -> dict:
    """List warnings and errors in API requests, order processing and queue attempts."""
    return await diagnose(search_events, failures=True, query=query, source=source, store_id=store_id,
                          crm_account_id=crm_account_id, hours=hours, limit=limit)


@server.tool(annotations=read_only)
async def get_order_timeline(order_id: OrderIdentifier, store_id: FilterText | None = None) -> dict:
    """Read the result and event history by service UUID or WooCommerce order number. Specify the store if the number is shared."""
    return await diagnose(order_timeline, order_id.strip(), store_id)


async def run_stdio() -> None:
    async with pool:
        await server.run_stdio_async()


if __name__ == "__main__":
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(run_stdio())
