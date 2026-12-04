from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException

from platform_auth import AuditLogMiddleware

from contracts.storage import StorageAdapter
from src.api.deps import get_storage, open_freshness_storage
from src.freshness import FreshnessSampler, OpenStorage
from src.config import verify_production_secrets


def create_app(*, freshness_storage: OpenStorage = open_freshness_storage) -> FastAPI:
    verify_production_secrets()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.freshness_sampler = FreshnessSampler(freshness_storage)
        try:
            yield
        finally:
            app.state.freshness_sampler.close()

    app = FastAPI(
        lifespan=lifespan,
        title="UTMIST documentation-system",
        version="0.1.0",
        description="Catalog of URLs: ingest, browse, and own documents.",
        docs_url="/swagger",
    )
    app.add_middleware(AuditLogMiddleware, logger_name="documentation_system.audit")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def readiness(storage: StorageAdapter = Depends(get_storage)) -> dict[str, str]:
        if not storage.is_ready():
            raise HTTPException(status_code=503, detail="documentation-system database unavailable")
        return {"status": "ok"}

    from src.api.routers import api_keys, discovery, docs, search, sources, meeting_records

    from src.api.routers import public_repository

    app.include_router(public_repository.router)
    app.include_router(discovery.router)
    app.include_router(docs.router)
    app.include_router(sources.router)
    app.include_router(search.router)
    app.include_router(api_keys.router)
    app.include_router(meeting_records.router)
    return app


app = create_app()
