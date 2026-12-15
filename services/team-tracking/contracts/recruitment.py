"""Website department IDs are opaque. Global directory levels confer no hiring rights."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool


class RecruitmentChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person_id: UUID
    department_id: UUID
    permission: Literal["review", "manage_postings"]
    grant: StrictBool


class RecruitmentAccess(BaseModel):
    active: bool
    review: list[UUID]
    manage_postings: list[UUID]


class RecruitmentForbidden(ValueError):
    """Only an active Misty superuser can change grants."""


class RecruitmentTargetMissing(ValueError):
    """The target must exist and must be active for a new grant."""
