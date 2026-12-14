import hashlib
import re
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator


AccessLevel = Literal["member", "admin", "superuser"]


def _normalize_email(v: str) -> str:
    """Canonical email normalization: strip whitespace and lowercase."""
    return v.strip().lower()


class DirectoryBase(BaseModel):
    """Common audit fields on every directory record.

    Subclasses declare their own `id` with the appropriate concrete type
    (UUID for people/teams/memberships, str slug for role_kinds).
    """

    model_config = ConfigDict(frozen=False, extra="forbid")

    created_at: datetime
    updated_at: datetime
    created_by: str
    updated_by: str


class Person(DirectoryBase):
    id: UUID
    display_name: str
    primary_email: str
    active: bool = True
    access_level: AccessLevel = "member"

    @field_validator("primary_email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        return _normalize_email(v)


class Team(DirectoryBase):
    id: UUID
    slug: str
    label: str
    description: str | None = None
    parent_id: UUID | None = None
    active: bool = True


class RoleKind(DirectoryBase):
    id: str  # slug PK, e.g. "executive", "director", "lead", "member"
    label: str
    description: str | None = None
    active: bool = True


class TeamMembership(DirectoryBase):
    id: UUID
    person_id: UUID
    team_id: UUID
    role_kind_id: str
    is_team_admin: bool = False
    started_at: date
    ended_at: date | None = None


class Provider(DirectoryBase):
    id: str  # slug PK, e.g. "discord", "github", "uoft_email"
    label: str
    description: str | None = None
    active: bool = True


class PersonIdentifier(DirectoryBase):
    id: UUID
    person_id: UUID
    provider: str
    external_id: str
    handle: str | None = None


# --- Input DTOs (for API create/update payloads) ---


class PersonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str
    primary_email: str
    access_level: AccessLevel = "member"

    @field_validator("primary_email")
    @classmethod
    def normalize_email(cls, v: str) -> str:
        return _normalize_email(v)


class PersonUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = None
    primary_email: str | None = None
    active: bool | None = None
    access_level: AccessLevel | None = None

    @field_validator("primary_email")
    @classmethod
    def normalize_email(cls, v: str | None) -> str | None:
        return _normalize_email(v) if v is not None else None


class PrimaryEmailLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    email: str = Field(min_length=1, max_length=320, repr=False)

    @field_validator("email")
    @classmethod
    def normalize(cls, value):
        email = _normalize_email(value)
        if not email or "\x00" in email:
            raise ValueError("email must be nonblank and contain no NUL")
        return email


class PersonSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    email: str | None = Field(default=None, min_length=1, max_length=320)
    active_only: bool = True
    limit: int = Field(default=5, ge=1, le=10, strict=True)

    @field_validator("name", "email")
    @classmethod
    def normalize_filter(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if not value or "\x00" in value:
            raise ValueError("search filter must be nonblank and contain no NUL")
        return value

    @model_validator(mode="after")
    def require_filter(self) -> "PersonSearch":
        if self.name is None and self.email is None:
            raise ValueError("provide name or email")
        return self


class PersonSearchMatch(BaseModel):
    """Only the fields needed to distinguish directory candidates."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    display_name: str
    primary_email: str
    active: bool


class PersonSearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matches: list[PersonSearchMatch]
    has_more: bool
    needs_disambiguation: bool


class TeamCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str
    label: str
    description: str | None = None
    parent_id: UUID | None = None

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z0-9_.]+", v):
            raise ValueError("slug must match [a-z0-9_.]+")
        return v


class TeamUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str | None = None
    label: str | None = None
    description: str | None = None
    parent_id: UUID | None = None
    active: bool | None = None

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str | None) -> str | None:
        if v is not None and not re.fullmatch(r"[a-z0-9_.]+", v):
            raise ValueError("slug must match [a-z0-9_.]+")
        return v


class TeamMembershipCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person_id: UUID
    team_id: UUID
    role_kind_id: str = "member"
    is_team_admin: bool = False
    started_at: date | None = None  # defaults to the current UTC date in storage
    ended_at: date | None = None


class TeamMembershipUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_kind_id: str | None = None
    is_team_admin: bool | None = None
    ended_at: date | None = None


class PersonIdentifierCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    external_id: str
    handle: str | None = None


class PersonIdentifierUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_id: str | None = None
    handle: str | None = None


class ChannelTeams(BaseModel):
    """Teams whose documents may inform answers in a Discord channel.

    An unconfigured channel has `team_ids == []` and no document access.
    """

    model_config = ConfigDict(extra="forbid")
    guild_id: str
    channel_id: str
    team_ids: list[UUID]  # active teams only, sorted
    updated_by: str | None = None

    @computed_field
    @property
    def version(self) -> str:
        """Fingerprint of the effective access. Derived from content, not
        timestamps, so it changes exactly when `team_ids` does regardless of the
        order concurrent writes commit in."""
        return hashlib.sha256(",".join(sorted(map(str, self.team_ids))).encode()).hexdigest()[:16]


class ChannelTeamsReplace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    team_ids: list[UUID]

    @field_validator("team_ids")
    @classmethod
    def no_duplicates(cls, v: list[UUID]) -> list[UUID]:
        if len(set(v)) != len(v):
            raise ValueError("team_ids must not contain duplicates")
        return v


GoogleGroupStatus = Literal["synced", "needs_external_members", "failed"]


class PendingGroupChange(BaseModel):
    """A membership write whose outcome is not yet confirmed."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["add", "remove"]
    email: str
    membership_name: str | None = None  # exact resource being removed
    operation_name: str | None = None  # diagnostic, when Google returned one


class TeamGoogleGroup(DirectoryBase):
    """A team's managed Google Group and the outcome of its last sync.

    `group_name` is the Cloud Identity resource (`groups/{id}`); it is None
    until creation succeeds, and `group_email` is fixed once it is set.
    """

    team_id: UUID
    group_email: str
    group_name: str | None = None
    status: GoogleGroupStatus
    last_error: str | None = None
    last_synced_at: datetime | None = None
    pending_changes: list[PendingGroupChange] = Field(default_factory=list)
    # Internal evidence for person reads. A legacy API/cron write changes updated_at
    # without clearing these columns, so only an exact row version can authorize.
    rejected_additions: list[str] = Field(default_factory=list, exclude=True)
    roster_checked_at: datetime | None = Field(default=None, exclude=True)

    @property
    def permits_individual_lookup(self) -> bool:
        return bool(
            self.status == "failed"
            and self.group_name
            and not self.pending_changes
            and self.rejected_additions
            and self.roster_checked_at == self.updated_at
        )


class ApiKey(DirectoryBase):
    """A named, scoped API key. `key_hash` is never returned by public APIs
    (only exists on writes back to storage); consumers get to see the plaintext
    key ONCE at issuance time.
    """

    id: UUID
    name: str
    prefix: str
    scopes: list[str]
    active: bool = True
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None


class ApiKeyCreate(BaseModel):
    """Input DTO for issuing a new API key. The plaintext key is not part of
    this DTO — the storage layer generates it and returns it in an issuance
    result the caller must handle carefully (log to stdout ONCE, never persist)."""

    model_config = ConfigDict(extra="forbid")
    name: str
    scopes: list[str] = []


class IssuedApiKey(BaseModel):
    """Result of issuing a key: the plaintext key (shown ONCE) plus the stored ApiKey row."""

    model_config = ConfigDict(extra="forbid")
    plaintext: str
    api_key: ApiKey
