from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status

from contracts.groups import GroupProvider, GroupProviderError
from contracts.storage import StorageAdapter
from contracts.types import (
    Person,
    PersonCreate,
    PersonSearch,
    PersonSearchResult,
    PersonUpdate,
    PrimaryEmailLookup,
    TeamGoogleGroup,
)
from src.api.auth import AuthedKey, get_actor, require_scope
from src.api.authz import require_access_level_change
from src.api.deps import get_group_provider, get_storage
from src.google_groups import current_team_ids, schedule_sync, synced_groups_containing

router = APIRouter(prefix="/people", tags=["people"])


@router.post("", response_model=Person, status_code=status.HTTP_201_CREATED)
def create_person(
    payload: PersonCreate,
    storage: StorageAdapter = Depends(get_storage),
    actor: str = Depends(get_actor),
    key: AuthedKey = Depends(require_scope("people:write")),
) -> Person:
    # Creating a person at a privileged access_level is an escalation vector;
    # ordinary (member) creation needs only people:write.
    if payload.access_level != "member":
        require_access_level_change(key)
    try:
        return storage.create_person(payload, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))


@router.get("", response_model=list[Person])
def list_people(
    active_only: bool = False,
    storage: StorageAdapter = Depends(get_storage),
    _: AuthedKey = Depends(require_scope("people:read")),
) -> list[Person]:
    return storage.list_people(active_only=active_only)


@router.post("/search", response_model=PersonSearchResult)
def search_people(
    payload: PersonSearch,
    storage: StorageAdapter = Depends(get_storage),
    key: AuthedKey = Depends(require_scope("people:read")),
) -> PersonSearchResult:
    if payload.email is not None and not key.has_scope("identifiers:read"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="email search requires scope: identifiers:read",
        )
    return storage.search_people(payload)


def _primary_email(email: str, storage: StorageAdapter) -> Person:
    try:
        person = storage.get_person_by_email(email)
    except Exception:
        # Driver errors and row validation errors can include the email.
        # Leave the exception handler before raising the public error so even
        # a logger that walks the exception chain cannot recover those values.
        pass
    else:
        if person is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="person not found")
        return person
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="lookup unavailable"
    )


@router.post("/by-email", response_model=Person)
def lookup_primary_email(
    payload: PrimaryEmailLookup,
    storage: StorageAdapter = Depends(get_storage),
    _: AuthedKey = Depends(require_scope("people:read")),
) -> Person:
    return _primary_email(payload.email, storage)


@router.get("/by-email/{email}", response_model=Person)
def get_person_by_email(
    email: str,
    storage: StorageAdapter = Depends(get_storage),
    _: AuthedKey = Depends(require_scope("people:read")),
) -> Person:
    return _primary_email(email, storage)


@router.get("/{person_id}", response_model=Person)
def get_person(
    person_id: UUID,
    storage: StorageAdapter = Depends(get_storage),
    _: AuthedKey = Depends(require_scope("people:read")),
) -> Person:
    person = storage.get_person(person_id)
    if person is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="person not found")
    return person


@router.get("/{person_id}/synced-google-teams", response_model=list[TeamGoogleGroup])
def list_synced_google_teams(
    person_id: UUID,
    include_individual: bool = False,
    storage: StorageAdapter = Depends(get_storage),
    groups: GroupProvider | None = Depends(get_group_provider),
    _: AuthedKey = Depends(require_scope("people:read")),
) -> list[TeamGoogleGroup]:
    person = storage.get_person(person_id)
    if person is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="person not found")
    if groups is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="google groups not configured",
        )
    try:
        return synced_groups_containing(
            storage, groups, person, include_individual=include_individual
        )
    except GroupProviderError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="google groups unavailable",
        )


@router.patch("/{person_id}", response_model=Person)
def update_person(
    person_id: UUID,
    payload: PersonUpdate,
    background: BackgroundTasks,
    storage: StorageAdapter = Depends(get_storage),
    groups: GroupProvider | None = Depends(get_group_provider),
    actor: str = Depends(get_actor),
    key: AuthedKey = Depends(require_scope("people:write")),
) -> Person:
    # Changing access_level (up or down) is a privilege grant, not an ordinary
    # edit; gate it behind the elevated scope rather than silently dropping it.
    if payload.access_level is not None:
        require_access_level_change(key)
    try:
        updated = storage.update_person(person_id, payload, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="person not found")
    if payload.active is not None or payload.primary_email is not None:
        schedule_sync(
            background, storage, groups, current_team_ids(storage, person_id), actor=actor
        )
    return updated
