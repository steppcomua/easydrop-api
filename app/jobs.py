import asyncio
from datetime import datetime
from threading import Event
from time import monotonic
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from procrastinate import App, PsycopgConnector, RetryStrategy, exceptions
from psycopg.types.json import Jsonb

from .config import settings
from .connections import settings_cipher
from .contracts import FulfillmentPart, OrderRequest, PartState, PreviewResult
from .crm_rows import bind_crm_rows, refresh_order_fulfillment, save_observations, tracked_rows
from .crm_sync import CRMObservation, inspect_crm_orders
from .database import add_event, pool
from .diagnostics import record_diagnostic
from .logs import event
from .order_plan import preview_order
from .webhooks import WebhookError, publish_order_update, signed_request


queue = App(connector=PsycopgConnector(conninfo=settings().database_url.get_secret_value()))
SYNC_TIME_ZONE = ZoneInfo("Europe/Kyiv")


@queue.task(queue="webhooks", retry=RetryStrategy(max_attempts=6, wait=2, exponential_wait=2))
async def deliver_webhook(event_id: str) -> None:
    async with pool.connection() as conn:
        delivery = await (await conn.execute("""
            SELECT e.id, e.order_id, e.payload, e.sent_at, s.webhook_url, s.webhook_secret
            FROM webhook_events e JOIN stores s ON s.id = e.store_id WHERE e.id = %s
        """, (UUID(event_id),))).fetchone()
        if delivery is None or delivery["sent_at"] is not None:
            return
        attempt = await (await conn.execute("""
            UPDATE webhook_events SET attempts = attempts + 1 WHERE id = %s RETURNING attempts
        """, (delivery["id"],))).fetchone()
    try:
        if not delivery["webhook_url"] or not delivery["webhook_secret"]:
            raise WebhookError("webhook_unconfigured")
        secret = settings_cipher().decrypt(delivery["webhook_secret"])
        status = await asyncio.to_thread(signed_request, delivery["webhook_url"], secret, delivery["payload"])
        if not 200 <= status < 300:
            raise WebhookError(f"http_{status}")
    except Exception as exc:
        code = str(exc) if isinstance(exc, WebhookError) else type(exc).__name__
        async with pool.connection() as conn:
            await conn.execute("UPDATE webhook_events SET last_error = %s WHERE id = %s", (code, delivery["id"]))
            await add_event(conn, delivery["order_id"], "webhook_failed",
                            event_id=event_id, attempt=attempt["attempts"], error_code=code)
        raise WebhookError(code) from None

    async with pool.connection() as conn:
        await conn.execute("UPDATE webhook_events SET sent_at = clock_timestamp(), last_error = NULL WHERE id = %s",
                           (delivery["id"],))
        await add_event(conn, delivery["order_id"], "webhook_delivered",
                        event_id=event_id, attempt=attempt["attempts"], http_status=status)


async def save_checkout_plan(order_id: UUID, result: PreviewResult) -> list[FulfillmentPart]:
    async with pool.connection() as conn:
        status = "processing" if result.outcome == "allocated" else "needs_review"
        await conn.execute("UPDATE orders SET result = %s, status = %s WHERE id = %s",
                           (Jsonb(result.model_dump(mode="json")), status, order_id))
        parts = []
        for plan in result.parts:
            part_id = uuid4()
            await conn.execute("""
                INSERT INTO fulfillment_parts (id, order_id, supplier_id, plan) VALUES (%s, %s, %s, %s)
            """, (part_id, order_id, plan.supplier_id, Jsonb(plan.model_dump(mode="json"))))
            parts.append(FulfillmentPart(**plan.model_dump(), id=part_id, status="pending"))
        await add_event(conn, order_id, "checkout_allocated" if parts else "needs_review", parts=len(parts))
        await publish_order_update(conn, order_id, deliver_webhook)
        return parts


async def save_checkout_checkpoint(order_id: UUID, part: FulfillmentPart, status: PartState,
                                   crm_rows: list[CRMObservation] | None) -> None:
    expected = "submitting" if status == "placed" else "pending"
    async with pool.connection() as conn:
        row = await (await conn.execute("""
            UPDATE fulfillment_parts SET status = %s
            WHERE id = %s AND order_id = %s AND status = %s RETURNING id
        """, (status, part.id, order_id, expected))).fetchone()
        if row is None:
            raise RuntimeError("checkout_checkpoint_conflict")
        if status == "placed":
            await bind_crm_rows(conn, order_id, part.id, crm_rows or [])
        if status in {"preview_completed", "placed"}:
            remaining = await (await conn.execute("""
                SELECT 1 FROM fulfillment_parts WHERE order_id = %s AND status <> %s LIMIT 1
            """, (order_id, status))).fetchone()
            if not remaining:
                await conn.execute("UPDATE orders SET status = %s WHERE id = %s", (status, order_id))
        kind = {"preview_completed": "part_previewed", "submitting": "part_submitting", "placed": "part_placed"}[status]
        await add_event(conn, order_id, kind, part_id=str(part.id), supplier_id=part.supplier_id,
                        crm_order_ids=[row.crm_order_id for row in crm_rows or []])
        await publish_order_update(conn, order_id, deliver_webhook)


async def checkout_needs_review(order_id: UUID, code: str) -> None:
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT status FROM orders WHERE id = %s FOR UPDATE", (order_id,))).fetchone()
        if not row or row["status"] != "processing":
            return
        placed = await (await conn.execute("""
            SELECT 1 FROM fulfillment_parts WHERE order_id = %s AND status = 'placed' LIMIT 1
        """, (order_id,))).fetchone()
        await conn.execute("""
            UPDATE fulfillment_parts SET status = 'needs_review', error_code =
                CASE WHEN status = 'submitting' THEN 'confirmation_unverified' ELSE %s END
            WHERE order_id = %s AND status IN ('pending', 'submitting')
        """, (code, order_id))
        status = "partially_placed" if placed else "needs_review"
        await conn.execute("UPDATE orders SET status = %s WHERE id = %s", (status, order_id))
        await add_event(conn, order_id, "needs_review", error_code=code)
        await publish_order_update(conn, order_id, deliver_webhook)


async def checkout_account(conn, account_id: str) -> dict:
    return await (await conn.execute("""
        SELECT active, crm_username, crm_password, proxy_url, proxy_username, proxy_password
        FROM crm_accounts WHERE id = %s
    """, (account_id,))).fetchone()


async def unverified_checkout_parts(conn, order_id: UUID) -> list[FulfillmentPart]:
    rows = await (await conn.execute("""
        SELECT p.id, p.status, p.error_code, p.plan
        FROM fulfillment_parts p JOIN orders o ON o.id = p.order_id
        WHERE p.order_id = %s AND p.status = 'needs_review'
          AND o.status IN ('needs_review', 'partially_placed')
          AND EXISTS (
              SELECT 1 FROM order_events e WHERE e.order_id = p.order_id
                AND e.kind = 'part_submitting' AND e.detail->>'part_id' = p.id::text
          )
        ORDER BY p.supplier_id
    """, (order_id,))).fetchall()
    return [FulfillmentPart.model_validate(row["plan"] | {"id": row["id"], "status": row["status"],
                                                         "error_code": row["error_code"]}) for row in rows]


@queue.task(queue="orders")
async def reconcile_checkout_order(order_id: str) -> None:
    from .crm_checkout import inspect_submitted_parts

    key = UUID(order_id)
    async with pool.connection() as conn:
        parts = await unverified_checkout_parts(conn, key)
        if not parts:
            return
        row = await (await conn.execute("SELECT crm_account_id FROM orders WHERE id = %s", (key,))).fetchone()
        account = await checkout_account(conn, row["crm_account_id"])
    try:
        receipts = await asyncio.to_thread(inspect_submitted_parts, account, parts)
    except Exception as exc:
        async with pool.connection() as conn:
            await add_event(conn, key, "checkout_reconcile_failed", error_code=type(exc).__name__)
        return

    async with pool.connection() as conn:
        linked = 0
        for part_id, crm_rows in receipts.items():
            changed = await (await conn.execute("""
                UPDATE fulfillment_parts SET status = 'placed', error_code = NULL
                WHERE id = %s AND order_id = %s AND status = 'needs_review' RETURNING id
            """, (part_id, key))).fetchone()
            if changed:
                await bind_crm_rows(conn, key, part_id, crm_rows)
                linked += 1
        await add_event(conn, key, "checkout_reconciled", matched_parts=linked, checked_parts=len(parts))
        if linked:
            await refresh_order_fulfillment(conn, key)
            await publish_order_update(conn, key, deliver_webhook)


async def browser_order(payload: OrderRequest, row: dict) -> None:
    from .crm_checkout import CheckoutError, run_checkout

    order_id = row["id"]
    if row["status"] == "processing":
        await checkout_needs_review(order_id, "worker_interrupted")
        return
    async with pool.connection() as conn:
        account = await checkout_account(conn, row["crm_account_id"])
        await conn.execute("UPDATE orders SET status = 'processing' WHERE id = %s", (order_id,))
        await add_event(conn, order_id, "checkout_started", queue_job_id=row["queue_job_id"])
        await publish_order_update(conn, order_id, deliver_webhook)

    loop = asyncio.get_running_loop()
    cancelled = Event()

    def save_plan(result: PreviewResult) -> list[FulfillmentPart]:
        if cancelled.is_set():
            raise CheckoutError("worker_interrupted")
        return asyncio.run_coroutine_threadsafe(save_checkout_plan(order_id, result), loop).result()

    def checkpoint(part: FulfillmentPart, status: PartState, crm_rows: list[CRMObservation] | None = None) -> None:
        if status == "submitting" and cancelled.is_set():
            raise CheckoutError("worker_interrupted")
        asyncio.run_coroutine_threadsafe(save_checkout_checkpoint(order_id, part, status, crm_rows), loop).result()

    browser = asyncio.create_task(asyncio.to_thread(run_checkout, payload, row, account, save_plan, checkpoint))
    try:
        await asyncio.shield(browser)
    except asyncio.CancelledError:
        cancelled.set()
        try:
            await asyncio.shield(browser)
        except Exception:
            pass
        await checkout_needs_review(order_id, "worker_interrupted")
        raise
    except Exception as exc:
        code = str(exc) if isinstance(exc, CheckoutError) else type(exc).__name__
        await checkout_needs_review(order_id, code)
        event("checkout_failed", order_id=order_id, crm_account_id=row["crm_account_id"], error_code=code)


@queue.task(name="preview_order", queue="orders", retry=RetryStrategy(max_attempts=3, wait=5))
async def process_order(order_id: str) -> None:
    start = monotonic()
    key = UUID(order_id)
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT * FROM orders WHERE id = %s", (key,))).fetchone()
    if row is None or row["status"] not in {"queued", "processing"}:
        return
    payload = OrderRequest.model_validate(row["payload"])
    if payload.uses_browser:
        await browser_order(payload, row)
        return

    async with pool.connection() as conn:
        await add_event(conn, key, "preview_started", queue_job_id=row["queue_job_id"])
        result = await asyncio.to_thread(preview_order, payload, row["store_id"], row["crm_account_id"])
        status = "needs_review" if result.outcome == "insufficient_stock" else "preview_completed"
        await conn.execute(
            "UPDATE orders SET status = %s, result = %s, updated_at = clock_timestamp() WHERE id = %s",
            (status, Jsonb(result.model_dump(mode="json")), key),
        )
        await add_event(conn, key, status, outcome=result.outcome, parts=len(result.parts),
                        duration_ms=round((monotonic() - start) * 1000))
    event(status, order_id=key, store_id=row["store_id"], crm_account_id=row["crm_account_id"],
          request_id=row["request_id"], queue_job_id=row["queue_job_id"], outcome=result.outcome)


@queue.task(queue="orders", retry=RetryStrategy(max_attempts=3, wait=30, linear_wait=30))
async def sync_crm_account(crm_account_id: str) -> None:
    async with pool.connection() as conn:
        account = await (await conn.execute("""
            SELECT active, crm_username, crm_password, proxy_url, proxy_username, proxy_password
            FROM crm_accounts WHERE id = %s AND active
        """, (crm_account_id,))).fetchone()
        if account is None:
            return
        linked = await tracked_rows(conn, crm_account_id)
        previous = await (await conn.execute("""
            SELECT tracking_marker, first_pages_hash, last_full_scan_at
            FROM crm_sync_checkpoints WHERE crm_account_id = %s
        """, (crm_account_id,))).fetchone()
    ids = {row["crm_order_id"] for row in linked}
    if not ids:
        return
    last_full = previous["last_full_scan_at"] if previous else None
    require_full = (last_full is None or last_full.astimezone(SYNC_TIME_ZONE).date() != datetime.now(SYNC_TIME_ZONE).date()
                    or any(row["last_seen_at"] is None or
                           (row["crm_status"] in {"new", "accepted"} and not row["tracking_number"]) for row in linked))
    browser = asyncio.create_task(asyncio.to_thread(inspect_crm_orders, account, ids, previous, require_full=require_full))
    try:
        scan = await asyncio.shield(browser)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(browser)
        except Exception:
            pass
        raise
    except Exception as exc:
        # Browser errors may contain recipient data in URL or page snapshots.
        code = type(exc).__name__
        await record_diagnostic(pool, source="worker", level="error", kind="crm_sync_failed",
                                crm_account_id=crm_account_id, error_code=code)
        event("crm_sync_failed", crm_account_id=crm_account_id, error_code=code)
        raise RuntimeError("crm_sync_failed") from None

    updated = await save_observations(crm_account_id, scan, deliver_webhook)
    details = {"observed_rows": len(scan.rows), "changed_orders": updated,
               "full_scan": scan.full_scan, "tracking_marker": scan.tracking_marker}
    if scan.full_scan:
        details["missing_rows"] = len(scan.missing_ids)
    event("crm_sync_completed", crm_account_id=crm_account_id, **details)
    await record_diagnostic(pool, source="worker", level="info", kind="crm_sync_completed",
                            crm_account_id=crm_account_id, **details)


@queue.periodic(cron="0 8-22/2 * * *", tzinfo=SYNC_TIME_ZONE)
@queue.task(queue="orders")
async def schedule_crm_sync(timestamp: int) -> None:
    async with pool.connection() as conn:
        accounts = await (await conn.execute("""
            SELECT DISTINCT a.id FROM crm_accounts a JOIN crm_order_rows r ON r.crm_account_id = a.id
            JOIN fulfillment_parts p ON p.id = r.part_id JOIN orders o ON o.id = p.order_id
            JOIN stores s ON s.id = o.store_id WHERE a.active AND s.active
        """)).fetchall()
    for account in accounts:
        account_id = account["id"]
        try:
            await sync_crm_account.configure(
                lock=f"crm:{account_id}", lock_mode="mutex", queueing_lock=f"crm-sync:{account_id}",
            ).defer_async(crm_account_id=account_id)
        except exceptions.AlreadyEnqueued:
            continue
