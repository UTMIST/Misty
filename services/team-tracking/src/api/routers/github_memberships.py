from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import PositiveInt

from contracts.github import GitHubProviderError
from contracts.github_memberships import (
    MAX_PROTECTED_MEMBERS,
    EnableMembershipSync,
    MembershipAuthorization,
    MembershipPreview,
    MembershipSyncState,
)
from contracts.storage import StorageAdapter
from src.api.auth import AuthedKey, get_actor, require_scope
from src.api.deps import get_github_memberships, get_storage
from src.github_memberships import GitHubMembershipSync, MembershipConflict

router = APIRouter(prefix="/teams/{team_id}/github-team/memberships", tags=["github-memberships"])


def _sync(storage=Depends(get_storage), provider=Depends(get_github_memberships)):
    return GitHubMembershipSync(storage, provider)


def _call(fn):
    try:
        return fn()
    except MembershipConflict as error:
        raise HTTPException(
            404 if str(error) == "mapping_not_found" else 409,
            str(error),
            headers={"Cache-Control": "no-store"},
        ) from None
    except GitHubProviderError as error:
        status = 429 if error.code == "rate_limited" else 503
        raise HTTPException(status, error.code, headers={"Cache-Control": "no-store"}) from None


@router.get("", response_model=MembershipSyncState)
def status(
    team_id: UUID,
    response: Response,
    storage: StorageAdapter = Depends(get_storage),
    _: AuthedKey = Depends(require_scope("github-memberships:read")),
):
    response.headers["Cache-Control"] = "no-store"
    mapping = storage.get_github_mapping(team_id)
    if mapping is None:
        raise HTTPException(404, "mapping_not_found")
    state = storage.get_github_membership_sync(team_id)
    if mapping.status != "active":
        state.enabled = False
    return state


@router.get("/preview", response_model=MembershipPreview)
def preview(
    team_id: UUID,
    response: Response,
    protected_github_ids: list[PositiveInt] | None = Query(
        default=None, max_length=MAX_PROTECTED_MEMBERS
    ),
    sync: GitHubMembershipSync = Depends(_sync),
    _: AuthedKey = Depends(require_scope("github-memberships:read")),
):
    response.headers["Cache-Control"] = "no-store"
    return _call(lambda: sync.preview(team_id, protected_github_ids=protected_github_ids))


@router.post("/enable", response_model=MembershipSyncState)
def enable(
    team_id: UUID,
    body: EnableMembershipSync,
    sync: GitHubMembershipSync = Depends(_sync),
    actor: str = Depends(get_actor),
    _: AuthedKey = Depends(require_scope("github-memberships:manage")),
):
    return _call(
        lambda: sync.enable(
            team_id, body.plan, protected_github_ids=body.protected_github_ids, actor=actor
        )
    )


@router.post("/pause", response_model=MembershipSyncState)
def pause(
    team_id: UUID,
    sync: GitHubMembershipSync = Depends(_sync),
    actor: str = Depends(get_actor),
    _: AuthedKey = Depends(require_scope("github-memberships:manage")),
):
    return _call(lambda: sync.pause(team_id, actor=actor))


@router.get("/authorization/{person_id}", response_model=MembershipAuthorization)
def authorize(
    team_id: UUID,
    response: Response,
    person_id: UUID,
    sync: GitHubMembershipSync = Depends(_sync),
    _: AuthedKey = Depends(require_scope("github-memberships:authorize")),
):
    response.headers["Cache-Control"] = "no-store"
    return _call(lambda: sync.authorize(team_id, person_id))
