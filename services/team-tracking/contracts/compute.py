"""A compute ban blocks one person from UTMIST compute without retiring their Misty account."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from contracts.types import DirectoryBase


class ComputeBan(DirectoryBase):
    id: UUID
    person_id: UUID
    reason: str
    banned_by_person_id: UUID
    expires_at: datetime | None = None
    lifted_at: datetime | None = None
    lifted_by_person_id: UUID | None = None


class ComputeBanChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person_id: UUID
    banned: StrictBool
    reason: (
        Annotated[
            str,
            # PostgreSQL text cannot hold a NUL, so refuse it here for every adapter.
            StringConstraints(
                strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00]+$"
            ),
        ]
        | None
    ) = None
    days: Annotated[int, Field(strict=True, ge=1, le=365)] | None = None

    @model_validator(mode="after")
    def check_ban_details(self) -> "ComputeBanChange":
        if self.banned and self.reason is None:
            raise ValueError("a ban needs a reason")
        if not self.banned and (self.reason is not None or self.days is not None):
            raise ValueError("lifting a ban takes no reason or length")
        return self


class ComputeAccess(BaseModel):
    active: bool
    banned: bool
    reason: str | None = None
    expires_at: datetime | None = None


class ComputeForbidden(ValueError):
    """The attested requester cannot ban or unban this person."""


class ComputeTargetMissing(ValueError):
    """No such person."""
