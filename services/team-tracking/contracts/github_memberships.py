from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal, NamedTuple, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from contracts.github import GitHubTeamMapping

MAX_ROSTER = 100
MAX_PROTECTED_MEMBERS = 250
GitHubAccountId = Annotated[int, Field(gt=0, strict=True)]


class MembershipConflict(Exception):
    pass


class DirectoryMember(BaseModel):
    person_id: UUID
    github_id: int | None
    login: str | None
    generation: UUID | None
    discord_id: str | None


class GitHubMember(BaseModel):
    github_id: GitHubAccountId
    login: str = Field(pattern=r"^[A-Za-z0-9-]{1,100}$")
    role: Literal["member", "maintainer"]


class ProtectedGitHubMember(GitHubMember):
    reason: Literal["maintainer", "operator_protected", "link_not_current"]


class GitHubInvitation(BaseModel):
    invitation_id: int = Field(gt=0, strict=True)
    login: str | None = Field(pattern=r"^[A-Za-z0-9-]{1,100}$")
    role: str


class GitHubRoster(BaseModel):
    organization_id: int
    team_id: int
    slug: str = Field(pattern=r"^[A-Za-z0-9-]{1,100}$")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    members: list[GitHubMember] = Field(max_length=250)
    pending: list[GitHubInvitation] = Field(max_length=250)


class UnresolvedMember(BaseModel):
    person_id: UUID
    github_id: int | None = None
    reason: Literal[
        "unlinked", "link_not_current", "organization_membership_required", "organization_owner"
    ]


class MembershipPreview(BaseModel):
    plan: str | None = None
    complete: bool = False
    error: str | None = None
    adds: list[GitHubMember] = Field(default_factory=list)
    removals: list[GitHubMember] = Field(default_factory=list)
    unchanged: list[GitHubMember] = Field(default_factory=list)
    protected: list[ProtectedGitHubMember] = Field(default_factory=list)
    protected_github_ids: list[GitHubAccountId] = Field(default_factory=list)
    pending: list[GitHubInvitation] = Field(default_factory=list)
    unresolved: list[UnresolvedMember] = Field(default_factory=list)


class EnableMembershipSync(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan: str = Field(pattern=r"^[0-9]{1,12}\.[0-9a-f]{64}$")
    protected_github_ids: list[GitHubAccountId] = Field(
        default_factory=list, max_length=MAX_PROTECTED_MEMBERS
    )


class MembershipFailure(BaseModel):
    github_id: int
    action: Literal["add", "remove"]
    code: str


class MembershipRun(BaseModel):
    status: Literal["running", "success", "partial", "failed"]
    error: str | None = None
    drift: int | None = None
    pending: int | None = None
    unresolved: int | None = None
    failures: list[MembershipFailure] = Field(default_factory=list)


class FirstMembershipWrite(BaseModel):
    action: Literal["add", "remove"]
    member: GitHubMember
    expected_fingerprint: str
    # Older in-flight attempts have only the complete recovery fingerprint.
    approved_add_ids: list[GitHubAccountId] = Field(default_factory=list)


class MembershipRetryCursor(BaseModel):
    action: Literal["add", "remove"]
    github_id: GitHubAccountId


class MembershipSyncState(BaseModel):
    team_id: UUID
    enabled: bool = False
    version: int = 0
    protected_github_ids: list[GitHubAccountId] = Field(default_factory=list)
    reviewed_fingerprint: str | None = Field(default=None, exclude=True)
    first_write: FirstMembershipWrite | None = Field(default=None, exclude=True)
    retry_cursor: MembershipRetryCursor | None = Field(default=None, exclude=True)
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    run: MembershipRun | None = None
    updated_by: str | None = None


class MembershipLock(NamedTuple):
    save: Callable[[MembershipSyncState], MembershipSyncState]
    check_session: Callable[[], None]


class MembershipAuthorization(BaseModel):
    team_id: UUID
    mapping_version: int
    organization_id: int
    github_team_id: int
    github_id: int
    generation: UUID


class GitHubMembershipClient(Protocol):
    def linked(self, member: DirectoryMember) -> bool: ...
    def snapshot(self, mapping: GitHubTeamMapping) -> GitHubRoster: ...
    def eligible(self, organization_id: int, member: GitHubMember) -> bool: ...
    def change(
        self,
        mapping: GitHubTeamMapping,
        revision: str,
        member: GitHubMember,
        action: Literal["add", "remove"],
    ) -> Literal["active", "pending", "removed"]: ...
