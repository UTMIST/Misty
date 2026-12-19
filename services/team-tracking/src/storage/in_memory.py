from contracts.github_identity import VerifiedGitHubIdentity
from contracts.github import GitHubTeamMapping
from contracts.github_memberships import DirectoryMember, MembershipLock, MembershipSyncState
from contextlib import contextmanager
import threading
from datetime import date, datetime, timezone
from uuid import UUID, uuid4

from contracts.recruitment import (
    RecruitmentAccess,
    RecruitmentChange,
    RecruitmentForbidden,
    RecruitmentGrant,
    RecruitmentOwnership,
    RecruitmentRecipient,
    RecruitmentRole,
    RecruitmentTargetMissing,
)
from contracts.cms import (
    WEBSITE_CMS_ROLE_IDS,
    CmsAccess,
    CmsAccessChange,
    CmsAccessForbidden,
    CmsAccessNotFound,
    CmsGrant,
    CmsRole,
    WebsiteCmsRoleId,
)
from contracts.types import (
    ApiKey,
    ChannelTeams,
    GoogleGroupStatus,
    PendingGroupChange,
    Person,
    PersonCreate,
    PersonIdentifier,
    PersonIdentifierCreate,
    PersonIdentifierUpdate,
    PersonSearch,
    PersonSearchMatch,
    PersonSearchResult,
    PersonUpdate,
    Provider,
    RoleKind,
    Team,
    TeamCreate,
    TeamGoogleGroup,
    TeamMembership,
    TeamMembershipCreate,
    TeamMembershipUpdate,
    TeamUpdate,
)
from src.storage.errors import UnknownParentTeamError


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _norm_email(v: str) -> str:
    return v.strip().lower()


def _ranges_overlap(start1: date, end1: date | None, start2: date, end2: date | None) -> bool:
    """Half-open [start, end) overlap; end=None means +infinity.

    Mirrors the Postgres EXCLUDE constraint on
    daterange(started_at, COALESCE(ended_at, 'infinity')) with && (overlap).
    Empty ranges (start >= end) overlap nothing, matching daterange semantics.
    """
    if end1 is not None and start1 >= end1:
        return False
    if end2 is not None and start2 >= end2:
        return False
    lo1_before_hi2 = end2 is None or start1 < end2
    lo2_before_hi1 = end1 is None or start2 < end1
    return lo1_before_hi2 and lo2_before_hi1


class InMemoryStorageAdapter:
    """In-process storage adapter used in tests and for quick prototyping.

    Not generally thread-safe; channel writes and Google Group claims are
    serialized. Not persistent. Enforces the same semantic invariants as the
    Postgres adapter (email uniqueness, slug uniqueness, no schema surprises).
    """

    def is_ready(self) -> bool:
        return True

    def __init__(
        self,
        seed_role_kinds: list[RoleKind] | None = None,
        seed_providers: list[Provider] | None = None,
    ) -> None:
        self._github_identities = {}
        self._retired_github_generations: set[tuple[UUID, UUID]] = set()
        self._github_identity_lock = threading.RLock()
        self._github_mappings = {}
        self._github_membership_sync = {}
        self._github_membership_locks = {}
        self._github_lock = threading.RLock()
        self._people: dict[UUID, Person] = {}
        self._teams: dict[UUID, Team] = {}
        self._role_kinds: dict[str, RoleKind] = {rk.id: rk for rk in (seed_role_kinds or [])}
        self._memberships: dict[UUID, TeamMembership] = {}
        self._cms_roles: dict[str, CmsRole] = {}
        self._cms_grants: dict[UUID, CmsGrant] = {}
        self._recruitment_owners: dict[UUID, RecruitmentOwnership] = {}
        self._recruitment_grants: dict[UUID, RecruitmentGrant] = {}
        # Publish account, team and membership changes atomically with grant checks.
        self._website_role_lock = threading.Lock()
        self._api_keys: dict[UUID, ApiKey] = {}
        self._api_key_hashes: dict[UUID, str] = {}
        self._providers: dict[str, Provider] = {pr.id: pr for pr in (seed_providers or [])}
        self._identifiers: dict[UUID, PersonIdentifier] = {}
        # (guild_id, channel_id) -> (team_ids, created_by)
        self._channel_teams: dict[tuple[str, str], tuple[list[UUID], str]] = {}
        # Append holds this across read/merge/replace; replace re-enters it.
        self._channel_teams_lock = threading.RLock()
        self._google_groups: dict[UUID, TeamGoogleGroup] = {}
        self._google_group_lock = threading.Lock()

    # --- Recruitment access ---

    def assign_recruitment_owner(
        self, department_id: UUID, team_slug: str, *, requester_id: UUID, actor: str
    ) -> bool:
        with self._website_role_lock:
            requester = self._people.get(requester_id)
            if not requester or not requester.active or requester.access_level != "superuser":
                raise RecruitmentForbidden()
            team = self.get_team_by_slug(team_slug)
            if not team or not team.active:
                raise RecruitmentTargetMissing()
            current = self._recruitment_owners.get(department_id)
            if current and current.team_id == team.id:
                return False
            now = _now()
            self._recruitment_owners[department_id] = RecruitmentOwnership(
                team_id=team.id,
                created_at=current.created_at if current else now,
                created_by=current.created_by if current else actor,
                updated_at=now,
                updated_by=actor,
            )
            return True

    def _can_manage_role(self, requester_id: UUID, team_id: UUID) -> bool:
        requester = self._people.get(requester_id)
        if not requester or not requester.active:
            return False
        return requester.access_level == "superuser" or (
            requester.access_level == "admin"
            and bool(
                self.list_memberships(team_id=team_id, person_id=requester_id, as_of=_now().date())
            )
        )

    def list_manageable_recruitment_roles(
        self, requester_id: UUID, query: str, *, grant: bool
    ) -> list[RecruitmentRole]:
        with self._website_role_lock:
            options = []
            for department_id, owner in sorted(self._recruitment_owners.items()):
                team = self._teams[owner.team_id]
                if (grant and not team.active) or not self._can_manage_role(requester_id, team.id):
                    continue
                if query in team.slug or query in str(department_id):
                    options.append(
                        RecruitmentRole(department_id=department_id, team_slug=team.slug)
                    )
            return options[:25]

    def list_recruitment_recipients(
        self, requester_id: UUID, department_id: UUID, query: str
    ) -> list[RecruitmentRecipient]:
        with self._website_role_lock:
            owner = self._recruitment_owners.get(department_id)
            if not owner or not self._can_manage_role(requester_id, owner.team_id):
                return []
            matches = []
            for grant in self._recruitment_grants.values():
                if grant.role_id != department_id or grant.revoked_at is not None:
                    continue
                person = self._people[grant.person_id]
                if query in person.display_name.lower() or query in str(person.id):
                    matches.append(
                        RecruitmentRecipient(person_id=person.id, display_name=person.display_name)
                    )
            return sorted(matches, key=lambda item: item.person_id)[:25]

    def get_recruitment_access(self, person_id: UUID) -> RecruitmentAccess:
        with self._website_role_lock:
            person = self._people.get(person_id)
            if not person or not person.active:
                return RecruitmentAccess(active=False, department_ids=[])
            return RecruitmentAccess(
                active=True,
                department_ids=sorted(
                    row.role_id
                    for row in self._recruitment_grants.values()
                    if row.person_id == person_id
                    and row.revoked_at is None
                    and self._teams[self._recruitment_owners[row.role_id].team_id].active
                ),
            )

    def change_recruitment_access(
        self, change: RecruitmentChange, *, requester_id: UUID, actor: str
    ) -> bool:
        with self._website_role_lock:
            owner = self._recruitment_owners.get(change.department_id)
            if owner is None:
                raise RecruitmentTargetMissing()
            team_id = owner.team_id
            if not self._can_manage_role(requester_id, team_id):
                raise RecruitmentForbidden()
            target = self._people.get(change.person_id)
            if not target or (
                change.grant and (not target.active or not self._teams[team_id].active)
            ):
                raise RecruitmentTargetMissing()
            assignment = next(
                (
                    row
                    for row in self._recruitment_grants.values()
                    if row.person_id == target.id
                    and row.role_id == change.department_id
                    and row.revoked_at is None
                ),
                None,
            )
            if change.grant == (assignment is not None):
                return False
            now = _now()
            if assignment is None:
                row = RecruitmentGrant(
                    id=uuid4(),
                    person_id=target.id,
                    role_id=change.department_id,
                    granted_by_person_id=requester_id,
                    created_at=now,
                    updated_at=now,
                    created_by=actor,
                    updated_by=actor,
                )
                self._recruitment_grants[row.id] = row
            else:
                assignment.revoked_at = now
                assignment.revoked_by_person_id = requester_id
                assignment.updated_at = now
                assignment.updated_by = actor
            return True

    # --- CMS access ---

    def _require_cms_superuser(self, requester_id: UUID) -> None:
        requester = self._people.get(requester_id)
        if requester is None or not requester.active or requester.access_level != "superuser":
            raise CmsAccessForbidden("an active Misty superuser is required to provision CMS roles")

    def _add_cms_role(self, role_id: str, team_id: UUID, actor: str) -> CmsRole:
        now = _now()
        role = CmsRole(
            id=role_id,
            team_id=team_id,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._cms_roles[role.id] = role
        return role

    def assign_cms_role_owner(
        self, role_id: WebsiteCmsRoleId, team_slug: str, *, requester_id: UUID, actor: str
    ) -> bool:
        with self._website_role_lock:
            self._require_cms_superuser(requester_id)
            team = self.get_team_by_slug(team_slug)
            if team is None or not team.active:
                raise CmsAccessNotFound("active owning team not found")
            role = self._cms_roles.get(role_id)
            if role is None:
                self._add_cms_role(role_id, team.id, actor)
            elif role.team_id == team.id:
                return False
            else:
                self._cms_roles[role_id] = role.model_copy(
                    update={"team_id": team.id, "updated_by": actor, "updated_at": _now()}
                )
            return True

    def list_manageable_cms_roles(
        self, requester_id: UUID, query: str, *, grant: bool
    ) -> list[str]:
        with self._website_role_lock:
            requester = self._people.get(requester_id)
            if (
                requester is None
                or not requester.active
                or requester.access_level not in ("admin", "superuser")
            ):
                return []
            team_ids = {
                member.team_id
                for member in self.list_memberships(person_id=requester_id, as_of=_now().date())
            }
            return sorted(
                role.id
                for role in self._cms_roles.values()
                if role.id in WEBSITE_CMS_ROLE_IDS
                and (requester.access_level == "superuser" or role.team_id in team_ids)
                and query in role.id
                and (not grant or self._teams[role.team_id].active)
            )[:25]

    def get_cms_access(self, person_id: UUID) -> CmsAccess:
        with self._website_role_lock:
            person = self._people.get(person_id)
            if person is None or not person.active:
                return CmsAccess(active=False, roles=[])
            roles = sorted(
                grant.role_id
                for grant in self._cms_grants.values()
                if grant.person_id == person_id
                and grant.revoked_at is None
                and grant.role_id in WEBSITE_CMS_ROLE_IDS
                and self._teams[self._cms_roles[grant.role_id].team_id].active
            )
            return CmsAccess(active=True, roles=roles)

    def change_cms_access(self, payload: CmsAccessChange, *, grant: bool, actor: str) -> bool:
        with self._website_role_lock:
            role = self._cms_roles.get(payload.role_id)
            if role is None:
                raise CmsAccessNotFound("CMS role not found")
            active_team = self._teams[role.team_id].active
            if not self._can_manage_role(payload.requester_id, role.team_id):
                raise CmsAccessForbidden("requester cannot manage this CMS role")
            person = self._people.get(payload.person_id)
            if person is None or (grant and (not person.active or not active_team)):
                raise CmsAccessNotFound("active target or CMS role not found")
            assignment = next(
                (
                    row
                    for row in self._cms_grants.values()
                    if row.person_id == person.id
                    and row.role_id == role.id
                    and row.revoked_at is None
                ),
                None,
            )
            if grant == (assignment is not None):
                return False
            now = _now()
            if assignment is None:
                row = CmsGrant(
                    id=uuid4(),
                    person_id=person.id,
                    role_id=role.id,
                    granted_by_person_id=payload.requester_id,
                    created_at=now,
                    updated_at=now,
                    created_by=actor,
                    updated_by=actor,
                )
                self._cms_grants[row.id] = row
            else:
                assignment.revoked_at = now
                assignment.revoked_by_person_id = payload.requester_id
                assignment.updated_at = now
                assignment.updated_by = actor
            return True

    # --- People ---

    def create_person(self, payload: PersonCreate, *, actor: str) -> Person:
        email = payload.primary_email.strip().lower()
        if any(p.primary_email == email for p in self._people.values()):
            raise ValueError(f"primary_email already exists: {email}")
        now = _now()
        p = Person(
            id=uuid4(),
            display_name=payload.display_name,
            primary_email=email,
            active=True,
            access_level=payload.access_level,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._people[p.id] = p
        return p

    def get_person(self, person_id: UUID) -> Person | None:
        return self._people.get(person_id)

    def get_person_by_email(self, primary_email: str) -> Person | None:
        target = primary_email.strip().lower()
        for p in self._people.values():
            if p.primary_email == target:
                return p
        return None

    def list_people(self, *, active_only: bool = False) -> list[Person]:
        people = list(self._people.values())
        if active_only:
            people = [p for p in people if p.active]
        return people

    def search_people(self, query: PersonSearch) -> PersonSearchResult:
        email_people = {
            identifier.person_id
            for identifier in self._identifiers.values()
            if identifier.provider == "email" and identifier.external_id == query.email
        }
        matches = sorted(
            (
                person
                for person in self._people.values()
                if (not query.active_only or person.active)
                and (query.name is None or query.name in person.display_name.lower())
                and (
                    query.email is None
                    or person.primary_email == query.email
                    or person.id in email_people
                )
            ),
            key=lambda person: (person.display_name.lower(), person.id),
        )
        return PersonSearchResult(
            matches=[PersonSearchMatch.model_validate(p) for p in matches[: query.limit]],
            has_more=len(matches) > query.limit,
            needs_disambiguation=len(matches) > 1,
        )

    def update_person(self, person_id: UUID, payload: PersonUpdate, *, actor: str) -> Person | None:
        existing = self._people.get(person_id)
        if existing is None:
            return None
        data = existing.model_dump()
        patch = payload.model_dump(exclude_unset=True)
        if "primary_email" in patch:
            patch["primary_email"] = _norm_email(patch["primary_email"])
        if "primary_email" in patch and patch["primary_email"] != existing.primary_email:
            new_email = patch["primary_email"]
            if any(
                p.primary_email == new_email and p.id != person_id for p in self._people.values()
            ):
                raise ValueError(f"primary_email already exists: {new_email}")
        data.update(patch)
        data["updated_at"] = _now()
        data["updated_by"] = actor
        updated = Person(**data)
        with self._website_role_lock:
            self._people[person_id] = updated
        return updated

    # --- Teams ---

    def create_team(self, payload: TeamCreate, *, actor: str) -> Team:
        if any(t.slug == payload.slug for t in self._teams.values()):
            raise ValueError(f"slug already exists: {payload.slug}")
        if payload.parent_id is not None and payload.parent_id not in self._teams:
            raise UnknownParentTeamError(payload.parent_id)
        now = _now()
        t = Team(
            id=uuid4(),
            slug=payload.slug,
            label=payload.label,
            description=payload.description,
            parent_id=payload.parent_id,
            active=True,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        with self._website_role_lock:
            self._teams[t.id] = t
        return t

    def get_team(self, team_id: UUID) -> Team | None:
        return self._teams.get(team_id)

    def get_team_by_slug(self, slug: str) -> Team | None:
        for t in self._teams.values():
            if t.slug == slug:
                return t
        return None

    def list_teams(self, *, active_only: bool = False) -> list[Team]:
        teams = list(self._teams.values())
        if active_only:
            teams = [t for t in teams if t.active]
        return teams

    def update_team(self, team_id: UUID, payload: TeamUpdate, *, actor: str) -> Team | None:
        with self._github_lock:
            existing = self._teams.get(team_id)
            if existing is None:
                return None
            data = existing.model_dump()
            patch = payload.model_dump(exclude_unset=True)
            if "slug" in patch and patch["slug"] != existing.slug:
                if any(t.slug == patch["slug"] and t.id != team_id for t in self._teams.values()):
                    raise ValueError(f"slug already exists: {patch['slug']}")
            data.update(patch)
            data["updated_at"] = _now()
            data["updated_by"] = actor
            updated = Team(**data)
            with self._website_role_lock:
                self._teams[team_id] = updated
            if not updated.active:
                self.deactivate_github_mapping(team_id, actor=actor)
            return updated

    # --- Role kinds ---

    def get_role_kind(self, role_kind_id: str) -> RoleKind | None:
        return self._role_kinds.get(role_kind_id)

    def list_role_kinds(self, *, active_only: bool = False) -> list[RoleKind]:
        kinds = list(self._role_kinds.values())
        if active_only:
            kinds = [k for k in kinds if k.active]
        return kinds

    # --- Team memberships ---

    def create_membership(self, payload: TeamMembershipCreate, *, actor: str) -> TeamMembership:
        if payload.person_id not in self._people:
            raise ValueError(f"person_id not found: {payload.person_id}")
        if payload.team_id not in self._teams:
            raise ValueError(f"team_id not found: {payload.team_id}")
        if payload.role_kind_id not in self._role_kinds:
            raise ValueError(f"role_kind_id not found: {payload.role_kind_id}")
        now = _now()
        new_start = payload.started_at or now.date()
        new_end = payload.ended_at
        for existing in self._memberships.values():
            if existing.person_id != payload.person_id or existing.team_id != payload.team_id:
                continue
            if _ranges_overlap(new_start, new_end, existing.started_at, existing.ended_at):
                raise ValueError(
                    "membership overlaps an existing active membership for this person and team"
                )
        m = TeamMembership(
            id=uuid4(),
            person_id=payload.person_id,
            team_id=payload.team_id,
            role_kind_id=payload.role_kind_id,
            is_team_admin=payload.is_team_admin,
            started_at=new_start,
            ended_at=payload.ended_at,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        with self._website_role_lock:
            self._memberships[m.id] = m
        return m

    def get_membership(self, membership_id: UUID) -> TeamMembership | None:
        return self._memberships.get(membership_id)

    def list_memberships(
        self,
        *,
        team_id: UUID | None = None,
        person_id: UUID | None = None,
        active_only: bool = False,
        as_of: date | None = None,
        is_team_admin: bool | None = None,
    ) -> list[TeamMembership]:
        results = list(self._memberships.values())
        if team_id is not None:
            results = [m for m in results if m.team_id == team_id]
        if person_id is not None:
            results = [m for m in results if m.person_id == person_id]
        if active_only:
            # "Currently active" = open-ended OR ends strictly after today, so a
            # future-dated ended_at still counts as active now.
            today = date.today()
            results = [m for m in results if m.ended_at is None or m.ended_at > today]
        if as_of is not None:
            results = [
                m
                for m in results
                if m.started_at <= as_of and (m.ended_at is None or m.ended_at > as_of)
            ]
        if is_team_admin is not None:
            results = [m for m in results if m.is_team_admin == is_team_admin]
        return results

    def update_membership(
        self, membership_id: UUID, payload: TeamMembershipUpdate, *, actor: str
    ) -> TeamMembership | None:
        existing = self._memberships.get(membership_id)
        if existing is None:
            return None
        data = existing.model_dump()
        patch = payload.model_dump(exclude_unset=True)
        if "role_kind_id" in patch and patch["role_kind_id"] not in self._role_kinds:
            raise ValueError(f"role_kind_id not found: {patch['role_kind_id']}")
        data.update(patch)
        data["updated_at"] = _now()
        data["updated_by"] = actor
        updated = TeamMembership(**data)
        # Mirror the Postgres EXCLUDE constraint: the updated range must not
        # overlap any OTHER active membership for the same (person, team). A
        # PATCH that re-opens/extends ended_at can re-introduce an overlap, so
        # re-check here, excluding the row being updated from the comparison.
        for other in self._memberships.values():
            if other.id == membership_id:
                continue
            if other.person_id != updated.person_id or other.team_id != updated.team_id:
                continue
            if _ranges_overlap(
                updated.started_at, updated.ended_at, other.started_at, other.ended_at
            ):
                raise ValueError(
                    "membership overlaps an existing active membership for this person and team"
                )
        with self._website_role_lock:
            self._memberships[membership_id] = updated
        return updated

    def end_membership(
        self, membership_id: UUID, ended_at: date, *, actor: str
    ) -> TeamMembership | None:
        """Set ended_at only.

        Delegates to update_membership; correctness relies on
        TeamMembershipUpdate.model_dump(exclude_unset=True) skipping fields
        the caller didn't set. If TeamMembershipUpdate ever grows a field
        with a non-None default, revisit this method.
        """
        return self.update_membership(
            membership_id, TeamMembershipUpdate(ended_at=ended_at), actor=actor
        )

    # --- API keys ---

    def create_api_key(
        self,
        *,
        name: str,
        prefix: str,
        key_hash: str,
        scopes: list[str],
        actor: str,
    ) -> ApiKey:
        if any(k.name == name for k in self._api_keys.values()):
            raise ValueError(f"name already exists: {name}")
        if any(k.prefix == prefix for k in self._api_keys.values()):
            raise ValueError(f"prefix already exists: {prefix}")
        now = _now()
        key = ApiKey(
            id=uuid4(),
            name=name,
            prefix=prefix,
            scopes=scopes,
            active=True,
            revoked_at=None,
            last_used_at=None,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._api_keys[key.id] = key
        self._api_key_hashes[key.id] = key_hash
        return key

    def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        for k in self._api_keys.values():
            if k.prefix == prefix:
                return k
        return None

    def get_api_key_hash(self, prefix: str) -> str | None:
        for k in self._api_keys.values():
            if k.prefix == prefix and k.active and k.revoked_at is None:
                return self._api_key_hashes.get(k.id)
        return None

    def list_api_keys(self, *, active_only: bool = False) -> list[ApiKey]:
        keys = list(self._api_keys.values())
        if active_only:
            keys = [k for k in keys if k.active and k.revoked_at is None]
        return keys

    def revoke_api_key(self, api_key_id: UUID, *, actor: str) -> ApiKey | None:
        existing = self._api_keys.get(api_key_id)
        if existing is None:
            return None
        now = _now()
        data = existing.model_dump()
        data["active"] = False
        data["revoked_at"] = now
        data["updated_at"] = now
        data["updated_by"] = actor
        revoked = ApiKey(**data)
        self._api_keys[api_key_id] = revoked
        return revoked

    def touch_api_key_last_used(self, api_key_id: UUID) -> None:
        existing = self._api_keys.get(api_key_id)
        if existing is None:
            return
        data = existing.model_dump()
        data["last_used_at"] = _now()
        self._api_keys[api_key_id] = ApiKey(**data)

    # --- Providers ---

    def list_providers(self, *, active_only: bool = False) -> list[Provider]:
        providers = list(self._providers.values())
        if active_only:
            providers = [p for p in providers if p.active]
        return providers

    def get_provider(self, provider_id: str) -> Provider | None:
        return self._providers.get(provider_id)

    # --- Person identifiers ---

    def list_person_identifiers(self, person_id: UUID) -> list[PersonIdentifier]:
        return [i for i in self._identifiers.values() if i.person_id == person_id]

    def create_person_identifier(
        self, person_id: UUID, payload: PersonIdentifierCreate, *, actor: str
    ) -> PersonIdentifier:
        if payload.provider == "email":
            raise ValueError("email_not_addressable_by_provider")
        for i in self._identifiers.values():
            if i.person_id == person_id and i.provider == payload.provider:
                raise ValueError(
                    f"person already has an identifier for provider: {payload.provider}"
                )
            if i.provider == payload.provider and i.external_id == payload.external_id:
                raise ValueError(
                    f"identifier already linked to another person: "
                    f"{payload.provider}/{payload.external_id}"
                )
        now = _now()
        pi = PersonIdentifier(
            id=uuid4(),
            person_id=person_id,
            provider=payload.provider,
            external_id=payload.external_id,
            handle=payload.handle,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._identifiers[pi.id] = pi
        return pi

    def update_person_identifier(
        self, person_id: UUID, provider: str, payload: PersonIdentifierUpdate, *, actor: str
    ) -> PersonIdentifier | None:
        if provider == "email":
            raise ValueError("email_not_addressable_by_provider")
        existing = next(
            (
                i
                for i in self._identifiers.values()
                if i.person_id == person_id and i.provider == provider
            ),
            None,
        )
        if existing is None:
            return None
        patch = payload.model_dump(exclude_unset=True)
        new_external = patch.get("external_id")
        if new_external is not None and new_external != existing.external_id:
            if any(
                i.provider == provider and i.external_id == new_external and i.id != existing.id
                for i in self._identifiers.values()
            ):
                raise ValueError(
                    f"identifier already linked to another person: {provider}/{new_external}"
                )
        data = existing.model_dump()
        data.update(patch)
        data["updated_at"] = _now()
        data["updated_by"] = actor
        updated = PersonIdentifier(**data)
        self._identifiers[existing.id] = updated
        return updated

    def delete_person_identifier(self, person_id: UUID, provider: str) -> bool:
        if provider == "email":
            raise ValueError("email_not_addressable_by_provider")
        target = next(
            (
                i
                for i in self._identifiers.values()
                if i.person_id == person_id and i.provider == provider
            ),
            None,
        )
        if target is None:
            return False
        del self._identifiers[target.id]
        return True

    def get_person_by_identifier(self, provider: str, external_id: str) -> Person | None:
        target = _norm_email(external_id) if provider == "email" else external_id
        for i in self._identifiers.values():
            if i.provider == provider and i.external_id == target:
                return self._people.get(i.person_id)
        return None

    def add_person_email(self, person_id: UUID, email: str, *, actor: str) -> PersonIdentifier:
        addr = _norm_email(email)
        if not addr:
            raise ValueError("email_must_not_be_empty")
        # already an email identifier somewhere?
        for i in self._identifiers.values():
            if i.provider == "email" and i.external_id == addr:
                if i.person_id == person_id:
                    return i  # idempotent
                raise ValueError("email_registered_to_another")
        # another person's primary_email?
        owner = self.get_person_by_email(addr)
        if owner is not None and owner.id != person_id:
            raise ValueError("email_registered_to_another")
        now = _now()
        pi = PersonIdentifier(
            id=uuid4(),
            person_id=person_id,
            provider="email",
            external_id=addr,
            handle=None,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._identifiers[pi.id] = pi
        return pi

    # --- Channel team access ---

    def get_channel_teams(self, guild_id: str, channel_id: str) -> ChannelTeams:
        entry = self._channel_teams.get((guild_id, channel_id))
        if entry is None:
            return ChannelTeams(guild_id=guild_id, channel_id=channel_id, team_ids=[])
        team_ids, created_by = entry
        return ChannelTeams(
            guild_id=guild_id,
            channel_id=channel_id,
            team_ids=sorted(t for t in team_ids if self._teams[t].active),
            updated_by=created_by,
        )

    def replace_channel_teams(
        self, guild_id: str, channel_id: str, team_ids: list[UUID], *, actor: str
    ) -> ChannelTeams:
        with self._channel_teams_lock:
            for t in team_ids:
                team = self._teams.get(t)
                if team is None or not team.active:
                    raise ValueError("unknown_or_inactive_team")
            if team_ids:
                self._channel_teams[(guild_id, channel_id)] = (list(team_ids), actor)
            else:
                self._channel_teams.pop((guild_id, channel_id), None)
            return self.get_channel_teams(guild_id, channel_id)

    def append_channel_teams(
        self, guild_id: str, channel_id: str, team_ids: list[UUID], *, actor: str
    ) -> ChannelTeams:
        with self._channel_teams_lock:
            current = self.get_channel_teams(guild_id, channel_id)
            # Empty input must not rewrite: a replace would stamp updated_by and
            # drop stored ids for retired teams that still belong to the configuration.
            if not team_ids:
                return current
            for t in team_ids:
                team = self._teams.get(t)
                if team is None or not team.active:
                    raise ValueError("unknown_or_inactive_team")
            merged = list(dict.fromkeys([*current.team_ids, *team_ids]))
            return self.replace_channel_teams(guild_id, channel_id, merged, actor=actor)

    def clear_channel_teams(self, guild_id: str, channel_id: str) -> None:
        with self._channel_teams_lock:
            self._channel_teams.pop((guild_id, channel_id), None)

    # --- Team Google Groups ---

    def get_team_google_group(self, team_id: UUID) -> TeamGoogleGroup | None:
        return self._google_groups.get(team_id)

    def list_team_google_groups(self) -> list[TeamGoogleGroup]:
        return list(self._google_groups.values())

    def put_team_google_group(
        self,
        team_id: UUID,
        *,
        group_email: str,
        group_name: str | None,
        status: GoogleGroupStatus,
        last_error: str | None,
        last_synced_at: datetime | None,
        actor: str,
        pending_changes: list[PendingGroupChange] | None = None,
        rejected_additions: list[str] | None = None,
    ) -> TeamGoogleGroup:
        if team_id not in self._teams:
            raise ValueError("team_id not found")
        now = _now()
        existing = self._google_groups.get(team_id)
        row = TeamGoogleGroup(
            team_id=team_id,
            group_email=group_email,
            group_name=group_name,
            status=status,
            last_error=last_error,
            last_synced_at=last_synced_at,
            rejected_additions=list(rejected_additions or []),
            roster_checked_at=now if rejected_additions else None,
            pending_changes=[p.model_copy(deep=True) for p in pending_changes or []],
            created_at=existing.created_at if existing else now,
            created_by=existing.created_by if existing else actor,
            updated_at=now,
            updated_by=actor,
        )
        self._google_groups[team_id] = row
        return row

    def lock_team_google_group(self, team_id: UUID) -> threading.Lock:
        # One process is all that can share this storage, so one lock suffices.
        return self._google_group_lock

    def github_membership_roster(self, team_id, *, as_of, limit, person_id=None):
        team = self.get_team(team_id)
        if team is None or not team.active:
            return []
        person_ids = {
            m.person_id
            for m in self.list_memberships(team_id=team_id, person_id=person_id, as_of=as_of)
            if self._people[m.person_id].active
        }
        result = []
        for member_id in sorted(person_ids)[:limit]:
            identity = self.get_verified_github(member_id)
            discord_ids = [
                item.external_id
                for item in self.list_person_identifiers(member_id)
                if item.provider == "discord"
            ]
            result.append(
                DirectoryMember(
                    person_id=member_id,
                    github_id=identity.github_id if identity else None,
                    login=identity.login if identity else None,
                    generation=identity.generation if identity else None,
                    discord_id=discord_ids[0] if len(discord_ids) == 1 else None,
                )
            )
        return result

    @contextmanager
    def try_lock_github_membership(self, team_id, *, actor):
        with self._github_lock:
            lock = self._github_membership_locks.setdefault(team_id, threading.Lock())
        if not lock.acquire(blocking=False):
            yield None
            return

        def save(state):
            if state.team_id != team_id or self.get_github_mapping(team_id) is None:
                raise ValueError("mapping not found")
            saved = state.model_copy(deep=True, update={"updated_by": actor})
            self._github_membership_sync[team_id] = saved
            return saved.model_copy(deep=True)

        try:
            # The process-local lock cannot disconnect.
            yield MembershipLock(save, lambda: None)
        finally:
            lock.release()

    def get_github_membership_sync(self, team_id):
        state = self._github_membership_sync.get(team_id)
        return state.model_copy(deep=True) if state else MembershipSyncState(team_id=team_id)

    def list_due_github_membership_sync(self, *, limit):
        states = [
            state
            for state in list(self._github_membership_sync.values())
            if state.enabled and self.get_github_mapping(state.team_id).status == "active"
        ]
        states.sort(
            key=lambda item: (item.last_attempt_at is not None, item.last_attempt_at, item.team_id)
        )
        return [state.team_id for state in states[:limit]]

    def get_github_mapping(self, team_id):
        with self._github_lock:
            item = self._github_mappings.get(team_id)
            if item is None:
                return None
            team = self.get_team(team_id)
            if not team or not team.active:
                return item.model_copy(update={"status": "inactive"})
            return item.model_copy()

    def reserve_github_mapping(self, team_id, organization_id, *, actor, github_team_id=None):
        with self._github_lock:
            team = self.get_team(team_id)
            if not team or not team.active:
                raise ValueError("unknown_or_inactive_team")
            if github_team_id is not None and any(
                m.organization_id == organization_id and m.github_team_id == github_team_id
                for m in self._github_mappings.values()
            ):
                raise ValueError("mapping_exists")
            old = self._github_mappings.get(team_id)
            if old is not None:
                if old.status != "retryable" or old.github_team_id is not None:
                    raise ValueError("mapping_exists")
                item = old.model_copy(
                    update={
                        "status": "pending",
                        "organization_id": organization_id,
                        "github_team_id": github_team_id,
                        "attempt_id": uuid4() if github_team_id is None else None,
                        "version": old.version + 1,
                        "updated_at": _now(),
                        "updated_by": actor,
                    }
                )
                self._github_mappings[team_id] = item
                return item.model_copy()
            now = _now()
            item = GitHubTeamMapping(
                team_id=team_id,
                organization_id=organization_id,
                github_team_id=github_team_id,
                attempt_id=uuid4() if github_team_id is None else None,
                created_at=now,
                updated_at=now,
                created_by=actor,
                updated_by=actor,
            )
            self._github_mappings[team_id] = item
            return item.model_copy()

    def mark_github_mapping_retryable(self, team_id, version, *, actor):
        with self._github_lock:
            item = self._github_mappings.get(team_id)
            if (
                item
                and item.status == "pending"
                and item.github_team_id is None
                and item.version == version
            ):
                self._github_mappings[team_id] = item.model_copy(
                    update={
                        "status": "retryable",
                        "attempt_id": None,
                        "version": item.version + 1,
                        "updated_at": _now(),
                        "updated_by": actor,
                    }
                )

    def finish_github_mapping(
        self, team_id, organization_id, github_team_id, slug, name, *, attempt_id=None, actor
    ):
        with self._github_lock:
            item = self.get_github_mapping(team_id)
            if not item or item.organization_id != organization_id:
                raise ValueError("inactive_or_unknown_mapping")
            original_create = attempt_id is not None and attempt_id == item.attempt_id
            if item.status not in ("pending", "active") and not (
                item.status == "inactive" and item.github_team_id is None and original_create
            ):
                raise ValueError("inactive_or_unknown_mapping")
            if (attempt_id is not None or item.github_team_id is None) and not original_create:
                raise ValueError("reservation_attempt_mismatch")
            if item.github_team_id not in (None, github_team_id):
                raise ValueError("identity_change_forbidden")
            if any(
                m.team_id != team_id
                and m.organization_id == organization_id
                and m.github_team_id == github_team_id
                for m in self._github_mappings.values()
            ):
                raise ValueError("github_team_already_mapped")
            item = item.model_copy(
                update={
                    "github_team_id": github_team_id,
                    "slug": slug,
                    "name": name,
                    "status": "inactive" if item.status == "inactive" else "active",
                    "version": item.version + 1,
                    "updated_at": _now(),
                    "updated_by": actor,
                }
            )
            self._github_mappings[team_id] = item
            return item.model_copy()

    def deactivate_github_mapping(self, team_id, *, actor):
        with self._github_lock:
            item = self._github_mappings.get(team_id)
            if item is None:
                return None
            item = item.model_copy(
                update={
                    "status": "inactive",
                    "version": item.version + 1,
                    "updated_at": _now(),
                    "updated_by": actor,
                }
            )
            self._github_mappings[team_id] = item
            return item.model_copy()

    def get_verified_github(self, person_id):
        with self._github_identity_lock:
            p = self.get_person(person_id)
            item = self._github_identities.get(person_id)
            return (
                item.model_copy()
                if item and item.github_id is not None and p and p.active
                else None
            )

    def set_verified_github(self, person_id, discord_id, github_id, login, *, generation, actor):
        with self._github_identity_lock:
            p = self.get_person(person_id)
            owner = self.get_person_by_identifier("discord", discord_id)
            if not p or not p.active or not owner or owner.id != person_id:
                raise ValueError("identity_binding_changed")
            if (person_id, generation) in self._retired_github_generations:
                raise ValueError("github_generation_retired")
            existing = self._github_identities.get(person_id)
            if existing and existing.github_id is not None and existing.github_id != github_id:
                raise ValueError("unlink_before_switching_accounts")
            if any(
                i.github_id == github_id and i.person_id != person_id
                for i in self._github_identities.values()
            ):
                raise ValueError("github_account_already_linked")
            item = VerifiedGitHubIdentity(
                person_id=person_id,
                generation=generation,
                github_id=github_id,
                login=login,
                verified_at=_now(),
                updated_by=actor,
            )
            if existing is not None and existing.generation != generation:
                self._retired_github_generations.add((person_id, existing.generation))
            self._github_identities[person_id] = item
            return item.model_copy()

    def unlink_verified_github(self, person_id, *, generation, actor):
        with self._github_identity_lock:
            if self.get_person(person_id) is None:
                return
            self._retired_github_generations.add((person_id, generation))
            item = self._github_identities.get(person_id)
            if item is not None and item.generation == generation:
                self._github_identities[person_id] = item.model_copy(
                    update={
                        "github_id": None,
                        "login": None,
                        "verified_at": _now(),
                        "updated_by": actor,
                    }
                )
