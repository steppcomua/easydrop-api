import argparse
import asyncio
from base64 import urlsafe_b64encode
import os
from secrets import token_bytes, token_hex, token_urlsafe
import sys


def configure_environment(*, server: bool) -> None:
    try:
        fd = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as config:
            if not server:
                config.write("DATABASE_URL=postgresql://postgres@127.0.0.1:5432/easydrop_api\n")
            config.write(
                "ADMIN_USERNAME=admin\n"
                f"ADMIN_PASSWORD={token_urlsafe(24)}\n"
                f"SESSION_SECRET={token_urlsafe(48)}\n"
                f"CONFIG_ENCRYPTION_KEY={urlsafe_b64encode(token_bytes(32)).decode('ascii')}\n"
                f"DEMO_STORE_KEY=ed_{token_urlsafe(32)}\n"
                f"POSTGRES_PASSWORD={token_hex(24)}\n"
                "APP_HOST=127.0.0.1\nAPP_PORT=8765\n"
                f"SECURE_COOKIES={'true' if server else 'false'}\n"
                "CHECKOUT_ALLOW_LIVE=false\nCHECKOUT_HEADLESS=true\n"
            )
    except FileExistsError:
        print(".env already exists.")
    else:
        print("Created .env with server settings." if server else "Created .env with local credentials.")


async def initialize(demo: bool) -> None:
    from .config import settings
    from .database import digest, migrate, pool
    from .jobs import queue

    key = settings().demo_store_key
    if demo and (key is None or len(key.get_secret_value()) < 24):
        raise SystemExit("Set DEMO_STORE_KEY to a random value of at least 24 characters.")
    async with pool:
        await pool.wait(timeout=8)
        await migrate(queue.schema_manager.get_schema())
        if demo:
            async with pool.connection() as conn:
                await conn.execute("""
                    INSERT INTO crm_accounts (id, name) VALUES ('stepp-easydrop', 'EasyDrop · Stepp')
                    ON CONFLICT (id) DO NOTHING
                """)
                await conn.execute("""
                    INSERT INTO stores (id, name, api_key_hash) VALUES ('stepp-preview', 'Stepp · тестовый магазин', %s)
                    ON CONFLICT (id) DO NOTHING
                """, (digest(key.get_secret_value()),))
                await conn.execute("""
                    INSERT INTO store_accounts VALUES ('stepp-preview', 'stepp-easydrop', true)
                    ON CONFLICT DO NOTHING
                """)
    print("Database and queue schema are ready." + (" Stepp preview store is available." if demo else ""))


async def serve() -> None:
    import uvicorn
    from .config import settings

    config = settings()
    server = uvicorn.Server(uvicorn.Config(
        "app.main:app", host=config.app_host, port=config.app_port, access_log=False, proxy_headers=False,
    ))
    await server.serve()
    if not server.started:
        raise SystemExit(1)


async def worker(concurrency: int) -> None:
    from .database import pool
    from .jobs import queue
    from .logs import configure_logs, event

    configure_logs()
    async with pool, queue.open_async(pool=pool):
        await pool.wait(timeout=8)
        event("worker_started", queues=["orders", "webhooks"], concurrency=concurrency)
        await queue.run_worker_async(
            queues=["orders", "webhooks"], concurrency=concurrency, fetch_job_polling_interval=2,
            install_signal_handlers=sys.platform != "win32",
        )


async def check_worker() -> None:
    from .operations import worker_alive
    from .database import pool

    async with pool, pool.connection(timeout=4) as conn:
        if not await worker_alive(conn):
            raise SystemExit("No recent worker heartbeat.")


async def recover_worker_jobs() -> None:
    from .database import pool
    from .jobs import queue
    from .logs import configure_logs
    from .operations import recover_stalled_jobs

    configure_logs()
    async with pool, queue.open_async(pool=pool):
        print(f"Recovered jobs: {await recover_stalled_jobs(pool, queue.job_manager)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Order integration service")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("configure-local")
    sub.add_parser("configure-server")
    init = sub.add_parser("init")
    init.add_argument("--demo", action="store_true")
    sub.add_parser("serve")
    sub.add_parser("check-worker")
    sub.add_parser("recover-worker-jobs")
    run_worker = sub.add_parser("worker")
    run_worker.add_argument("--concurrency", type=int, choices=range(1, 5), default=2)
    args = parser.parse_args()

    if args.command in {"configure-local", "configure-server"}:
        configure_environment(server=args.command == "configure-server")
        return
    if args.command == "init":
        operation = initialize(args.demo)
    elif args.command == "serve":
        operation = serve()
    elif args.command == "check-worker":
        operation = check_worker()
    elif args.command == "recover-worker-jobs":
        operation = recover_worker_jobs()
    else:
        operation = worker(args.concurrency)
    # Psycopg's async API needs a selector event loop on Windows.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(operation)


if __name__ == "__main__":
    main()
