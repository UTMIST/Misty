import asyncio
from contextlib import suppress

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


async def bounded(request, operation, budget):
    task = asyncio.create_task(operation)
    try:
        async with asyncio.timeout(55):
            while not task.done():
                if await request.is_disconnected():
                    raise HTTPException(499, "cancelled")
                await asyncio.wait({task}, timeout=0.1)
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
        request.state.audit_extra = {"github_provider_attempts": budget.attempts}
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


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
