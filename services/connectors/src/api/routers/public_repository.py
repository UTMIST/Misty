import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request

from contracts.public_repository import (
    Evidence,
    PublicRepositories,
    ProviderBudget,
    Repository,
    RepositoryError,
    Selection,
)
from src.api.auth import require_scope
from src.api.deps import get_public_repositories

router = APIRouter(
    prefix="/github/public", dependencies=[Depends(require_scope("github-public:read"))]
)


async def wait_for_disconnect(request):
    # FastAPI has already consumed the request body. Block on the effective
    # ASGI receive channel so this also works through BaseHTTPMiddleware.
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def bounded(request, operation, budget):
    task = asyncio.create_task(operation)
    disconnect = asyncio.create_task(wait_for_disconnect(request))
    try:
        async with asyncio.timeout(55):
            await asyncio.wait({task, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if disconnect.done():
                disconnect.result()
                raise HTTPException(499, "cancelled")
            return task.result()
    except RepositoryError as error:
        code = str(error)
        raise HTTPException(
            {
                "disabled": 503,
                "access_denied": 403,
                "branch_missing": 404,
                "budget_exhausted": 429,
            }.get(code, 502),
            code,
        ) from None
    except HTTPException:
        raise
    except Exception:
        # Provider exceptions can contain source, credentials or request bodies.
        raise HTTPException(502, "provider_unavailable") from None
    finally:
        task.cancel()
        disconnect.cancel()
        await asyncio.gather(task, disconnect, return_exceptions=True)
        request.state.audit_extra = {"github_provider_attempts": budget.attempts}


@router.post("/check", status_code=204)
async def check(
    body: Repository,
    request: Request,
    provider: PublicRepositories = Depends(get_public_repositories),
):
    budget = ProviderBudget(2)
    await bounded(request, provider.check(body, budget), budget)


@router.post("/read", response_model=Evidence)
async def read(
    body: Selection,
    request: Request,
    provider: PublicRepositories = Depends(get_public_repositories),
):
    budget = ProviderBudget(16)
    return await bounded(request, provider.read(body, budget), budget)
