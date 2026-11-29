from collections import defaultdict
from dataclasses import astuple
from uuid import UUID

from .crm_sync import CRMObservation, CRMScan
from .database import add_event, pool
from .statuses import CRMState
from .webhooks import publish_order_update


async def bind_crm_rows(conn, order_id: UUID, part_id: UUID, rows: list[CRMObservation]) -> None:
    account = await (await conn.execute("SELECT crm_account_id FROM orders WHERE id = %s", (order_id,))).fetchone()
    if not account or not rows:
        raise RuntimeError("checkout_without_crm_rows")
    for row in rows:
        await conn.execute("""
            INSERT INTO crm_order_rows
            (crm_account_id, part_id, crm_order_id, model_name, size, quantity, crm_status,
             delivery_status, delivery_status_raw, tracking_number, last_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
        """, (account["crm_account_id"], part_id, *astuple(row)))


async def tracked_rows(conn, account_id: str, *, lock: bool = False) -> list[dict]:
    query = """
        SELECT r.*, p.order_id FROM crm_order_rows r JOIN fulfillment_parts p ON p.id = r.part_id
        JOIN orders o ON o.id = p.order_id JOIN stores s ON s.id = o.store_id
        WHERE r.crm_account_id = %s AND s.active
        ORDER BY r.crm_order_id
    """
    return await (await conn.execute(query + (" FOR UPDATE OF r" if lock else ""), (account_id,))).fetchall()


async def refresh_order_fulfillment(conn, order_id: UUID) -> None:
    await conn.execute("""
        UPDATE orders SET status = (
            SELECT CASE
                WHEN bool_or(status NOT IN ('placed', 'partially_cancelled', 'cancelled')) THEN 'partially_placed'
                WHEN bool_and(status = 'cancelled') THEN 'cancelled'
                WHEN bool_or(status IN ('cancelled', 'partially_cancelled')) THEN 'partially_cancelled'
                ELSE 'placed'
            END FROM fulfillment_parts WHERE order_id = %s
        ) WHERE id = %s
    """, (order_id, order_id))


async def record_missing_row(conn, account_id: str, existing: dict) -> bool:
    if existing["crm_status"] != CRMState.NEW or existing["tracking_number"] or existing["last_seen_at"] is None:
        return False
    result = await conn.execute("""
        UPDATE crm_order_rows SET missing_since = coalesce(missing_since, clock_timestamp()),
            crm_status = CASE WHEN missing_since IS NULL THEN crm_status ELSE 'cancelled' END
        WHERE crm_account_id=%s AND crm_order_id=%s RETURNING crm_status
    """, (account_id, existing["crm_order_id"]))
    return (await result.fetchone())["crm_status"] == CRMState.CANCELLED


async def refresh_cancelled_parts(conn, order_id: UUID, part_ids: set[UUID]) -> None:
    await conn.execute("""
        UPDATE fulfillment_parts p SET status = states.status
        FROM (
            SELECT part_id, CASE
                WHEN bool_and(crm_status IS NOT DISTINCT FROM 'cancelled') THEN 'cancelled'
                WHEN bool_or(crm_status = 'cancelled') THEN 'partially_cancelled'
                ELSE 'placed'
            END AS status
            FROM crm_order_rows WHERE part_id = ANY(%s) GROUP BY part_id
        ) AS states
        WHERE p.id = states.part_id AND p.status IN ('placed', 'partially_cancelled', 'cancelled')
    """, (list(part_ids),))
    await refresh_order_fulfillment(conn, order_id)


async def save_observations(account_id: str, scan: CRMScan, defer_webhook) -> int:
    changed: dict[UUID, int] = defaultdict(int)
    affected_parts: dict[UUID, set[UUID]] = defaultdict(set)
    cancelled_rows: dict[UUID, list[str]] = defaultdict(list)
    async with pool.connection() as conn:
        for existing in await tracked_rows(conn, account_id, lock=True):
            order_id, crm_id = existing["order_id"], existing["crm_order_id"]
            row = scan.rows.get(crm_id)
            if row is None:
                if scan.full_scan and crm_id in scan.missing_ids and await record_missing_row(conn, account_id, existing):
                    changed[order_id] += 1
                    affected_parts[order_id].add(existing["part_id"])
                    cancelled_rows[order_id].append(crm_id)
                continue
            delivery = ((row.delivery_status, row.delivery_status_raw) if row.delivery_status_raw
                        else (existing["delivery_status"], existing["delivery_status_raw"]))
            number = row.tracking_number or existing["tracking_number"]
            values = (row.model_name or existing["model_name"], row.size or existing["size"],
                      row.quantity, row.crm_status, *delivery, number)
            old = tuple(existing[key] for key in (
                "model_name", "size", "quantity", "crm_status", "delivery_status", "delivery_status_raw", "tracking_number",
            ))
            await conn.execute("""
                UPDATE crm_order_rows SET model_name=%s, size=%s, quantity=%s, crm_status=%s, delivery_status=%s,
                    delivery_status_raw=%s, tracking_number=%s, last_seen_at=clock_timestamp(), missing_since=NULL
                WHERE crm_account_id=%s AND crm_order_id=%s
            """, (*values, account_id, crm_id))
            if values != old:
                changed[order_id] += 1
                if existing["crm_status"] == CRMState.CANCELLED:
                    affected_parts[order_id].add(existing["part_id"])
        for order_id, count in sorted(changed.items()):
            if order_id in affected_parts:
                await refresh_cancelled_parts(conn, order_id, affected_parts[order_id])
            if order_id in cancelled_rows:
                await add_event(conn, order_id, "crm_rows_cancelled", crm_order_ids=cancelled_rows[order_id],
                                reason="missing_from_crm")
            await add_event(conn, order_id, "crm_synced", changed_rows=count)
            await publish_order_update(conn, order_id, defer_webhook)
        await conn.execute("""
            INSERT INTO crm_sync_checkpoints (crm_account_id, tracking_marker, first_pages_hash, last_full_scan_at)
            VALUES (%s, %s, %s, CASE WHEN %s THEN clock_timestamp() END)
            ON CONFLICT (crm_account_id) DO UPDATE SET tracking_marker = EXCLUDED.tracking_marker,
                first_pages_hash = EXCLUDED.first_pages_hash,
                last_full_scan_at = coalesce(EXCLUDED.last_full_scan_at, crm_sync_checkpoints.last_full_scan_at)
        """, (account_id, scan.tracking_marker, scan.first_pages_hash, scan.full_scan))
    return len(changed)
