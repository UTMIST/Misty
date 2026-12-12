from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints

from contracts.types import DirectoryBase

DepartmentId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)]


class RecruitmentAccess(BaseModel):
    active: bool
    department_ids: list[DepartmentId]


class RecruitmentGrant(DirectoryBase):
    changed_by_person_id: UUID
    revoked_at: datetime | None


class RecruitmentAccessChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requester_id: UUID
    person_id: UUID
    department_id: DepartmentId
    grant: StrictBool


class RecruitmentAccessForbidden(ValueError):
    """The requester cannot manage recruitment grants."""


class RecruitmentMemberNotFound(ValueError):
    """The target is missing or inactive for a new grant."""
