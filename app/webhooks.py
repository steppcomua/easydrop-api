from collections import defaultdict
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import hmac
from ipaddress import ip_address
import json
import socket
import ssl
from time import time
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg.types.json import Jsonb

from .config import settings
from .contracts import OrderUpdated, WebhookOrder
from .statuses import crm_delivery_code


class WebhookError(Exception):
    pass


async def load_parts(conn, order_id: UUID) -> list[dict]:
    rows = await (await conn.execute("""
        SELECT id, status, error_code, plan
        FROM fulfillment_parts WHERE order_id = %s ORDER BY supplier_id
    """, (order_id,))).fetchall()
    details = await (await conn.execute("""
        SELECT r.part_id, r.crm_account_id, r.crm_order_id, r.model_name, r.size, r.quantity, r.crm_status,
               r.delivery_status, r.delivery_status_raw, r.tracking_number
        FROM crm_order_rows r JOIN fulfillment_parts p ON p.id = r.part_id
        WHERE p.order_id = %s ORDER BY r.crm_order_id
    """, (order_id,))).fetchall()
    crm_rows, shipments, states = defaultdict(list), defaultdict(dict), defaultdict(set)
    for row in details:
        part_id = row.pop("part_id")
        account_id = row.pop("crm_account_id")
        number = row.pop("tracking_number")
        shipment_id = None
        if number:
            shipment_id = uuid5(NAMESPACE_URL, f"easydrop:{account_id}:nova_poshta:{number}")
            shipments[part_id][shipment_id] = {
                "id": shipment_id, "carrier": "nova_poshta", "tracking_number": number,
            }
            if row["delivery_status_raw"]:
                states[part_id, shipment_id].add((row["delivery_status"], row["delivery_status_raw"]))
        crm_rows[part_id].append(row | {
            "shipment_id": shipment_id, "delivery_status_code": crm_delivery_code(row["delivery_status"]),
        })

    parts = []
    for row in rows:
        part_id = row["id"]
        parcels = []
        for shipment_id, shipment in shipments[part_id].items():
            statuses = states[part_id, shipment_id]
            status, label = next(iter(statuses)) if len(statuses) == 1 else (None, None)
            parcels.append(shipment | {"delivery_status": status, "delivery_status_raw": label,
                                       "delivery_status_code": crm_delivery_code(status)})
        parts.append(row["plan"] | {key: value for key, value in row.items() if key != "plan"}
                     | {"crm_rows": crm_rows[part_id], "shipments": parcels})
    return parts


async def publish_order_update(conn, order_id: UUID, defer_webhook) -> None:
    order = await (await conn.execute("""
        UPDATE orders SET version = version + 1, updated_at = clock_timestamp() WHERE id = %s
        RETURNING store_id, external_order_id, version, status, payload->>'dry_run' AS dry_run
    """, (order_id,))).fetchone()
    store = await (await conn.execute("""
        SELECT webhook_url, webhook_secret IS NOT NULL AS signed FROM stores WHERE id = %s
    """, (order["store_id"],))).fetchone()
    if not store["webhook_url"] or not store["signed"]:
        return

    event_id = uuid4()
    webhook = OrderUpdated(
        event_id=event_id, occurred_at=datetime.now(UTC), store_id=order["store_id"],
        order=WebhookOrder(id=order_id, external_order_id=order["external_order_id"], version=order["version"],
                           status=order["status"], dry_run=order["dry_run"] == "true",
                           parts=await load_parts(conn, order_id)),
    )
    await conn.execute("""
        INSERT INTO webhook_events (id, order_id, store_id, version, payload) VALUES (%s, %s, %s, %s, %s)
    """, (event_id, order_id, order["store_id"], order["version"], Jsonb(webhook.model_dump(mode="json"))))
    await defer_webhook.configure(connection=conn).defer_async(event_id=str(event_id))


def signed_request(endpoint: str, secret: bytes, payload: dict) -> int:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    timestamp = str(int(time()))
    signature = hmac.digest(secret, timestamp.encode("ascii") + b"." + body, "sha256").hex()
    headers = {
        "Content-Type": "application/json", "X-Webhook-Id": payload["event_id"],
        "X-Webhook-Timestamp": timestamp, "X-Webhook-Signature": f"sha256={signature}",
    }

    try:
        url = urlsplit(endpoint)
        host = url.hostname
        port = url.port or (443 if url.scheme == "https" else 80)
    except ValueError as exc:
        raise WebhookError("invalid_endpoint") from exc
    if not host or url.username is not None or url.password is not None or url.fragment:
        raise WebhookError("invalid_endpoint")
    loopback_test = (endpoint == settings().webhook_test_url and url.scheme == "http"
                     and host in {"127.0.0.1", "::1"})
    if url.scheme != "https" and not loopback_test:
        raise WebhookError("https_required")

    connection = HTTPConnection(host, port, timeout=8) if loopback_test else HTTPSConnection(host, port, timeout=8)
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not loopback_test and any(not ip_address(address[4][0]).is_global for address in addresses):
            raise WebhookError("non_public_endpoint")
        # Connect to a checked address while retaining the original TLS and HTTP hostname.
        last_error = None
        for family, kind, protocol, _, address in addresses:
            sock = socket.socket(family, kind, protocol)
            try:
                sock.settimeout(8)
                sock.connect(address)
                connection.sock = sock if loopback_test else ssl.create_default_context().wrap_socket(sock, server_hostname=host)
                break
            except OSError as exc:
                sock.close()
                last_error = exc
        if connection.sock is None:
            raise WebhookError("connection_failed") from last_error
        target = (url.path or "/") + (f"?{url.query}" if url.query else "")
        connection.request("POST", target, body=body, headers=headers)
        with connection.getresponse() as response:
            return response.status
    except (OSError, HTTPException) as exc:
        raise WebhookError(type(exc).__name__) from exc
    finally:
        connection.close()
