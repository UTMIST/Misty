from contracts.github_identity import VerifiedGitHubIdentity
from contextlib import AbstractContextManager
from datetime import date, datetime
from typing import Protocol
from uuid import UUID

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


from contracts.recruitment import (
    RecruitmentAccess,
    RecruitmentChange,
    RecruitmentRecipient,
    RecruitmentRole,
)
from contracts.cms import CmsAccess, CmsAccessChange, WebsiteCmsRoleId
from contracts.github import GitHubTeamMapping
from contracts.github_memberships import DirectoryMember, MembershipSyncState


class StorageAdapter(Protocol):
    """Stable internal contract between the API and the persistence layer.

    Any concrete adapter (Postgres, SQLite, in-memory, ...) implements these
    methods with identical semantics. Consumers of the API never see this
    interface — only the API layer does.

    Conventions:
    - All methods that write also stamp created_by/updated_by using the actor arg.
    - `list_*` methods that take filters return every matching record; pagination
      is not implemented in v1 (add later if the roster grows past ~500 people).
    - `end_membership` is a semantic helper: sets ended_at without deleting the row.
    - Records are never hard-deleted; use `active=False` on Person/Team, or
      `end_membership` for soft-removal.
    """

    def is_ready(self) -> bool:
        """Return whether the backing store can answer a trivial query."""
        ...

    def assign_cms_role_owner(
        self, role_id: WebsiteCmsRoleId, team_slug: str, *, requester_id: UUID, actor: str
    ) -> bool:
        """An active superuser can create or transfer a role without changing its grants."""
        ...

    def list_manageable_cms_roles(
        self, requester_id: UUID, query: str, *, grant: bool
    ) -> list[str]:
        """Find up to 25 sorted role IDs the active requester can manage for this operation."""
        ...

    def assign_recruitment_owner(
        self, department_id: UUID, team_slug: str, *, requester_id: UUID, actor: str
    ) -> bool:
        """Superusers can assign or transfer a department without changing its grants."""
        ...

    def list_manageable_recruitment_roles(
        self, requester_id: UUID, query: str, *, grant: bool
    ) -> list[RecruitmentRole]:
        """Up to 25 departments this requester can grant or revoke."""
        ...

    def list_recruitment_recipients(
        self, requester_id: UUID, department_id: UUID, query: str
    ) -> list[RecruitmentRecipient]:
        """Up to 25 unrevoked grants visible to this department's managers."""
        ...

    def get_recruitment_access(self, person_id: UUID) -> RecruitmentAccess:
        """Return current department grants, empty for inactive or unknown people."""
        ...

    def change_recruitment_access(
        self, change: RecruitmentChange, *, requester_id: UUID, actor: str
    ) -> bool:
        """Verify current ownership, active rank and membership at write time."""
        ...

    def get_cms_access(self, person_id: UUID) -> CmsAccess:
        """Return active status and sorted current roles owned by active teams."""
        ...

    def change_cms_access(self, payload: CmsAccessChange, *, grant: bool, actor: str) -> bool:
        """Check current role-management authority and apply a grant or soft revocation.

        Return whether the assignment changed. An active superuser can manage any team’s
        roles. An active admin must be a current member of the owning team.
        """
        ...

    # People
    def create_person(self, payload: PersonCreate, *, actor: str) -> Person: ...
    def get_person(self, person_id: UUID) -> Person | None: ...
    def get_person_by_email(self, primary_email: str) -> Person | None: ...
    def list_people(self, *, active_only: bool = False) -> list[Person]:
        """List every person. To fetch people for a specific team, use
        `list_memberships(team_id=...)` and resolve `person_id` values."""
        ...

    def search_people(self, query: PersonSearch) -> PersonSearchResult:
        """Bounded candidates, active-only by default; no identity mutation.

        Name is a case-insensitive literal substring of display_name. Email is
        an exact normalized primary_email or registered provider='email' match.
        Query filters are stripped/lowercased by PersonSearch and combined with
        AND on the same person; identifier matches never duplicate a person.
        Order by lower(display_name) (code-point order), then UUID ascending.
        Return at most query.limit candidates; has_more reports overflow and
        needs_disambiguation reports multiple matches, even with limit=1.
        A candidate is not an attested identity; callers must resolve ambiguity.
        """
        ...

    def update_person(
        self, person_id: UUID, payload: PersonUpdate, *, actor: str
    ) -> Person | None: ...

    # Teams
    def create_team(self, payload: TeamCreate, *, actor: str) -> Team: ...
    def get_team(self, team_id: UUID) -> Team | None: ...
    def get_team_by_slug(self, slug: str) -> Team | None: ...
    def list_teams(self, *, active_only: bool = False) -> list[Team]: ...
    def update_team(self, team_id: UUID, payload: TeamUpdate, *, actor: str) -> Team | None: ...

    # Role kinds
    def get_role_kind(self, role_kind_id: str) -> RoleKind | None: ...
    def list_role_kinds(self, *, active_only: bool = False) -> list[RoleKind]: ...

    # Team memberships
    def create_membership(self, payload: TeamMembershipCreate, *, actor: str) -> TeamMembership: ...
    def get_membership(self, membership_id: UUID) -> TeamMembership | None: ...
    def list_memberships(
        self,
        *,
        team_id: UUID | None = None,
        person_id: UUID | None = None,
        active_only: bool = False,
        as_of: date | None = None,
        is_team_admin: bool | None = None,
    ) -> list[TeamMembership]:
        """List memberships matching every provided filter.

        `as_of`: return only memberships active on that date — i.e. rows where
        `started_at <= as_of` AND (`ended_at IS NULL` OR `ended_at > as_of`).
        """
        ...

    def update_membership(
        self, membership_id: UUID, payload: TeamMembershipUpdate, *, actor: str
    ) -> TeamMembership | None: ...
    def end_membership(
        self, membership_id: UUID, ended_at: date, *, actor: str
    ) -> TeamMembership | None:
        """Set `ended_at` without touching role_kind or admin flag.

        Prefer this over `update_membership` for soft-closes so intent is clear
        at the call site. `update_membership` accepts `ended_at` too, but is
        semantically the general edit path.
        """
        ...

    # API keys (Level 2 security)
    def create_api_key(
        self,
        *,
        name: str,
        prefix: str,
        key_hash: str,
        scopes: list[str],
        actor: str,
    ) -> ApiKey: ...
    def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        """Return the ApiKey row for a given prefix. Includes the key_hash for
        the caller to verify against a candidate plaintext.

        The prefix is a public identifier (first 8 chars of the key) — lookup
        by prefix is safe."""
        ...

    def get_api_key_hash(self, prefix: str) -> str | None:
        """Return the argon2 key_hash for a prefix, or None if not found or revoked.
        Separate from get_api_key_by_prefix so the public ApiKey model never has
        to carry the hash string in its Pydantic shape."""
        ...

    def list_api_keys(self, *, active_only: bool = False) -> list[ApiKey]: ...
    def revoke_api_key(self, api_key_id: UUID, *, actor: str) -> ApiKey | None:
        """Mark a key revoked (sets revoked_at, active=false). Never hard-deletes."""
        ...

    def touch_api_key_last_used(self, api_key_id: UUID) -> None:
        """Idempotently update last_used_at. Callers should invoke on every
        successful auth. Failure to update should not fail the request (best-effort)."""
        ...

    # Providers (identity vocabulary — read-only through the API)
    def list_providers(self, *, active_only: bool = False) -> list[Provider]: ...
    def get_provider(self, provider_id: str) -> Provider | None: ...

    # Person identifiers (external account links)
    def list_person_identifiers(self, person_id: UUID) -> list[PersonIdentifier]: ...
    def create_person_identifier(
        self, person_id: UUID, payload: PersonIdentifierCreate, *, actor: str
    ) -> PersonIdentifier:
        """Link an external account to a person. Raises ValueError if the person
        already has this provider linked, or the (provider, external_id) already
        belongs to another person. Does not validate person/provider existence —
        the router pre-checks those to map 404 vs 400.

        Rejects provider='email' with ValueError('email_not_addressable_by_provider')
        — email is multi-valued; use `add_person_email` instead."""
        ...

    def add_person_email(self, person_id: UUID, email: str, *, actor: str) -> PersonIdentifier:
        """Attach a verified email (provider='email') to a person.

        Normalizes the address; raises ValueError('email_registered_to_another')
        if another person owns it (as primary_email or an email identifier);
        idempotently returns the caller's existing email identifier if present.
        The generic create/update/delete_person_identifier reject provider='email'
        (multi-valued; use this method / the /emails endpoint instead).
        """
        ...

    def update_person_identifier(
        self, person_id: UUID, provider: str, payload: PersonIdentifierUpdate, *, actor: str
    ) -> PersonIdentifier | None:
        """Update external_id/handle of the (person_id, provider) link. Returns
        None if no such link. Raises ValueError if a new external_id collides
        with another person's link on the same provider.

        Rejects provider='email' with ValueError('email_not_addressable_by_provider')
        — email is multi-valued; use `add_person_email` instead."""
        ...

    def delete_person_identifier(self, person_id: UUID, provider: str) -> bool:
        """Hard-delete the (person_id, provider) link. True if removed, False if
        no such link. Identity mappings are current state, not history.

        Rejects provider='email' with ValueError('email_not_addressable_by_provider')
        — email is multi-valued; deletion is not exposed for it here."""
        ...

    def get_person_by_identifier(self, provider: str, external_id: str) -> Person | None:
        """Reverse lookup: resolve an external account to its Person, or None.
        For provider='email' the external_id is normalized before matching."""
        ...

    # Channel team access (current state, like person identifiers)
    def get_channel_teams(self, guild_id: str, channel_id: str) -> ChannelTeams:
        """Return the channel's active teams, sorted. Never None: an unconfigured
        channel returns empty `team_ids` with `updated_by` None. Retired teams are
        omitted from `team_ids`."""
        ...

    def replace_channel_teams(
        self, guild_id: str, channel_id: str, team_ids: list[UUID], *, actor: str
    ) -> ChannelTeams:
        """Atomically replace the channel's team set. An empty list clears it.
        Concurrent replaces/clears of one channel serialize; the last to commit
        wins outright, never a union. Raises ValueError('unknown_or_inactive_team')
        if any id is not an active team, leaving the existing configuration
        untouched."""
        ...

    def append_channel_teams(
        self, guild_id: str, channel_id: str, team_ids: list[UUID], *, actor: str
    ) -> ChannelTeams:
        """Atomically union `team_ids` onto the channel's current active set.
        Holds the same per-channel write lock as replace/clear for the whole
        read-merge-write, so a concurrent clear cannot be overwritten with a
        stale prior set. An empty list is a true no-op: return the current
        configuration without rewriting rows. Raises
        ValueError('unknown_or_inactive_team') if any id is not an active team,
        leaving the existing configuration untouched."""
        ...

    def clear_channel_teams(self, guild_id: str, channel_id: str) -> None:
        """Hard-delete the channel's configuration. Idempotent."""
        ...

    # Team Google Groups (one row per team, written after each sync attempt)
    def get_team_google_group(self, team_id: UUID) -> TeamGoogleGroup | None: ...
    def list_team_google_groups(self) -> list[TeamGoogleGroup]: ...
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
        """Insert or overwrite the team's row; every field is replaced as given.
        Omitted pending_changes means an empty list. Persist before each Google
        membership write, and retain unresolved writes across sync attempts.
        Only a roster readback with known rejected adds sets rejected_additions;
        bind it to this update and clear it on every other write.
        Raises ValueError('team_id not found') for an unknown team."""
        ...

    def lock_team_google_group(self, team_id: UUID) -> AbstractContextManager[None]:
        """Exclusive per-team lock, held across one whole sync. Must exclude
        every process sharing this storage (API workers and the CLI cron)."""
        ...

    def github_membership_roster(
        self, team_id: UUID, *, as_of: date, limit: int, person_id: UUID | None = None
    ) -> list[DirectoryMember]:
        """Active people with current memberships and their current verified links.

        Sorted by person ID, bounded by limit. Callers request one extra to detect overflow.
        """
        ...

    def try_lock_github_membership(self, team_id: UUID) -> AbstractContextManager[bool]:
        """Serialize enable, pause and reconcile across processes without waiting."""
        ...

    def get_github_membership_sync(self, team_id: UUID) -> MembershipSyncState:
        """Return default disabled state for mappings with no explicit configuration."""
        ...

    def save_github_membership_sync(
        self, state: MembershipSyncState, *, actor: str
    ) -> MembershipSyncState:
        """Persist state under the team's membership lock."""
        ...

    def list_due_github_membership_sync(self, *, limit: int) -> list[UUID]:
        """Return enabled active mappings, oldest / never attempted first."""
        ...

    def get_github_mapping(self, team_id: UUID) -> GitHubTeamMapping | None:
        """Read mapping, with retired teams projected inactive. No provider effects."""
        ...

    def reserve_github_mapping(
        self, team_id: UUID, organization_id: int, *, actor: str, github_team_id: int | None = None
    ) -> GitHubTeamMapping:
        """Reserve before provision/adoption; atomically reclaim only retryable rows."""
        ...

    def mark_github_mapping_retryable(self, team_id: UUID, version: int, *, actor: str) -> None:
        """Mark only this pending, unbound attempt retryable after definitive rejection."""
        ...

    def finish_github_mapping(
        self,
        team_id: UUID,
        organization_id: int,
        github_team_id: int,
        slug: str,
        name: str,
        *,
        attempt_id: UUID | None = None,
        actor: str,
    ) -> GitHubTeamMapping:
        """Complete pending reservation or refresh same identity. Unique even if inactive."""
        ...

    def deactivate_github_mapping(self, team_id: UUID, *, actor: str) -> GitHubTeamMapping | None:
        """Soft-disable and increment version; never delete a GitHub team."""
        ...

    def get_verified_github(self, person_id: UUID) -> VerifiedGitHubIdentity | None:
        """Verified links only, never legacy username identifiers; inactive people return None."""
        ...

    def set_verified_github(
        self,
        person_id: UUID,
        discord_id: str,
        github_id: int,
        login: str,
        *,
        generation: UUID,
        actor: str,
    ) -> VerifiedGitHubIdentity:
        """Active person and current Discord link must match. Duplicate accounts conflict.
        Reconnect may update login for same numeric ID; switching requires unlink first.
        """
        ...

    def unlink_verified_github(self, person_id: UUID, *, generation: UUID, actor: str) -> None:
        """Clear only the matching generation; retain the audited row. Stale deletes are no-ops."""
        ...
