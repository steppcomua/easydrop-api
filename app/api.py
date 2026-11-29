from typing import Annotated
import json
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.types.json import Jsonb

from .api_examples import ORDER_EXAMPLES
from .config import settings
from .contracts import AcceptedOrder, ErrorResult, OrderRequest, OrderStatus
from .database import add_event, digest, pool
from .jobs import process_order
from .logs import event
from .webhooks import load_parts


router = APIRouter(prefix="/v1", tags=["Заказы"])
bearer = HTTPBearer(auto_error=False, scheme_name="StoreApiKey")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message


async def authorize_store(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
    if credentials and len(credentials.credentials) <= 160:
        async with pool.connection() as conn:
            store = await (await conn.execute(
                "SELECT id FROM stores WHERE api_key_hash = %s AND active", (digest(credentials.credentials),),
            )).fetchone()
        if store:
            return store["id"]
    raise ApiError(401, "invalid_api_key", "Use an active store API key as a Bearer token.")


async def resolve_account(conn, store_id: str, requested_id: str | None, idempotency_key: str) -> str:
    if requested_id is None:
        account = await (await conn.execute(
            """SELECT coalesce(
                   (SELECT crm_account_id FROM orders WHERE store_id = %s AND idempotency_key = %s),
                   (SELECT crm_account_id FROM store_accounts WHERE store_id = %s AND is_default)
               ) AS crm_account_id""", (store_id, idempotency_key, store_id),
        )).fetchone()
    else:
        account = await (await conn.execute(
            "SELECT crm_account_id FROM store_accounts WHERE store_id = %s AND crm_account_id = %s",
            (store_id, requested_id),
        )).fetchone()
    if account is None or account["crm_account_id"] is None:
        raise ApiError(403, "account_not_connected", "The requested CRM account is not connected to this store.")
    return account["crm_account_id"]


@router.post("/orders", status_code=202, response_model=AcceptedOrder, responses={
    401: {"model": ErrorResult}, 403: {"model": ErrorResult},
    409: {"model": ErrorResult}, 422: {"model": ErrorResult}, 503: {"model": ErrorResult},
}, summary="Поставить заказ в очередь")
async def accept_order(
    payload: Annotated[OrderRequest, Body(openapi_examples=ORDER_EXAMPLES)], request: Request, response: Response,
    store_id: Annotated[str, Depends(authorize_store)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")],
) -> AcceptedOrder:
    request.state.store_id = store_id
    if payload.store_id and payload.store_id != store_id:
        raise ApiError(403, "store_mismatch", "The API key identifies a different store.")
    if not payload.dry_run and not settings().checkout_allow_live:
        raise ApiError(409, "live_checkout_disabled", "Live CRM confirmation is disabled.")

    candidate_id = uuid4()
    request_id = request.state.request_id
    async with pool.connection() as conn:
        account_id = await resolve_account(conn, store_id, payload.crm_account_id, idempotency_key)
        request.state.crm_account_id = account_id
        try:
            payload.to_draft(store_id, account_id)
        except ValueError as exc:
            raise ApiError(422, "invalid_order", str(exc)) from exc

        normalized = payload.model_dump(mode="json") | {"store_id": store_id, "crm_account_id": account_id}
        payload_hash = digest(json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
        row = await (await conn.execute(
            """INSERT INTO orders (id, store_id, crm_account_id, external_order_id, idempotency_key,
                                    payload_hash, request_id, status, payload)
               VALUES (%s, %s, %s, %s, %s, %s, %s, 'queued', %s)
               ON CONFLICT DO NOTHING RETURNING id, status""",
            (candidate_id, store_id, account_id, payload.external_order_id, idempotency_key,
             payload_hash, request_id, Jsonb(normalized)),
        )).fetchone()

        replayed = row is None
        if replayed:
            matches = await (await conn.execute(
                """SELECT id, status, idempotency_key, payload_hash, queue_job_id FROM orders
                   WHERE store_id = %s AND (idempotency_key = %s OR external_order_id = %s)""",
                (store_id, idempotency_key, payload.external_order_id),
            )).fetchall()
            if len(matches) != 1 or matches[0]["idempotency_key"] != idempotency_key or matches[0]["payload_hash"] != payload_hash:
                raise ApiError(409, "order_conflict", "The store has already used this key or order ID. Replay the original key and payload.")
            row = matches[0]
            job_id = row["queue_job_id"]
        else:
            account = await (await conn.execute(
                "SELECT active FROM crm_accounts WHERE id = %s", (account_id,),
            )).fetchone()
            if not account["active"]:
                raise ApiError(409, "account_paused", "The connected CRM account is paused.")
            job_id = await process_order.configure(
                connection=conn, lock=f"crm:{account_id}", lock_mode="mutex",
            ).defer_async(order_id=str(candidate_id))
            await conn.execute("UPDATE orders SET queue_job_id = %s WHERE id = %s", (job_id, candidate_id))
            await add_event(conn, candidate_id, "order_accepted", request_id=str(request_id), queue_job_id=job_id)

    event("order_replayed" if replayed else "order_accepted", request_id=request_id,
          order_id=row["id"], queue_job_id=job_id, store_id=store_id, crm_account_id=account_id)
    request.state.order_id = row["id"]
    request.state.replayed = replayed
    response.headers["Location"] = f"/v1/orders/{row['id']}"
    return AcceptedOrder(id=row["id"], external_order_id=payload.external_order_id,
                         status=row["status"], queue_job_id=job_id, dry_run=payload.dry_run, replayed=replayed)


@router.get("/orders/{order_id}", response_model=OrderStatus, responses={
    401: {"model": ErrorResult}, 404: {"model": ErrorResult}, 422: {"model": ErrorResult}, 503: {"model": ErrorResult},
}, summary="Получить результат обработки заказа")
async def order_status(order_id: UUID, request: Request, store_id: Annotated[str, Depends(authorize_store)]) -> OrderStatus:
    request.state.store_id = store_id
    async with pool.connection() as conn:
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = await (await conn.execute(
            """SELECT id, store_id, crm_account_id, external_order_id, status, queue_job_id,
                      request_id, created_at, updated_at, result, NULLIF(version, 0) AS version,
                      (payload->>'dry_run')::boolean AS dry_run
               FROM orders WHERE id = %s AND store_id = %s""", (order_id, store_id),
        )).fetchone()
        if row is None:
            raise ApiError(404, "order_not_found", "The order was not found for this store.")
        if row["version"] is not None:
            row["parts"] = await load_parts(conn, order_id)
    request.state.order_id = order_id
    request.state.crm_account_id = row["crm_account_id"]
    return OrderStatus.model_validate(row)
