from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import StrictBool

from contracts.cms import (
    WEBSITE_CMS_ROLE_IDS,
    CmsAccess,
    CmsAccessChange,
    CmsAccessForbidden,
    CmsAccessNotFound,
    CmsRoleExists,
    CmsRoleId,
    CmsRoleOwner,
    WebsiteCmsRoleId,
)
from contracts.storage import StorageAdapter
from src.api.auth import AuthedKey, get_actor, require_api_key, require_scope
from src.api.deps import get_storage

router = APIRouter(prefix="/cms-access", tags=["CMS access"])


class ChangeAssignment(CmsAccessChange):
    grant: StrictBool


def require_cms_delegate(
    requester_id: UUID | None = Header(default=None, alias="X-On-Behalf-Of"),
    key: AuthedKey = Depends(require_api_key),
) -> UUID:
    if "cms:configure:delegated" not in key.scopes or key.is_bootstrap:
        raise HTTPException(403, "missing scope: cms:configure:delegated")
    if requester_id is None:
        raise HTTPException(400, "an authenticated Misty requester is required")
    return requester_id


@router.get("/role-options", response_model=list[WebsiteCmsRoleId])
def list_role_options(
    response: Response,
    requester_id: UUID = Depends(require_cms_delegate),
    storage: StorageAdapter = Depends(get_storage),
) -> list[str]:
    requester = storage.get_person(requester_id)
    if requester is None or not requester.active or requester.access_level != "superuser":
        raise HTTPException(403, "an active Misty superuser is required to provision CMS roles")
    response.headers["Cache-Control"] = "no-store"
    return sorted(WEBSITE_CMS_ROLE_IDS)


@router.put("/roles/{role_id}/owner")
def assign_role_owner(
    role_id: WebsiteCmsRoleId,
    payload: CmsRoleOwner,
    request: Request,
    requester_id: UUID = Depends(require_cms_delegate),
    actor: str = Depends(get_actor),
    storage: StorageAdapter = Depends(get_storage),
) -> dict[str, bool]:
    request.state.audit_extra = {
        "requester_id": str(requester_id),
        "role_id": role_id,
        "team_slug": payload.team_slug,
    }
    try:
        changed = storage.assign_cms_role_owner(
            role_id, payload.team_slug, requester_id=requester_id, actor=actor
        )
    except CmsAccessForbidden as exc:
        raise HTTPException(403, str(exc)) from exc
    except CmsRoleExists as exc:
        raise HTTPException(409, str(exc)) from exc
    except CmsAccessNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"changed": changed}


@router.get("/roles", response_model=list[CmsRoleId])
def list_roles(
    requester_id: UUID,
    response: Response,
    q: str = Query("", max_length=64, pattern=r"^[a-zA-Z0-9 -]*$"),
    grant: bool = True,
    _: AuthedKey = Depends(require_scope("cms:read")),
    storage: StorageAdapter = Depends(get_storage),
) -> list[str]:
    response.headers["Cache-Control"] = "no-store"
    return storage.list_manageable_cms_roles(requester_id, q.strip().lower(), grant=grant)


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
