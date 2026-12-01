import logging
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import asyncpg
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from shortlink import __version__
from shortlink.config import Settings
from shortlink.db import create_pool
from shortlink.links import AliasTaken, CodeAllocationFailed, create_link, get_link
from shortlink.logging import configure_logging, log_event, request_id_var
from shortlink.migrate import migrate
from shortlink.models import CreateLinkRequest, LinkResponse

http_logger = logging.getLogger("shortlink.http")
app_logger = logging.getLogger("shortlink.app")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging("app", settings.log_level)
        await migrate(settings.database_url)
        app.state.pool = await create_pool(settings)
        log_event(app_logger, logging.INFO, "startup", version=__version__)
        try:
            yield
        finally:
            await app.state.pool.close()
            log_event(app_logger, logging.INFO, "shutdown", version=__version__)

    app = FastAPI(lifespan=lifespan)

    @app.middleware("http")
    async def request_logging(request: Request, call_next) -> Response:
        request_id = request.headers.get("X-Request-ID") or secrets.token_hex(8)
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        try:
            try:
                response = await call_next(request)
            except Exception:  # noqa: BLE001 - the last-resort handler: log it, answer 500
                log_event(app_logger, logging.ERROR, "unhandled_error", exc_info=True)
                response = JSONResponse({"detail": "internal server error"}, status_code=500)
            response.headers["X-Request-ID"] = request_id
            if settings.log_requests:
                log_event(
                    http_logger,
                    logging.ERROR if response.status_code >= 500 else logging.INFO,
                    "http_request",
                    method=request.method,
                    path=request.url.path,
                    status=response.status_code,
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
            return response
        finally:
            request_id_var.reset(token)

    @app.exception_handler(AliasTaken)
    async def alias_taken(request: Request, exc: AliasTaken) -> JSONResponse:
        return JSONResponse({"detail": "alias already in use"}, status_code=409)

    @app.exception_handler(CodeAllocationFailed)
    async def code_allocation_failed(request: Request, exc: CodeAllocationFailed) -> JSONResponse:
        return JSONResponse({"detail": "could not allocate a short code"}, status_code=503)

    @app.post("/api/urls", status_code=201)
    async def post_url(body: CreateLinkRequest, request: Request) -> LinkResponse:
        link = await create_link(request.app.state.pool, body)
        return LinkResponse(
            code=link.code,
            short_url=f"{settings.base_url}/{link.code}",
            url=link.long_url,
            expires_at=link.expires_at,
        )

    @app.get("/health")
    async def health(request: Request) -> JSONResponse:
        try:
            await request.app.state.pool.fetchval("SELECT 1")
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            log_event(app_logger, logging.ERROR, "health_db_unavailable", exc_info=True)
            return JSONResponse({"status": "db unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    # Registered last: `/{code}` matches any single path segment, so `/health`
    # and `/api/*` must be declared before it.
    @app.get("/{code}")
    async def redirect(code: str, request: Request) -> Response:
        # Postgres text cannot hold NUL; the query would raise and answer 500.
        link = None if "\x00" in code else await get_link(request.app.state.pool, code)
        if link is None:
            return JSONResponse({"detail": "link not found"}, status_code=404)
        if link.expires_at is not None and link.expires_at <= datetime.now(UTC):
            return JSONResponse({"detail": "link expired"}, status_code=410)
        return RedirectResponse(link.long_url, status_code=302)

    return app
