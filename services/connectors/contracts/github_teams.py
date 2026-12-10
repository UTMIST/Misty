from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class GitHubTeam(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: int = Field(gt=0, strict=True)
    team_id: int = Field(gt=0, strict=True)
    slug: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9-]+$")
    name: str = Field(min_length=1, max_length=100)
    parent_id: int | None = None
    managed_marker: str | None = None


class ProvisionTeam(BaseModel):
    model_config = ConfigDict(extra="forbid")
    misty_team_id: UUID
    organization_id: int = Field(gt=0, strict=True)
    attempt_id: UUID
    # Reconciliation is read-only after any uncertain creation. Never blind retry.
    reconcile_only: bool = False
    recovery_team_id: int | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode="after")
    def check_recovery(self):
        if self.recovery_team_id is not None and not self.reconcile_only:
            raise ValueError("recovery_team_id requires read-only reconciliation")
        return self


class GitHubTeamError(Exception):
    def __init__(self, code: str, *, uncertain: bool = False, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain
        self.retryable = retryable


class GitHubTeams(Protocol):
    def inspect(self, team_id: int, *, organization_id: int) -> GitHubTeam: ...
    def provision(
        self,
        team_id: UUID,
        *,
        organization_id: int,
        attempt_id: UUID,
        reconcile_only: bool,
        recovery_team_id: int | None = None,
    ) -> GitHubTeam: ...


class TeamMember(BaseModel):
    github_id: int = Field(gt=0, strict=True)
    login: str = Field(pattern=r"^[A-Za-z0-9-]{1,100}$")
    role: Literal["member", "maintainer"]


class TeamInvitation(BaseModel):
    invitation_id: int = Field(gt=0, strict=True)
    login: str | None = Field(pattern=r"^[A-Za-z0-9-]{1,100}$")
    role: str = Field(min_length=1, max_length=40)


class TeamMembershipSnapshot(BaseModel):
    organization_id: int
    team_id: int
    slug: str
    revision: str
    members: list[TeamMember]
    pending: list[TeamInvitation]


class TeamMembershipAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: int = Field(gt=0, strict=True)
    github_id: int = Field(gt=0, strict=True)
    login: str = Field(pattern=r"^[A-Za-z0-9-]{1,100}$")


class TeamMembershipChange(TeamMembershipAccount):
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    action: Literal["add", "remove"]


class GitHubTeamMemberships(Protocol):
    def snapshot(self, team_id: int, *, organization_id: int) -> TeamMembershipSnapshot: ...
    def eligible(self, organization_id: int, github_id: int, login: str) -> bool: ...
    def change(
        self, team_id: int, change: TeamMembershipChange
    ) -> Literal["active", "pending", "removed"]: ...
