"""Login state belongs to the gateway; code secrets belong to verification."""

import re
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, IPvAnyAddress, SecretStr, field_validator

from contracts.directory import CmsAccess, ComputeAccess, RecruitmentAccess


class VerificationUnavailable(Exception):
    """Private verification failed; no upstream payload may escape."""


class VerificationTimeout(VerificationUnavailable):
    """The upstream deadline expired before a usable response arrived."""


class VerificationRateLimited(VerificationUnavailable):
    """Verification explicitly refused delivery before sending any email."""

    def __init__(self, retry_after: int):
        super().__init__("code delivery cooling down")
        self.retry_after = retry_after


class VerificationCheckRejected(Exception):
    """An expired or throttled check has the same public response as an invalid code."""

    def __init__(self, reason: Literal["expired", "rate_limited"]):
        super().__init__(reason)
        self.reason = reason


class VerificationClient(Protocol):
    def request_code(self, subject: str, email: str) -> None: ...
    def confirm_code(self, subject: str, code: str) -> str | None: ...
    def close(self) -> None: ...


class LoginChallenge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    owner: str
    email: str
    created_at: datetime
    expires_at: datetime
    person_id: UUID | None = None
    attempts: int = 0
    redeemed: bool = False


class EmailStartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=254)
    # An attestation from the authenticated backend, never a public browser header.
    client_ip: IPvAnyAddress

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("invalid email")
        value = value.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("invalid email")
        return value


class EmailConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: UUID
    code: SecretStr
    client_ip: IPvAnyAddress

    @field_validator("code")
    @classmethod
    def valid_code(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"[0-9]{6}", value.get_secret_value()):
            raise ValueError("expected six digits")
        return value


class IssuerOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str


class RecruitmentAccessOut(IssuerOut, RecruitmentAccess):
    pass


class CmsAccessOut(IssuerOut, CmsAccess):
    pass


class ComputeAccessOut(IssuerOut, ComputeAccess):
    pass


class EmailStartOut(IssuerOut):
    challenge_id: UUID
    expires_in: int = 600
    message: str = "If an active Misty account matches, a code will be sent."


class EmailConfirmOut(IssuerOut):
    person_id: UUID
    email: str


class PersonStatusOut(IssuerOut):
    active: bool
