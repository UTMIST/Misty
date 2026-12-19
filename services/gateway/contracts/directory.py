from typing import Annotated, Protocol

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator


class CmsAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    active: bool
    roles: list[
        Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)]
    ]

    @model_validator(mode="after")
    def check_inactive(self) -> "CmsAccess":
        if not self.active and self.roles:
            raise ValueError("inactive people cannot have CMS access")
        return self


class RecruitmentAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    active: bool
    department_ids: list[str]

    @model_validator(mode="after")
    def validate_departments(self) -> "RecruitmentAccess":
        departments = self.department_ids
        if not self.active and departments:
            raise ValueError("inactive people cannot have recruitment grants")
        if any(str(UUID(value)) != value for value in departments):
            raise ValueError("invalid department identifier")
        return self


class ComputeAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    active: bool
    banned: bool
    reason: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    expires_at: Annotated[AwareDatetime, Field(strict=False)] | None = None

    @model_validator(mode="after")
    def check_ban_details(self) -> "ComputeAccess":
        if self.banned != (self.reason is not None) or (self.expires_at and not self.banned):
            raise ValueError("ban details must match the ban")
        return self


class DirectoryUnavailable(Exception):
    """Raised when team-tracking is unreachable or its response is unusable."""


class DirectoryTimeout(DirectoryUnavailable):
    """The upstream deadline expired before a usable response arrived."""


class DirectoryClient(Protocol):
    def get_person_by_email(self, email: str) -> dict | None: ...
    def get_person(self, person_id: str) -> dict | None: ...
    def get_person_by_github(self, github_login: str) -> dict | None: ...
    def list_identifiers(self, person_id: str) -> list[dict]: ...
    def get_recruitment_access(self, person_id: str) -> RecruitmentAccess: ...
    def get_cms_access(self, person_id: str) -> CmsAccess: ...
    def get_compute_access(self, person_id: str) -> ComputeAccess: ...
    def close(self) -> None: ...
