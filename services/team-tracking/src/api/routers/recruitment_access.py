from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from contracts.recruitment import (
    RecruitmentAccess,
    RecruitmentChange,
    RecruitmentForbidden,
    RecruitmentTargetMissing,
)
from contracts.storage import StorageAdapter
from src.api.auth import AuthedKey, get_actor, require_api_key, require_scope
from src.api.deps import get_storage

router = APIRouter(prefix="/recruitment-access", tags=["Recruitment access"])


@router.get("/people/{person_id}", response_model=RecruitmentAccess)
def get_access(
    person_id: UUID,
    response: Response,
    _: AuthedKey = Depends(require_scope("recruitment:read")),
    storage: StorageAdapter = Depends(get_storage),
) -> RecruitmentAccess:
    response.headers["Cache-Control"] = "no-store"
    return storage.get_recruitment_access(person_id)


def require_delegate(
    requester_id: UUID | None = Header(default=None, alias="X-On-Behalf-Of"),
    key: AuthedKey = Depends(require_api_key),
) -> UUID:
    if "recruitment:write:delegated" not in key.scopes or key.is_bootstrap:
        raise HTTPException(403, "missing scope: recruitment:write:delegated")
    if requester_id is None:
        raise HTTPException(400, "an authenticated Misty requester is required")
    return requester_id


@router.patch("/assignments")
def change_assignment(
    payload: RecruitmentChange,
    request: Request,
    requester_id: UUID = Depends(require_delegate),
    actor: str = Depends(get_actor),
    storage: StorageAdapter = Depends(get_storage),
) -> dict[str, bool]:
    request.state.audit_extra = {
        "requester_id": str(requester_id),
        **payload.model_dump(mode="json"),
    }
    try:
        changed = storage.change_recruitment_access(payload, requester_id=requester_id, actor=actor)
    except RecruitmentForbidden as exc:
        raise HTTPException(403, "active Misty superuser required") from exc
    except RecruitmentTargetMissing as exc:
        raise HTTPException(404, "member missing or ineligible") from exc
    return {"changed": changed}
