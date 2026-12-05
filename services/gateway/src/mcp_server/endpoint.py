"""The MCP endpoint at /mcp, kept separate from the /v1 routers.

Mounted only when MCP_ENABLED is true; while off, /mcp does not exist and
answers 404. Bearer tokens are checked against the session store (see
oauth.py); a request without a live token for this resource and environment
gets 401. The sign-in routes (discovery, /authorize, /token, /revoke and the
login page) are mounted only when EMAIL_LOGIN_ENABLED is also true. See
docs/ARCHITECTURE.md#mcp-endpoint for why the official SDK is used and how it
mounts.
"""

from contextlib import AsyncExitStack, asynccontextmanager
import logging

from fastapi import FastAPI
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from pydantic import AnyHttpUrl
from starlette.types import Receive, Scope, Send

from src.api.deps import directory_for, get_directory, get_storage
from src.config import get_settings
from src.mcp_server import login
from src.mcp_server.oauth import MistyOAuthProvider, sign_in_routes

MCP_PATH = "/mcp"


def _build_server() -> MCPServer:
    # MCPServer's constructor calls logging.basicConfig, which under Uvicorn
    # (root logger has no handlers) adds a stderr handler and lowers the root
    # level to INFO. That turns on httpx's INFO request lines, which include
    # full upstream URLs such as the email-login directory lookup
    # /people/by-email/<address>. Restore the root logger so mounting MCP
    # never changes what the rest of the gateway logs.
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    try:
        # subscriptions=False: a stateless server sends no events, and the
        # default bus would advertise subscriptions and hold a
        # subscriptions/listen SSE stream open, like the GET stream in _handle.
        return MCPServer(name="misty", title="Misty", version="0.1.0", subscriptions=False)
    finally:
        root.setLevel(level)
        root.handlers[:] = handlers


@asynccontextmanager
async def _run_mcp(app: FastAPI):
    # The SDK's session manager can run only once, so each app lifespan builds a
    # fresh server. Stateless: the gateway keeps no MCP session between
    # requests, so a restart drops nothing. JSON responses: tool calls return
    # one result rather than an SSE stream. (The standalone GET stream is
    # refused in _handle; json_response does not turn it off.)
    server = _build_server()
    server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # The SDK otherwise enables localhost-only Host checks, which would
        # reject Railway's public hostname. /mcp authenticates with a bearer
        # token, never a cookie, so a rebinding page has no credential to ride.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    manager = server.session_manager
    async with manager.run():
        app.state.mcp_session_manager = manager
        try:
            yield
        finally:
            app.state.mcp_session_manager = None


async def _handle(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["method"] == "GET":
        # The SDK answers GET with an SSE stream for server-initiated messages
        # even when stateless. A stateless server never sends any, so that
        # stream would sit open forever, one idle connection per request. The
        # spec lets a server without that stream answer 405.
        response = JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Method Not Allowed"},
            },
            status_code=405,
            headers={"Allow": "POST"},
        )
        await response(scope, receive, send)
        return
    await scope["app"].state.mcp_session_manager.handle_request(scope, receive, send)


def build_provider(app: FastAPI) -> MistyOAuthProvider:
    # Resolved per call, honoring dependency overrides, so tests inject fakes
    # exactly as they do for the FastAPI routes.
    def storage():
        return app.dependency_overrides.get(get_storage, get_storage)()

    def directory():
        override = app.dependency_overrides.get(get_directory)
        return override() if override is not None else directory_for(app)

    return MistyOAuthProvider(get_settings(), storage=storage, directory=directory)


def mount_mcp(app: FastAPI) -> None:
    """Add /mcp (and sign-in, when email login is on) and run the MCP session manager."""
    provider = build_provider(app)
    sign_in = get_settings().email_login_enabled
    resource = AnyHttpUrl(provider.resource)
    # A plain ASGI endpoint (not a FastAPI route), so it accepts every HTTP method
    # the transport uses. The gateway's app-level middleware (audit log, per-IP
    # edge limit) still wraps it, because it sits inside the same app.
    endpoint = AuthenticationMiddleware(
        RequireAuthMiddleware(
            _handle,
            required_scopes=[],
            # Points agents at discovery, but only while sign-in is served.
            resource_metadata_url=build_resource_metadata_url(resource) if sign_in else None,
        ),
        backend=BearerAuthBackend(ProviderTokenVerifier(provider), resource_server_url=resource),
    )
    app.router.routes.append(Route(MCP_PATH, endpoint=endpoint, include_in_schema=False))
    if sign_in:
        app.router.routes.extend(sign_in_routes(provider))
        app.include_router(login.router)
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            state = await stack.enter_async_context(inner(app))
            await stack.enter_async_context(_run_mcp(app))
            yield state

    app.router.lifespan_context = lifespan
