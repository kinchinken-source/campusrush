import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.api.routes import router
from app.config import get_settings
from app.db import engine
from app.errors import DomainError
from app.observability import TimingMiddleware

logger = logging.getLogger("campusrush")


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    from app.services.redis_support import redis_support

    await redis_support.client.aclose()
    await engine.dispose()


app = FastAPI(
    title="CampusRush",
    version="0.1.0",
    lifespan=lifespan,
    description="Campus event reservations. PostgreSQL is the inventory authority.",
)
app.include_router(router)
if not get_settings().optimized_http:

    @app.middleware("http")
    async def original_dispatch(request: Request, call_next):
        response = await call_next(request)
        return response


app.add_middleware(
    TimingMiddleware,
    enabled=get_settings().diagnostics_enabled,
    log_dir=get_settings().diagnostics_log_dir,
)


@app.exception_handler(DomainError)
async def domain_error(request: Request, exc: DomainError):
    headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
    if exc.status in (429, 503):
        headers["Retry-After"] = str(getattr(exc, "retry_after", 1))
    body = exc.body()
    if hasattr(exc, "dimensions"):
        body["error"]["dimensions"] = exc.dimensions
    return JSONResponse(body, status_code=exc.status, headers=headers)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Do not reflect request bodies (passwords or tokens) in validation errors.
    details = [
        {"loc": list(e["loc"]), "type": e["type"], "message": e["msg"]} for e in exc.errors()
    ]
    return JSONResponse(
        {"error": {"code": "VALIDATION_ERROR", "message": "Invalid request", "details": details}},
        status_code=422,
    )


@app.exception_handler(DBAPIError)
@app.exception_handler(PoolTimeout)
async def database_error(request: Request, exc: Exception):
    logger.error(
        "database request failed request_id=%s exception=%s",
        request.state.request_id,
        type(exc).__name__,
    )
    return JSONResponse(
        {
            "error": {
                "code": "DATABASE_UNAVAILABLE",
                "message": "Retry with the same Idempotency-Key",
            }
        },
        status_code=503,
        headers={"Retry-After": "1"},
    )


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    logger.error(
        "unexpected request failure request_id=%s exception=%s",
        request.state.request_id,
        type(exc).__name__,
    )
    return JSONResponse(
        {"error": {"code": "INTERNAL_ERROR", "message": "Unexpected server error"}}, status_code=500
    )
