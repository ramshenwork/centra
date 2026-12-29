"""
wiring/app_runtime.py
---------------------
The ONE place the application is assembled: settings, logging, database,
middleware, every service's router, static files and error handling.
The HTTP entrypoint builds one of these and nothing else.

Database tables are created on startup if missing (create_all). This
release has no migration tool: adding a column later means running an
ALTER TABLE on Supabase before activating the new release.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app_platform.config import DATA_DIR, FRONTEND_DIR, get_settings
from app_platform.errors import AppError
from app_platform.hub import start_hub
from app_platform.logger import get_logger, request_id_var, setup_logging
from dbhandlers.database import create_all, init_engine
from middlewares.security import SecurityMiddleware

log = get_logger("runtime")

_FIELD_MESSAGES = {
    "email": "Enter a valid email address.", "date": "Choose a valid date.", "time": "Choose a valid time.",
    "services": "Choose at least one service.", "service_ids": "Choose at least one service.",
}


def create_app(database_url: str | None = None) -> FastAPI:
    setup_logging()
    s = get_settings()
    init_engine(database_url)
    added = create_all()
    from dbhandlers.database import session_factory
    from services.store.catalog import seed_starter

    with session_factory()() as _db:
        seeded = seed_starter(_db)
    if seeded:
        log.info("product list: %s starter items added", seeded, extra={"event": "catalog.seeded", "count": seeded})
    if added:
        log.info("database updated: %s", ", ".join(added))

    # MCP server for AI assistants (services/mcp). Its session manager must run for the app's lifetime.
    from services.mcp.server import build_server, transport_security

    mcp = build_server()
    mcp_http = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                       transport_security=transport_security())

    @asynccontextmanager
    async def lifespan(_app):
        import asyncio

        from services.jobs import scheduler

        task = asyncio.create_task(scheduler.loop()) if s.scheduler_enabled else None
        hub = start_hub("1.0.0")  # None unless CENTER_KEY is set
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            if task is not None:
                task.cancel()
            if hub:
                await run_in_threadpool(hub.stop)

    app = FastAPI(title="CENTRA", version="1.0.0", docs_url=None if s.is_production else "/api/docs",
                  redoc_url=None, openapi_url=None if s.is_production else "/api/openapi.json", lifespan=lifespan)
    app.add_middleware(SecurityMiddleware)

    def _ref(request: Request) -> str:
        return getattr(request.state, "request_id", "-")

    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError):
        if exc.status >= 500:
            log.warning("%s: %s", exc.code, exc.message, extra={"event": "app.error", "code": exc.code,
                                                                "path": request.url.path})
        return JSONResponse({"error": {"code": exc.code, "message": exc.message, **exc.extra, "ref": _ref(request)}},
                            status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        msg = "Some details are missing or invalid. Please check the form."
        for err in exc.errors():
            loc = [str(x) for x in err.get("loc", [])]
            for field, text in _FIELD_MESSAGES.items():
                if field in loc:
                    msg = text
                    break
        fields = ",".join(".".join(str(x) for x in e.get("loc", [])) for e in exc.errors())[:200]
        log.info("invalid input fields=%s", fields, extra={"event": "http.invalid", "path": request.url.path})
        return JSONResponse({"error": {"code": "invalid", "message": msg, "ref": _ref(request)}}, status_code=400)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        ref = _ref(request)
        # This handler runs outside the request middleware, so the request id is restored here.
        token = request_id_var.set(ref)
        try:
            log.error("unhandled error %s %s", request.method, request.url.path, exc_info=exc,
                      extra={"event": "app.crash", "path": request.url.path})
        finally:
            request_id_var.reset(token)
        return JSONResponse({"error": {"code": "server_error", "ref": ref,
                                       "message": f"Something went wrong on our side (ref {ref}). Please try again."}},
                            status_code=500, headers={"X-Request-Id": ref})

    from services.auth.router import router as auth_router
    from services.booking.router import router as public_router
    from services.business.router import router as dashboard_router
    from services.payments.router import router as payments_router
    from services.reviews.router import router as reviews_router
    from services.signup.router import router as signup_router
    from services.store.router import dash as store_dash_router, public as store_public_router
    from wiring.pages import router as pages_router

    for r in (auth_router, signup_router, store_dash_router, dashboard_router, public_router, store_public_router,
              payments_router, reviews_router):
        app.include_router(r)

    app.mount("/static", StaticFiles(directory=FRONTEND_DIR / "static"), name="static")
    uploads = DATA_DIR / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    app.mount("/uploads", StaticFiles(directory=uploads), name="uploads")
    @app.api_route("/mcp", methods=["HEAD", "OPTIONS"], include_in_schema=False)
    async def mcp_probe():
        """Connector checks (e.g. Claude's) probe /mcp with HEAD first; 405 there reads as 'needs sign-in'."""
        from fastapi.responses import Response

        return Response(status_code=200, headers={"Allow": "GET, POST, HEAD, OPTIONS"})

    app.router.routes.extend(mcp_http.routes)  # POST /mcp (must come before the /{slug} catch-all)
    app.include_router(pages_router)  # last: it owns the catch-all /{slug}
    if s.test_otp_code:
        log.warning("TESTING MODE: TEST_OTP_CODE is set. Every OTP is the fixed test code. "
                    "Remove TEST_OTP_CODE before real customers use the app.")
    log.info("CENTRA 1.0.0 ready env=%s payments=%s email=%s storage=%s",
             s.app_env, s.payments_mode, s.email_backend, s.storage_backend)
    return app
