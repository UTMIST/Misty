"""MCP sign-in end to end: /authorize → login page → /token → /mcp, against fakes."""

import asyncio
import base64
from datetime import timedelta
import hashlib
import json
import logging
import re
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from fastapi.testclient import TestClient
from mcp.server.auth.provider import AuthorizationParams, AuthorizeError
from pydantic import AnyUrl
import pytest

from src import cli
from src import login_policy as policy
from src.api import deps
from src.api.app import create_app
from src.api.hashing import generate_key
from src.config import CLAUDE_CODE_CLIENT_ID, LOOPBACK_REDIRECT_HOSTS, Settings, get_settings
from src.api.middleware import RedactSecretQueries
from src.mcp_server.login import COOKIE, CSP
from src.mcp_server.oauth import MistyOAuthProvider, token_hash
from src.storage.in_memory import InMemoryStorageAdapter
from test_email_login import EMAIL, PERSON_ID, Directory, Verification

ORIGIN = "https://testserver"
RESOURCE = f"{ORIGIN}/mcp"
REDIRECT = "http://127.0.0.1:43123/callback"
VERIFIER = "synthetic-verifier-" + "x" * 40
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
)
SAME_ORIGIN = {"Origin": ORIGIN}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


class Clock:
    """Stands in for login_policy.now, which all sign-in state is timed by."""

    def __init__(self):
        self.now = policy.now()

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


class Env:
    def __init__(self, client, store, directory, verification, compute_key, clock):
        self.clock = clock
        self.client = client
        self.store = store
        self.directory = directory
        self.verification = verification
        self.compute_key = compute_key


def _build(monkeypatch, *, email_login=True, grace=10):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("GATEWAY_ENV", "local")
    monkeypatch.setenv("MCP_ENABLED", "true")
    monkeypatch.setenv("EMAIL_LOGIN_ENABLED", "true" if email_login else "false")
    monkeypatch.setenv("GATEWAY_PUBLIC_URL", ORIGIN)
    monkeypatch.setenv("MCP_REFRESH_GRACE_SECONDS", str(grace))
    get_settings.cache_clear()
    store, directory, verification = InMemoryStorageAdapter(), Directory(), Verification()
    token, prefix, key_hash = generate_key()
    store.create_api_key(
        name="compute", prefix=prefix, key_hash=key_hash, scopes=["auth:email"], actor="test"
    )
    app = create_app()
    app.dependency_overrides[deps.get_storage] = lambda: store
    app.dependency_overrides[deps.get_directory] = lambda: directory
    app.dependency_overrides[deps.get_verification] = lambda: verification
    return app, store, directory, verification, token


@pytest.fixture
def env(monkeypatch):
    app, store, directory, verification, key = _build(monkeypatch)
    clock = Clock()
    monkeypatch.setattr(policy, "now", clock)
    with TestClient(
        app, base_url=ORIGIN, client=("192.0.2.10", 50000), follow_redirects=False
    ) as client:
        yield Env(client, store, directory, verification, key, clock)
    get_settings.cache_clear()


def authorize_params(**overrides) -> dict:
    params = {
        "response_type": "code",
        "client_id": CLAUDE_CODE_CLIENT_ID,
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "agent-state",
        "resource": RESOURCE,
        **overrides,
    }
    return {k: v for k, v in params.items() if v is not None}


def authorize(client, **overrides):
    return client.get("/authorize", params=authorize_params(**overrides))


def open_login_page(client, **overrides):
    response = authorize(client, **overrides)
    assert response.status_code == 302, response.text
    login = response.headers["location"]
    assert login.startswith(f"{ORIGIN}/mcp/login?request=")
    landing = client.get(login)
    # The handle leaves the address bar and moves into a cookie.
    assert landing.status_code == 303
    assert landing.headers["location"] == "/mcp/login"
    assert COOKIE in landing.headers["set-cookie"]
    for flag in ("Secure", "HttpOnly", "SameSite=lax"):
        assert flag.lower() in landing.headers["set-cookie"].lower()
    page = client.get("/mcp/login")
    assert page.status_code == 200
    assert 'name="email"' in page.text
    return page


def shown_for(client) -> str:
    """The sign-in the page currently shown in this browser belongs to."""
    found = re.search(r'name="request" value="([^"]+)"', client.get("/mcp/login").text)
    return found.group(1) if found else ""


def submit_email(client, email=EMAIL, bound_to=None):
    data = {"email": email, "request": shown_for(client) if bound_to is None else bound_to}
    return client.post("/mcp/login/email", data=data, headers=SAME_ORIGIN)


def submit_code(client, code="123456", bound_to=None):
    data = {"code": code, "request": shown_for(client) if bound_to is None else bound_to}
    return client.post("/mcp/login/code", data=data, headers=SAME_ORIGIN)


def sign_in(client, **overrides) -> str:
    """Run the browser half and return the authorization code sent to the agent."""
    open_login_page(client, **overrides)
    assert submit_email(client).status_code == 303
    callback = submit_code(client)
    assert callback.status_code == 303, callback.text
    target = urlsplit(callback.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == overrides.get(
        "redirect_uri", REDIRECT
    )
    query = parse_qs(target.query)
    assert query["state"] == ["agent-state"]
    return query["code"][0]


def exchange(client, code, verifier=VERIFIER, redirect_uri=REDIRECT, **extra):
    return client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": CLAUDE_CODE_CLIENT_ID,
            "code_verifier": verifier,
            **extra,
        },
    )


def refresh(client, token, **extra):
    return client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": token,
            "client_id": CLAUDE_CODE_CLIENT_ID,
            **extra,
        },
    )


def tokens(env_or_client) -> dict:
    client = env_or_client.client if isinstance(env_or_client, Env) else env_or_client
    response = exchange(client, sign_in(client))
    assert response.status_code == 200, response.text
    return response.json()


def mcp_status(client, access) -> int:
    return client.post(
        "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": f"Bearer {access}"}
    ).status_code


# --- discovery --------------------------------------------------------------


def test_discovery_documents_name_this_gateway(env):
    resource = env.client.get("/.well-known/oauth-protected-resource/mcp")
    assert resource.status_code == 200
    assert resource.json()["resource"] == RESOURCE
    assert resource.json()["authorization_servers"] == [ORIGIN]
    server = env.client.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == ORIGIN
    assert server["authorization_endpoint"] == f"{ORIGIN}/authorize"
    assert server["token_endpoint"] == f"{ORIGIN}/token"
    assert server["revocation_endpoint"] == f"{ORIGIN}/revoke"
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    assert server["client_id_metadata_document_supported"] is True
    assert "registration_endpoint" not in server
    assert env.client.post("/register", json={}).status_code == 404


def test_unauthenticated_mcp_points_agents_at_discovery(env):
    response = env.client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == 401
    assert (
        f'resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp"'
        in response.headers["www-authenticate"]
    )


@pytest.mark.parametrize(
    "path",
    [
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/authorize",
        "/token",
        "/revoke",
        "/mcp/login",
    ],
)
def test_sign_in_is_absent_while_email_login_is_off(monkeypatch, path):
    app, *_ = _build(monkeypatch, email_login=False)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get(path).status_code == 404
        response = client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
        assert response.status_code == 401
        assert "resource_metadata" not in response.headers["www-authenticate"]
    get_settings.cache_clear()


# --- the whole sign-in ------------------------------------------------------


def test_member_signs_in_and_calls_mcp(env):
    issued = tokens(env)
    assert issued["token_type"] == "Bearer"
    assert issued["access_token"].startswith("mcp_at_")
    assert issued["refresh_token"].startswith("mcp_rt_")
    assert 3590 <= issued["expires_in"] <= 3600
    assert mcp_status(env.client, issued["access_token"]) == 200
    # The session is the member's, in this environment, for this resource.
    session = env.store.get_mcp_session_by_access(
        token_hash(issued["access_token"]), "misty:local", policy.now()
    )
    assert session.person_id == UUID(PERSON_ID)
    assert session.resource == RESOURCE
    assert session.expires_at - session.created_at == timedelta(days=30)
    # Mail went to the member under app "mcp", via #331's verification subject.
    assert list(env.verification.sent.values()) == [EMAIL]


def test_token_response_is_not_cached(env):
    response = exchange(env.client, sign_in(env.client))
    assert response.headers["cache-control"] == "no-store"


def test_any_loopback_port_is_accepted(env):
    for port in (3118, 61234):
        env.clock.advance(seconds=61)  # #331 sends one code per mailbox per minute
        redirect = f"http://localhost:{port}/callback"
        code = sign_in(env.client, redirect_uri=redirect)
        assert exchange(env.client, code, redirect_uri=redirect).status_code == 200


def test_non_member_sees_the_same_page_and_gets_no_code(env):
    open_login_page(env.client)
    member = submit_email(env.client)
    env.client.cookies.clear()
    open_login_page(env.client)
    stranger = submit_email(env.client, "stranger@example.com")
    assert (stranger.status_code, stranger.headers["location"]) == (
        member.status_code,
        member.headers["location"],
    )
    assert "Check your email" in env.client.get("/mcp/login").text
    assert "stranger@example.com" not in env.verification.sent.values()
    response = submit_code(env.client)
    assert response.status_code == 400
    assert "wrong or has expired" in response.text
    assert "location" not in response.headers


def test_wrong_code_then_right_code(env):
    open_login_page(env.client)
    submit_email(env.client)
    assert submit_code(env.client, "000000").status_code == 400
    assert submit_code(env.client, "12345x").status_code == 400  # malformed: no guess spent
    assert submit_code(env.client).status_code == 303


def test_former_member_cannot_finish_signing_in(env):
    open_login_page(env.client)
    submit_email(env.client)
    env.directory.person["active"] = False
    assert submit_code(env.client).status_code == 400


def test_expired_authorization_code_is_refused(env):
    code = sign_in(env.client)
    env.clock.advance(seconds=61)
    response = exchange(env.client, code)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_authorization_code_works_once(env):
    code = sign_in(env.client)
    assert exchange(env.client, code).status_code == 200
    again = exchange(env.client, code)
    assert again.status_code == 400
    assert again.json()["error"] == "invalid_grant"


def test_wrong_pkce_verifier_is_refused(env):
    code = sign_in(env.client)
    response = exchange(env.client, code, verifier="not-the-verifier-" + "y" * 40)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_redirect_uri_must_match_at_the_token_endpoint(env):
    code = sign_in(env.client)
    response = exchange(env.client, code, redirect_uri="http://127.0.0.1:9/callback")
    assert response.status_code == 400


# --- /authorize rejections --------------------------------------------------


def test_unknown_client_is_refused_without_a_redirect(env):
    response = authorize(env.client, client_id="https://evil.example/client.json")
    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.parametrize(
    "redirect",
    [
        "https://127.0.0.1:43123/callback",
        "http://evil.example/callback",
        "http://127.0.0.1:43123/other",
        "http://127.0.0.1:43123/callback?extra=1",
        "http://127.0.0.1.evil.example/callback",
        "http://user@127.0.0.1:43123/callback",
    ],
)
def test_unregistered_redirects_are_refused_without_a_redirect(env, redirect):
    response = authorize(env.client, redirect_uri=redirect)
    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.parametrize("method", ["plain", "S512"])
def test_only_s256_pkce_is_accepted(env, method):
    response = authorize(env.client, code_challenge_method=method)
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert response.headers["location"].startswith(REDIRECT)
    assert query["error"] == ["invalid_request"]


@pytest.mark.parametrize(
    "resource", [None, "https://other.example/mcp", f"{ORIGIN}/v1", "not a url"]
)
def test_resource_must_be_this_gateways_mcp(env, resource):
    response = authorize(env.client, resource=resource)
    assert response.status_code == 302
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["error"] == ["invalid_target"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"code_challenge": "too-short"},
        {"code_challenge": "x" * 42 + "!"},
    ],
    ids=["short-challenge", "bad-alphabet"],
)
def test_malformed_authorize_input_is_refused_before_storing(env, overrides):
    response = authorize(env.client, **overrides)
    assert response.status_code == 302
    assert parse_qs(urlsplit(response.headers["location"]).query)["error"] == ["invalid_request"]
    assert env.store._mcp_requests == {}


@pytest.mark.parametrize(
    "state",
    ["s" * 513, "nul\x00state", "del\x7fstate"],
    ids=["too-long", "nul", "del"],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_malformed_state_is_refused_without_echoing_it(env, state, method):
    params = authorize_params(state=state)
    if method == "GET":
        response = env.client.get("/authorize", params=params)
    else:
        response = env.client.post("/authorize", data=params)
    # Answered directly: the SDK's error redirect would carry the state back.
    assert response.status_code == 400
    assert "location" not in response.headers
    assert response.json()["error"] == "invalid_request"
    assert state not in response.text
    assert len(response.content) < 200
    assert env.store._mcp_requests == {}


def test_longest_printable_state_is_accepted(env):
    state = "".join(chr(c) for c in range(0x20, 0x7F))
    state = (state * 6)[:512]
    response = authorize(env.client, state=state)
    assert response.status_code == 302
    assert response.headers["location"].startswith(f"{ORIGIN}/mcp/login?request=")


@pytest.mark.parametrize(
    "states", [["agent-state", "s" * 513], ["s" * 513, "agent-state"]], ids=["last", "first"]
)
def test_a_malformed_copy_of_state_is_refused_wherever_it_is(env, states):
    # The SDK reads one copy and echoes it; the guard must not check another.
    params = [(k, v) for k, v in authorize_params(state=None).items()]
    response = env.client.get("/authorize", params=params + [("state", s) for s in states])
    assert response.status_code == 400
    assert "location" not in response.headers
    assert env.store._mcp_requests == {}


def test_authorize_by_form_post_signs_in(env):
    # The state guard reads the body before the SDK does; the SDK must still get all of it.
    response = env.client.post("/authorize", data=authorize_params(state="posted-state"))
    assert response.status_code == 302, response.text
    assert env.client.get(response.headers["location"]).status_code == 303
    assert submit_email(env.client).status_code == 303
    callback = parse_qs(urlsplit(submit_code(env.client).headers["location"]).query)
    assert callback["state"] == ["posted-state"]


def test_the_provider_never_stores_a_malformed_state(env):
    # Behind the route guard, so called directly: storage must never see one.
    provider = MistyOAuthProvider(
        get_settings(), storage=lambda: env.store, directory=lambda: env.directory
    )
    params = AuthorizationParams(
        state="nul\x00state",
        scopes=[],
        code_challenge=CHALLENGE,
        redirect_uri=AnyUrl(REDIRECT),
        redirect_uri_provided_explicitly=True,
        resource=RESOURCE,
    )

    async def attempt():
        client = await provider.get_client(CLAUDE_CODE_CLIENT_ID)
        await provider.authorize(client, params)

    with pytest.raises(AuthorizeError):
        asyncio.run(attempt())
    assert env.store._mcp_requests == {}


@pytest.mark.parametrize("target", ["https://other.example/mcp", f"{ORIGIN}/v1", "not a url"])
def test_token_exchange_for_another_resource_keeps_the_code(env, target):
    code = sign_in(env.client)
    refused = exchange(env.client, code, resource=target)
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_target"
    # Refused before the code was spent.
    assert exchange(env.client, code, resource=RESOURCE).status_code == 200


def test_refresh_for_another_resource_keeps_the_token(env):
    issued = tokens(env)
    refused = refresh(env.client, issued["refresh_token"], resource="https://other.example/mcp")
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_target"
    assert mcp_status(env.client, issued["access_token"]) == 200
    assert refresh(env.client, issued["refresh_token"]).status_code == 200


@pytest.mark.parametrize("other", ["last", "first"])
def test_another_resource_anywhere_in_a_token_request_is_refused(env, other):
    # The SDK reads one copy of `resource`; every copy must name this /mcp.
    targets = [RESOURCE, "https://other.example/mcp"]
    if other == "first":
        targets.reverse()
    refused = exchange(env.client, sign_in(env.client), resource=targets)
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_target"


# --- refresh, reuse and revocation ------------------------------------------


def test_refresh_rotates_both_tokens(env):
    first = tokens(env)
    second = refresh(env.client, first["refresh_token"])
    assert second.status_code == 200, second.text
    second = second.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert mcp_status(env.client, first["access_token"]) == 401
    assert mcp_status(env.client, second["access_token"]) == 200


def test_refresh_after_membership_ends_revokes_the_session(env):
    issued = tokens(env)
    env.directory.person["active"] = False
    response = refresh(env.client, issued["refresh_token"])
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    env.directory.person["active"] = True
    assert mcp_status(env.client, issued["access_token"]) == 401
    assert refresh(env.client, issued["refresh_token"]).status_code == 400


def test_refresh_during_a_directory_outage_keeps_the_session(env):
    issued = tokens(env)

    from contracts.directory import DirectoryUnavailable

    def outage(person_id):
        raise DirectoryUnavailable("synthetic outage")

    env.directory.get_person = outage
    assert refresh(env.client, issued["refresh_token"]).status_code == 503
    del env.directory.get_person
    assert refresh(env.client, issued["refresh_token"]).status_code == 200


def test_reuse_of_any_spent_refresh_token_revokes_the_session(env):
    oldest = tokens(env)
    middle = refresh(env.client, oldest["refresh_token"]).json()
    newest = refresh(env.client, middle["refresh_token"]).json()
    env.clock.advance(minutes=1)
    # Two rotations later, the oldest token still leads back to its session.
    assert refresh(env.client, oldest["refresh_token"]).status_code == 400
    assert mcp_status(env.client, newest["access_token"]) == 401
    assert refresh(env.client, newest["refresh_token"]).status_code == 400


def test_reuse_within_grace_is_refused_but_keeps_the_session(env):
    first = tokens(env)
    second = refresh(env.client, first["refresh_token"]).json()
    env.clock.advance(seconds=10)
    race = refresh(env.client, first["refresh_token"])
    assert race.status_code == 400
    assert race.json()["error"] == "invalid_grant"
    assert mcp_status(env.client, second["access_token"]) == 200
    assert refresh(env.client, second["refresh_token"]).status_code == 200


def test_reuse_after_grace_revokes_the_session(env):
    first = tokens(env)
    second = refresh(env.client, first["refresh_token"]).json()
    env.clock.advance(seconds=10, microseconds=1)
    assert refresh(env.client, first["refresh_token"]).status_code == 400
    assert mcp_status(env.client, second["access_token"]) == 401
    assert refresh(env.client, second["refresh_token"]).status_code == 400


def test_access_token_expires(env):
    issued = tokens(env)
    env.clock.advance(hours=1, seconds=1)
    assert mcp_status(env.client, issued["access_token"]) == 401
    assert refresh(env.client, issued["refresh_token"]).status_code == 200


def test_refresh_never_outlives_the_session(env):
    # Sessions last a fixed 30 days from sign-in; refreshing never extends them.
    current = tokens(env)["refresh_token"]
    for _ in range(29):
        env.clock.advance(days=1)
        response = refresh(env.client, current)
        assert response.status_code == 200
        current = response.json()["refresh_token"]
    env.clock.advance(hours=23, minutes=30)
    last = refresh(env.client, current).json()
    # The last access token is cut short to end with the session.
    assert last["expires_in"] <= 1800
    env.clock.advance(hours=1)
    assert refresh(env.client, last["refresh_token"]).status_code == 400


@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
def test_revoke_ends_the_session(env, which):
    issued = tokens(env)
    response = env.client.post(
        "/revoke", data={"token": issued[which], "client_id": CLAUDE_CODE_CLIENT_ID}
    )
    assert response.status_code == 200
    assert mcp_status(env.client, issued["access_token"]) == 401
    assert refresh(env.client, issued["refresh_token"]).status_code == 400


def test_admin_command_revokes_all_of_a_persons_sessions(env, monkeypatch, capsys):
    one = tokens(env)
    env.clock.advance(seconds=61)
    two = tokens(env)
    monkeypatch.setattr(cli, "_adapter", lambda: env.store)
    capsys.readouterr()  # drop the HTTP audit lines from signing in
    assert cli.main(["--actor", "ops", "revoke-sessions", PERSON_ID]) == 0
    captured = capsys.readouterr()
    assert "revoked 2 MCP session(s)" in captured.err
    line = json.loads(captured.err.splitlines()[0])
    assert line["mcp_event"] == "admin_revoke" and line["sessions"] == 2
    assert captured.out == ""
    for issued in (one, two):
        assert mcp_status(env.client, issued["access_token"]) == 401
        assert refresh(env.client, issued["refresh_token"]).status_code == 400
    assert cli.main(["revoke-sessions", "not-a-uuid"]) == 2


def test_tokens_from_another_environment_are_refused(env):
    from mcp_sessions import issue_tokens

    access, refresh_token, _ = issue_tokens(
        env.store, environment="misty:production", resource=RESOURCE
    )
    assert mcp_status(env.client, access) == 401
    assert refresh(env.client, refresh_token).json()["error"] == "invalid_grant"
    access, _, _ = issue_tokens(env.store, resource="https://other.example/mcp")
    assert mcp_status(env.client, access) == 401
    access, _, _ = issue_tokens(env.store, resource=RESOURCE)
    assert mcp_status(env.client, access) == 200


def test_codes_from_another_environment_are_refused(env):
    from mcp_sessions import issue_code

    code = issue_code(
        env.store,
        PERSON_ID,
        environment="misty:production",
        resource=RESOURCE,
        redirect_uri=REDIRECT,
        code_challenge=CHALLENGE,
    )
    assert exchange(env.client, code).json()["error"] == "invalid_grant"


# --- #331 email login reuse -------------------------------------------------


def _challenge_id(env):
    handle = env.client.cookies.get(COOKIE)
    return env.store.get_mcp_auth_request(token_hash(handle), policy.now()).challenge_id


def test_mcp_challenge_cannot_be_confirmed_by_another_app(env):
    open_login_page(env.client)
    submit_email(env.client)
    response = env.client.post(
        "/v1/auth/email/confirm",
        json={"challenge_id": str(_challenge_id(env)), "code": "123456", "client_ip": "192.0.2.10"},
        headers={"X-API-Key": env.compute_key},
    )
    assert response.status_code == 400
    # And the member can still finish through MCP.
    assert submit_code(env.client).status_code == 303


def test_ip_start_limit_is_shared_with_other_apps(env):
    for _ in range(5):
        assert (
            env.client.post(
                "/v1/auth/email/start",
                json={"email": f"x{_}@example.com", "client_ip": "192.0.2.10"},
                headers={"X-API-Key": env.compute_key},
            ).status_code
            == 202
        )
    open_login_page(env.client)
    response = submit_email(env.client)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "60"
    assert "Too many attempts" in response.text


@pytest.mark.parametrize(
    ("via_relay", "expected_ip"), [(True, "198.51.100.7"), (False, "192.0.2.10")]
)
def test_browser_login_quotas_use_ingress_identity(monkeypatch, via_relay, expected_ip):
    secret = "synthetic-test-ingress-credential-32"
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("GATEWAY_INGRESS_SECRET", secret)
    app, store, *_ = _build(monkeypatch)
    seen = []
    original = store.allow_login_request

    def record(owner, operation, client_ip, now, **kwargs):
        seen.append((owner, operation, client_ip))
        return original(owner, operation, client_ip, now, **kwargs)

    store.allow_login_request = record
    with TestClient(
        app, base_url=ORIGIN, client=("192.0.2.10", 50000), follow_redirects=False
    ) as client:
        client.headers["X-Real-IP"] = "192.0.2.99"
        if via_relay:
            client.headers.update({"X-Misty-Ingress-Key": secret, "X-Misty-Client-IP": expected_ip})
        sign_in(client)
    assert seen == [("mcp", "start", expected_ip), ("mcp", "confirm", expected_ip)]
    get_settings.cache_clear()


# --- login page hardening ---------------------------------------------------


def test_login_page_security_headers(env):
    page = open_login_page(env.client)
    assert page.headers["cache-control"] == "no-store"
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "script-src" not in csp
    assert page.headers["x-frame-options"] == "DENY"
    # no-referrer would make browsers send `Origin: null` on the page's own posts.
    assert page.headers["referrer-policy"] == "same-origin"
    assert "<script" not in page.text


@pytest.mark.parametrize(
    "headers",
    [{"Origin": "https://evil.example"}, {}, {"Sec-Fetch-Site": "cross-site"}],
    ids=["foreign-origin", "no-origin", "cross-site"],
)
def test_cross_site_form_posts_are_refused(env, headers):
    open_login_page(env.client)
    for path, data in (("/mcp/login/email", {"email": EMAIL}), ("/mcp/login/code", {"code": "1"})):
        response = env.client.post(path, data=data, headers=headers)
        assert response.status_code == 403
    assert env.verification.sent == {}


@pytest.mark.parametrize(
    "hostile",
    ['"><script>alert(1)</script>@example.com', "<script>alert(1)</script>"],
    ids=["valid-shape", "invalid"],
)
def test_input_is_never_echoed(env, hostile):
    open_login_page(env.client)
    response = submit_email(env.client, hostile)
    for page in (response, env.client.get("/mcp/login")):
        assert "<script>" not in page.text and "alert(1)" not in page.text


def test_login_page_without_a_live_request_is_expired(env):
    assert env.client.get("/mcp/login").status_code == 400
    assert env.client.get("/mcp/login?request=forged").status_code == 400
    assert submit_email(env.client).status_code == 400


def test_an_expired_sign_in_cookie_is_cleared(env):
    open_login_page(env.client)
    env.clock.advance(minutes=11)
    response = env.client.get("/mcp/login")
    assert response.status_code == 400
    assert "max-age=0" in response.headers["set-cookie"].lower()


def test_an_overlong_landing_handle_never_reaches_storage(env, monkeypatch):
    def unexpected(*args):
        raise AssertionError("an overlong handle reached storage")

    monkeypatch.setattr(env.store, "rekey_mcp_auth_request", unexpected)
    assert env.client.get("/mcp/login", params={"request": "a" * 129}).status_code == 400


def test_a_login_link_cannot_be_finished_twice(env):
    sign_in(env.client)
    assert env.client.get("/mcp/login").status_code == 400


def test_landing_spends_the_address_bar_handle(env):
    login = authorize(env.client).headers["location"]
    handle = parse_qs(urlsplit(login).query)["request"][0]
    landing = env.client.get(login)
    assert landing.status_code == 303
    assert env.client.cookies.get(COOKIE) not in (None, handle)
    # The handle that passed through the address bar (and any log) is dead.
    env.client.cookies.clear()
    assert env.client.get(login).status_code == 400


def test_a_spent_landing_link_keeps_the_newer_sign_in(env):
    old = authorize(env.client, state="first-agent").headers["location"]
    env.client.get(old)
    open_login_page(env.client)
    cookie = env.client.cookies.get(COOKIE)
    # Revisiting the first agent's (now spent) link must not end the newer one.
    revisited = env.client.get(old)
    assert revisited.status_code == 400
    assert "set-cookie" not in revisited.headers
    assert env.client.cookies.get(COOKIE) == cookie
    assert submit_email(env.client).status_code == 303
    callback = submit_code(env.client)
    assert callback.status_code == 303
    assert parse_qs(urlsplit(callback.headers["location"]).query)["state"] == ["agent-state"]


def test_an_older_tab_cannot_continue_a_newer_sign_in(env):
    open_login_page(env.client)
    first = shown_for(env.client)
    open_login_page(env.client, state="second-agent")
    second = shown_for(env.client)
    assert first != second
    stale = submit_email(env.client, bound_to=first)
    assert stale.status_code == 409
    assert env.verification.sent == {}
    assert submit_email(env.client, bound_to=second).status_code == 303
    assert submit_code(env.client, bound_to=first).status_code == 409
    callback = submit_code(env.client, bound_to=second)
    assert callback.status_code == 303
    assert parse_qs(urlsplit(callback.headers["location"]).query)["state"] == ["second-agent"]


def test_form_post_without_its_sign_in_is_refused(env):
    open_login_page(env.client)
    assert submit_email(env.client, bound_to="").status_code == 409


def test_access_log_never_shows_the_sign_in_handle():
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("192.0.2.10:5000", "GET", "/mcp/login?request=secret-handle", "1.1", 303),
        None,
    )
    assert RedactSecretQueries().filter(record)
    assert "secret-handle" not in record.getMessage()
    assert "/mcp/login?[redacted]" in record.getMessage()
    other = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        "%s %s %s",
        ("c", "GET", "/v1/resolve?x=1"),
        None,
    )
    RedactSecretQueries().filter(other)
    assert other.getMessage() == "c GET /v1/resolve?x=1"


def test_every_accepted_callback_host_is_allowed_by_the_page_policy():
    for host in LOOPBACK_REDIRECT_HOSTS:
        assert f"http://{host}:*" in CSP


@pytest.mark.parametrize(
    "redirect", ["http://[::1]/callback", "http://127.0.0.2/callback", "http://example.com/cb"]
)
def test_config_refuses_callbacks_the_page_policy_would_block(redirect):
    with pytest.raises(ValueError):
        Settings(_env_file=None, mcp_allowed_clients={CLAUDE_CODE_CLIENT_ID: [redirect]})


# --- audit ------------------------------------------------------------------


def test_audit_log_records_events_without_secrets(env, caplog):
    caplog.set_level(logging.INFO, logger="gateway.audit")
    open_login_page(env.client)
    handle = env.client.cookies.get(COOKIE)
    submit_email(env.client)
    submit_code(env.client, "000000")
    callback = submit_code(env.client)
    code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
    issued = exchange(env.client, code).json()
    rotated = refresh(env.client, issued["refresh_token"]).json()
    env.client.post(
        "/revoke", data={"token": rotated["refresh_token"], "client_id": CLAUDE_CODE_CLIENT_ID}
    )
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.name == "gateway.audit"]
    events = [line.get("mcp_event") for line in lines if line.get("mcp_event")]
    assert events == ["authorize", "sign_in_failed", "sign_in", "token_issued", "refresh", "logout"]
    text = "\n".join(r.getMessage() for r in caplog.records)
    secrets = [code, VERIFIER, EMAIL, "123456", handle]
    secrets += [issued["access_token"], issued["refresh_token"], rotated["access_token"]]
    for secret in secrets:
        assert secret not in text
