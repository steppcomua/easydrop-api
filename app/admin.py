from datetime import datetime
from hmac import compare_digest
from pathlib import Path
from secrets import token_urlsafe
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from psycopg.errors import UniqueViolation
from procrastinate.exceptions import AlreadyEnqueued

from .config import settings
from .connections import ConnectionInput, CRMCredentialsError, EncryptionUnavailable, load_connection, save_connection
from .database import add_event, pool
from .diagnostics import read_transaction, search_events
from .logs import event
from .jobs import reconcile_checkout_order, unverified_checkout_parts
from .statuses import CRM_STATE_LABELS, CRMDeliveryCode
from .webhooks import load_parts


router = APIRouter(prefix="/admin", include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).with_name("templates"))
STATUS = {"queued": "В очереди", "processing": "Обрабатывается", "preview_completed": "Проверен",
          "placed": "Оформлен", "partially_placed": "Оформлен частично", "needs_review": "Требует проверки",
          "cancelled": "Отменён", "partially_cancelled": "Отменён частично"}
PART_STATUS = STATUS | {"pending": "Ожидает обработки", "submitting": "Подтверждение в CRM"}
EVENTS = {"order_accepted": "Запрос принят", "preview_started": "Воркер начал проверку",
          "preview_completed": "Проверка завершена", "needs_review": "Требуется ручная проверка",
          "checkout_started": "Начато заполнение в CRM", "checkout_allocated": "Поставщики подобраны",
          "part_previewed": "Форма поставщика проверена", "part_submitting": "Подтверждение поставщика",
          "part_placed": "Часть оформлена в CRM", "webhook_delivered": "Вебхук доставлен",
          "webhook_failed": "Ошибка доставки вебхука", "crm_synced": "Обновлены данные из CRM",
          "crm_rows_cancelled": "Обнаружена отмена в CRM",
          "crm_sync_failed": "Ошибка синхронизации CRM",
          "checkout_reconcile_queued": "Назначена сверка отправки",
          "checkout_reconciled": "Сверка отправки завершена",
          "checkout_reconcile_failed": "Ошибка сверки отправки"}
LOG_EVENTS = EVENTS | {"http_request": "Запрос к сервису", "order_replayed": "Повтор запроса",
                       "job_failed": "Задача завершилась с ошибкой", "job_deferred_for_retry": "Запланирован повтор",
                       "job_aborted": "Задача остановлена", "create_connection": "Подключение создано",
                       "update_connection": "Настройки подключения изменены", "crm_sync_completed": "Сверка аккаунта завершена"}


def local_time(value: datetime | None) -> str:
    return value.astimezone(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y, %H:%M:%S") if value else "—"


def uah(minor: int) -> str:
    whole, cents = divmod(minor, 100)
    return f"{whole:,}".replace(",", " ") + f",{cents:02d} грн"


templates.env.filters["local_time"] = local_time
templates.env.filters["uah"] = uah


def render(request: Request, template: str, status_code: int = 200, **data):
    return templates.TemplateResponse(request=request, name=template, status_code=status_code, context={
        "status_text": STATUS, "event_text": EVENTS, "csrf": request.session.get("csrf", ""),
        "live_checkout": settings().checkout_allow_live, **data,
    })


def same(value: str, expected: str) -> bool:
    return compare_digest(value.encode("utf-8"), expected.encode("utf-8"))


def require_admin(request: Request) -> str:
    if request.session.get("admin") != settings().admin_username:
        raise HTTPException(303, headers={"Location": "/admin/login"})
    return request.session["admin"]


def verify_csrf(request: Request, csrf: str) -> None:
    expected = request.session.get("csrf")
    if not expected or not same(csrf, expected):
        raise HTTPException(403, "Обновите страницу и повторите действие.")


protected = APIRouter(dependencies=[Depends(require_admin)])


@router.get("/login")
async def login_page(request: Request):
    if request.session.get("admin") == settings().admin_username:
        return RedirectResponse("/admin/", 303)
    if "csrf" not in request.session:
        request.session["csrf"] = token_urlsafe(24)
    return render(request, "login.html", title="Вход")


@router.post("/login")
async def login(request: Request, username: Annotated[str, Form(max_length=160)],
                password: Annotated[str, Form(max_length=512)], csrf: Annotated[str, Form()]):
    verify_csrf(request, csrf)
    config = settings()
    valid_password = same(password, config.admin_password.get_secret_value())
    if not same(username, config.admin_username) or not valid_password:
        event("admin_login_failed", request_id=request.state.request_id)
        return render(request, "login.html", 401, title="Вход", error="Проверьте логин и пароль.")
    request.session.clear()
    request.session.update(admin=config.admin_username, csrf=token_urlsafe(24))
    event("admin_login", request_id=request.state.request_id)
    return RedirectResponse("/admin/", 303)


@protected.post("/logout")
async def logout(request: Request, csrf: Annotated[str, Form()]):
    verify_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/admin/login", 303)


@protected.get("/")
async def overview(request: Request):
    async with pool.connection() as conn:
        metrics = await (await conn.execute("""
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE o.status IN ('preview_completed', 'placed')) AS completed,
                   count(*) FILTER (WHERE o.status = 'needs_review' OR j.status = 'failed') AS review,
                   count(*) FILTER (WHERE j.status IN ('todo', 'doing')) AS waiting
            FROM orders o LEFT JOIN procrastinate_jobs j ON j.id = o.queue_job_id
        """)).fetchone()
        workers = await (await conn.execute("""
            SELECT count(*) FILTER (WHERE last_heartbeat >= now() - interval '45 seconds') AS active,
                   max(last_heartbeat) AS latest
            FROM procrastinate_workers
        """)).fetchone()
        orders = await (await conn.execute("""
            SELECT o.id, o.external_order_id, o.status, o.created_at, s.name AS store_name,
                   a.name AS account_name, j.status AS job_status
            FROM orders o JOIN stores s ON s.id = o.store_id JOIN crm_accounts a ON a.id = o.crm_account_id
            LEFT JOIN procrastinate_jobs j ON j.id = o.queue_job_id
            ORDER BY o.created_at DESC LIMIT 30
        """)).fetchall()
    return render(request, "overview.html", title="Заказы", section="orders", metrics=metrics,
                  workers=workers, orders=orders)


@protected.get("/orders/{order_id}")
async def order_detail(request: Request, order_id: UUID):
    async with pool.connection() as conn:
        order = await (await conn.execute("""
            SELECT o.id, o.external_order_id, o.status, o.created_at, o.request_id, o.queue_job_id,
                   o.result, o.payload->'lines' AS lines,
                   s.name AS store_name, a.name AS account_name, j.status AS job_status, j.attempts
            FROM orders o JOIN stores s ON s.id = o.store_id JOIN crm_accounts a ON a.id = o.crm_account_id
            LEFT JOIN procrastinate_jobs j ON j.id = o.queue_job_id
            WHERE o.id = %s
        """, (order_id,))).fetchone()
        if not order:
            raise HTTPException(404, "Заказ не найден.")
        timeline = await (await conn.execute(
            "SELECT kind, created_at, detail FROM order_events WHERE order_id = %s ORDER BY id", (order_id,),
        )).fetchall()
        parts = await load_parts(conn, order_id)
        can_reconcile = bool(await unverified_checkout_parts(conn, order_id))
    return render(request, "order.html", title=f"Заказ {order['external_order_id']}", section="orders",
                  order=order, timeline=timeline, parts=parts, part_status=PART_STATUS, can_reconcile=can_reconcile,
                  crm_states=CRM_STATE_LABELS)


@protected.post("/orders/{order_id}/reconcile")
async def reconcile_order(request: Request, order_id: UUID, csrf: Annotated[str, Form()]):
    verify_csrf(request, csrf)
    try:
        async with pool.connection() as conn:
            if not await unverified_checkout_parts(conn, order_id):
                raise HTTPException(409, "Нет частей заказа, ожидающих сверки подтверждения.")
            account = await (await conn.execute("SELECT crm_account_id FROM orders WHERE id = %s", (order_id,))).fetchone()
            job = await reconcile_checkout_order.configure(
                connection=conn, lock=f"crm:{account['crm_account_id']}", lock_mode="mutex",
                queueing_lock=f"crm-reconcile:{order_id}",
            ).defer_async(order_id=str(order_id))
            await add_event(conn, order_id, "checkout_reconcile_queued", queue_job_id=job)
    except AlreadyEnqueued:
        pass
    return RedirectResponse(f"/admin/orders/{order_id}", status_code=303)


@protected.get("/logs")
async def logs_page(request: Request, q: Annotated[str, Query(max_length=160)] = "",
                    level: Literal["", "info", "warning", "error"] = "",
                    source: Literal["", "api", "worker", "queue", "admin"] = "",
                    scope: Literal["all", "failures"] = "all",
                    hours: Annotated[int, Query(ge=1, le=720)] = 168,
                    page: Annotated[int, Query(ge=1, le=1000)] = 1):
    async with read_transaction(pool) as conn:
        rows = await search_events(conn, query=q, level=level or None, source=source or None,
                                   failures=scope == "failures", hours=hours, limit=51, offset=(page - 1) * 50)
    return render(request, "logs.html", title="Журнал", section="logs", rows=rows[:50],
                  labels=LOG_EVENTS, q=q, level=level, source=source, scope=scope, hours=hours, page=page,
                  next_page=str(request.url.include_query_params(page=page + 1).replace(scheme="", netloc=""))
                  if len(rows) > 50 and page < 1000 else None,
                  previous_page=str(request.url.include_query_params(page=page - 1).replace(scheme="", netloc=""))
                  if page > 1 else None)


@protected.get("/connections")
async def connections(request: Request):
    async with read_transaction(pool) as conn:
        stores = await (await conn.execute("""
            SELECT s.id, s.name, s.webhook_url IS NOT NULL AS has_webhook,
                   a.crm_username, a.proxy_url IS NOT NULL AS has_proxy
            FROM stores s LEFT JOIN store_accounts c ON c.store_id = s.id AND c.is_default
            LEFT JOIN crm_accounts a ON a.id = c.crm_account_id ORDER BY s.name, s.id
        """)).fetchall()
    return render(request, "connections.html", title="Подключения", section="connections", stores=stores)


def connection_form(request: Request, values: dict, *, creating: bool, status: int = 200,
                    error: str | None = None, error_field: str | None = None, saved: bool = False):
    title = "Новое подключение" if creating else "Настройки подключения"
    return render(request, "connection_form.html", status, title=title, section="connections",
                  creating=creating, values=values, error=error, error_field=error_field, saved=saved)


@protected.get("/connections/new")
async def new_connection(request: Request):
    return connection_form(request, {}, creating=True)


async def get_connection(store_id: str) -> dict:
    async with read_transaction(pool) as conn:
        row = await load_connection(conn, store_id)
    if row is None:
        raise HTTPException(404, "Подключение не найдено.")
    return row


@protected.get("/connections/{store_id}")
async def edit_connection(request: Request, store_id: str, saved: bool = False):
    return connection_form(request, await get_connection(store_id), creating=False, saved=saved)


async def submit_connection(request: Request, store_id: str | None = None):
    creating = store_id is None
    original = {} if creating else await get_connection(store_id)
    form = await request.form()
    verify_csrf(request, str(form.get("csrf", "")))
    fields = {key: str(form[key]) for key in ConnectionInput.model_fields if key in form}
    if not creating:
        fields["store_id"] = store_id
    visible = ("store_id", "name", "crm_username", "webhook_url", "proxy_url", "proxy_username")
    values = original | {key: fields[key] for key in visible if key in fields}
    try:
        draft = ConnectionInput.model_validate(fields)
        async with pool.connection() as conn:
            result = await save_connection(conn, draft, request.session["admin"], creating=creating)
    except ValidationError as exc:
        issue = exc.errors(include_input=False)[0]
        field = issue["loc"][0] if issue["loc"] else None
        if field in ("crm_username", "crm_password"):
            error = "Проверьте логин для входа в CRM." if field == "crm_username" else "Пароль CRM должен быть не длиннее 512 символов."
            return connection_form(request, values, creating=creating, status=422, error=error, error_field=field)
        error = issue["msg"].removeprefix("Value error, ") if issue["type"] == "value_error" else "Проверьте название, ID и длину полей."
        return connection_form(request, values, creating=creating, status=422, error=error)
    except CRMCredentialsError as exc:
        return connection_form(request, values, creating=creating, status=422, error=str(exc), error_field=exc.field)
    except UniqueViolation:
        return connection_form(request, values, creating=creating, status=409, error="Такой ID уже используется.")
    except EncryptionUnavailable:
        return connection_form(request, values, creating=creating, status=503, error="Для записи секретов настройте ключ шифрования сервиса.")
    if result is None:
        raise HTTPException(404, "Подключение не найдено.")
    if result["api_key"] or result["webhook_secret"]:
        return render(request, "connection_saved.html", 201 if creating else 200, title="Подключение сохранено",
                      section="connections", store_id=draft.store_id, secrets=result)
    return RedirectResponse(f"/admin/connections/{draft.store_id}?saved=1", 303)


@protected.post("/connections/new")
async def create_connection(request: Request):
    return await submit_connection(request)


@protected.post("/connections/{store_id}")
async def update_connection(request: Request, store_id: str):
    return await submit_connection(request, store_id=store_id)


@protected.get("/api")
async def docs(request: Request):
    return render(request, "docs.html", title="Документация API", section="docs",
                  tracking_codes=list(CRMDeliveryCode), crm_states=CRM_STATE_LABELS)


@protected.get("/api/reference")
async def swagger(request: Request):
    return get_swagger_ui_html(openapi_url=str(request.app.url_path_for("admin_openapi")),
                               title="EasyDrop · Справочник API")


@protected.get("/api/openapi.json", name="admin_openapi")
async def openapi(request: Request):
    return request.app.openapi()


router.include_router(protected)
