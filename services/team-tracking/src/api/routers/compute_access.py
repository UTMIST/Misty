from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from contracts.compute import (
    ComputeAccess,
    ComputeBanChange,
    ComputeForbidden,
    ComputeTargetMissing,
)
from contracts.storage import StorageAdapter
from src.api.auth import AuthedKey, get_actor, require_api_key, require_scope
from src.api.deps import get_storage

router = APIRouter(prefix="/compute-access", tags=["Compute access"])


@router.get("/people/{person_id}", response_model=ComputeAccess)
def get_access(
    person_id: UUID,
    response: Response,
    _: AuthedKey = Depends(require_scope("compute:read")),
    storage: StorageAdapter = Depends(get_storage),
) -> ComputeAccess:
    response.headers["Cache-Control"] = "no-store"
    return storage.get_compute_access(person_id)


def require_delegate(
    requester_id: UUID | None = Header(default=None, alias="X-On-Behalf-Of"),
    key: AuthedKey = Depends(require_api_key),
) -> UUID:
    if "compute:write:delegated" not in key.scopes or key.is_bootstrap:
        raise HTTPException(403, "missing scope: compute:write:delegated")
    if requester_id is None:
        raise HTTPException(400, "an authenticated Misty requester is required")
    return requester_id


@router.patch("/bans")
def change_ban(
    payload: ComputeBanChange,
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
        changed = storage.change_compute_ban(payload, requester_id=requester_id, actor=actor)
    except ComputeForbidden as exc:
        raise HTTPException(403, "cannot ban or unban this member") from exc
    except ComputeTargetMissing as exc:
        raise HTTPException(404, "member not found") from exc
    return {"changed": changed}
