from contextlib import asynccontextmanager

from fastapi import FastAPI
from platform_auth import AuditLogMiddleware

from src.config import get_settings, verify_production_secrets


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if get_settings().github_oauth_enabled:
        from src.api.deps import get_github_linking

        # Volumes mount at runtime. Open the vault under the service's actual UID
        # before exposing health or accepting any linking requests.
        get_github_linking()
    yield


def create_app() -> FastAPI:
    verify_production_secrets()
    from src.api.github_logging import protect_callback_logs

    protect_callback_logs()

    from src.api.deps import get_key_store

    get_key_store()  # fail fast on a malformed CONSUMER_KEYS at boot, not first request

    app = FastAPI(
        lifespan=lifespan,
        title="UTMIST connectors",
        version="0.1.0",
        description="Shared internal source-connector API (document URL to text).",
    )
    app.add_middleware(AuditLogMiddleware, logger_name="connectors.audit")

    from src.api.routers import discovery, meeting, fetch as fetch_router

    app.include_router(fetch_router.router)
    app.include_router(discovery.router)
    app.include_router(meeting.router)
    from src.api.routers import github_oauth

    app.include_router(github_oauth.router)

    from src.api.routers import github_teams, public_repository

    app.include_router(public_repository.router)

    app.include_router(github_teams.router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
