from contracts.github_identity import VerifiedGitHubIdentity
from src.storage.schema import retired_github_generations, verified_github_identities
from contracts.github import GitHubTeamMapping
from contracts.github_memberships import (
    DirectoryMember,
    MembershipLock,
    MembershipConflict,
    MembershipSyncState,
)
from src.storage.schema import team_github_mappings
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Table, Text, and_, delete, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from contracts.recruitment import (
    RecruitmentAccess,
    RecruitmentChange,
    RecruitmentForbidden,
    RecruitmentRecipient,
    RecruitmentRole,
    RecruitmentRoleExists,
    RecruitmentTargetMissing,
)
from contracts.cms import (
    WEBSITE_CMS_ROLE_IDS,
    CmsAccess,
    CmsAccessChange,
    CmsAccessForbidden,
    CmsAccessNotFound,
    CmsRoleExists,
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
from src.storage.schema import (
    api_keys,
    channel_team_access,
    recruitment_grants,
    recruitment_roles,
    cms_grants,
    cms_roles,
    people,
    person_identifiers,
    providers,
    role_kinds,
    team_google_groups,
    team_github_membership_sync,
    team_memberships,
    teams,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_active_superuser(conn: Connection, requester_id: UUID, *, lock: bool) -> bool:
    query = select(people.c.id).where(
        people.c.id == requester_id, people.c.active.is_(True), people.c.access_level == "superuser"
    )
    if lock:
        query = query.with_for_update(read=True)
    return conn.scalar(query) is not None


def _require_cms_superuser(conn: Connection, requester_id: UUID, *, lock: bool) -> None:
    if not _is_active_superuser(conn, requester_id, lock=lock):
        raise CmsAccessForbidden("an active Misty superuser is required to provision CMS roles")


def _current_team_membership(person_id, team_id):
    today = _now().date()
    return select(team_memberships.c.id).where(
        team_memberships.c.person_id == person_id,
        team_memberships.c.team_id == team_id,
        team_memberships.c.started_at <= today,
        or_(team_memberships.c.ended_at.is_(None), team_memberships.c.ended_at > today),
    )


def _manageable_by(requester_id, team_id):
    return and_(
        people.c.active.is_(True),
        or_(
            people.c.access_level == "superuser",
            and_(
                people.c.access_level == "admin",
                _current_team_membership(requester_id, team_id).exists(),
            ),
        ),
    )


def _role_eligibility(
    conn: Connection, team_id: UUID, requester_id: UUID, person_id: UUID, grant: bool
) -> tuple[bool, bool]:
    """After locking the owner, check manager authority then recipient eligibility."""
    active_team = conn.scalar(
        select(teams.c.active).where(teams.c.id == team_id).with_for_update(read=True)
    )

    # Lock in a stable order. The target lock serializes grant/revoke,
    # and the requester lock holds active status and rank through commit.
    users = conn.execute(
        select(people.c.id, people.c.active, people.c.access_level)
        .where(people.c.id.in_([requester_id, person_id]))
        .order_by(people.c.id)
        .with_for_update(key_share=True)
    ).all()
    by_id = {row.id: row for row in users}
    requester = by_id.get(requester_id)
    if (
        requester is None
        or not requester.active
        or requester.access_level not in ("admin", "superuser")
        or (
            requester.access_level == "admin"
            and conn.scalar(
                _current_team_membership(requester.id, team_id).with_for_update(read=True)
            )
            is None
        )
    ):
        return False, False

    person = by_id.get(person_id)
    return True, person is not None and (not grant or (person.active and active_team))


def _set_grant(
    conn: Connection,
    grants: Table,
    role_id: str | UUID,
    requester_id: UUID,
    person_id: UUID,
    grant: bool,
    actor: str,
) -> bool:
    """Keep a history of explicit grants, independent of the role's current owner."""
    if grant:
        stmt = (
            pg_insert(grants)
            .values(
                person_id=person_id,
                role_id=role_id,
                granted_by_person_id=requester_id,
                created_by=actor,
                updated_by=actor,
            )
            .on_conflict_do_nothing(
                index_elements=[grants.c.person_id, grants.c.role_id],
                index_where=grants.c.revoked_at.is_(None),
            )
        )
    else:
        now = _now()
        stmt = (
            update(grants)
            .where(
                grants.c.person_id == person_id,
                grants.c.role_id == role_id,
                grants.c.revoked_at.is_(None),
            )
            .values(
                revoked_at=now,
                revoked_by_person_id=requester_id,
                updated_at=now,
                updated_by=actor,
            )
        )
    return conn.scalar(stmt.returning(grants.c.id)) is not None


def _constraint_name(e: IntegrityError) -> str | None:
    return getattr(getattr(getattr(e, "orig", None), "diag", None), "constraint_name", None)


def _translate_membership_integrity_error(e: IntegrityError, payload=None) -> ValueError:
    """Map a membership IntegrityError to a ValueError so the router returns 400.

    Covers FK violations (bad person_id / team_id / role_kind_id) and the
    temporal-overlap EXCLUDE constraint (team_memberships_no_overlap).
    """
    constraint = _constraint_name(e)
    if constraint == "team_memberships_no_overlap":
        return ValueError(
            "membership overlaps an existing active membership for this person and team"
        )
    if payload is not None:
        return ValueError(
            "invalid membership reference: check person_id, team_id, and role_kind_id "
            f"(person_id={payload.person_id}, team_id={payload.team_id}, "
            f"role_kind_id={payload.role_kind_id})"
        )
    return ValueError("invalid membership reference: check role_kind_id")


def _norm_email(v: str) -> str:
    return v.strip().lower()


def _person_row_to_model(row) -> Person:
    return Person(
        id=row.id,
        display_name=row.display_name,
        primary_email=row.primary_email,
        active=row.active,
        access_level=row.access_level,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def _team_row_to_model(row) -> Team:
    return Team(
        id=row.id,
        slug=row.slug,
        label=row.label,
        description=row.description,
        parent_id=row.parent_id,
        active=row.active,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def _role_kind_row_to_model(row) -> RoleKind:
    return RoleKind(
        id=row.id,
        label=row.label,
        description=row.description,
        active=row.active,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def _membership_row_to_model(row) -> TeamMembership:
    return TeamMembership(
        id=row.id,
        person_id=row.person_id,
        team_id=row.team_id,
        role_kind_id=row.role_kind_id,
        is_team_admin=row.is_team_admin,
        started_at=row.started_at,
        ended_at=row.ended_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def _api_key_row_to_model(row) -> ApiKey:
    return ApiKey(
        id=row.id,
        name=row.name,
        prefix=row.prefix,
        scopes=list(row.scopes),
        active=row.active,
        revoked_at=row.revoked_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def _provider_row_to_model(row) -> Provider:
    return Provider(
        id=row.id,
        label=row.label,
        description=row.description,
        active=row.active,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def _identifier_row_to_model(row) -> PersonIdentifier:
    return PersonIdentifier(
        id=row.id,
        person_id=row.person_id,
        provider=row.provider,
        external_id=row.external_id,
        handle=row.handle,
        created_at=row.created_at,
        updated_at=row.updated_at,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


class PostgresStorageAdapter:
    """Postgres-backed StorageAdapter using SQLAlchemy Core.

    Every method returns Pydantic domain models (never raw rows). Callers should
    not need to know this backend exists — they see StorageAdapter (Protocol).
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def is_ready(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return False
        return True

    # --- CMS access ---

    def assign_cms_role_owner(
        self, role_id: WebsiteCmsRoleId, team_slug: str, *, requester_id: UUID, actor: str
    ) -> bool:
        owner_query = select(cms_roles.c.team_id).where(cms_roles.c.id == role_id)
        with self._engine.begin() as conn:
            _require_cms_superuser(conn, requester_id, lock=False)
            # Acquire the role lock before locking any people, as grant/revoke does.
            existing_owner = conn.scalar(owner_query.with_for_update(key_share=True))
            new_owner = conn.scalar(
                select(teams.c.id)
                .where(teams.c.slug == team_slug, teams.c.active.is_(True))
                .with_for_update(read=True)
            )
            _require_cms_superuser(conn, requester_id, lock=True)
            if new_owner is None:
                raise CmsAccessNotFound("active owning team not found")
            if existing_owner == new_owner:
                return False
            if existing_owner is None:
                inserted = conn.scalar(
                    pg_insert(cms_roles)
                    .values(id=role_id, team_id=new_owner, created_by=actor, updated_by=actor)
                    .on_conflict_do_nothing(index_elements=[cms_roles.c.id])
                    .returning(cms_roles.c.id)
                )
                if inserted is None:
                    if conn.scalar(owner_query) == new_owner:
                        return False
                    raise CmsRoleExists("CMS role was registered concurrently")
            else:
                conn.execute(
                    update(cms_roles)
                    .where(cms_roles.c.id == role_id)
                    .values(team_id=new_owner, updated_by=actor, updated_at=_now())
                )
            return True

    def list_manageable_cms_roles(
        self, requester_id: UUID, query: str, *, grant: bool
    ) -> list[str]:
        stmt = (
            select(cms_roles.c.id)
            .join(teams, teams.c.id == cms_roles.c.team_id)
            .join(people, people.c.id == requester_id)
            .where(
                _manageable_by(requester_id, cms_roles.c.team_id),
                cms_roles.c.id.in_(WEBSITE_CMS_ROLE_IDS),
                func.strpos(cms_roles.c.id, query) > 0,
            )
            .order_by(cms_roles.c.id.collate("C"))
            .limit(25)
        )
        if grant:
            stmt = stmt.where(teams.c.active.is_(True))
        with self._engine.connect() as conn:
            return list(conn.scalars(stmt))

    def assign_recruitment_owner(
        self, department_id: UUID, team_slug: str, *, requester_id: UUID, actor: str
    ) -> bool:
        roles = recruitment_roles.c
        owner = select(roles.team_id).where(roles.id == department_id)
        with self._engine.begin() as conn:
            # Deny early, but preserve the role → team → person lock order used by grants.
            if not _is_active_superuser(conn, requester_id, lock=False):
                raise RecruitmentForbidden()
            current = conn.scalar(owner.with_for_update(key_share=True))
            team_id = conn.scalar(
                select(teams.c.id)
                .where(teams.c.slug == team_slug, teams.c.active.is_(True))
                .with_for_update(read=True)
            )
            if not _is_active_superuser(conn, requester_id, lock=True):
                raise RecruitmentForbidden()
            if team_id is None:
                raise RecruitmentTargetMissing()
            if current == team_id:
                return False
            if current is None:
                inserted = conn.scalar(
                    pg_insert(recruitment_roles)
                    .values(id=department_id, team_id=team_id, created_by=actor, updated_by=actor)
                    .on_conflict_do_nothing(index_elements=[roles.id])
                    .returning(roles.id)
                )
                if inserted is None:
                    if conn.scalar(owner) == team_id:
                        return False
                    raise RecruitmentRoleExists()
            else:
                conn.execute(
                    update(recruitment_roles)
                    .where(roles.id == department_id)
                    .values(team_id=team_id, updated_by=actor, updated_at=_now())
                )
            return True

    def list_manageable_recruitment_roles(
        self, requester_id: UUID, query: str, *, grant: bool
    ) -> list[RecruitmentRole]:
        roles = recruitment_roles.c
        stmt = (
            select(roles.id, teams.c.slug)
            .join(teams, teams.c.id == roles.team_id)
            .join(people, people.c.id == requester_id)
            .where(
                _manageable_by(requester_id, roles.team_id),
                or_(
                    func.strpos(teams.c.slug, query) > 0,
                    func.strpos(roles.id.cast(Text), query) > 0,
                ),
            )
            .order_by(roles.id)
            .limit(25)
        )
        if grant:
            stmt = stmt.where(teams.c.active.is_(True))
        with self._engine.connect() as conn:
            return [
                RecruitmentRole(department_id=row.id, team_slug=row.slug)
                for row in conn.execute(stmt)
            ]

    def list_recruitment_recipients(
        self, requester_id: UUID, department_id: UUID, query: str
    ) -> list[RecruitmentRecipient]:
        recipient = people.alias("recipient")
        grants = recruitment_grants.c
        stmt = (
            select(grants.person_id, recipient.c.display_name)
            .select_from(recruitment_grants)
            .join(recruitment_roles, recruitment_roles.c.id == grants.role_id)
            .join(people, people.c.id == requester_id)
            .join(recipient, recipient.c.id == grants.person_id)
            .where(
                grants.role_id == department_id,
                grants.revoked_at.is_(None),
                _manageable_by(requester_id, recruitment_roles.c.team_id),
                or_(
                    func.strpos(func.lower(recipient.c.display_name), query) > 0,
                    func.strpos(grants.person_id.cast(Text), query) > 0,
                ),
            )
            .order_by(grants.person_id)
            .limit(25)
        )
        with self._engine.connect() as conn:
            return [RecruitmentRecipient(**row) for row in conn.execute(stmt).mappings()]

    def get_recruitment_access(self, person_id: UUID) -> RecruitmentAccess:
        grants = recruitment_grants.c
        visible = (
            select(grants.person_id, grants.role_id)
            .join(recruitment_roles, recruitment_roles.c.id == grants.role_id)
            .join(teams, teams.c.id == recruitment_roles.c.team_id)
            .where(
                grants.person_id == person_id, grants.revoked_at.is_(None), teams.c.active.is_(True)
            )
            .subquery()
        )
        stmt = (
            select(visible.c.role_id)
            .select_from(people.outerjoin(visible, visible.c.person_id == people.c.id))
            .where(people.c.id == person_id, people.c.active.is_(True))
            .order_by(visible.c.role_id)
        )
        with self._engine.connect() as conn:
            ids = conn.scalars(stmt).all()
        return RecruitmentAccess(active=bool(ids), department_ids=[d for d in ids if d is not None])

    def change_recruitment_access(
        self, change: RecruitmentChange, *, requester_id: UUID, actor: str
    ) -> bool:
        with self._engine.begin() as conn:
            team_id = conn.scalar(
                select(recruitment_roles.c.team_id)
                .where(recruitment_roles.c.id == change.department_id)
                .with_for_update(read=True)
            )
            if team_id is None:
                raise RecruitmentTargetMissing()
            authorized, eligible = _role_eligibility(
                conn, team_id, requester_id, change.person_id, change.grant
            )
            if not authorized:
                raise RecruitmentForbidden()
            if not eligible:
                raise RecruitmentTargetMissing()
            return _set_grant(
                conn,
                recruitment_grants,
                change.department_id,
                requester_id,
                change.person_id,
                change.grant,
                actor,
            )

    def get_cms_access(self, person_id: UUID) -> CmsAccess:
        visible_roles = (
            select(cms_grants.c.person_id, cms_grants.c.role_id)
            .join(cms_roles, cms_roles.c.id == cms_grants.c.role_id)
            .join(teams, teams.c.id == cms_roles.c.team_id)
            .where(
                cms_grants.c.person_id == person_id,
                cms_grants.c.revoked_at.is_(None),
                cms_grants.c.role_id.in_(WEBSITE_CMS_ROLE_IDS),
                teams.c.active.is_(True),
            )
            .subquery()
        )
        stmt = (
            select(visible_roles.c.role_id)
            .select_from(people.outerjoin(visible_roles, visible_roles.c.person_id == people.c.id))
            .where(people.c.id == person_id, people.c.active.is_(True))
        )
        with self._engine.connect() as conn:
            roles = conn.scalars(stmt).all()
        return CmsAccess(
            active=bool(roles), roles=sorted(role for role in roles if role is not None)
        )

    def change_cms_access(self, payload: CmsAccessChange, *, grant: bool, actor: str) -> bool:
        with self._engine.begin() as conn:
            team_id = conn.scalar(
                select(cms_roles.c.team_id)
                .where(cms_roles.c.id == payload.role_id)
                .with_for_update(read=True)
            )
            if team_id is None:
                raise CmsAccessNotFound("CMS role not found")
            authorized, eligible = _role_eligibility(
                conn, team_id, payload.requester_id, payload.person_id, grant
            )
            if not authorized:
                raise CmsAccessForbidden("requester cannot manage this CMS role")
            if not eligible:
                raise CmsAccessNotFound("active target or CMS role not found")
            return _set_grant(
                conn,
                cms_grants,
                payload.role_id,
                payload.requester_id,
                payload.person_id,
                grant,
                actor,
            )

    # --- People ---

    def create_person(self, payload: PersonCreate, *, actor: str) -> Person:
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    insert(people)
                    .values(
                        display_name=payload.display_name,
                        primary_email=payload.primary_email,
                        access_level=payload.access_level,
                        created_by=actor,
                        updated_by=actor,
                    )
                    .returning(people)
                ).one()
        except IntegrityError as e:
            raise ValueError(f"primary_email already exists: {payload.primary_email}") from e
        return _person_row_to_model(row)

    def get_person(self, person_id: UUID) -> Person | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(people).where(people.c.id == person_id)).one_or_none()
        return _person_row_to_model(row) if row else None

    def get_person_by_email(self, primary_email: str) -> Person | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(people).where(people.c.primary_email == primary_email)
            ).one_or_none()
        return _person_row_to_model(row) if row else None

    def search_people(self, query: PersonSearch) -> PersonSearchResult:
        stmt = select(people.c.id, people.c.display_name, people.c.primary_email, people.c.active)
        if query.active_only:
            stmt = stmt.where(people.c.active.is_(True))
        if query.name is not None:
            # strpos is literal: %, _ and backslashes are not LIKE wildcards.
            stmt = stmt.where(func.strpos(func.lower(people.c.display_name), query.name) > 0)
        if query.email is not None:
            alternate = (
                select(person_identifiers.c.id)
                .where(
                    person_identifiers.c.person_id == people.c.id,
                    person_identifiers.c.provider == "email",
                    person_identifiers.c.external_id == query.email,
                )
                .exists()
            )
            stmt = stmt.where(or_(people.c.primary_email == query.email, alternate))
        # C collation makes ordering independent of the database's locale.
        stmt = stmt.order_by(func.lower(people.c.display_name).collate("C"), people.c.id)
        with self._engine.connect() as conn:
            rows = conn.execute(stmt.limit(query.limit + 1)).all()
        return PersonSearchResult(
            matches=[PersonSearchMatch.model_validate(row) for row in rows[: query.limit]],
            has_more=len(rows) > query.limit,
            needs_disambiguation=len(rows) > 1,
        )

    def list_people(self, *, active_only: bool = False) -> list[Person]:
        stmt = select(people)
        if active_only:
            stmt = stmt.where(people.c.active.is_(True))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [_person_row_to_model(r) for r in rows]

    def update_person(self, person_id: UUID, payload: PersonUpdate, *, actor: str) -> Person | None:
        patch = payload.model_dump(exclude_unset=True)
        if not patch:
            return self.get_person(person_id)
        patch["updated_at"] = _now()
        patch["updated_by"] = actor
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    update(people).where(people.c.id == person_id).values(**patch).returning(people)
                ).one_or_none()
        except IntegrityError as e:
            raise ValueError(
                f"primary_email conflict on update: {patch.get('primary_email')}"
            ) from e
        return _person_row_to_model(row) if row else None

    # --- Teams ---

    def create_team(self, payload: TeamCreate, *, actor: str) -> Team:
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    insert(teams)
                    .values(
                        slug=payload.slug,
                        label=payload.label,
                        description=payload.description,
                        parent_id=payload.parent_id,
                        created_by=actor,
                        updated_by=actor,
                    )
                    .returning(teams)
                ).one()
        except IntegrityError as e:
            constraint = getattr(
                getattr(getattr(e, "orig", None), "diag", None), "constraint_name", None
            )
            if constraint == "teams_parent_id_fkey":
                raise UnknownParentTeamError(payload.parent_id) from e
            raise ValueError(f"slug already exists: {payload.slug}") from e
        return _team_row_to_model(row)

    def get_team(self, team_id: UUID) -> Team | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(teams).where(teams.c.id == team_id)).one_or_none()
        return _team_row_to_model(row) if row else None

    def get_team_by_slug(self, slug: str) -> Team | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(teams).where(teams.c.slug == slug)).one_or_none()
        return _team_row_to_model(row) if row else None

    def list_teams(self, *, active_only: bool = False) -> list[Team]:
        stmt = select(teams)
        if active_only:
            stmt = stmt.where(teams.c.active.is_(True))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [_team_row_to_model(r) for r in rows]

    def update_team(self, team_id: UUID, payload: TeamUpdate, *, actor: str) -> Team | None:
        patch = payload.model_dump(exclude_unset=True)
        if not patch:
            return self.get_team(team_id)
        patch["updated_at"] = _now()
        patch["updated_by"] = actor
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    update(teams).where(teams.c.id == team_id).values(**patch).returning(teams)
                ).one_or_none()
                if row is not None and patch.get("active") is False:
                    conn.execute(
                        update(team_github_mappings)
                        .where(team_github_mappings.c.team_id == team_id)
                        .values(
                            status="inactive",
                            version=team_github_mappings.c.version + 1,
                            updated_at=_now(),
                            updated_by=actor,
                        )
                    )
        except IntegrityError as e:
            raise ValueError(f"slug conflict on update: {patch.get('slug')}") from e
        return _team_row_to_model(row) if row else None

    # --- Role kinds ---

    def get_role_kind(self, role_kind_id: str) -> RoleKind | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(role_kinds).where(role_kinds.c.id == role_kind_id)
            ).one_or_none()
        return _role_kind_row_to_model(row) if row else None

    def list_role_kinds(self, *, active_only: bool = False) -> list[RoleKind]:
        stmt = select(role_kinds)
        if active_only:
            stmt = stmt.where(role_kinds.c.active.is_(True))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [_role_kind_row_to_model(r) for r in rows]

    # --- Team memberships ---

    def create_membership(self, payload: TeamMembershipCreate, *, actor: str) -> TeamMembership:
        values = {
            "person_id": payload.person_id,
            "team_id": payload.team_id,
            "role_kind_id": payload.role_kind_id,
            "is_team_admin": payload.is_team_admin,
            "started_at": payload.started_at or _now().date(),
            "ended_at": payload.ended_at,
            "created_by": actor,
            "updated_by": actor,
        }
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    insert(team_memberships).values(**values).returning(team_memberships)
                ).one()
        except IntegrityError as e:
            raise _translate_membership_integrity_error(e, payload) from e
        return _membership_row_to_model(row)

    def get_membership(self, membership_id: UUID) -> TeamMembership | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(team_memberships).where(team_memberships.c.id == membership_id)
            ).one_or_none()
        return _membership_row_to_model(row) if row else None

    def list_memberships(
        self,
        *,
        team_id: UUID | None = None,
        person_id: UUID | None = None,
        active_only: bool = False,
        as_of: date | None = None,
        is_team_admin: bool | None = None,
    ) -> list[TeamMembership]:
        stmt = select(team_memberships)
        conditions = []
        if team_id is not None:
            conditions.append(team_memberships.c.team_id == team_id)
        if person_id is not None:
            conditions.append(team_memberships.c.person_id == person_id)
        if active_only:
            # "Currently active" = open-ended OR ends strictly after today. A
            # future-dated ended_at means the membership is still active now, so
            # a bare `ended_at IS NULL` would wrongly drop future-dated rows.
            conditions.append(
                or_(
                    team_memberships.c.ended_at.is_(None),
                    team_memberships.c.ended_at > func.current_date(),
                )
            )
        if as_of is not None:
            conditions.append(team_memberships.c.started_at <= as_of)
            conditions.append(
                or_(
                    team_memberships.c.ended_at.is_(None),
                    team_memberships.c.ended_at > as_of,
                )
            )
        if is_team_admin is not None:
            conditions.append(team_memberships.c.is_team_admin.is_(is_team_admin))
        if conditions:
            stmt = stmt.where(and_(*conditions))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [_membership_row_to_model(r) for r in rows]

    def update_membership(
        self, membership_id: UUID, payload: TeamMembershipUpdate, *, actor: str
    ) -> TeamMembership | None:
        patch = payload.model_dump(exclude_unset=True)
        if not patch:
            return self.get_membership(membership_id)
        patch["updated_at"] = _now()
        patch["updated_by"] = actor
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    update(team_memberships)
                    .where(team_memberships.c.id == membership_id)
                    .values(**patch)
                    .returning(team_memberships)
                ).one_or_none()
        except IntegrityError as e:
            # A bad role_kind_id FK, or re-opening a membership (moving ended_at
            # into the future) that now overlaps another active one.
            raise _translate_membership_integrity_error(e) from e
        return _membership_row_to_model(row) if row else None

    def end_membership(
        self, membership_id: UUID, ended_at: date, *, actor: str
    ) -> TeamMembership | None:
        return self.update_membership(
            membership_id, TeamMembershipUpdate(ended_at=ended_at), actor=actor
        )

    # --- Providers ---

    def list_providers(self, *, active_only: bool = False) -> list[Provider]:
        stmt = select(providers)
        if active_only:
            stmt = stmt.where(providers.c.active.is_(True))
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [_provider_row_to_model(r) for r in rows]

    def get_provider(self, provider_id: str) -> Provider | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(providers).where(providers.c.id == provider_id)).one_or_none()
        return _provider_row_to_model(row) if row else None

    # --- Person identifiers ---

    def list_person_identifiers(self, person_id: UUID) -> list[PersonIdentifier]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(person_identifiers).where(person_identifiers.c.person_id == person_id)
            ).all()
        return [_identifier_row_to_model(r) for r in rows]

    def create_person_identifier(
        self, person_id: UUID, payload: PersonIdentifierCreate, *, actor: str
    ) -> PersonIdentifier:
        if payload.provider == "email":
            raise ValueError("email_not_addressable_by_provider")
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    insert(person_identifiers)
                    .values(
                        person_id=person_id,
                        provider=payload.provider,
                        external_id=payload.external_id,
                        handle=payload.handle,
                        created_by=actor,
                        updated_by=actor,
                    )
                    .returning(person_identifiers)
                ).one()
        except IntegrityError as e:
            constraint = getattr(
                getattr(getattr(e, "orig", None), "diag", None), "constraint_name", None
            )
            if constraint == "uq_person_identifiers_person_provider":
                raise ValueError(
                    f"person already has an identifier for provider: {payload.provider}"
                ) from e
            if constraint == "uq_person_identifiers_provider_external":
                raise ValueError(
                    f"identifier already linked to another person: "
                    f"{payload.provider}/{payload.external_id}"
                ) from e
            raise ValueError(f"identifier conflict for provider {payload.provider}") from e
        return _identifier_row_to_model(row)

    def update_person_identifier(
        self, person_id: UUID, provider: str, payload: PersonIdentifierUpdate, *, actor: str
    ) -> PersonIdentifier | None:
        if provider == "email":
            raise ValueError("email_not_addressable_by_provider")
        patch = payload.model_dump(exclude_unset=True)
        patch["updated_at"] = _now()
        patch["updated_by"] = actor
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    update(person_identifiers)
                    .where(
                        person_identifiers.c.person_id == person_id,
                        person_identifiers.c.provider == provider,
                    )
                    .values(**patch)
                    .returning(person_identifiers)
                ).one_or_none()
        except IntegrityError as e:
            raise ValueError(f"external_id conflict on update for provider {provider}") from e
        return _identifier_row_to_model(row) if row else None

    def delete_person_identifier(self, person_id: UUID, provider: str) -> bool:
        if provider == "email":
            raise ValueError("email_not_addressable_by_provider")
        with self._engine.begin() as conn:
            result = conn.execute(
                delete(person_identifiers).where(
                    person_identifiers.c.person_id == person_id,
                    person_identifiers.c.provider == provider,
                )
            )
        return result.rowcount > 0

    def get_person_by_identifier(self, provider: str, external_id: str) -> Person | None:
        target = _norm_email(external_id) if provider == "email" else external_id
        with self._engine.connect() as conn:
            row = conn.execute(
                select(people)
                .select_from(
                    person_identifiers.join(people, person_identifiers.c.person_id == people.c.id)
                )
                .where(
                    person_identifiers.c.provider == provider,
                    person_identifiers.c.external_id == target,
                )
            ).one_or_none()
        return _person_row_to_model(row) if row else None

    # --- Channel team access ---

    @staticmethod
    def _lock_channel(conn, guild_id: str, channel_id: str) -> None:
        """Serialize writers to one channel until commit. Row locks can't do this:
        an unconfigured channel has no rows to lock. A hashtext collision only
        over-serializes two unrelated channels, never under-serializes."""
        conn.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"{guild_id}:{channel_id}"))))

    @staticmethod
    def _read_channel_teams(conn, guild_id: str, channel_id: str) -> ChannelTeams:
        rows = conn.execute(
            select(channel_team_access.c.created_by, teams.c.id, teams.c.active)
            .select_from(
                channel_team_access.join(teams, channel_team_access.c.team_id == teams.c.id)
            )
            .where(
                channel_team_access.c.guild_id == guild_id,
                channel_team_access.c.channel_id == channel_id,
            )
        ).all()
        if not rows:
            return ChannelTeams(guild_id=guild_id, channel_id=channel_id, team_ids=[])
        return ChannelTeams(
            guild_id=guild_id,
            channel_id=channel_id,
            team_ids=sorted(r.id for r in rows if r.active),
            updated_by=rows[0].created_by,
        )

    def get_channel_teams(self, guild_id: str, channel_id: str) -> ChannelTeams:
        with self._engine.connect() as conn:
            return self._read_channel_teams(conn, guild_id, channel_id)

    def _put_channel_teams(
        self, conn, guild_id: str, channel_id: str, team_ids: list[UUID], *, actor: str
    ) -> ChannelTeams:
        """Validate and rewrite rows. Caller must already hold `_lock_channel`."""
        if team_ids:
            # FOR SHARE blocks a concurrent retire until this transaction commits.
            active = conn.execute(
                select(teams.c.id)
                .where(teams.c.id.in_(team_ids), teams.c.active.is_(True))
                .with_for_update(read=True)
            ).all()
            if len(active) != len(set(team_ids)):
                raise ValueError("unknown_or_inactive_team")
        conn.execute(
            delete(channel_team_access).where(
                channel_team_access.c.guild_id == guild_id,
                channel_team_access.c.channel_id == channel_id,
            )
        )
        if team_ids:
            conn.execute(
                insert(channel_team_access),
                [
                    {
                        "guild_id": guild_id,
                        "channel_id": channel_id,
                        "team_id": t,
                        "created_by": actor,
                    }
                    for t in team_ids
                ],
            )
        return self._read_channel_teams(conn, guild_id, channel_id)

    def replace_channel_teams(
        self, guild_id: str, channel_id: str, team_ids: list[UUID], *, actor: str
    ) -> ChannelTeams:
        with self._engine.begin() as conn:
            self._lock_channel(conn, guild_id, channel_id)
            return self._put_channel_teams(conn, guild_id, channel_id, team_ids, actor=actor)

    def append_channel_teams(
        self, guild_id: str, channel_id: str, team_ids: list[UUID], *, actor: str
    ) -> ChannelTeams:
        with self._engine.begin() as conn:
            self._lock_channel(conn, guild_id, channel_id)
            current = self._read_channel_teams(conn, guild_id, channel_id)
            # Empty input must not rewrite: a put would stamp updated_by and
            # drop rows for retired teams that still belong to the configuration.
            if not team_ids:
                return current
            merged = list(dict.fromkeys([*current.team_ids, *team_ids]))
            return self._put_channel_teams(conn, guild_id, channel_id, merged, actor=actor)

    def clear_channel_teams(self, guild_id: str, channel_id: str) -> None:
        with self._engine.begin() as conn:
            self._lock_channel(conn, guild_id, channel_id)
            conn.execute(
                delete(channel_team_access).where(
                    channel_team_access.c.guild_id == guild_id,
                    channel_team_access.c.channel_id == channel_id,
                )
            )

    # --- Team Google Groups ---

    def get_team_google_group(self, team_id: UUID) -> TeamGoogleGroup | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(team_google_groups).where(team_google_groups.c.team_id == team_id)
            ).one_or_none()
        return TeamGoogleGroup(**row._mapping) if row else None

    def list_team_google_groups(self) -> list[TeamGoogleGroup]:
        with self._engine.connect() as conn:
            rows = conn.execute(select(team_google_groups)).all()
        return [TeamGoogleGroup(**r._mapping) for r in rows]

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
        now = _now()
        values = {
            "group_email": group_email,
            "group_name": group_name,
            "status": status,
            "last_error": last_error,
            "last_synced_at": last_synced_at,
            "pending_changes": [p.model_dump() for p in pending_changes or []],
            "rejected_additions": rejected_additions or [],
            "roster_checked_at": now if rejected_additions else None,
            "updated_at": now,
            "updated_by": actor,
        }
        stmt = pg_insert(team_google_groups).values(team_id=team_id, created_by=actor, **values)
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[team_google_groups.c.team_id], set_=values
                    ).returning(team_google_groups)
                ).one()
        except IntegrityError as e:
            raise ValueError("team_id not found") from e
        return TeamGoogleGroup(**row._mapping)

    @contextmanager
    def lock_team_google_group(self, team_id: UUID) -> Iterator[None]:
        """Session-level advisory lock on a dedicated connection, so it spans
        the whole sync and every process. A hashtext collision only
        over-serializes, never under-serializes. If the connection dies, the
        server drops the lock with it."""
        key = func.hashtext(f"google-group:{team_id}")
        with self._engine.connect() as conn:
            conn.execute(select(func.pg_advisory_lock(key)))
            conn.commit()  # don't sit idle in a transaction for the whole sync
            try:
                yield
            finally:
                conn.execute(select(func.pg_advisory_unlock(key)))
                conn.commit()

    def add_person_email(self, person_id: UUID, email: str, *, actor: str) -> PersonIdentifier:
        addr = _norm_email(email)
        if not addr:
            raise ValueError("email_must_not_be_empty")
        with self._engine.begin() as conn:
            existing = conn.execute(
                select(person_identifiers).where(
                    person_identifiers.c.provider == "email",
                    person_identifiers.c.external_id == addr,
                )
            ).one_or_none()
            if existing is not None:
                if existing.person_id == person_id:
                    return _identifier_row_to_model(existing)
                raise ValueError("email_registered_to_another")
            primary_owner = conn.execute(
                select(people.c.id).where(people.c.primary_email == addr)
            ).scalar_one_or_none()
            if primary_owner is not None and primary_owner != person_id:
                raise ValueError("email_registered_to_another")
            row = conn.execute(
                pg_insert(person_identifiers)
                .values(
                    person_id=person_id,
                    provider="email",
                    external_id=addr,
                    handle=None,
                    created_by=actor,
                    updated_by=actor,
                )
                .on_conflict_do_nothing(constraint="uq_person_identifiers_provider_external")
                .returning(person_identifiers)
            ).one_or_none()
            if row is not None:
                return _identifier_row_to_model(row)
            # Lost a concurrent insert race on our own (person_id, addr) pair, or
            # someone else grabbed this address between our pre-check and insert.
            # Re-read to disambiguate: same person -> idempotent; else -> conflict.
            conflicting = conn.execute(
                select(person_identifiers).where(
                    person_identifiers.c.provider == "email",
                    person_identifiers.c.external_id == addr,
                )
            ).one_or_none()
            if conflicting is not None and conflicting.person_id == person_id:
                return _identifier_row_to_model(conflicting)
            raise ValueError("email_registered_to_another")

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
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    insert(api_keys)
                    .values(
                        name=name,
                        prefix=prefix,
                        key_hash=key_hash,
                        scopes=scopes,
                        created_by=actor,
                        updated_by=actor,
                    )
                    .returning(api_keys)
                ).one()
        except IntegrityError as e:
            raise ValueError(f"name or prefix already exists: {name!r} / {prefix!r}") from e
        return _api_key_row_to_model(row)

    def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        with self._engine.connect() as conn:
            row = conn.execute(select(api_keys).where(api_keys.c.prefix == prefix)).one_or_none()
        return _api_key_row_to_model(row) if row else None

    def get_api_key_hash(self, prefix: str) -> str | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(api_keys.c.key_hash).where(
                    api_keys.c.prefix == prefix,
                    api_keys.c.active.is_(True),
                    api_keys.c.revoked_at.is_(None),
                )
            ).one_or_none()
        return row.key_hash if row else None

    def list_api_keys(self, *, active_only: bool = False) -> list[ApiKey]:
        stmt = select(api_keys)
        if active_only:
            stmt = stmt.where(
                api_keys.c.active.is_(True),
                api_keys.c.revoked_at.is_(None),
            )
        with self._engine.connect() as conn:
            rows = conn.execute(stmt).all()
        return [_api_key_row_to_model(r) for r in rows]

    def revoke_api_key(self, api_key_id: UUID, *, actor: str) -> ApiKey | None:
        now = _now()
        with self._engine.begin() as conn:
            row = conn.execute(
                update(api_keys)
                .where(api_keys.c.id == api_key_id)
                .values(active=False, revoked_at=now, updated_at=now, updated_by=actor)
                .returning(api_keys)
            ).one_or_none()
        return _api_key_row_to_model(row) if row else None

    def touch_api_key_last_used(self, api_key_id: UUID) -> None:
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    update(api_keys).where(api_keys.c.id == api_key_id).values(last_used_at=_now())
                )
        except Exception:
            pass  # best-effort; DB blips must not fail the auth path

    def github_membership_roster(self, team_id, *, as_of, limit, person_id=None):
        members = (
            select(team_memberships.c.person_id)
            .join(people)
            .join(teams, team_memberships.c.team_id == teams.c.id)
            .where(
                team_memberships.c.team_id == team_id,
                teams.c.active.is_(True),
                people.c.active.is_(True),
                team_memberships.c.started_at <= as_of,
                or_(team_memberships.c.ended_at.is_(None), team_memberships.c.ended_at > as_of),
            )
        )
        if person_id is not None:
            members = members.where(team_memberships.c.person_id == person_id)
        members = members.distinct().order_by(team_memberships.c.person_id).limit(limit).subquery()
        links = verified_github_identities
        discord = (
            select(
                person_identifiers.c.person_id,
                func.min(person_identifiers.c.external_id).label("discord_id"),
            )
            .where(person_identifiers.c.provider == "discord")
            .where(person_identifiers.c.person_id.in_(select(members.c.person_id)))
            .group_by(person_identifiers.c.person_id)
            .having(func.count() == 1)
            .subquery()
        )
        stmt = (
            select(
                members.c.person_id,
                links.c.github_id,
                links.c.login,
                links.c.generation,
                discord.c.discord_id,
            )
            .outerjoin(
                links,
                and_(links.c.person_id == members.c.person_id, links.c.github_id.is_not(None)),
            )
            .outerjoin(discord, discord.c.person_id == members.c.person_id)
            .order_by(members.c.person_id)
        )
        with self._engine.connect() as conn:
            return [DirectoryMember(**row) for row in conn.execute(stmt).mappings()]

    @contextmanager
    def try_lock_github_membership(self, team_id, *, actor):
        key = func.hashtextextended(f"github-memberships:{team_id}", 0)
        with self._engine.connect() as conn:
            acquired = conn.execute(select(func.pg_try_advisory_lock(key))).scalar_one()
            conn.commit()
            if not acquired:
                yield None
                return

            def save(state):
                if state.team_id != team_id:
                    raise ValueError("mapping not found")
                # Never check out a replacement connection after losing this session.
                with conn.begin():
                    return self._save_github_membership_sync(conn, state, actor=actor)

            def check_session():
                # Directory reads use other connections and can outlive this session.
                with conn.begin():
                    conn.execute(select(1))

            try:
                try:
                    yield MembershipLock(save, check_session)
                finally:
                    if not conn.invalidated:
                        conn.execute(select(func.pg_advisory_unlock(key)))
                        conn.commit()
            except SQLAlchemyError:
                if conn.invalidated:
                    raise MembershipConflict("sync_lock_lost") from None
                raise

    def get_github_membership_sync(self, team_id):
        table = team_github_membership_sync
        with self._engine.connect() as conn:
            row = conn.execute(select(table).where(table.c.team_id == team_id)).mappings().first()
        return MembershipSyncState(**row) if row else MembershipSyncState(team_id=team_id)

    def _save_github_membership_sync(self, conn, state, *, actor):
        table = team_github_membership_sync
        values = state.model_dump(exclude={"team_id", "updated_by"})
        values["updated_by"] = actor
        values["reviewed_fingerprint"] = state.reviewed_fingerprint
        values["approved_add_ids"] = state.approved_add_ids
        values["first_write"] = state.first_write.model_dump() if state.first_write else None
        values["retry_cursor"] = state.retry_cursor.model_dump() if state.retry_cursor else None
        stmt = pg_insert(table).values(team_id=state.team_id, **values)
        try:
            row = (
                conn.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[table.c.team_id], set_=values
                    ).returning(table)
                )
                .mappings()
                .one()
            )
        except IntegrityError:
            raise ValueError("mapping not found") from None
        return MembershipSyncState(**row)

    def list_due_github_membership_sync(self, *, limit):
        table = team_github_membership_sync
        stmt = (
            select(table.c.team_id)
            .join(team_github_mappings, table.c.team_id == team_github_mappings.c.team_id)
            .join(teams, teams.c.id == table.c.team_id)
            .where(
                table.c.enabled.is_(True),
                team_github_mappings.c.status == "active",
                teams.c.active.is_(True),
            )
            .order_by(table.c.last_attempt_at.asc().nulls_first(), table.c.team_id)
            .limit(limit)
        )
        with self._engine.connect() as conn:
            return list(conn.execute(stmt).scalars())

    def get_github_mapping(self, team_id):
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(team_github_mappings, teams.c.active.label("team_active"))
                    .join(teams)
                    .where(team_github_mappings.c.team_id == team_id)
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            data = dict(row)
            if not data.pop("team_active"):
                data["status"] = "inactive"
            return GitHubTeamMapping(**data)

    def reserve_github_mapping(self, team_id, organization_id, *, actor, github_team_id=None):
        try:
            with self._engine.begin() as conn:
                team = conn.execute(
                    select(teams.c.active).where(teams.c.id == team_id).with_for_update()
                ).first()
                if not team or not team.active:
                    raise ValueError("unknown_or_inactive_team")
                old = (
                    conn.execute(
                        select(team_github_mappings)
                        .where(team_github_mappings.c.team_id == team_id)
                        .with_for_update()
                    )
                    .mappings()
                    .first()
                )
                if old is not None:
                    if old["status"] != "retryable" or old["github_team_id"] is not None:
                        raise ValueError("mapping_exists")
                    row = (
                        conn.execute(
                            update(team_github_mappings)
                            .where(team_github_mappings.c.team_id == team_id)
                            .values(
                                status="pending",
                                organization_id=str(organization_id),
                                github_team_id=str(github_team_id) if github_team_id else None,
                                attempt_id=uuid4() if github_team_id is None else None,
                                version=old["version"] + 1,
                                updated_at=_now(),
                                updated_by=actor,
                            )
                            .returning(team_github_mappings)
                        )
                        .mappings()
                        .one()
                    )
                    return GitHubTeamMapping(**row)
                row = (
                    conn.execute(
                        insert(team_github_mappings)
                        .values(
                            team_id=team_id,
                            organization_id=str(organization_id),
                            github_team_id=str(github_team_id) if github_team_id else None,
                            attempt_id=uuid4() if github_team_id is None else None,
                            created_by=actor,
                            updated_by=actor,
                        )
                        .returning(team_github_mappings)
                    )
                    .mappings()
                    .one()
                )
                return GitHubTeamMapping(**row)
        except IntegrityError:
            raise ValueError("mapping_exists") from None

    def mark_github_mapping_retryable(self, team_id, version, *, actor):
        with self._engine.begin() as conn:
            conn.execute(
                update(team_github_mappings)
                .where(
                    team_github_mappings.c.team_id == team_id,
                    team_github_mappings.c.status == "pending",
                    team_github_mappings.c.github_team_id.is_(None),
                    team_github_mappings.c.version == version,
                )
                .values(
                    status="retryable",
                    attempt_id=None,
                    version=version + 1,
                    updated_at=_now(),
                    updated_by=actor,
                )
            )

    def finish_github_mapping(
        self, team_id, organization_id, github_team_id, slug, name, *, attempt_id=None, actor
    ):
        try:
            with self._engine.begin() as conn:
                team = conn.execute(
                    select(teams.c.active).where(teams.c.id == team_id).with_for_update()
                ).first()
                row = (
                    conn.execute(
                        select(team_github_mappings)
                        .where(team_github_mappings.c.team_id == team_id)
                        .with_for_update()
                    )
                    .mappings()
                    .first()
                )
                if not team or not row or int(row["organization_id"]) != organization_id:
                    raise ValueError("inactive_or_unknown_mapping")
                status = row["status"] if team.active else "inactive"
                original_create = attempt_id is not None and attempt_id == row["attempt_id"]
                if status not in ("pending", "active") and not (
                    status == "inactive" and row["github_team_id"] is None and original_create
                ):
                    raise ValueError("inactive_or_unknown_mapping")
                if (
                    attempt_id is not None or row["github_team_id"] is None
                ) and not original_create:
                    raise ValueError("reservation_attempt_mismatch")
                if (
                    row["github_team_id"] is not None
                    and int(row["github_team_id"]) != github_team_id
                ):
                    raise ValueError("identity_change_forbidden")
                result = (
                    conn.execute(
                        update(team_github_mappings)
                        .where(team_github_mappings.c.team_id == team_id)
                        .values(
                            github_team_id=str(github_team_id),
                            slug=slug,
                            name=name,
                            status="inactive" if status == "inactive" else "active",
                            version=team_github_mappings.c.version + 1,
                            updated_at=_now(),
                            updated_by=actor,
                        )
                        .returning(team_github_mappings)
                    )
                    .mappings()
                    .one()
                )
                return GitHubTeamMapping(**result)
        except IntegrityError:
            raise ValueError("github_team_already_mapped") from None

    def deactivate_github_mapping(self, team_id, *, actor):
        with self._engine.begin() as conn:
            row = (
                conn.execute(
                    update(team_github_mappings)
                    .where(team_github_mappings.c.team_id == team_id)
                    .values(
                        status="inactive",
                        version=team_github_mappings.c.version + 1,
                        updated_at=_now(),
                        updated_by=actor,
                    )
                    .returning(team_github_mappings)
                )
                .mappings()
                .first()
            )
            return GitHubTeamMapping(**row) if row else None

    def get_verified_github(self, person_id):
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(verified_github_identities)
                    .join(people)
                    .where(
                        people.c.id == person_id,
                        people.c.active.is_(True),
                        verified_github_identities.c.github_id.is_not(None),
                    )
                )
                .mappings()
                .first()
            )
            return VerifiedGitHubIdentity(**row) if row else None

    def set_verified_github(self, person_id, discord_id, github_id, login, *, generation, actor):
        try:
            with self._engine.begin() as conn:
                person = conn.execute(
                    select(people).where(people.c.id == person_id).with_for_update()
                ).first()
                owner = conn.execute(
                    select(person_identifiers)
                    .where(
                        person_identifiers.c.provider == "discord",
                        person_identifiers.c.external_id == discord_id,
                    )
                    .with_for_update()
                ).first()
                if not person or not person.active or not owner or owner.person_id != person_id:
                    raise ValueError("identity_binding_changed")
                retired = conn.execute(
                    select(retired_github_generations.c.generation).where(
                        retired_github_generations.c.person_id == person_id,
                        retired_github_generations.c.generation == generation,
                    )
                ).first()
                if retired:
                    raise ValueError("github_generation_retired")
                old = conn.execute(
                    select(verified_github_identities)
                    .where(verified_github_identities.c.person_id == person_id)
                    .with_for_update()
                ).first()
                if old and old.github_id is not None and int(old.github_id) != github_id:
                    raise ValueError("unlink_before_switching_accounts")
                if old and old.generation != generation:
                    self._retire_github_generation(conn, person_id, old.generation)
                row = (
                    conn.execute(
                        pg_insert(verified_github_identities)
                        .values(
                            person_id=person_id,
                            generation=generation,
                            github_id=str(github_id),
                            login=login,
                            updated_by=actor,
                        )
                        .on_conflict_do_update(
                            index_elements=[verified_github_identities.c.person_id],
                            set_={
                                "generation": generation,
                                "github_id": str(github_id),
                                "login": login,
                                "verified_at": _now(),
                                "updated_by": actor,
                            },
                        )
                        .returning(verified_github_identities)
                    )
                    .mappings()
                    .one()
                )
                return VerifiedGitHubIdentity(**row)
        except IntegrityError:
            raise ValueError("github_account_already_linked") from None

    @staticmethod
    def _retire_github_generation(conn, person_id, generation):
        conn.execute(
            pg_insert(retired_github_generations)
            .values(person_id=person_id, generation=generation)
            .on_conflict_do_nothing()
        )

    def unlink_verified_github(self, person_id, *, generation, actor):
        with self._engine.begin() as conn:
            # Use the same lock as verification, including when no identity exists yet.
            person = conn.execute(
                select(people.c.id).where(people.c.id == person_id).with_for_update()
            ).first()
            if person is None:
                return
            self._retire_github_generation(conn, person_id, generation)
            conn.execute(
                update(verified_github_identities)
                .where(verified_github_identities.c.person_id == person_id)
                .where(verified_github_identities.c.generation == generation)
                .values(github_id=None, login=None, verified_at=_now(), updated_by=actor)
            )
