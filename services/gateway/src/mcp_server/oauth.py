"""OAuth authorization server for MCP sign-in, built on the official SDK's handlers.

The SDK's handlers do the protocol work: request parsing, S256-only PKCE
verification, redirect checks and error formats. This module supplies the
provider they call, backed by the gateway's session store. Every code and
token is a random value of 32+ bytes, stored only as a SHA-256 hash; deleting
a session row ends its code and every token it issued.

Identity always comes from the session (set by the login page after #331's
email code is confirmed), never from the agent.
"""

from contextvars import ContextVar
from datetime import datetime, timedelta
from hashlib import sha256
import re
import secrets
from typing import Callable
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import AnyHttpUrl, AnyUrl, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
)
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    cors_middleware,
    create_auth_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    RequestBodyLimitMiddleware,
)
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)

from contracts.directory import DirectoryClient
from contracts.mcp import McpAuthRequest
from contracts.storage import StorageAdapter
from src import login_policy as policy
from src.api.routers.email_login import _eligible
from src.config import LOOPBACK_REDIRECT_HOSTS, Settings

# The app name #331's email login files MCP sign-ins under.
LOGIN_APP_NAME = policy.MCP_APP_NAME
LOGIN_PATH = "/mcp/login"
AUTH_REQUEST_TTL = policy.TTL
CODE_TTL = timedelta(seconds=60)
# base64url of a SHA-256 digest, unpadded (RFC 7636 §4.2).
S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
# Echoed back to the agent's callback, so bounded and limited to the
# printable ASCII RFC 6749 allows (which also keeps NUL out of the text column).
VALID_STATE = re.compile(r"[\x20-\x7e]{0,512}")

_audit_state: ContextVar[dict | None] = ContextVar("mcp_audit_state", default=None)


def token_hash(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def new_secret(prefix: str) -> str:
    # The prefix lets secret scanners recognize a leaked value.
    return prefix + secrets.token_urlsafe(32)


def audit(**fields) -> None:
    """Add fields to this request's audit line. Never pass tokens, codes or emails."""
    state = _audit_state.get()
    if state is not None:
        extra = state.get("audit_extra")
        state["audit_extra"] = {**(extra if isinstance(extra, dict) else {}), **fields}


class _AuditScope:
    """Expose the request's state dict to provider code, which never sees the request."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        reset = _audit_state.set(scope.setdefault("state", {}))
        try:
            await self.app(scope, receive, send)
        finally:
            _audit_state.reset(reset)


def redirect_allowed(requested: str, registered: list[str]) -> bool:
    """Exact match, except that a loopback redirect may use any port (RFC 8252 §7.3)."""
    target = urlsplit(requested)
    if target.scheme != "http" or target.hostname not in LOOPBACK_REDIRECT_HOSTS or target.fragment:
        return False
    try:
        target.port
    except ValueError:
        return False
    for entry in registered:
        allowed = urlsplit(entry)
        if (
            allowed.hostname == target.hostname
            and (allowed.path or "/") == (target.path or "/")
            and allowed.query == target.query
            and not target.username
            and not target.password
        ):
            return True
    return False


class MistyClient(OAuthClientInformationFull):
    """An allowlisted public client with pinned metadata."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        registered = [str(uri) for uri in self.redirect_uris or []]
        if redirect_uri is None or not redirect_allowed(str(redirect_uri), registered):
            raise InvalidRedirectUriError("redirect_uri is not registered for this client")
        return redirect_uri

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        # Tokens carry no scopes: access is the member's own, decided per request.
        return []


class MistyAuthorizationCode(AuthorizationCode):
    session_id: UUID
    session_expires_at: datetime


class MistyRefreshToken(RefreshToken):
    session_id: UUID
    person_id: UUID
    # When this token was rotated away; None while it is the session's current one.
    spent_at: datetime | None = None


def _timestamp(value: datetime) -> int:
    return int(value.timestamp())


class MistyOAuthProvider:
    """OAuthAuthorizationServerProvider over the gateway's session store."""

    def __init__(
        self,
        settings: Settings,
        *,
        storage: Callable[[], StorageAdapter],
        directory: Callable[[], DirectoryClient],
    ):
        self._settings = settings
        self._storage = storage
        self._directory = directory
        self.issuer = settings.gateway_public_url
        self.resource = f"{self.issuer}/mcp"
        self.environment = f"misty:{settings.gateway_env}"

    # --- clients -----------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        redirects = self._settings.mcp_allowed_clients.get(client_id)
        if redirects is None:
            return None
        return MistyClient(
            client_id=client_id,
            redirect_uris=[AnyUrl(uri) for uri in redirects],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("dynamic client registration is disabled")

    # --- authorization -----------------------------------------------------

    def is_this_resource(self, resource: str | None) -> bool:
        try:
            requested = str(AnyHttpUrl(resource or ""))
        except ValidationError:
            return False
        return requested.removesuffix("/") == str(AnyHttpUrl(self.resource)).removesuffix("/")

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not self.is_this_resource(params.resource):
            raise AuthorizeError("invalid_target", "resource must be this gateway's /mcp")
        # Checked before anything is stored: a bad challenge could never be
        # redeemed, and state is echoed back to the agent.
        if not S256_CHALLENGE.fullmatch(params.code_challenge):
            raise AuthorizeError("invalid_request", "code_challenge must be an S256 challenge")
        if params.state is not None and not VALID_STATE.fullmatch(params.state):
            # _AuthorizeState answers this first; kept so storage never sees one.
            raise AuthorizeError("invalid_request", "state is malformed")
        handle = secrets.token_urlsafe(32)
        now = policy.now()
        request = McpAuthRequest(
            id=uuid4(),
            client_id=client.client_id,
            redirect_uri=str(params.redirect_uri),
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            code_challenge=params.code_challenge,
            state=params.state,
            resource=self.resource,
            created_at=now,
            expires_at=now + AUTH_REQUEST_TTL,
        )
        await run_in_threadpool(
            self._storage().create_mcp_auth_request, request, token_hash(handle)
        )
        audit(mcp_event="authorize", client_id=client.client_id)
        return f"{self.issuer}{LOGIN_PATH}?request={handle}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> MistyAuthorizationCode | None:
        session = await run_in_threadpool(
            self._storage().get_mcp_code, token_hash(authorization_code), policy.now()
        )
        if (
            session is None
            or session.client_id != client.client_id
            or session.environment != self.environment
            or session.code_challenge is None
            or session.code_expires_at is None
            or session.redirect_uri is None
        ):
            return None
        return MistyAuthorizationCode(
            code=authorization_code,
            scopes=[],
            expires_at=session.code_expires_at.timestamp(),
            client_id=session.client_id,
            code_challenge=session.code_challenge,
            redirect_uri=AnyUrl(session.redirect_uri),
            redirect_uri_provided_explicitly=session.redirect_uri_provided_explicitly,
            resource=session.resource,
            subject=str(session.person_id),
            session_id=session.id,
            session_expires_at=session.expires_at,
        )

    def _access_expiry(self, now: datetime, session_expires_at: datetime) -> datetime:
        return min(
            now + timedelta(seconds=self._settings.mcp_access_token_ttl_seconds), session_expires_at
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: MistyAuthorizationCode
    ) -> OAuthToken:
        access, refresh = new_secret("mcp_at_"), new_secret("mcp_rt_")
        now = policy.now()
        access_expires_at = self._access_expiry(now, authorization_code.session_expires_at)
        session = await run_in_threadpool(
            self._storage().redeem_mcp_code,
            token_hash(authorization_code.code),
            token_hash(access),
            token_hash(refresh),
            access_expires_at,
            now,
        )
        if session is None:
            # Lost a race with another redemption of the same code.
            raise TokenError("invalid_grant", "authorization code does not exist")
        audit(mcp_event="token_issued", client_id=client.client_id, session_id=str(session.id))
        return self._token_response(access, refresh, access_expires_at, now)

    def _token_response(
        self, access: str, refresh: str, access_expires_at: datetime, now: datetime
    ) -> OAuthToken:
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=max(1, int((access_expires_at - now).total_seconds())),
            refresh_token=refresh,
        )

    # --- refresh -----------------------------------------------------------

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> MistyRefreshToken | None:
        match = await run_in_threadpool(
            self._storage().find_mcp_refresh,
            token_hash(refresh_token),
            self.environment,
            policy.now(),
        )
        if match is None or match.session.client_id != client.client_id:
            return None
        session = match.session
        return MistyRefreshToken(
            token=refresh_token,
            client_id=session.client_id,
            scopes=[],
            expires_at=_timestamp(session.expires_at),
            resource=session.resource,
            subject=str(session.person_id),
            session_id=session.id,
            person_id=session.person_id,
            spent_at=match.spent_at,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: MistyRefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        storage = self._storage()
        now = policy.now()
        session_id = str(refresh_token.session_id)
        if refresh_token.spent_at is not None:
            grace = timedelta(seconds=self._settings.mcp_refresh_grace_seconds)
            if now - refresh_token.spent_at <= grace:
                # Two windows refreshing at once: the loser gets an error but
                # the session survives, so it can read the winner's tokens.
                audit(mcp_event="refresh_race", client_id=client.client_id, session_id=session_id)
            else:
                # Any spent refresh token reused later is treated as stolen.
                await run_in_threadpool(storage.revoke_mcp_session, refresh_token.session_id)
                audit(
                    mcp_event="refresh_reuse_revoked",
                    client_id=client.client_id,
                    session_id=session_id,
                )
            raise TokenError("invalid_grant", "refresh token does not exist")

        # Membership is rechecked before rotating, so an outage (503) keeps the token usable.
        person = await run_in_threadpool(self._directory().get_person, str(refresh_token.person_id))
        if _eligible(person) != refresh_token.person_id:
            await run_in_threadpool(storage.revoke_mcp_session, refresh_token.session_id)
            audit(mcp_event="refresh_denied", client_id=client.client_id, session_id=session_id)
            raise TokenError("invalid_grant", "refresh token does not exist")

        access, refresh = new_secret("mcp_at_"), new_secret("mcp_rt_")
        session_expires_at = datetime.fromtimestamp(refresh_token.expires_at or 0, tz=now.tzinfo)
        access_expires_at = self._access_expiry(now, session_expires_at)
        session = await run_in_threadpool(
            storage.rotate_mcp_refresh,
            refresh_token.session_id,
            token_hash(refresh_token.token),
            token_hash(access),
            token_hash(refresh),
            access_expires_at,
            now,
        )
        if session is None:
            # A concurrent refresh rotated first; this is within the grace by definition.
            audit(mcp_event="refresh_race", client_id=client.client_id, session_id=session_id)
            raise TokenError("invalid_grant", "refresh token does not exist")
        audit(mcp_event="refresh", client_id=client.client_id, session_id=session_id)
        return self._token_response(access, refresh, access_expires_at, now)

    # --- access and revocation ---------------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        session = await run_in_threadpool(
            self._storage().get_mcp_session_by_access,
            token_hash(token),
            self.environment,
            policy.now(),
        )
        if session is None or session.access_expires_at is None:
            return None
        return AccessToken(
            token=token,
            client_id=session.client_id,
            scopes=[],
            expires_at=_timestamp(session.access_expires_at),
            resource=session.resource,
            subject=str(session.person_id),
            claims={
                "iss": self.issuer,
                "environment": session.environment,
                "session_id": str(session.id),
                "session_expires_at": _timestamp(session.expires_at),
            },
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, MistyRefreshToken):
            session_id = token.session_id
        else:
            session_id = UUID((token.claims or {})["session_id"])
        await run_in_threadpool(self._storage().revoke_mcp_session, session_id)
        audit(mcp_event="logout", client_id=token.client_id, session_id=str(session_id))


def authorization_server_metadata(provider: MistyOAuthProvider) -> OAuthMetadata:
    issuer = provider.issuer
    # Validated from strings so the issuer keeps its exact spelling (no added "/").
    return OAuthMetadata.model_validate(
        {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "revocation_endpoint": f"{issuer}/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            # Public clients only: PKCE, not a client secret, proves the caller.
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "client_id_metadata_document_supported": True,
        }
    )


class _RevocationHandler:
    """RFC 7009 revocation for public clients.

    The SDK's RevocationHandler declares `client_secret` as a required field,
    so a public client (which has no secret and sends none) always gets 400.
    This keeps its behavior otherwise: the client is identified first, an
    unknown or foreign token is answered 200 without revealing anything.
    """

    def __init__(self, provider: MistyOAuthProvider):
        self.provider = provider
        self.authenticator = ClientAuthenticator(provider)

    async def handle(self, request: Request) -> Response:
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        try:
            client = await self.authenticator.authenticate_request(request)
        except AuthenticationError:
            return JSONResponse({"error": "unauthorized_client"}, status_code=401, headers=headers)
        form = await request.form()
        token = form.get("token")
        if not isinstance(token, str) or not token:
            return JSONResponse({"error": "invalid_request"}, status_code=400, headers=headers)
        found = await self.provider.load_access_token(
            token
        ) or await self.provider.load_refresh_token(client, token)
        if found is not None and found.client_id == client.client_id:
            await self.provider.revoke_token(found)
        return Response(status_code=200, headers=headers)


async def _read_form(scope: Scope, receive: Receive):
    """Read the form once and return it with a receive that replays the body."""
    body = await Request(scope, receive).body()

    def replay() -> Receive:
        sent = False

        async def receive_again():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return receive_again

    try:
        form = await Request(scope, replay()).form()
    except Exception:
        # Unparseable: the SDK handler answers it in its own format.
        form = None
    return form, replay()


class _AuthorizeState:
    """Refuse a malformed `state` before the SDK's /authorize handler runs.

    The SDK echoes `state` into every error redirect, including the one for a
    rejected state, so a bad value is answered here directly, without a
    redirect and without repeating it.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["method"] == "POST":
            form, receive = await _read_form(scope, receive)
            states = form.getlist("state") if form is not None else []
        else:
            states = Request(scope).query_params.getlist("state")
        if any(not isinstance(s, str) or not VALID_STATE.fullmatch(s) for s in states):
            response = JSONResponse(
                {
                    "error": "invalid_request",
                    "error_description": "state must be at most 512 printable ASCII characters",
                },
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
            return await response(scope, receive, send)
        await self.app(scope, receive, send)


class _TokenTarget:
    """Refuse a token request naming any other resource (RFC 8707 §2.2).

    The SDK's token handler ignores the `resource` parameter, so this runs
    first: a mismatched target is answered before the code is spent or the
    refresh token rotated. Omitting `resource` keeps the session's own /mcp.
    """

    def __init__(self, app: ASGIApp, provider: MistyOAuthProvider):
        self.app = app
        self.provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        form, receive = await _read_form(scope, receive)
        targets = form.getlist("resource") if form is not None else []
        if any(
            not isinstance(target, str) or not self.provider.is_this_resource(target)
            for target in targets
        ):
            response = JSONResponse(
                {
                    "error": "invalid_target",
                    "error_description": "resource must be this gateway's /mcp",
                },
                status_code=400,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
            return await response(scope, receive, send)
        await self.app(scope, receive, send)


def sign_in_routes(provider: MistyOAuthProvider) -> list[Route]:
    """Discovery documents plus /authorize, /token and /revoke. No registration."""
    routes = create_auth_routes(
        provider,
        AnyHttpUrl(provider.issuer),
        client_registration_options=ClientRegistrationOptions(enabled=False),
        revocation_options=RevocationOptions(enabled=True),
    )
    metadata = MetadataHandler(authorization_server_metadata(provider))
    revocation = _RevocationHandler(provider)
    replacements = {
        "/.well-known/oauth-authorization-server": Route(
            "/.well-known/oauth-authorization-server",
            endpoint=cors_middleware(metadata.handle, ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
        ),
        "/revoke": Route(
            "/revoke",
            endpoint=RequestBodyLimitMiddleware(
                request_response(revocation.handle), DEFAULT_MAX_REQUEST_BODY_SIZE
            ),
            methods=["POST"],
        ),
    }
    routes = [replacements.get(route.path, route) for route in routes]
    # Each guard reads the body before the SDK does, so it gets its own body limit.
    guards = {"/authorize": _AuthorizeState, "/token": lambda app: _TokenTarget(app, provider)}
    routes = [
        Route(
            route.path,
            endpoint=RequestBodyLimitMiddleware(
                guards[route.path](route.app), DEFAULT_MAX_REQUEST_BODY_SIZE
            ),
            methods=route.methods,
        )
        if route.path in guards
        else route
        for route in routes
    ]
    # Built from strings, like the issuer above: the SDK helper would advertise
    # the authorization server as "<issuer>/", which strict clients reject.
    resource_metadata = ProtectedResourceMetadataHandler(
        ProtectedResourceMetadata.model_validate(
            {
                "resource": provider.resource,
                "authorization_servers": [provider.issuer],
                "resource_name": "Misty",
            }
        )
    )
    routes.append(
        Route(
            urlsplit(str(build_resource_metadata_url(AnyHttpUrl(provider.resource)))).path,
            endpoint=cors_middleware(resource_metadata.handle, ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
        )
    )
    return [
        Route(route.path, endpoint=_AuditScope(route.app), methods=route.methods)
        for route in routes
    ]
