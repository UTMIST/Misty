"""Authenticated email-archive Google Doc writer boundary. No vendor or application imports."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from contracts.fetch import FetchResponse, SourcePermission


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class CreateEmailDoc(StrictModel):
    submission_id: UUID
    attempt_id: UUID
    title: str = Field(min_length=1, max_length=250, repr=False)
    html: str = Field(min_length=1, max_length=4_000_000, repr=False)


class EmailDocSearch(StrictModel):
    submission_id: UUID


class EmailDocSharing(StrictModel):
    submitter_email: str | None = Field(default=None, min_length=3, max_length=320, repr=False)
    reader_groups: list[str] = Field(default_factory=list, max_length=100)


class GoogleEmailDoc(StrictModel):
    document_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    url: str


class TaggedEmailDoc(StrictModel):
    document_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,200}$")
    attempt_id: UUID
    created_at: datetime
    trashed: bool


class EmailDocPermission(SourcePermission):
    """SourcePermission plus writer-attested identity evidence for email archives."""

    allowlisted_admin: bool = False
    verified_principal: str | None = None


class EmailDocFetchResponse(FetchResponse):
    permissions: list[EmailDocPermission] | None = None


class EmailDocWriteError(Exception):
    """Content-free code; uncertain=True forbids blind create retries."""

    def __init__(
        self,
        code: str,
        *,
        uncertain: bool = False,
        reasons: frozenset[str] = frozenset(),
    ):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain
        self.reasons = reasons


class EmailDocWriter(Protocol):
    def create(self, body: CreateEmailDoc) -> GoogleEmailDoc: ...
    def search(self, submission_id: UUID) -> list[TaggedEmailDoc]: ...
    def share(
        self,
        document_id: str,
        submitter_email: str | None,
        reader_groups: list[str],
    ) -> list[EmailDocPermission]: ...
    def fetch(self, document_id: str) -> EmailDocFetchResponse: ...
    def status(self, document_id: str) -> str: ...
    def delete(self, document_id: str) -> None: ...
