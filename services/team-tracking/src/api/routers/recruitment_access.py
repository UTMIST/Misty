from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response

from contracts.recruitment import (
    RecruitmentAccess,
    RecruitmentChange,
    RecruitmentForbidden,
    RecruitmentOwner,
    RecruitmentRecipient,
    RecruitmentRole,
    RecruitmentRoleExists,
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


@router.put("/roles/{department_id}/owner")
def assign_owner(
    department_id: UUID,
    payload: RecruitmentOwner,
    request: Request,
    requester_id: UUID = Depends(require_delegate),
    actor: str = Depends(get_actor),
    storage: StorageAdapter = Depends(get_storage),
) -> dict[str, bool]:
    request.state.audit_extra = {
        "requester_id": str(requester_id),
        "department_id": str(department_id),
        "team_slug": payload.team_slug,
    }
    try:
        changed = storage.assign_recruitment_owner(
            department_id, payload.team_slug, requester_id=requester_id, actor=actor
        )
    except RecruitmentForbidden as exc:
        raise HTTPException(403, "active Misty superuser required") from exc
    except RecruitmentTargetMissing as exc:
        raise HTTPException(404, "active team not found") from exc
    except RecruitmentRoleExists as exc:
        raise HTTPException(409, "department registered concurrently") from exc
    return {"changed": changed}


@router.get("/roles", response_model=list[RecruitmentRole])
def list_roles(
    response: Response,
    requester_id: UUID = Depends(require_delegate),
    q: str = Query("", max_length=64, pattern=r"^[a-zA-Z0-9_. -]*$"),
    grant: bool = True,
    storage: StorageAdapter = Depends(get_storage),
) -> list[RecruitmentRole]:
    response.headers["Cache-Control"] = "no-store"
    return storage.list_manageable_recruitment_roles(requester_id, q.strip().lower(), grant=grant)


@router.get("/roles/{department_id}/grants")
def list_grants(
    department_id: UUID,
    response: Response,
    requester_id: UUID = Depends(require_delegate),
    q: str = Query("", max_length=64, pattern=r"^[^\x00-\x1f]*$"),
    storage: StorageAdapter = Depends(get_storage),
) -> list[RecruitmentRecipient]:
    response.headers["Cache-Control"] = "no-store"
    return storage.list_recruitment_recipients(requester_id, department_id, q.strip().lower())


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
        raise HTTPException(403, "cannot manage this department") from exc
    except RecruitmentTargetMissing as exc:
        raise HTTPException(404, "member or department missing or ineligible") from exc
    return {"changed": changed}
