import asyncio
from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from contracts.public_repository import (
    Enrollment,
    Evidence,
    EvidenceRequest,
    Name,
    PublicRepositories,
    Repository,
    RepositoryError,
    Selection,
)
from contracts.storage import StorageAdapter
from src.api.auth import get_actor, require_scope
from src.api.deps import get_public_repositories, get_storage
from src.config import get_settings

router = APIRouter(prefix="/github/public")
manage = Depends(require_scope("github-public:manage"))
read_scope = Depends(require_scope("github-public:read"))


async def invoke(operation):
    try:
        return await operation
    except RepositoryError as error:
        raise HTTPException(
            {
                "access_denied": 403,
                "branch_missing": 404,
                "budget_exhausted": 429,
                "disabled": 503,
            }.get(str(error), 502),
            str(error),
        ) from None


def current(name, storage, generation=None):
    s = get_settings()
    if s.github_qa_daily_cents < s.github_qa_reservation_cents:
        raise HTTPException(503, "disabled")
    row = storage.get_repository(name)
    if not row or (generation is not None and generation != row.generation):
        raise HTTPException(403, "access_denied")
    return row


def identity(row):
    return Repository(**row.model_dump(include={"organization_id", "repository_id", "name"}))


async def wait_for_disconnect(request):
    # The body has already been parsed. Polling is_disconnected() can miss
    # messages delivered through BaseHTTPMiddleware.
    while (await request.receive())["type"] != "http.disconnect":
        pass


@router.post("/enroll", response_model=Enrollment, status_code=201, dependencies=[manage])
async def enroll(
    body: Repository,
    actor: str = Depends(get_actor),
    storage: StorageAdapter = Depends(get_storage),
    provider: PublicRepositories = Depends(get_public_repositories),
):
    await invoke(provider.check(body))
    row = Enrollment(**body.model_dump(), generation=uuid4(), created_by=actor)
    try:
        return await run_in_threadpool(storage.enroll_repository, row)
    except ValueError:
        raise HTTPException(409, "repository already enrolled") from None


@router.delete("/{name}", status_code=204, dependencies=[manage])
def remove(name: Name, generation: UUID, storage: StorageAdapter = Depends(get_storage)):
    if not storage.remove_repository(name, generation):
        raise HTTPException(404, "enrollment missing")


@router.post("/{name}/admit", dependencies=[read_scope])
async def admit(
    name: Name,
    storage: StorageAdapter = Depends(get_storage),
    provider: PublicRepositories = Depends(get_public_repositories),
):
    s = get_settings()
    row = await run_in_threadpool(current, name, storage)
    if not await run_in_threadpool(
        storage.reserve_repository_spend,
        datetime.now(timezone.utc).date(),
        s.github_qa_reservation_cents,
        s.github_qa_daily_cents,
    ):
        raise HTTPException(429, "daily_cap")
    await invoke(provider.check(identity(row)))
    await run_in_threadpool(current, name, storage, row.generation)
    return {"generation": row.generation}


@router.post("/{name}/check", status_code=204, dependencies=[read_scope])
async def check(
    name: Name,
    generation: UUID,
    storage: StorageAdapter = Depends(get_storage),
    provider: PublicRepositories = Depends(get_public_repositories),
):
    row = await run_in_threadpool(current, name, storage, generation)
    await invoke(provider.check(identity(row)))
    await run_in_threadpool(current, name, storage, generation)


@router.post("/{name}/read", response_model=Evidence, dependencies=[read_scope])
async def read(
    name: Name,
    body: EvidenceRequest,
    request: Request,
    storage: StorageAdapter = Depends(get_storage),
    provider: PublicRepositories = Depends(get_public_repositories),
):
    row = await run_in_threadpool(current, name, storage, body.generation)
    repo = identity(row)
    task = asyncio.create_task(
        invoke(provider.read(Selection(repository=repo, terms=body.terms, branch=body.branch)))
    )
    disconnect = asyncio.create_task(wait_for_disconnect(request))
    try:
        await asyncio.wait({task, disconnect}, return_when=asyncio.FIRST_COMPLETED)
        if disconnect.done():
            disconnect.result()
            raise HTTPException(499, "cancelled")
        result = task.result()
    finally:
        task.cancel()
        disconnect.cancel()
        await asyncio.gather(task, disconnect, return_exceptions=True)
    await run_in_threadpool(current, name, storage, body.generation)
    if result.repository != repo or (body.branch is not None and result.branch != body.branch):
        raise HTTPException(502, "invalid_provider_response")
    return result
