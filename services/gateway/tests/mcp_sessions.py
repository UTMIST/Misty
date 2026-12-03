"""Mint real MCP sessions straight into a storage adapter, for tests of /mcp."""

from datetime import timedelta
from uuid import UUID, uuid4

from contracts.mcp import McpSession
from src import login_policy as policy
from src.mcp_server.oauth import new_secret, token_hash

RESOURCE = "http://localhost:8006/mcp"
CLIENT_ID = "https://claude.ai/oauth/claude-code-client-metadata"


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
    code, access, refresh = new_secret("mcp_ac_"), new_secret("mcp_at_"), new_secret("mcp_rt_")
    handle = new_secret("")
    from contracts.mcp import McpAuthRequest

    request = McpAuthRequest(
        id=uuid4(),
        client_id=CLIENT_ID,
        redirect_uri="http://localhost:3118/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="synthetic-challenge",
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
        code_challenge=request.code_challenge,
        code_expires_at=now + timedelta(seconds=60),
    )
    assert store.complete_mcp_auth_request(token_hash(handle), session, token_hash(code), now)
    redeemed = store.redeem_mcp_code(
        token_hash(code), token_hash(access), token_hash(refresh), now + access_ttl, now
    )
    assert redeemed is not None
    return access, refresh, redeemed
