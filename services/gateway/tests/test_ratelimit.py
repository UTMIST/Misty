import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.api.auth import require_scope
from src.api.deps import get_storage
from src.api.hashing import generate_key
from src.api.middleware import AuditLogMiddleware
from src.api.ratelimit import (
    ClientRateLimitMiddleware,
    FixedWindowCounter,
    build_key_rate_limit,
)
from src.storage.in_memory import InMemoryStorageAdapter


# --- FixedWindowCounter -------------------------------------------------------


def test_counts_within_a_window_then_refuses():
    c = FixedWindowCounter(limit=2, window_s=60)
    assert c.hit("a", now=100.0) is True
    assert c.hit("a", now=100.5) is True
    assert c.hit("a", now=100.9) is False


def test_identities_are_independent():
    c = FixedWindowCounter(limit=1, window_s=60)
    assert c.hit("a", now=100.0) is True
    assert c.hit("a", now=100.1) is False
    assert c.hit("b", now=100.1) is True


def test_window_rolls_over():
    c = FixedWindowCounter(limit=1, window_s=10)
    assert c.hit("a", now=100.0) is True
    assert c.hit("a", now=105.0) is False
    assert c.hit("a", now=110.0) is True  # new window


def test_concurrent_requests_share_one_quota():
    counter = FixedWindowCounter(limit=60, window_s=60)
    with ThreadPoolExecutor(max_workers=16) as pool:
        allowed = list(pool.map(lambda _: counter.hit("consumer", now=100), range(1000)))
    assert sum(allowed) == 60
    assert len(counter) == 1


def test_capacity_is_hard():
    """The whole point: an attacker varying the identity cannot grow this.

    The previous implementation kept an unbounded dict keyed on the raw
    X-API-Key header, in front of auth, so anyone could add entries without
    limit inside a window — and past 1024 entries each request paid a full scan.
    """
    c = FixedWindowCounter(limit=10, window_s=60, capacity=32)
    for i in range(10_000):
        c.hit(f"attacker-{i}", now=100.0)
    assert len(c) == 32


def test_eviction_drops_the_oldest_window_first():
    c = FixedWindowCounter(limit=10, window_s=60, capacity=3)
    c.hit("oldest", now=100.0)
    c.hit("middle", now=101.0)
    c.hit("newest", now=102.0)
    c.hit("arrival", now=103.0)
    assert "oldest" not in c._hits
    assert set(c._hits) == {"middle", "newest", "arrival"}


def test_restarting_a_window_moves_an_entry_to_the_back():
    # Ordering is what makes O(1) eviction correct: an entry whose window
    # restarts is no longer the oldest and must not be the next one evicted.
    c = FixedWindowCounter(limit=10, window_s=10, capacity=2)
    c.hit("a", now=100.0)
    c.hit("b", now=101.0)
    c.hit("a", now=120.0)  # a's window restarts; a is now the newest
    c.hit("c", now=121.0)  # evicts one entry
    assert "b" not in c._hits
    assert set(c._hits) == {"a", "c"}


_INGRESS_SECRET = SecretStr("synthetic-test-ingress-credential-32")


def _forwarded(address):
    return {
        "X-Misty-Ingress-Key": _INGRESS_SECRET.get_secret_value(),
        "X-Misty-Client-IP": address,
        "X-Railway-Edge": "test",
        "X-Real-IP": "192.0.2.1",  # The second hop sees the relay.
    }


# --- per-IP middleware --------------------------------------------------------


def _ip_app(**kwargs) -> TestClient:
    app = FastAPI()

    @app.get("/x")
    def x():
        return {"ok": True}

    @app.get("/health")
    @app.get("/health/ready")
    def health():
        return {"status": "ok"}

    app.add_middleware(ClientRateLimitMiddleware, **kwargs)
    app.add_middleware(AuditLogMiddleware, logger_name="gateway.audit")
    return TestClient(app, client=("10.0.0.1", 1234))


def test_ip_limit_applies_without_any_key():
    # The point of this layer: it bounds unauthenticated callers, who by
    # definition have no key to meter.
    c = _ip_app(limit=2, window_s=60)
    assert c.get("/x").status_code == 200
    assert c.get("/x").status_code == 200
    assert c.get("/x").status_code == 429


def test_rotating_the_api_key_does_not_escape_the_ip_limit():
    c = _ip_app(limit=2, window_s=60)
    assert c.get("/x", headers={"X-API-Key": "gw_one"}).status_code == 200
    assert c.get("/x", headers={"X-API-Key": "gw_two"}).status_code == 200
    assert c.get("/x", headers={"X-API-Key": "gw_three"}).status_code == 429


def test_clients_behind_the_same_proxy_have_independent_budgets():
    c = _ip_app(limit=2, window_s=60, ingress_secret=_INGRESS_SECRET)
    first = _forwarded("203.0.113.1")
    second = _forwarded("203.0.113.2")
    for headers in (first, second):
        assert c.get("/x", headers=headers).status_code == 200
        assert c.get("/x", headers=headers).status_code == 200
        assert c.get("/x", headers=headers).status_code == 429
    # A changing forwarded chain must not refresh the first client's budget.
    first["X-Forwarded-For"] = "198.51.100.1, 100.64.0.3"
    assert c.get("/x", headers=first).status_code == 429


def test_equivalent_ipv6_addresses_share_a_budget():
    c = _ip_app(limit=1, window_s=60, ingress_secret=_INGRESS_SECRET)
    assert c.get("/x", headers=_forwarded("2001:0db8:0000::1")).status_code == 200
    assert c.get("/x", headers=_forwarded("2001:db8::1")).status_code == 429


@pytest.mark.parametrize("ingress", [None, _INGRESS_SECRET])
def test_private_requests_use_peer_for_quota_and_audit(ingress, capsys):
    c = _ip_app(limit=1, ingress_secret=ingress)
    for i, status in enumerate((200, 429), 1):
        headers = {"X-Real-IP": f"203.0.113.{i}", "X-Forwarded-For": "192.0.2.5"}
        assert c.get("/x", headers=headers).status_code == status
        entry = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert entry["remote"] == entry["peer"] == "10.0.0.1"


def test_verified_client_is_audited_on_success_and_quota_rejection(capsys):
    c = _ip_app(limit=1, ingress_secret=_INGRESS_SECRET)
    for address, status in [("::ffff:203.0.113.2", 200), ("203.0.113.2", 429)]:
        assert c.get("/x", headers=_forwarded(address)).status_code == status
        audit_line = capsys.readouterr().out.strip().splitlines()[-1]
        assert _INGRESS_SECRET.get_secret_value() not in audit_line
        entry = json.loads(audit_line)
        assert entry["remote"] == "203.0.113.2"
        assert entry["peer"] == "10.0.0.1"


@pytest.mark.parametrize("address", ["", "not-an-ip", "192.0.2.1, 192.0.2.2", "fe80::1%en0"])
def test_invalid_attested_address_is_refused(address):
    assert (
        _ip_app(ingress_secret=_INGRESS_SECRET).get("/x", headers=_forwarded(address)).status_code
        == 403
    )


@pytest.mark.parametrize("duplicate", ["X-Misty-Ingress-Key", "X-Misty-Client-IP"])
def test_duplicate_attestation_header_is_refused(duplicate):
    headers = _forwarded("203.0.113.1")
    values = [*headers.items(), (duplicate, headers[duplicate])]
    assert _ip_app(ingress_secret=_INGRESS_SECRET).get("/x", headers=values).status_code == 403


@pytest.mark.parametrize("ingress", [None, _INGRESS_SECRET])
@pytest.mark.parametrize(
    "headers",
    [
        {"X-Railway-Edge": "test", "X-Real-IP": "203.0.113.1"},
        {"X-Misty-Client-IP": "203.0.113.1"},
        {"X-Misty-Ingress-Key": _INGRESS_SECRET.get_secret_value()},
        {"X-Misty-Ingress-Key": "invalid", "X-Misty-Client-IP": "203.0.113.1"},
    ],
)
def test_unverified_forwarding_fails_closed_and_audits_peer(ingress, headers, capsys):
    c = _ip_app(ingress_secret=ingress)
    assert c.get("/x", headers=headers).status_code == 403
    entry = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert entry["remote"] == entry["peer"] == "10.0.0.1"


def test_peer_only_mode_refuses_relay_claims():
    assert _ip_app().get("/x", headers=_forwarded("203.0.113.1")).status_code == 403


@pytest.mark.parametrize("path", ["/health", "/health/ready"])
def test_health_is_exempt(path):
    # Deployment probes stay available; readiness bounds its DB work separately.
    c = _ip_app(limit=1, window_s=60)
    for _ in range(5):
        assert c.get(path, headers={"X-Railway-Edge": "test"}).status_code == 200


# --- per-key quota ------------------------------------------------------------


def _keyed_app(limit: int):
    store = InMemoryStorageAdapter()
    plaintext, prefix, key_hash = generate_key()
    store.create_api_key(
        name="consumer", prefix=prefix, key_hash=key_hash, scopes=["resolve:discord"], actor="t"
    )
    other_plain, other_prefix, other_hash = generate_key()
    store.create_api_key(
        name="other",
        prefix=other_prefix,
        key_hash=other_hash,
        scopes=["resolve:discord"],
        actor="t",
    )

    counter = FixedWindowCounter(limit=limit, window_s=60)
    app = FastAPI(dependencies=[Depends(build_key_rate_limit(counter))])

    @app.get("/probe")
    def probe(_=Depends(require_scope("resolve:discord"))):
        return {"ok": True}

    app.dependency_overrides[get_storage] = lambda: store
    return TestClient(app), plaintext, other_plain


def test_key_quota_is_per_issued_key():
    c, key, other = _keyed_app(limit=2)
    assert c.get("/probe", headers={"X-API-Key": key}).status_code == 200
    assert c.get("/probe", headers={"X-API-Key": key}).status_code == 200
    assert c.get("/probe", headers={"X-API-Key": key}).status_code == 429
    # A different issued key has its own bucket.
    assert c.get("/probe", headers={"X-API-Key": other}).status_code == 200


def test_unauthenticated_requests_never_reach_the_key_counter():
    """401 must win over 429, and an anonymous caller must not create a bucket.

    This is the structural fix: the quota runs behind require_api_key, so the
    only strings it can ever be keyed on are names of keys we issued.
    """
    c, key, _ = _keyed_app(limit=1)
    for _ in range(5):
        assert c.get("/probe").status_code == 401
        assert c.get("/probe", headers={"X-API-Key": "gw_bogus"}).status_code == 401
    # The real key still has its full quota — the noise above consumed none.
    assert c.get("/probe", headers={"X-API-Key": key}).status_code == 200


def test_429_is_still_audited(capsys):
    # Audit is added last, so it is outermost and observes the flood guard's
    # short-circuit. Mirrors the order in src.api.app.create_app().
    app = FastAPI()

    @app.get("/x")
    def x():
        return {"ok": True}

    app.add_middleware(ClientRateLimitMiddleware, limit=1, window_s=60)
    app.add_middleware(AuditLogMiddleware, logger_name="gateway.audit")

    c = TestClient(app)
    assert c.get("/x").status_code == 200
    assert c.get("/x").status_code == 429

    entries = [
        json.loads(line)
        for line in capsys.readouterr().out.strip().splitlines()
        if line.startswith("{")
    ]
    statuses = [e.get("status") for e in entries]
    assert 429 in statuses
    assert 200 in statuses
