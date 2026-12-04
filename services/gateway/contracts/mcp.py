"""MCP sign-in state owned by the gateway: pending authorizations and sessions.

Storage sees only SHA-256 hashes of the browser handle, authorization code and
tokens. Raw values exist only in the HTTP exchange that hands them out.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class McpAuthRequest(BaseModel):
    """An /authorize request waiting for the member to finish the login page."""

    model_config = ConfigDict(extra="forbid")
    id: UUID
    client_id: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    state: str | None = None
    resource: str
    challenge_id: UUID | None = None
    created_at: datetime
    expires_at: datetime


class McpSession(BaseModel):
    """One sign-in. Deleting it ends its code and every token it issued."""

    model_config = ConfigDict(extra="forbid")
    id: UUID
    person_id: UUID
    client_id: str
    environment: str
    resource: str
    created_at: datetime
    # Fixed at sign-in; refreshing never extends it.
    expires_at: datetime
    # Authorization code, until redeemed.
    redirect_uri: str | None = None
    redirect_uri_provided_explicitly: bool = True
    code_challenge: str | None = None
    code_expires_at: datetime | None = None
    access_expires_at: datetime | None = None


class McpRefreshMatch(BaseModel):
    """A refresh token lookup: the session's current token, or one it already spent."""

    model_config = ConfigDict(extra="forbid")
    session: McpSession
    # When this token was rotated away; None while it is the current one.
    spent_at: datetime | None = None
