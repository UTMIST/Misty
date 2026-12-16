"""Each website department UUID identifies one team-owned recruitment role."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints

from contracts.types import DirectoryBase


class RecruitmentOwner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    team_slug: Annotated[str, StringConstraints(pattern=r"^[a-z0-9_.]+$")]


class RecruitmentOwnership(DirectoryBase):
    team_id: UUID


class RecruitmentRole(BaseModel):
    department_id: UUID
    team_slug: str


class RecruitmentGrant(DirectoryBase):
    id: UUID
    person_id: UUID
    role_id: UUID
    granted_by_person_id: UUID
    revoked_at: datetime | None = None
    revoked_by_person_id: UUID | None = None


class RecruitmentRecipient(BaseModel):
    person_id: UUID
    display_name: str


class RecruitmentChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person_id: UUID
    department_id: UUID
    grant: StrictBool


class RecruitmentAccess(BaseModel):
    active: bool
    department_ids: list[UUID]


class RecruitmentForbidden(ValueError):
    """The attested requester cannot manage the role or its owner."""


class RecruitmentTargetMissing(ValueError):
    """Missing or ineligible team, role or recipient."""


class RecruitmentRoleExists(ValueError):
    """A different team registered this role concurrently."""
