from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import StrictBool

from contracts.cms import (
    CmsAccess,
    CmsAccessChange,
    CmsAccessForbidden,
    CmsAccessNotFound,
    CmsRole,
    CmsRoleCreate,
    CmsRoleExists,
)
from contracts.storage import StorageAdapter
from src.api.auth import AuthedKey, get_actor, require_scope
from src.api.deps import get_storage

router = APIRouter(prefix="/cms-access", tags=["CMS access"])


class ChangeAssignment(CmsAccessChange):
    grant: StrictBool


@router.post("/roles", response_model=CmsRole, status_code=201)
def create_role(
    payload: CmsRoleCreate,
    _: AuthedKey = Depends(require_scope("cms:configure")),
    actor: str = Depends(get_actor),
    storage: StorageAdapter = Depends(get_storage),
) -> CmsRole:
    try:
        return storage.create_cms_role(payload, actor=actor)
    except CmsRoleExists as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/people/{person_id}", response_model=CmsAccess)
def get_access(
    person_id: UUID,
    response: Response,
    _: AuthedKey = Depends(require_scope("cms:read")),
    storage: StorageAdapter = Depends(get_storage),
) -> CmsAccess:
    response.headers["Cache-Control"] = "no-store"
    return storage.get_cms_access(person_id)


@router.patch("/assignments")
def change_assignment(
    payload: ChangeAssignment,
    _: AuthedKey = Depends(require_scope("cms:write")),
    actor: str = Depends(get_actor),
    storage: StorageAdapter = Depends(get_storage),
) -> dict[str, bool]:
    try:
        changed = storage.change_cms_access(payload, grant=payload.grant, actor=actor)
    except CmsAccessForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except CmsAccessNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"changed": changed}
