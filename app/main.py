from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg import OperationalError, errors
from psycopg_pool import PoolTimeout
from procrastinate.exceptions import ConnectorException
from starlette.middleware.sessions import SessionMiddleware

from . import admin, api
from .config import settings
from .contracts import OrderUpdated
from .database import pool, schema_ready
from .diagnostics import record_diagnostic
from .jobs import queue
from .logs import configure_logs, event
from .statuses import CRMDeliveryCode


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logs()
    async with pool, queue.open_async(pool=pool):
        await pool.wait(timeout=8)
        yield


config = settings()
app = FastAPI(
    title="EasyDrop Integration API", version="0.1.0",
    description="Асинхронный приём заказов, проверка оформления в CRM и доставка событий на сайт.",
    docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
)
app.add_middleware(
    SessionMiddleware, secret_key=config.session_secret.get_secret_value(),
    session_cookie="integration_admin", max_age=8 * 3600, same_site="lax", https_only=config.secure_cookies,
)
app.mount("/assets", StaticFiles(directory=Path(__file__).with_name("static")), name="assets")
app.include_router(api.router)
app.include_router(admin.router)


@app.webhooks.post(
    "order.updated",
    response_class=Response,
    status_code=204,
    openapi_extra={
        "x-delivery-status-codes": {
            str(code.value): {"status": code.status.value, "label": code.label}
            for code in CRMDeliveryCode
        }
    },
)
async def describe_order_updated(payload: OrderUpdated):
    """Снимок заказа и всех частей. Приёмник сайта подтверждает доставку ответом 2xx."""


@app.middleware("http")
async def observe_request(request: Request, call_next):
    try:
        request_id = UUID(request.headers.get("X-Request-ID", ""))
    except ValueError:
        request_id = uuid4()
    request.state.request_id = request_id
    started = monotonic()
    status = None
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception as exc:
        status = 500
        request.state.error_code = type(exc).__name__
        raise
    finally:
        path = request.url.path
        if status is not None and path.startswith(("/v1/", "/admin")):
            route = getattr(request.scope.get("route"), "path", None)
            duration_ms = round((monotonic() - started) * 1000)
            event("http_request", request_id=request_id, method=request.method, route=route,
                  status=status, duration_ms=duration_ms)
            if path.startswith("/v1/") or status >= 400:
                level = "error" if status >= 500 else "warning" if status >= 400 else "info"
                await record_diagnostic(
                    pool, source="api" if path.startswith("/v1/") else "admin", level=level,
                    kind="order_replayed" if getattr(request.state, "replayed", False) else "http_request",
                    request_id=request_id, order_id=getattr(request.state, "order_id", None),
                    store_id=getattr(request.state, "store_id", None),
                    crm_account_id=getattr(request.state, "crm_account_id", None),
                    method=request.method, route=route, status=status, duration_ms=duration_ms,
                    error_code=getattr(request.state, "error_code", None),
                )
    response.headers["X-Request-ID"] = str(request_id)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store"
    return response


def problem(request: Request, status: int, code: str, message: str):
    request.state.error_code = code
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse({"error": code, "message": message, "request_id": str(request.state.request_id)},
                        status_code=status, headers=headers)


@app.exception_handler(api.ApiError)
async def api_error(request: Request, exc: api.ApiError):
    return problem(request, exc.status, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    fields = [".".join(map(str, issue["loc"])) for issue in exc.errors()[:8]]
    return problem(request, 422, "invalid_request", "Check the request fields: " + ", ".join(fields))


@app.exception_handler(OperationalError)
@app.exception_handler(PoolTimeout)
@app.exception_handler(ConnectorException)
async def service_error(request: Request, exc: Exception):
    event("database_unavailable", request_id=request.state.request_id, cause=type(exc).__name__)
    return problem(request, 503, "temporarily_unavailable", "The database or queue is temporarily unavailable.")


@app.get("/healthz", tags=["Диагностика"], summary="Проверить доступность API и базы")
async def health(request: Request):
    try:
        async with pool.connection() as conn:
            ready = await schema_ready(conn)
    except errors.UndefinedTable:
        ready = False
    if not ready:
        return problem(request, 503, "schema_not_ready", "Apply the database migrations.")
    return {"status": "ok", "mode": "live" if config.checkout_allow_live else "preview"}


@app.get("/", include_in_schema=False)
async def home():
    return RedirectResponse("/admin/")
