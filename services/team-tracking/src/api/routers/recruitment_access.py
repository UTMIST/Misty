from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response

from contracts.recruitment import (
    RecruitmentAccess,
    RecruitmentAccessChange,
    RecruitmentAccessForbidden,
    RecruitmentMemberNotFound,
)
from contracts.storage import StorageAdapter
from src.api.auth import AuthedKey, get_actor, require_scope
from src.api.deps import get_storage

router = APIRouter(prefix="/recruitment-access", tags=["recruitment access"])


@router.get("/people/{person_id}", response_model=RecruitmentAccess)
def read_access(
    person_id: UUID,
    response: Response,
    _: AuthedKey = Depends(require_scope("recruitment:read")),
    storage: StorageAdapter = Depends(get_storage),
) -> RecruitmentAccess:
    response.headers["Cache-Control"] = "no-store"
    return storage.get_recruitment_access(person_id)


@router.patch("/assignments")
def change_access(
    change: RecruitmentAccessChange,
    _: AuthedKey = Depends(require_scope("recruitment:write")),
    actor: str = Depends(get_actor),
    storage: StorageAdapter = Depends(get_storage),
) -> dict[str, bool]:
    try:
        return {"changed": storage.change_recruitment_access(change, actor=actor)}
    except RecruitmentAccessForbidden as exc:
        raise HTTPException(403, "requester cannot manage recruitment grants") from exc
    except RecruitmentMemberNotFound as exc:
        raise HTTPException(404, "eligible target not found") from exc
