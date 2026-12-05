import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI

from platform_auth import AuditLogMiddleware

from src.api.routers.meetings import router as meetings_router
from src.api.routers.spike import router as spike_router
from src.api.wiring import get_qna_runner, get_record_handoff, shutdown_qna_runner
from src.config import get_settings, verify_production_secrets
from src.logging_setup import configure_logging


_SINGLE_INSTANCE_NOTE = (
    "meeting holds every live session in process memory: a session's WebSocket, "
    "/transcript polls and /stop MUST all reach the same process. Run exactly one "
    "instance -- one replica, one uvicorn worker. railway.json pins that shape "
    "(numReplicas=1 in us-east4, overlapSeconds=0 so a redeploy never briefly "
    "runs two) and config in code beats the dashboard, so it cannot be silently "
    "undone. NOTE that this does not make a redeploy safe: the "
    "outgoing process keeps its sessions in memory while it drains, but routing "
    "has already moved on, so any meeting in progress loses its /stop and its "
    "minutes. Redeploy between meetings until sessions live outside the process."
)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    runner = get_qna_runner()
    logging.getLogger(__name__).info("dedicated Q&A capacity: %s workers", runner.max_workers)
    try:
        yield
    finally:
        if get_record_handoff.cache_info().currsize:
            await get_record_handoff().close()
        get_record_handoff.cache_clear()
        shutdown_qna_runner()


def create_app() -> FastAPI:
    # FIRST, before anything here logs. uvicorn leaves the root logger without a
    # handler, so until this runs every INFO record in this service is dropped
    # on the floor -- which is exactly what happened to the note below.
    configure_logging(get_settings().log_level)

    verify_production_secrets()

    from src.api.deps import get_key_store

    get_key_store()  # fail fast on a malformed CONSUMER_KEYS at boot, not first request

    logging.getLogger(__name__).info(_SINGLE_INSTANCE_NOTE)
    app = FastAPI(
        title="UTMIST meeting",
        version="0.1.0",
        description="Meeting recording + transcription service.",
        lifespan=_lifespan,
    )
    app.add_middleware(AuditLogMiddleware, logger_name="meeting.audit")
    app.include_router(meetings_router)
    # Measurement spike (#334); answers 404 outside local and the dev instance.
    app.include_router(spike_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
