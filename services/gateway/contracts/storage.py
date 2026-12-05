from datetime import datetime
from typing import Protocol
from uuid import UUID

from contracts.types import ApiKey
from contracts.login import LoginChallenge
from contracts.mcp import McpAuthRequest, McpRefreshMatch, McpSession


class StorageAdapter(Protocol):
    def allow_login_request(
        self,
        owner: str,
        operation: str,
        client_ip: str | None,
        now: datetime,
        *,
        status_limit: int = 600,
    ) -> bool:
        """Atomically spend app and attested-IP quotas; prune expired login state."""
        ...

    def reserve_login(self, challenge: LoginChallenge) -> bool:
        """Atomically reserve mailbox send quotas and persist a pending challenge.

        Quotas apply equally to unknown/inactive mailboxes and are never refunded.
        Other challenges remain independently usable until expiry or redemption.
        """
        ...

    def activate_login(self, challenge_id: UUID, person_id: UUID, now: datetime) -> bool:
        """Bind after delivery without changing any other challenge's validity."""
        ...

    def admit_login_attempt(
        self, challenge_id: UUID, owner: str, now: datetime
    ) -> LoginChallenge | None:
        """Atomically spend this challenge's attempt budget before verification."""
        ...

    def redeem_login(self, challenge_id: UUID, owner: str, now: datetime) -> bool:
        """Single-use compare-and-set; exactly one concurrent redemption can succeed."""
        ...

    # --- MCP sign-in (#440). Arguments named *_hash are SHA-256 hex digests. ---

    def create_mcp_auth_request(self, request: McpAuthRequest, handle_hash: str) -> None:
        """Store a pending /authorize request; prune expired MCP state."""
        ...

    def get_mcp_auth_request(self, handle_hash: str, now: datetime) -> McpAuthRequest | None: ...

    def rekey_mcp_auth_request(self, handle_hash: str, new_handle_hash: str, now: datetime) -> bool:
        """Single-use: replace a live request's handle, so the old one stops working."""
        ...

    def attach_mcp_challenge(self, handle_hash: str, challenge_id: UUID, now: datetime) -> bool:
        """Point a live pending request at the email challenge just started."""
        ...

    def complete_mcp_auth_request(
        self,
        handle_hash: str,
        session: McpSession,
        code_hash: str,
        now: datetime,
    ) -> bool:
        """Atomically consume the pending request and create the session holding its code.

        Exactly one concurrent completion of the same request can succeed.
        """
        ...

    def get_mcp_code(self, code_hash: str, now: datetime) -> McpSession | None:
        """Look up an unexpired, unredeemed authorization code without spending it."""
        ...

    def redeem_mcp_code(
        self,
        code_hash: str,
        access_hash: str,
        refresh_hash: str,
        access_expires_at: datetime,
        now: datetime,
    ) -> McpSession | None:
        """Single-use: clear the code and set the first token pair, or return None."""
        ...

    def get_mcp_session_by_access(
        self, access_hash: str, environment: str, now: datetime
    ) -> McpSession | None:
        """The live session whose unexpired access token this is, in this environment."""
        ...

    def find_mcp_refresh(
        self, refresh_hash: str, environment: str, now: datetime
    ) -> McpRefreshMatch | None:
        """Match a live session's current refresh token, or any token it has spent."""
        ...

    def rotate_mcp_refresh(
        self,
        session_id: UUID,
        refresh_hash: str,
        new_access_hash: str,
        new_refresh_hash: str,
        access_expires_at: datetime,
        now: datetime,
    ) -> McpSession | None:
        """Compare-and-set on the current refresh token; one concurrent rotation wins.

        The spent token is kept, with `now`, until the session ends.
        """
        ...

    def revoke_mcp_session(self, session_id: UUID) -> bool:
        """Delete one session, ending every token it issued."""
        ...

    def revoke_mcp_person_sessions(self, person_id: UUID) -> int:
        """Delete all of one person's sessions; return how many there were."""
        ...

    def is_ready(self) -> bool: ...
    def create_api_key(
        self, *, name: str, prefix: str, key_hash: str, scopes: list[str], actor: str
    ) -> ApiKey: ...
    def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None: ...
    def get_api_key_hash(self, prefix: str) -> str | None: ...
    def list_api_keys(self, *, active_only: bool = False) -> list[ApiKey]: ...
    def revoke_api_key(self, api_key_id: UUID, *, actor: str) -> ApiKey | None: ...
    def touch_api_key_last_used(self, api_key_id: UUID) -> None: ...
