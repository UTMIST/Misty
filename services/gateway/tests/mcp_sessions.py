"""Mint real MCP sessions straight into a storage adapter, for tests of /mcp."""

from datetime import timedelta
from uuid import UUID, uuid4

from contracts.mcp import McpAuthRequest, McpSession
from src import login_policy as policy
from src.mcp_server.oauth import new_secret, token_hash

RESOURCE = "http://localhost:8006/mcp"
CLIENT_ID = "https://claude.ai/oauth/claude-code-client-metadata"


def issue_code(
    store,
    person_id: UUID | None = None,
    *,
    environment: str = "misty:local",
    resource: str = RESOURCE,
    redirect_uri: str = "http://localhost:3118/callback",
    code_challenge: str = "synthetic-challenge",
) -> str:
    """Complete a sign-in as the login page would and return its authorization code."""
    now = policy.now()
    code, handle = new_secret("mcp_ac_"), new_secret("")
    request = McpAuthRequest(
        id=uuid4(),
        client_id=CLIENT_ID,
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=True,
        code_challenge=code_challenge,
        resource=resource,
        created_at=now,
        expires_at=now + timedelta(minutes=10),
    )
    store.create_mcp_auth_request(request, token_hash(handle))
    session = McpSession(
        id=uuid4(),
        person_id=person_id or uuid4(),
        client_id=CLIENT_ID,
        environment=environment,
        resource=resource,
        created_at=now,
        expires_at=now + timedelta(days=30),
        redirect_uri=request.redirect_uri,
        redirect_uri_provided_explicitly=True,
        code_challenge=request.code_challenge,
        code_expires_at=now + timedelta(seconds=60),
    )
    assert store.complete_mcp_auth_request(token_hash(handle), session, token_hash(code), now)
    return code


def issue_tokens(
    store,
    person_id: UUID | None = None,
    *,
    environment: str = "misty:local",
    resource: str = RESOURCE,
    access_ttl: timedelta = timedelta(hours=1),
) -> tuple[str, str, McpSession]:
    """Create a signed-in session and return (access token, refresh token, session)."""
    now = policy.now()
    code = issue_code(store, person_id, environment=environment, resource=resource)
    access, refresh = new_secret("mcp_at_"), new_secret("mcp_rt_")
    redeemed = store.redeem_mcp_code(
        token_hash(code), token_hash(access), token_hash(refresh), now + access_ttl, now
    )
    assert redeemed is not None
    return access, refresh, redeemed
