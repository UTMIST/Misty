"""The MCP endpoint at /mcp, kept separate from the /v1 routers.

Mounted only when MCP_ENABLED is true; while off, /mcp does not exist and
answers 404. Bearer tokens are checked against the session store (see
oauth.py) and the directory (members.py); a request without a live token for
this resource and environment, or from someone no longer a member, gets 401.
The tools are in tools.py. The sign-in routes (discovery, /authorize, /token,
/revoke and the login page) are mounted only when EMAIL_LOGIN_ENABLED is also
true. See
docs/ARCHITECTURE.md#mcp-endpoint for why the official SDK is used and how it
mounts.
"""

from contextlib import AsyncExitStack, asynccontextmanager
import logging

from fastapi import FastAPI
import anyio
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    RequestBodyLimitMiddleware,
    TransportSecuritySettings,
)
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from pydantic import AnyHttpUrl
from starlette.types import Message, Receive, Scope, Send

from src.api.deps import directory_for, get_directory, get_storage
from src.config import get_settings
from src.mcp_server import login
from src.mcp_server.limits import MemberLimits
from src.mcp_server.members import MemberTokenVerifier, on_auth_error
from src.mcp_server.oauth import MistyOAuthProvider, _AuditScope, audit, sign_in_routes
from src.mcp_server.tools import register_tools

MCP_PATH = "/mcp"


def _build_server(app: FastAPI) -> MCPServer:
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
        server = MCPServer(name="misty", title="Misty", version="0.1.0", subscriptions=False)
    finally:
        root.setLevel(level)
        root.handlers[:] = handlers
    register_tools(server, app)
    return server


@asynccontextmanager
async def _run_mcp(app: FastAPI):
    # The SDK's session manager can run only once, so each app lifespan builds a
    # fresh server. Stateless: the gateway keeps no MCP session between
    # requests, so a restart drops nothing. JSON responses: tool calls return
    # one result rather than an SSE stream. (The standalone GET stream is
    # refused in _handle; json_response does not turn it off.)
    server = _build_server(app)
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
    # The size limit is the SDK's own, applied first so _until_disconnect never
    # buffers more than it allows.
    await RequestBodyLimitMiddleware(_until_disconnect, DEFAULT_MAX_REQUEST_BODY_SIZE)(
        scope, receive, send
    )


# Logged for a request the client abandoned; nothing reaches the client.
CLIENT_CLOSED = 499


async def _until_disconnect(scope: Scope, receive: Receive, send: Send) -> None:
    """Run the request, cancelling it if the client closes the connection.

    A stateless server can't act on notifications/cancelled (it arrives as a
    separate request with no session to find the call in), and the SDK doesn't
    watch for disconnects on a JSON response. So an agent cancelling a tool
    call (or giving up on it) is seen here as the connection closing, which
    cancels the call and with it the wait on documentation-system. Work already
    started there may still finish.
    """
    # The body is already buffered (RequestBodyLimitMiddleware), so this only
    # replays it; once it is read, the next message can only be the disconnect.
    body: list[Message] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            await _client_closed(send)  # gone before the request was even read
            return
        body.append(message)
        if not message.get("more_body", False):
            break

    async def replay() -> Message:
        if body:
            return body.pop(0)
        await anyio.sleep_forever()  # the SDK reads only the body; the watcher has the rest
        raise AssertionError("unreachable")

    started = False

    async def tracked_send(message: Message) -> None:
        nonlocal started
        started = started or message["type"] == "http.response.start"
        await send(message)

    disconnected = False
    async with anyio.create_task_group() as group:

        async def watch() -> None:
            nonlocal disconnected
            while (await receive())["type"] != "http.disconnect":
                pass
            disconnected = True
            group.cancel_scope.cancel()

        group.start_soon(watch)
        await scope["app"].state.mcp_session_manager.handle_request(scope, replay, tracked_send)
        group.cancel_scope.cancel()
    if disconnected and not started:
        await _client_closed(send)


async def _client_closed(send: Send) -> None:
    # The app's middleware expects a response; the client never sees it.
    audit(mcp_event="client_closed")
    await send({"type": "http.response.start", "status": CLIENT_CLOSED, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def build_provider(app: FastAPI) -> MistyOAuthProvider:
    # Resolved per call, honoring dependency overrides, so tests inject fakes
    # exactly as they do for the FastAPI routes.
    def storage():
        return app.dependency_overrides.get(get_storage, get_storage)()

    def directory():
        override = app.dependency_overrides.get(get_directory)
        return override() if override is not None else directory_for(app)

    return MistyOAuthProvider(get_settings(), storage=storage, directory=directory)


def build_verifier(app: FastAPI, provider: MistyOAuthProvider) -> MemberTokenVerifier:
    def storage():
        return app.dependency_overrides.get(get_storage, get_storage)()

    def directory():
        override = app.dependency_overrides.get(get_directory)
        return override() if override is not None else directory_for(app)

    return MemberTokenVerifier(provider, storage=storage, directory=directory)


def mount_mcp(app: FastAPI) -> None:
    """Add /mcp (and sign-in, when email login is on) and run the MCP session manager."""
    provider = build_provider(app)
    sign_in = get_settings().email_login_enabled
    resource = AnyHttpUrl(provider.resource)
    app.state.mcp_verifier = build_verifier(app, provider)
    app.state.mcp_limits = MemberLimits()
    # A plain ASGI endpoint (not a FastAPI route), so it accepts every HTTP method
    # the transport uses. The gateway's app-level middleware (audit log, per-IP
    # edge limit) still wraps it, because it sits inside the same app.
    endpoint = _AuditScope(
        AuthenticationMiddleware(
            RequireAuthMiddleware(
                # Makes the verified token available to tools (get_access_token).
                AuthContextMiddleware(_handle),
                required_scopes=[],
                # Points agents at discovery, but only while sign-in is served.
                resource_metadata_url=build_resource_metadata_url(resource) if sign_in else None,
            ),
            backend=BearerAuthBackend(app.state.mcp_verifier, resource_server_url=resource),
            on_error=on_auth_error,
        )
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
