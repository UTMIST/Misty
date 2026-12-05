import logging

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler

from contracts.directory import DirectoryUnavailable
from contracts.storage import StorageAdapter
from contracts.login import VerificationUnavailable
from src.api.deps import get_storage, lifespan
from src.api.middleware import (
    LOGIN_PATH_PREFIXES,
    AuditLogMiddleware,
    LoginBodyLimitMiddleware,
    LoginBoundaryMiddleware,
    redact_access_log,
)
from src.api.ratelimit import ClientRateLimitMiddleware
from src.api.readiness import ReadinessProbe
from src.api.routers import resolve, email_login
from src.config import get_settings, verify_production_secrets
from src.mcp_server.endpoint import mount_mcp

logger = logging.getLogger("gateway")


def create_app() -> FastAPI:
    settings = get_settings()
    verify_production_secrets(settings)
    redact_access_log()
    app = FastAPI(
        title="UTMIST gateway",
        version="0.1.0",
        description="External API gateway.",
        docs_url="/docs",
        lifespan=lifespan,
    )
    # Order matters, and add_middleware prepends: the last one added is the
    # outermost. Audit must be outermost so it still records the requests the
    # flood guard short-circuits — a 429 storm is exactly what you want in the
    # log. The per-key quota is not here; it runs as a router dependency, after
    # auth has resolved the key (see src/api/ratelimit.py). Login no-store wraps
    # the IP limit, which must reject floods before reading any request body.
    app.add_middleware(LoginBodyLimitMiddleware)
    app.add_middleware(
        ClientRateLimitMiddleware,
        limit=settings.edge_requests_per_minute,
        ingress_secret=settings.gateway_ingress_secret if settings.trust_proxy_headers else None,
    )
    app.add_middleware(LoginBoundaryMiddleware)
    app.add_middleware(AuditLogMiddleware, logger_name="gateway.audit")
    readiness_probe = ReadinessProbe()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def readiness(storage: StorageAdapter = Depends(get_storage)) -> dict[str, str]:
        if not readiness_probe.is_ready(storage):
            raise HTTPException(status_code=503, detail="gateway database unavailable")
        return {"status": "ok"}

    app.include_router(resolve.router)
    app.include_router(email_login.router)
    if get_settings().mcp_enabled:
        # Off by default: without this, /mcp is simply not a route (404).
        mount_mcp(app)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(LOGIN_PATH_PREFIXES):
            # Default Pydantic errors echo the input, including mistyped codes.
            return JSONResponse(
                status_code=422,
                content={"detail": "invalid login request"},
                headers={"Cache-Control": "no-store"},
            )
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(VerificationUnavailable)
    async def _verification_unavailable(request: Request, exc: VerificationUnavailable):
        logger.warning("verification unavailable")
        return JSONResponse(status_code=503, content={"detail": "login temporarily unavailable"})

    @app.exception_handler(DirectoryUnavailable)
    async def _directory_unavailable(request: Request, exc: DirectoryUnavailable):
        logger.warning("directory unavailable: %s", exc)
        return JSONResponse(
            status_code=503, content={"detail": "directory temporarily unavailable"}
        )

    return app


app = create_app()
