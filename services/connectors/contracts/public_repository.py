"""Authenticated catalog-to-connectors wire contract for public source only."""

from dataclasses import dataclass
from typing import Annotated, Protocol
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Identifier = Annotated[int, Field(strict=True, gt=0, le=2**53 - 1)]
Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")]
Branch = Annotated[str, Field(min_length=1, max_length=1024)]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Repository(StrictModel):
    organization_id: Identifier
    repository_id: Identifier
    name: Name

    @field_validator("name")
    @classmethod
    def canonical_name(cls, value):
        if value in {".", ".."}:
            raise ValueError("invalid repository name")
        return value.lower()


class Selection(StrictModel):
    repository: Repository
    branch: Branch | None = None
    terms: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_]{1,64}$")]] = Field(
        min_length=1, max_length=8
    )


class Excerpt(StrictModel):
    path: str = Field(min_length=1, max_length=1024)
    blob: Sha
    first_line: int = Field(strict=True, gt=0)
    last_line: int = Field(strict=True, gt=0)
    text: str = Field(max_length=1400)
    url: str


class Evidence(StrictModel):
    repository: Repository
    branch: Branch
    commit: Sha
    excerpts: list[Excerpt] = Field(max_length=4)
    warnings: list[Annotated[str, Field(max_length=180)]] = Field(max_length=8)

    @model_validator(mode="after")
    def verify_citations(self):
        for item in self.excerpts:
            expected = (
                f"https://github.com/UTMIST/{self.repository.name}/blob/{self.commit}/"
                f"{quote(item.path)}#L{item.first_line}-L{item.last_line}"
            )
            if (
                item.url != expected
                or item.last_line - item.first_line != item.text.count("\n")
                or any(part in {"", ".", ".."} for part in item.path.split("/"))
            ):
                raise ValueError("invalid pinned citation")
        return self


class RepositoryError(Exception):
    """Only stable codes cross the service boundary."""


@dataclass
class ProviderBudget:
    limit: int
    attempts: int = 0

    def charge(self, *, reserve: int = 0):
        if self.attempts + reserve >= self.limit:
            raise RepositoryError("budget_exhausted")
        self.attempts += 1


class PublicRepositories(Protocol):
    async def check(self, repo: Repository, budget: ProviderBudget) -> None: ...
    async def read(self, selection: Selection, budget: ProviderBudget) -> Evidence: ...
