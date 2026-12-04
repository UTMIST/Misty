from datetime import datetime, timedelta, timezone
from threading import Lock
from uuid import UUID, uuid4

from contracts.types import ApiKey
from contracts.login import LoginChallenge
from contracts.mcp import McpAuthRequest, McpRefreshMatch, McpSession
from src import login_policy as policy


def _now() -> datetime:
    return datetime.now(timezone.utc)


class InMemoryStorageAdapter:
    """In-process adapter for tests. Not persistent, not thread-safe."""

    def __init__(self) -> None:
        self._login_lock = Lock()
        self._logins: dict[UUID, LoginChallenge] = {}
        self._limits: dict[str, tuple[int, datetime]] = {}
        self._api_keys: dict[UUID, ApiKey] = {}
        self._hashes: dict[UUID, str] = {}
        self._mcp_lock = Lock()
        self._mcp_requests: dict[str, McpAuthRequest] = {}
        # session id -> (session, {"code": .., "access": .., "refresh": ..})
        self._mcp_sessions: dict[UUID, tuple[McpSession, dict[str, str | None]]] = {}
        # spent refresh hash -> (session id, spent at); dropped with its session.
        self._mcp_spent: dict[str, tuple[UUID, datetime]] = {}

    def _spend(self, limits: list[policy.Limit], now: datetime) -> bool:
        for key, maximum, _ in limits:
            count, expires = self._limits.get(key, (0, now))
            if expires > now and count >= maximum:
                return False
        for key, _, seconds in limits:
            count, expires = self._limits.get(key, (0, now))
            if expires <= now:
                count, expires = 0, now + timedelta(seconds=seconds)
            self._limits[key] = (count + 1, expires)
        return True

    def allow_login_request(self, owner, operation, client_ip, now, *, status_limit=600):
        with self._login_lock:
            self._logins = {k: v for k, v in self._logins.items() if v.expires_at > now}
            self._limits = {k: v for k, v in self._limits.items() if v[1] > now}
            return self._spend(
                policy.request_limits(owner, operation, client_ip, status_limit=status_limit), now
            )

    def reserve_login(self, challenge: LoginChallenge) -> bool:
        with self._login_lock:
            if not self._spend(policy.send_limits(challenge.email), challenge.created_at):
                return False
            self._logins[challenge.id] = challenge.model_copy()
            return True

    def activate_login(self, challenge_id, person_id, now):
        with self._login_lock:
            item = self._logins.get(challenge_id)
            if item is None or item.expires_at <= now or item.redeemed:
                return False
            self._logins[challenge_id] = item.model_copy(update={"person_id": person_id})
            return True

    def admit_login_attempt(self, challenge_id, owner, now):
        with self._login_lock:
            item = self._logins.get(challenge_id)
            if (
                item is None
                or item.owner != owner
                or item.expires_at <= now
                or item.redeemed
                or item.attempts >= policy.MAX_ATTEMPTS
            ):
                return None
            item = item.model_copy(update={"attempts": item.attempts + 1})
            self._logins[challenge_id] = item
            return item.model_copy()

    def redeem_login(self, challenge_id, owner, now):
        with self._login_lock:
            item = self._logins.get(challenge_id)
            if (
                item is None
                or item.owner != owner
                or item.expires_at <= now
                or item.redeemed
                or item.person_id is None
            ):
                return False
            self._logins[challenge_id] = item.model_copy(update={"redeemed": True})
            return True

    # --- MCP sign-in -------------------------------------------------------

    def _mcp_find(self, field: str, value: str) -> tuple[McpSession, dict] | None:
        return next((item for item in self._mcp_sessions.values() if item[1][field] == value), None)

    def create_mcp_auth_request(self, request: McpAuthRequest, handle_hash: str) -> None:
        now = request.created_at
        with self._mcp_lock:
            self._mcp_requests = {k: v for k, v in self._mcp_requests.items() if v.expires_at > now}
            self._mcp_sessions = {
                k: (s, h)
                for k, (s, h) in self._mcp_sessions.items()
                if s.expires_at > now
                and not (h["access"] is None and (s.code_expires_at or now) <= now)
            }
            self._mcp_drop_orphans()
            self._mcp_requests[handle_hash] = request.model_copy()

    def _mcp_drop_orphans(self) -> None:
        # Postgres cascades this from the session row.
        self._mcp_spent = {k: v for k, v in self._mcp_spent.items() if v[0] in self._mcp_sessions}

    def get_mcp_auth_request(self, handle_hash, now):
        with self._mcp_lock:
            item = self._mcp_requests.get(handle_hash)
            return item.model_copy() if item is not None and item.expires_at > now else None

    def rekey_mcp_auth_request(self, handle_hash, new_handle_hash, now):
        with self._mcp_lock:
            item = self._mcp_requests.get(handle_hash)
            if item is None or item.expires_at <= now:
                return False
            del self._mcp_requests[handle_hash]
            self._mcp_requests[new_handle_hash] = item
            return True

    def attach_mcp_challenge(self, handle_hash, challenge_id, now):
        with self._mcp_lock:
            item = self._mcp_requests.get(handle_hash)
            if item is None or item.expires_at <= now:
                return False
            self._mcp_requests[handle_hash] = item.model_copy(update={"challenge_id": challenge_id})
            return True

    def complete_mcp_auth_request(self, handle_hash, session, code_hash, now):
        with self._mcp_lock:
            item = self._mcp_requests.get(handle_hash)
            if item is None or item.expires_at <= now:
                return False
            del self._mcp_requests[handle_hash]
            hashes = {"code": code_hash, "access": None, "refresh": None}
            self._mcp_sessions[session.id] = (session.model_copy(), hashes)
            return True

    def get_mcp_code(self, code_hash, now):
        with self._mcp_lock:
            found = self._mcp_find("code", code_hash)
            if found is None:
                return None
            session, _ = found
            if session.code_expires_at is None or session.code_expires_at <= now:
                return None
            return session.model_copy()

    def redeem_mcp_code(self, code_hash, access_hash, refresh_hash, access_expires_at, now):
        with self._mcp_lock:
            found = self._mcp_find("code", code_hash)
            if found is None:
                return None
            session, hashes = found
            if session.code_expires_at is None or session.code_expires_at <= now:
                return None
            session = session.model_copy(
                update={
                    "code_challenge": None,
                    "code_expires_at": None,
                    "access_expires_at": access_expires_at,
                }
            )
            hashes = {**hashes, "code": None, "access": access_hash, "refresh": refresh_hash}
            self._mcp_sessions[session.id] = (session, hashes)
            return session.model_copy()

    def get_mcp_session_by_access(self, access_hash, environment, now):
        with self._mcp_lock:
            found = self._mcp_find("access", access_hash)
            if found is None:
                return None
            session, _ = found
            if (
                session.environment != environment
                or session.expires_at <= now
                or session.access_expires_at is None
                or session.access_expires_at <= now
            ):
                return None
            return session.model_copy()

    def find_mcp_refresh(self, refresh_hash, environment, now):
        with self._mcp_lock:
            spent_at = None
            found = self._mcp_find("refresh", refresh_hash)
            if found is None and refresh_hash in self._mcp_spent:
                session_id, spent_at = self._mcp_spent[refresh_hash]
                found = self._mcp_sessions.get(session_id)
            if found is None:
                return None
            session, _ = found
            if session.environment != environment or session.expires_at <= now:
                return None
            return McpRefreshMatch(session=session.model_copy(), spent_at=spent_at)

    def rotate_mcp_refresh(
        self, session_id, refresh_hash, new_access_hash, new_refresh_hash, access_expires_at, now
    ):
        with self._mcp_lock:
            found = self._mcp_sessions.get(session_id)
            if found is None:
                return None
            session, hashes = found
            if hashes["refresh"] != refresh_hash or session.expires_at <= now:
                return None
            session = session.model_copy(update={"access_expires_at": access_expires_at})
            hashes = {**hashes, "access": new_access_hash, "refresh": new_refresh_hash}
            self._mcp_sessions[session_id] = (session, hashes)
            self._mcp_spent[refresh_hash] = (session_id, now)
            return session.model_copy()

    def revoke_mcp_session(self, session_id):
        with self._mcp_lock:
            removed = self._mcp_sessions.pop(session_id, None) is not None
            self._mcp_drop_orphans()
            return removed

    def revoke_mcp_person_sessions(self, person_id):
        with self._mcp_lock:
            doomed = [k for k, (s, _) in self._mcp_sessions.items() if s.person_id == person_id]
            for key in doomed:
                del self._mcp_sessions[key]
            self._mcp_drop_orphans()
            return len(doomed)

    def is_ready(self) -> bool:
        return True

    def create_api_key(
        self, *, name: str, prefix: str, key_hash: str, scopes: list[str], actor: str
    ) -> ApiKey:
        if any(k.name == name for k in self._api_keys.values()):
            raise ValueError(f"api key name already exists: {name}")
        if any(k.prefix == prefix for k in self._api_keys.values()):
            raise ValueError(f"api key prefix already exists: {prefix}")
        now = _now()
        key = ApiKey(
            id=uuid4(),
            name=name,
            prefix=prefix,
            scopes=list(scopes),
            active=True,
            created_at=now,
            updated_at=now,
            created_by=actor,
            updated_by=actor,
        )
        self._api_keys[key.id] = key
        self._hashes[key.id] = key_hash
        return key

    def _by_prefix(self, prefix: str) -> ApiKey | None:
        return next((k for k in self._api_keys.values() if k.prefix == prefix), None)

    def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        return self._by_prefix(prefix)

    def get_api_key_hash(self, prefix: str) -> str | None:
        row = self._by_prefix(prefix)
        return self._hashes.get(row.id) if row and row.active and row.revoked_at is None else None

    def list_api_keys(self, *, active_only: bool = False) -> list[ApiKey]:
        keys = list(self._api_keys.values())
        if active_only:
            keys = [k for k in keys if k.active and k.revoked_at is None]
        return keys

    def revoke_api_key(self, api_key_id: UUID, *, actor: str) -> ApiKey | None:
        key = self._api_keys.get(api_key_id)
        if key is None:
            return None
        if key.revoked_at is not None:
            return key
        now = _now()
        updated = key.model_copy(
            update={"active": False, "revoked_at": now, "updated_at": now, "updated_by": actor}
        )
        self._api_keys[api_key_id] = updated
        return updated

    def touch_api_key_last_used(self, api_key_id: UUID) -> None:
        key = self._api_keys.get(api_key_id)
        if key is not None:
            self._api_keys[api_key_id] = key.model_copy(update={"last_used_at": _now()})
