from typing import Annotated, Protocol

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator


class RecruitmentAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    active: bool
    department_ids: list[
        Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)]
    ]

    @model_validator(mode="after")
    def validate_grants(self) -> "RecruitmentAccess":
        if not self.active and self.department_ids:
            raise ValueError("inactive people cannot have recruitment access")
        return self


class DirectoryUnavailable(Exception):
    """Raised when team-tracking is unreachable or its response is unusable."""


class DirectoryTimeout(DirectoryUnavailable):
    """The upstream deadline expired before a usable response arrived."""


class DirectoryClient(Protocol):
    def get_person_by_email(self, email: str) -> dict | None: ...
    def get_person(self, person_id: str) -> dict | None: ...
    def get_recruitment_access(self, person_id: str) -> RecruitmentAccess: ...
    def get_person_by_github(self, github_login: str) -> dict | None: ...
    def list_identifiers(self, person_id: str) -> list[dict]: ...
    def close(self) -> None: ...
