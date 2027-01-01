"""Bearer-token verification for /mcp: a live session *and* a current member.

The session store says whom a token was issued to; the directory says whether
that person is still an active member. Both are checked before any tool runs,
so a member removed from the directory loses tool access within MEMBER_TTL_S
rather than when their access token expires.

This wraps the provider's `load_access_token` instead of changing it, because
the sign-in routes (`/revoke` in particular) also load access tokens and must
still find a removed member's session in order to end it.
"""

from collections import OrderedDict
import time
from threading import Lock
from typing import Callable
from uuid import UUID

from mcp.server.auth.provider import AccessToken, TokenVerifier
from starlette.authentication import AuthenticationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, PlainTextResponse, Response

from contracts.directory import DirectoryClient, DirectoryUnavailable
from contracts.storage import StorageAdapter
from src.api.routers.email_login import _eligible
from src.mcp_server.oauth import MistyOAuthProvider, audit

# How long a confirmed membership is trusted before the directory is asked again.
MEMBER_TTL_S = 60.0
# Seconds an agent is told to wait when the directory can't be reached.
UNAVAILABLE_RETRY_S = 5


class MembershipUnavailable(AuthenticationError):
    """The directory could not say whether the token's person is a member."""


class MemberCache:
    """Recently confirmed members: person id -> primary email, for MEMBER_TTL_S.

    Only confirmations are cached, so a reactivated member is let back in on
    their next sign-in without waiting. Bounded like FixedWindowCounter, and
    keyed only by person ids taken from live sessions, never by caller input.
    """

    def __init__(self, ttl_s: float = MEMBER_TTL_S, capacity: int = 8192) -> None:
        self._ttl = ttl_s
        self._capacity = capacity
        self._entries: OrderedDict[UUID, tuple[str, float]] = OrderedDict()
        self._lock = Lock()

    def get(self, person_id: UUID, now: float | None = None) -> str | None:
        now = time.monotonic() if now is None else now
        with self._lock:
            entry = self._entries.get(person_id)
            if entry is None:
                return None
            email, confirmed_at = entry
            if now - confirmed_at >= self._ttl:
                del self._entries[person_id]
                return None
            return email

    def put(self, person_id: UUID, email: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._entries.pop(person_id, None)
            while len(self._entries) >= self._capacity:
                self._entries.popitem(last=False)
            self._entries[person_id] = (email, now)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


class MemberTokenVerifier(TokenVerifier):
    """A token is valid on /mcp only while its session lives and its person is a member.

    On success the returned AccessToken carries the member's primary email in
    `claims["email"]` (for `whoami`). A person the directory no longer lists as
    an active member gets None, so a 401, and their session is revoked: the
    refresh token would be refused anyway, and the agent must sign in again.
    """

    def __init__(
        self,
        provider: MistyOAuthProvider,
        *,
        storage: Callable[[], StorageAdapter],
        directory: Callable[[], DirectoryClient],
        cache: MemberCache | None = None,
    ) -> None:
        self._provider = provider
        self._storage = storage
        self._directory = directory
        self.cache = cache or MemberCache()

    async def verify_token(self, token: str) -> AccessToken | None:
        access = await self._provider.load_access_token(token)
        if access is None:
            return None
        person_id = UUID(access.subject)
        email = self.cache.get(person_id)
        if email is None:
            email = await self._confirm(person_id)
            if email is None:
                session_id = (access.claims or {})["session_id"]
                await run_in_threadpool(self._storage().revoke_mcp_session, UUID(session_id))
                audit(
                    mcp_event="member_inactive", client_id=access.client_id, session_id=session_id
                )
                return None
            self.cache.put(person_id, email)
        return access.model_copy(update={"claims": {**(access.claims or {}), "email": email}})

    async def _confirm(self, person_id: UUID) -> str | None:
        try:
            person = await run_in_threadpool(self._directory().get_person, str(person_id))
            # _eligible raises DirectoryUnavailable for a malformed person.
            if _eligible(person) != person_id:
                return None
        except DirectoryUnavailable:
            raise MembershipUnavailable("directory unavailable") from None
        return person["primary_email"]


def on_auth_error(conn: HTTPConnection, exc: AuthenticationError) -> Response:
    """AuthenticationMiddleware's error response for /mcp.

    A directory outage is not a bad token: answering 401 would send every
    agent back through sign-in. It gets a retryable 503 instead.
    """
    if isinstance(exc, MembershipUnavailable):
        audit(mcp_event="member_check_unavailable")
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32603, "message": "unavailable: try again shortly"},
            },
            status_code=503,
            headers={"Retry-After": str(UNAVAILABLE_RETRY_S)},
        )
    # Starlette's default for any other AuthenticationError.
    return PlainTextResponse(str(exc), status_code=400)
