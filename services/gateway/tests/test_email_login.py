from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api import deps
from src.api.app import create_app
from src.api.hashing import generate_key
from src.config import Settings, get_settings
from src.directory.http_client import HttpDirectoryClient
from src.storage.in_memory import InMemoryStorageAdapter
from src import login_policy as policy

EMAIL = "member@example.com"
PERSON_ID = str(uuid4())
PERSON = {"id": PERSON_ID, "primary_email": EMAIL, "active": True}


class Directory:
    def __init__(self):
        self.person = dict(PERSON)

    def get_person_by_email(self, email):
        if self.person and email == self.person["primary_email"]:
            return self.person
        return None

    def get_person(self, person_id):
        return self.person if self.person and self.person["id"] == person_id else None


class Verification:
    """Only replace private HTTP; retain gateway state and authentication."""

    def __init__(self):
        self.sent = {}
        self.guesses = []

    def request_code(self, subject, email):
        self.sent[subject] = email

    def confirm_code(self, subject, code):
        self.guesses.append((subject, code))
        return self.sent.get(subject) if code == "123456" else None


@pytest.fixture
def login(monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("GATEWAY_ENV", "local")
    monkeypatch.setenv("EMAIL_LOGIN_ENABLED", "true")
    get_settings.cache_clear()
    store, directory, verification = InMemoryStorageAdapter(), Directory(), Verification()
    token, prefix, key_hash = generate_key()
    store.create_api_key(
        name="compute",
        prefix=prefix,
        key_hash=key_hash,
        scopes=["auth:email", "auth:status"],
        actor="test",
    )
    app = create_app()
    app.dependency_overrides[deps.get_storage] = lambda: store
    app.dependency_overrides[deps.get_directory] = lambda: directory
    app.dependency_overrides[deps.get_verification] = lambda: verification
    with TestClient(app, headers={"X-API-Key": token}) as client:
        yield client, store, directory, verification
    get_settings.cache_clear()


def start(client, email=EMAIL, **extra):
    return client.post(
        "/v1/auth/email/start", json={"email": email, "client_ip": "192.0.2.1", **extra}
    )


def confirm(client, challenge, code="123456", **extra):
    return client.post(
        "/v1/auth/email/confirm",
        json={"challenge_id": challenge, "code": code, "client_ip": "192.0.2.1", **extra},
    )


def test_cms_access_requires_its_own_key_and_shares_the_status_budget(login, monkeypatch):
    client, store, _, _ = login
    monkeypatch.setenv("LOGIN_STATUS_PER_MINUTE", "2")
    get_settings.cache_clear()
    key, prefix, key_hash = generate_key()
    store.create_api_key(
        name="website",
        prefix=prefix,
        key_hash=key_hash,
        scopes=["auth:status", "cms:read"],
        actor="test",
    )
    calls = []

    def upstream(request):
        assert request.url.path == f"/cms-access/people/{PERSON_ID}"
        assert request.headers["X-API-Key"] == "test-directory-key"
        calls.append(request)
        return httpx.Response(200, json={"active": True, "roles": ["engineering-page"]})

    with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
        directory = HttpDirectoryClient("http://directory", "test-directory-key", client=http)
        client.app.dependency_overrides[deps.get_directory] = lambda: directory
        path = f"/v1/auth/people/{PERSON_ID}/cms-access"
        assert client.get(path).status_code == 403
        assert client.get(path, headers={"X-API-Key": ""}).status_code == 401
        assert not calls
        headers = {"X-API-Key": key}
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "active": True,
            "roles": ["engineering-page"],
            "issuer": "misty:local",
        }
        assert client.get("/v1/auth/issuer", headers=headers).status_code == 200
        assert client.get(path, headers=headers).status_code == 429
        assert len(calls) == 1


@pytest.mark.parametrize(
    ("upstream_status", "upstream_body", "status"),
    [
        (200, {"active": False, "roles": []}, 200),
        (200, {"active": "true", "roles": ["engineering-page"]}, 503),
        (200, {"active": False, "roles": ["engineering-page"]}, 503),
        (200, {"active": True, "roles": ["*"], "primary_email": EMAIL}, 503),
        (404, {}, 503),
        (503, {}, 503),
    ],
)
def test_cms_access_fails_closed_on_upstream_errors(login, upstream_status, upstream_body, status):
    client, store, _, _ = login
    key, prefix, key_hash = generate_key()
    store.create_api_key(
        name="website", prefix=prefix, key_hash=key_hash, scopes=["cms:read"], actor="test"
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(upstream_status, json=upstream_body)
    )
    with httpx.Client(transport=transport) as http:
        directory = HttpDirectoryClient("http://directory", "test-directory-key", client=http)
        client.app.dependency_overrides[deps.get_directory] = lambda: directory
        response = client.get(f"/v1/auth/people/{PERSON_ID}/cms-access", headers={"X-API-Key": key})
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    if status == 200:
        assert response.json() == {"active": False, "roles": [], "issuer": "misty:local"}
    else:
        assert response.json() == {"detail": "directory temporarily unavailable"}


@pytest.mark.parametrize(
    "email",
    [
        "member\x00@example.com",
        "member\x1f@example.com",
        "member\x7f@example.com",
        "member\u200b@example.com",
        "member\u202e@example.com",
        "\tmember@example.com",
    ],
)
def test_nonprintable_email_is_rejected_before_login_work(login, monkeypatch, email):
    client, store, directory, verification = login
    calls = []

    def unexpected(*args, **kwargs):
        calls.append(True)
        return False

    monkeypatch.setattr(store, "allow_login_request", unexpected)
    monkeypatch.setattr(directory, "get_person_by_email", unexpected)
    response = start(client, email)
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid login request"}
    assert response.headers["cache-control"] == "no-store"
    assert not calls
    assert not verification.sent


def test_other_challenges_cannot_exhaust_a_valid_code(login, monkeypatch):
    client, _, _, verification = login
    clock = [datetime(2026, 10, 26, tzinfo=timezone.utc)]
    monkeypatch.setattr(policy, "now", lambda: clock[0])
    for _ in range(3):
        challenge = start(client).json()["challenge_id"]
        for _ in range(5):
            assert confirm(client, challenge, "000000").status_code == 400
        clock[0] += timedelta(seconds=61)
    victim = start(client, client_ip="192.0.2.99").json()["challenge_id"]
    assert f"gateway-login:{victim}" in verification.sent
    assert confirm(client, victim, client_ip="192.0.2.99").status_code == 200


def test_new_delivery_does_not_invalidate_another_browser_code(login, monkeypatch):
    client, _, _, _ = login
    now = datetime(2026, 10, 26, tzinfo=timezone.utc)
    monkeypatch.setattr(policy, "now", lambda: now)
    first = start(client).json()["challenge_id"]
    now += timedelta(seconds=61)
    second = start(client, client_ip="192.0.2.99").json()["challenge_id"]
    assert confirm(client, first).status_code == 200
    assert confirm(client, second, client_ip="192.0.2.99").status_code == 200


def test_issuer_is_authenticated_and_matches_environment(login):
    client, store, _, _ = login
    assert client.get("/v1/auth/issuer").json() == {"issuer": "misty:local"}
    assert client.get("/v1/auth/issuer", headers={"X-API-Key": "invalid"}).status_code == 401
    token, prefix, key_hash = generate_key()
    store.create_api_key(
        name="resolver", prefix=prefix, key_hash=key_hash, scopes=["resolve:discord"], actor="test"
    )
    assert client.get("/v1/auth/issuer", headers={"X-API-Key": token}).status_code == 403


@pytest.mark.parametrize("eligible", ["active", "missing", "inactive"])
def test_start_is_generic_and_only_sends_to_active_people(login, eligible):
    client, _, directory, verification = login
    if eligible == "missing":
        directory.person = None
    elif eligible == "inactive":
        directory.person["active"] = False
    response = start(client, " MEMBER@EXAMPLE.COM ")
    assert response.status_code == 202
    assert set(response.json()) == {"challenge_id", "expires_in", "message", "issuer"}
    assert response.json()["expires_in"] == 600
    assert EMAIL not in response.text
    assert len(verification.sent) == (1 if eligible == "active" else 0)
    result = confirm(client, response.json()["challenge_id"])
    assert result.status_code == (200 if eligible == "active" else 400)
    if eligible == "active":
        assert result.json() == {"person_id": PERSON_ID, "email": EMAIL, "issuer": "misty:local"}


def test_success_is_single_use_even_under_concurrent_requests(login):
    client, _, _, _ = login
    challenge = start(client).json()["challenge_id"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda _: confirm(client, challenge), range(8)))
    assert sum(r.status_code == 200 for r in responses) == 1
    assert all(r.status_code in {200, 400} for r in responses)


@pytest.mark.parametrize("change", ["retired", "email_changed", "reassigned"])
def test_confirmation_rechecks_original_person_and_email(login, change):
    client, _, directory, _ = login
    challenge = start(client).json()["challenge_id"]
    if change == "retired":
        directory.person["active"] = False
    elif change == "email_changed":
        directory.person["primary_email"] = "changed@example.com"
    else:
        directory.person["id"] = str(uuid4())
    response = confirm(client, challenge)
    assert response.status_code == 400
    assert EMAIL not in response.text


def test_concurrent_wrong_guesses_cannot_exceed_three_attempts(login):
    client, _, _, verification = login
    challenge = start(client).json()["challenge_id"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda _: confirm(client, challenge, "999999"), range(8)))
    assert all(r.status_code == 400 for r in responses)
    assert len(verification.guesses) == 3
    assert confirm(client, challenge).status_code == 400


def test_repeated_send_is_generic_and_does_not_send_again(login):
    client, _, _, verification = login
    first, second = start(client), start(client)
    assert first.status_code == second.status_code == 202
    assert first.json()["message"] == second.json()["message"]
    assert len(verification.sent) == 1
    assert confirm(client, second.json()["challenge_id"]).status_code == 400
    assert confirm(client, first.json()["challenge_id"]).status_code == 200


def test_confirm_is_bound_to_the_issued_consumer(login):
    client, store, _, _ = login
    challenge = start(client).json()["challenge_id"]
    token, prefix, key_hash = generate_key()
    store.create_api_key(
        name="another-app",
        prefix=prefix,
        key_hash=key_hash,
        scopes=["auth:email"],
        actor="test",
    )
    response = client.post(
        "/v1/auth/email/confirm",
        headers={"X-API-Key": token},
        json={"challenge_id": challenge, "code": "123456", "client_ip": "192.0.2.1"},
    )
    assert response.status_code == 400
    assert confirm(client, challenge).status_code == 200


@pytest.mark.parametrize(
    "person,active", [(PERSON, True), ({**PERSON, "active": False}, False), (None, False)]
)
def test_status_is_minimal_and_checks_current_state(login, person, active):
    client, _, directory, _ = login
    directory.person = person
    response = client.get(f"/v1/auth/people/{PERSON_ID}/status")
    assert response.status_code == 200
    assert response.json() == {"active": active, "issuer": "misty:local"}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "endpoint,body",
    [
        ("/v1/auth/email/start", {"email": EMAIL, "client_ip": "192.0.2.1"}),
        (
            "/v1/auth/email/confirm",
            {"challenge_id": str(uuid4()), "code": "123456", "client_ip": "192.0.2.1"},
        ),
    ],
)
def test_wrong_scope_stops_before_upstream_construction(login, endpoint, body):
    client, store, _, _ = login
    token, prefix, key_hash = generate_key()
    store.create_api_key(
        name="resolve-only",
        prefix=prefix,
        key_hash=key_hash,
        scopes=["resolve:discord"],
        actor="test",
    )

    def unexpected():
        raise AssertionError("upstream was constructed before scope validation")

    client.app.dependency_overrides[deps.get_directory] = unexpected
    client.app.dependency_overrides[deps.get_verification] = unexpected
    assert client.post(endpoint, headers={"X-API-Key": token}, json=body).status_code == 403


def test_a_key_named_like_the_mcp_login_page_is_refused(login):
    # A key issued before `mcp` was reserved must not reach the MCP page's
    # challenges or quotas, which are filed under the same name.
    client, store, _, verification = login
    token, prefix, key_hash = generate_key()
    store.create_api_key(
        name=policy.MCP_APP_NAME,
        prefix=prefix,
        key_hash=key_hash,
        scopes=["auth:email", "auth:status"],
        actor="test",
    )
    headers = {"X-API-Key": token}
    body = {"email": EMAIL, "client_ip": "192.0.2.1"}
    assert client.post("/v1/auth/email/start", headers=headers, json=body).status_code == 403
    confirm_body = {"challenge_id": str(uuid4()), "code": "123456", "client_ip": "192.0.2.1"}
    assert (
        client.post("/v1/auth/email/confirm", headers=headers, json=confirm_body).status_code == 403
    )
    assert client.get("/v1/auth/issuer", headers=headers).status_code == 403
    assert client.get(f"/v1/auth/people/{PERSON_ID}/status", headers=headers).status_code == 403
    assert not verification.sent


def test_strict_inputs_and_no_input_echo_in_errors(login):
    client, _, _, verification = login
    assert start(client, subject="attacker-chosen").status_code == 422
    response = confirm(client, str(uuid4()), "secret-typed-by-mistake")
    assert response.status_code == 422
    assert "secret-typed-by-mistake" not in response.text
    assert not verification.sent


def test_disabled_login_fails_closed(login, monkeypatch):
    client, _, _, verification = login
    monkeypatch.setenv("EMAIL_LOGIN_ENABLED", "false")
    get_settings.cache_clear()
    assert start(client).status_code == 503
    assert not verification.sent


def test_large_body_rejected_before_dependencies(login):
    client, _, _, _ = login

    def unexpected():
        raise AssertionError("large bodies must be rejected before upstream work")

    client.app.dependency_overrides[deps.get_directory] = unexpected
    response = client.post(
        "/v1/auth/email/start", content=b"x" * 4097, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413


def test_upstream_failures_do_not_leak_details(login, caplog):
    from contracts.directory import DirectoryUnavailable
    from contracts.login import VerificationUnavailable

    client, _, directory, verification = login

    def unavailable(*args):
        raise VerificationUnavailable("private-secret-provider-response")

    verification.request_code = unavailable
    result = start(client)
    assert result.status_code == 202
    assert "private-secret-provider-response" not in caplog.text

    def down(*args):
        raise DirectoryUnavailable("directory unavailable")

    directory.get_person = down
    response = client.get(f"/v1/auth/people/{PERSON_ID}/status")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"


def test_wrong_verification_email_cannot_authenticate(login):
    client, _, _, verification = login
    challenge = start(client).json()["challenge_id"]
    verification.confirm_code = lambda subject, code: "other@example.com"
    assert confirm(client, challenge).status_code == 400


def test_bad_directory_shape_fails_closed(login):
    client, _, directory, verification = login
    directory.person["active"] = "true"
    assert start(client).status_code == 202
    assert not verification.sent
    assert client.get(f"/v1/auth/people/{PERSON_ID}/status").status_code == 503


def test_login_start_response_is_sent_before_mail_delivery(login):
    # Observe ASGI send order; TestClient itself waits for background tasks.
    client, _, _, verification = login
    app = client.app
    response_sent = []

    async def observed(scope, receive, send):
        async def record(message):
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_sent.append(True)
            await send(message)

        await app(scope, receive, record)

    original = verification.request_code

    def deliver(subject, email):
        assert response_sent
        original(subject, email)

    verification.request_code = deliver
    with TestClient(observed, headers=client.headers) as other:
        assert start(other).status_code == 202
    assert len(verification.sent) == 1


def test_failed_resend_keeps_previous_code_usable(login, monkeypatch):
    from datetime import timedelta
    from contracts.login import VerificationUnavailable
    from src import login_policy

    client, _, _, verification = login
    first = start(client).json()["challenge_id"]
    later = login_policy.now() + timedelta(seconds=61)
    monkeypatch.setattr(login_policy, "now", lambda: later)

    def failed(*args):
        raise VerificationUnavailable("delivery rejected")

    verification.request_code = failed
    second = start(client).json()["challenge_id"]
    assert confirm(client, second).status_code == 400
    assert confirm(client, first).status_code == 200


@pytest.mark.parametrize("bad_id", [1, True, [], {}])
def test_invalid_upstream_id_returns_sanitized_503(login, bad_id):
    client, _, directory, _ = login
    directory.get_person = lambda _: {**PERSON, "id": bad_id}
    assert client.get(f"/v1/auth/people/{PERSON_ID}/status").status_code == 503


def test_missing_and_active_challenges_share_verification_failure_behavior(login):
    from contracts.login import VerificationUnavailable

    client, _, directory, verification = login
    active = start(client).json()["challenge_id"]
    directory.person = None
    missing = start(client, "missing@example.com").json()["challenge_id"]

    def unavailable(*args):
        raise VerificationUnavailable("upstream down")

    verification.confirm_code = unavailable
    first = confirm(client, active, "999999")
    second = confirm(client, missing, "999999")
    assert first.status_code == second.status_code == 503
    assert first.json() == second.json()


def test_status_capacity_exceeds_thirty_active_members(login):
    client, _, directory, _ = login
    directory.get_person = lambda person_id: {**PERSON, "id": person_id}
    people = [str(uuid4()) for _ in range(100)]
    for _ in range(2):
        for person_id in people:
            response = client.get(f"/v1/auth/people/{person_id}/status")
            assert response.status_code == 200
            assert response.json()["active"] is True


@pytest.mark.parametrize("retry_outcome", ["sent", "retired", "expired", "throttled"])
def test_explicit_delivery_cooldown_is_retried_once(login, monkeypatch, retry_outcome):
    import json
    import httpx
    from src.api.routers import email_login
    from src.verification.http_client import HttpVerificationClient

    client, _, directory, verification = login
    original = verification.request_code
    calls = []
    waits = []
    clock = [policy.now()]
    monkeypatch.setattr(policy, "now", lambda: clock[0])

    async def wait(seconds):
        waits.append(seconds)
        clock[0] += timedelta(seconds=seconds)
        if retry_outcome == "retired":
            directory.person["active"] = False
        if retry_outcome == "expired":
            clock[0] += timedelta(minutes=10)

    monkeypatch.setattr(email_login, "sleep", wait, raising=False)

    def handle(request):
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) == 1 or retry_outcome == "throttled":
            return httpx.Response(
                429, json={"detail": "rate_limited"}, headers={"Retry-After": "1"}
            )
        original(data["subject"], data["email"])
        return httpx.Response(202, json={"status": "sent"})

    upstream = HttpVerificationClient(
        "http://verification.test",
        "test-key",
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    verification.request_code = upstream.request_code
    try:
        response = start(client)
        assert response.status_code == 202
        assert waits == [1]
        assert len(calls) == (1 if retry_outcome in {"retired", "expired"} else 2)
        if retry_outcome == "sent":
            assert confirm(client, response.json()["challenge_id"]).status_code == 200
        else:
            assert not verification.sent
    finally:
        upstream.close()


@pytest.mark.parametrize("status", [429, 500, 502])
def test_ambiguous_delivery_failure_never_retries(login, status):
    import httpx
    from src.verification.http_client import HttpVerificationClient

    client, _, _, verification = login
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, json={"detail": "unknown"})

    upstream = HttpVerificationClient(
        "http://verification.test",
        "test-key",
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    verification.request_code = upstream.request_code
    try:
        assert start(client).status_code == 202
        assert len(calls) == 1
    finally:
        upstream.close()


def test_login_spans_keep_private_values_out_and_external_context_disconnected(login, monkeypatch):
    import json
    from itertools import count
    from platform_auth import telemetry

    # Keep the six-digit fixture code from coinciding with part of a random trace ID.
    ids = count(1)
    monkeypatch.setattr(telemetry, "token_hex", lambda size: f"{next(ids):0{size * 2}x}")
    client, _, _, _ = login
    events = []
    monkeypatch.setattr(telemetry._emitter, "offer", events.append)
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    client.headers["traceparent"] = "00-" + "ac" * 16 + "-" + "db" * 8 + "-01"
    started = start(client)
    challenge = started.json()["challenge_id"]
    assert confirm(client, challenge, code="098765").status_code == 400
    assert confirm(client, challenge).status_code == 200
    assert confirm(client, challenge).status_code == 400
    ends = [e for e in events if e["event_name"] == "end"]
    [accepted] = [e for e in ends if e["operation"] == "login.start"]
    assert accepted["result"] == "accepted"
    [sent] = [e for e in ends if e["operation"] == "login.send"]
    [delivery] = [e for e in ends if e["operation"] == "login.delivery"]
    assert sent["trace_id"] == delivery["trace_id"] == accepted["trace_id"]
    assert sent["parent_span_id"] == delivery["span_id"]
    assert delivery["parent_span_id"] == accepted["span_id"]
    assert [e["result"] for e in ends if e["operation"] == "login.confirm"] == [
        "denied",
        "success",
        "denied",
    ]
    assert [e["result"] for e in ends if e["operation"] == "login.check"] == ["denied", "success"]
    serialized = json.dumps(events)
    assert all(
        value not in serialized
        for value in (EMAIL, PERSON_ID, challenge, "098765", "192.0.2.1", "ac" * 16)
    )


@pytest.mark.parametrize("phase", ["directory", "send", "check", "status"])
@pytest.mark.parametrize(
    "failure,outcome", [("read", "timeout"), ("504", "timeout"), ("503", "unavailable")]
)
def test_upstream_deadlines_remain_private_and_are_not_retried(
    login, monkeypatch, phase, failure, outcome
):
    import httpx
    from platform_auth import telemetry
    from src.directory.http_client import HttpDirectoryClient
    from src.verification.http_client import HttpVerificationClient

    client, _, directory, verification = login
    challenge = start(client).json()["challenge_id"] if phase == "check" else None
    events, calls = [], []
    monkeypatch.setattr(telemetry._emitter, "offer", events.append)
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")

    def fail(request):
        calls.append(request.url.path)
        if failure == "read":
            raise httpx.ReadTimeout("private timeout details", request=request)
        return httpx.Response(int(failure), text="private upstream details")

    with httpx.Client(transport=httpx.MockTransport(fail)) as transport:
        if phase in ("directory", "status"):
            upstream = HttpDirectoryClient("http://directory.test", "private-key", client=transport)
            method = "get_person_by_email" if phase == "directory" else "get_person"
            monkeypatch.setattr(directory, method, getattr(upstream, method))
        else:
            upstream = HttpVerificationClient(
                "http://verification.test", "private-key", client=transport
            )
            method = "request_code" if phase == "send" else "confirm_code"
            monkeypatch.setattr(verification, method, getattr(upstream, method))
        if phase == "check":
            response = confirm(client, challenge)
            expected = {"login.check", "login.confirm"}
            assert response.status_code == 503
            assert response.json() == {"detail": "login temporarily unavailable"}
        elif phase == "status":
            response = client.get(f"/v1/auth/people/{PERSON_ID}/status")
            expected = {"login.directory", "login.status"}
            assert response.status_code == 503
            assert response.json() == {"detail": "directory temporarily unavailable"}
        else:
            assert start(client).status_code == 202
            expected = {f"login.{phase}", "login.delivery"}
    assert len(calls) == 1
    observed = {e["operation"]: e["result"] for e in events if e["event_name"] == "end"}
    assert {name: observed[name] for name in expected} == dict.fromkeys(expected, outcome)
    assert "private" not in str(events) and EMAIL not in str(events)


@pytest.mark.parametrize("status,result", [(410, "expired"), (429, "rate_limited")])
def test_verification_check_rejection_preserves_private_reason(login, monkeypatch, status, result):
    import httpx
    from platform_auth import telemetry
    from src.verification.http_client import HttpVerificationClient

    client, _, _, verification = login
    challenge = start(client).json()["challenge_id"]
    events = []
    monkeypatch.setattr(telemetry._emitter, "offer", events.append)
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as transport:
        upstream = HttpVerificationClient("http://verification.test", "test-key", client=transport)
        monkeypatch.setattr(verification, "confirm_code", upstream.confirm_code)
        response = confirm(client, challenge)

    assert response.status_code == 400
    assert response.json() == {"detail": "invalid or expired login challenge"}
    observed = [(e["operation"], e["result"]) for e in events if e["event_name"] == "end"]
    assert ("login.check", result) in observed
    assert ("login.confirm", "denied") in observed


@pytest.mark.parametrize(
    "acknowledgement,outcome",
    [
        (b'{"status":"sent"}', "success"),
        (b'{"status":"pending"}', "unavailable"),
        (b'{"status":"pending","status":"sent"}', "unavailable"),
        (b'{"status":"sent","status":"pending"}', "unavailable"),
        (b'{"status":"sent","status":"sent"}', "success"),
        (b'{"nested":{"status":"pending"},"status":"sent"}', "success"),
        (b'[["status","sent"]]', "unavailable"),
        (b"", "unavailable"),
    ],
)
def test_delivery_requires_verification_send_acknowledgement(
    login, monkeypatch, acknowledgement, outcome
):
    import httpx
    from platform_auth import telemetry
    from src.verification.http_client import HttpVerificationClient

    client, _, _, verification = login
    events, sends = [], []
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setattr(telemetry._emitter, "offer", events.append)

    def respond(request):
        sends.append(request.url.path)
        return httpx.Response(202, content=acknowledgement)

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        upstream = HttpVerificationClient("http://verification.test", "test-key", client=transport)
        monkeypatch.setattr(verification, "request_code", upstream.request_code)
        assert start(client).status_code == 202

    assert sends == ["/verification/request-code"]
    assert {
        e["operation"]: e["result"]
        for e in events
        if e["event_name"] == "end" and e["operation"] in {"login.send", "login.delivery"}
    } == {"login.send": outcome, "login.delivery": outcome}


@pytest.mark.parametrize(
    "receipt,expected_sends",
    [
        (b'{"detail":"uncertain","detail":"rate_limited"}', 1),
        (b'{"detail":"rate_limited","detail":"uncertain"}', 1),
        (b'{"detail":"rate_limited"}', 2),
    ],
)
def test_only_unambiguous_cooldown_authorizes_another_send(
    login, monkeypatch, receipt, expected_sends
):
    import httpx
    from src.api.routers import email_login
    from src.verification.http_client import HttpVerificationClient

    client, _, _, verification = login
    sends = []

    async def wait(seconds):
        assert seconds == 1

    def respond(request):
        sends.append(request.url.path)
        if len(sends) == 1:
            return httpx.Response(429, content=receipt, headers={"Retry-After": "1"})
        return httpx.Response(202, json={"status": "sent"})

    monkeypatch.setattr(email_login, "sleep", wait)
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        upstream = HttpVerificationClient("http://verification.test", "test-key", client=transport)
        monkeypatch.setattr(verification, "request_code", upstream.request_code)
        assert start(client).status_code == 202
    assert len(sends) == expected_sends


def test_website_recruitment_grants_are_scoped_and_validated(login):
    client, store, _, _ = login

    def headers_for(scope):
        key, prefix, key_hash = generate_key()
        store.create_api_key(
            name=scope, prefix=prefix, key_hash=key_hash, scopes=[scope], actor="test"
        )
        return {"X-API-Key": key}

    path = f"/v1/auth/people/{PERSON_ID}/recruitment-access"
    headers = headers_for("recruitment:read")
    department = str(uuid4())
    granted = {"active": True, "department_ids": [department]}
    body = granted
    status = 200
    calls = []

    def upstream(request):
        calls.append(request)
        assert request.url.path == f"/recruitment-access/people/{PERSON_ID}"
        assert request.headers["X-API-Key"] == "test-directory-key"
        return httpx.Response(status, json=body)

    with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
        directory = HttpDirectoryClient("http://directory", "test-directory-key", client=http)
        client.app.dependency_overrides[deps.get_directory] = lambda: directory
        assert client.get(path).status_code == 403
        assert client.get(path, headers=headers_for("cms:read")).status_code == 403
        assert not calls
        for body in [
            granted,
            {"active": True, "department_ids": []},
            {"active": False, "department_ids": []},
        ]:
            response = client.get(path, headers=headers)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {**body, "issuer": "misty:local"}
        for body in [
            {**granted, "active": False},
            {**granted, "active": "yes"},
            {**granted, "department_ids": ["*"]},
            {**granted, "roles": []},
            {"active": True, "review": [department], "manage_postings": []},
        ]:
            assert client.get(path, headers=headers).status_code == 503
        for status in (403, 404, 500):
            body = granted
            result = client.get(path, headers=headers)
            assert result.status_code == 503
            assert result.headers["Cache-Control"] == "no-store"


def test_compute_access_is_scoped_and_validated(login):
    client, store, _, _ = login

    def headers_for(scope):
        key, prefix, key_hash = generate_key()
        store.create_api_key(
            name=scope, prefix=prefix, key_hash=key_hash, scopes=[scope], actor="test"
        )
        return {"X-API-Key": key}

    path = f"/v1/auth/people/{PERSON_ID}/compute-access"
    headers = headers_for("compute:read")
    allowed = {"active": True, "banned": False, "reason": None, "expires_at": None}
    banned = {**allowed, "banned": True, "reason": "mining"}
    body = allowed
    status = 200
    calls = []

    def upstream(request):
        calls.append(request)
        assert request.url.path == f"/compute-access/people/{PERSON_ID}"
        assert request.headers["X-API-Key"] == "test-directory-key"
        return httpx.Response(status, json=body)

    with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
        directory = HttpDirectoryClient("http://directory", "test-directory-key", client=http)
        client.app.dependency_overrides[deps.get_directory] = lambda: directory
        assert client.get(path).status_code == 403
        assert client.get(path, headers=headers_for("auth:status")).status_code == 403
        assert not calls
        for body in [
            allowed,
            banned,
            {**allowed, "active": False},
            {**banned, "active": False},
            {**banned, "expires_at": "2027-01-01T00:00:00Z"},
        ]:
            response = client.get(path, headers=headers)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {**body, "issuer": "misty:local"}
        for body in [
            {**banned, "reason": None},
            {**allowed, "reason": "mining"},
            {**allowed, "expires_at": "2027-01-01T00:00:00Z"},
            {**banned, "expires_at": "2027-01-01T00:00:00"},
            {**banned, "banned": "yes"},
            {**banned, "reason": "x" * 201},
            {**allowed, "roles": []},
            {"active": True},
        ]:
            assert client.get(path, headers=headers).status_code == 503
        for status in (403, 404, 500):
            body = allowed
            result = client.get(path, headers=headers)
            assert result.status_code == 503
            assert result.headers["Cache-Control"] == "no-store"
