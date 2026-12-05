"""Shared MCP session-store behavior; run against both adapters."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

from contracts.mcp import McpAuthRequest, McpSession

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
ENV = "misty:local"
CLIENT = "https://claude.ai/oauth/claude-code-client-metadata"


def h(label: str) -> str:
    # Stands in for a SHA-256 hex digest; storage only ever compares them.
    return f"{label:0>64}"[-64:]


def pending(adapter, handle="handle", at=NOW) -> McpAuthRequest:
    request = McpAuthRequest(
        id=uuid4(),
        client_id=CLIENT,
        redirect_uri="http://localhost:3118/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="challenge",
        state="state",
        resource="http://localhost:8006/mcp",
        created_at=at,
        expires_at=at + timedelta(minutes=10),
    )
    adapter.create_mcp_auth_request(request, h(handle))
    return request


def session(person_id=None, at=NOW, environment=ENV) -> McpSession:
    return McpSession(
        id=uuid4(),
        person_id=person_id or uuid4(),
        client_id=CLIENT,
        environment=environment,
        resource="http://localhost:8006/mcp",
        created_at=at,
        expires_at=at + timedelta(days=30),
        redirect_uri="http://localhost:3118/callback",
        code_challenge="challenge",
        code_expires_at=at + timedelta(seconds=60),
    )


def signed_in(adapter, label="a", person_id=None, at=NOW, environment=ENV) -> McpSession:
    pending(adapter, f"handle-{label}", at)
    item = session(person_id, at, environment)
    assert adapter.complete_mcp_auth_request(h(f"handle-{label}"), item, h(f"code-{label}"), at)
    redeemed = adapter.redeem_mcp_code(
        h(f"code-{label}"), h(f"access-{label}"), h(f"refresh-{label}"), at + timedelta(hours=1), at
    )
    assert redeemed is not None
    return redeemed


class McpSessionStorageCases:
    def test_pending_request_round_trips_and_expires(self, adapter):
        request = pending(adapter)
        assert adapter.get_mcp_auth_request(h("handle"), NOW) == request
        assert adapter.get_mcp_auth_request(h("other"), NOW) is None
        assert adapter.get_mcp_auth_request(h("handle"), request.expires_at) is None

    def test_rekey_spends_the_old_handle_once(self, adapter):
        request = pending(adapter)
        assert adapter.rekey_mcp_auth_request(h("handle"), h("fresh"), NOW)
        assert adapter.get_mcp_auth_request(h("handle"), NOW) is None
        assert adapter.get_mcp_auth_request(h("fresh"), NOW) == request
        assert not adapter.rekey_mcp_auth_request(h("handle"), h("again"), NOW)
        assert not adapter.rekey_mcp_auth_request(h("fresh"), h("late"), request.expires_at)

    def test_attach_challenge_only_to_a_live_request(self, adapter):
        request = pending(adapter)
        challenge = uuid4()
        assert adapter.attach_mcp_challenge(h("handle"), challenge, NOW)
        assert adapter.get_mcp_auth_request(h("handle"), NOW).challenge_id == challenge
        assert not adapter.attach_mcp_challenge(h("handle"), uuid4(), request.expires_at)
        assert not adapter.attach_mcp_challenge(h("missing"), uuid4(), NOW)

    def test_completing_a_request_is_single_use_under_concurrency(self, adapter):
        pending(adapter)
        barrier = Barrier(8)

        def complete(index):
            barrier.wait()
            return adapter.complete_mcp_auth_request(
                h("handle"), session(), h(f"code-{index}"), NOW
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(complete, range(8)))
        assert results.count(True) == 1
        assert adapter.get_mcp_auth_request(h("handle"), NOW) is None

    def test_code_redeems_once_under_concurrency(self, adapter):
        pending(adapter)
        item = session()
        assert adapter.complete_mcp_auth_request(h("handle"), item, h("code"), NOW)
        assert adapter.get_mcp_code(h("code"), NOW).person_id == item.person_id
        barrier = Barrier(8)

        def redeem(index):
            barrier.wait()
            return adapter.redeem_mcp_code(
                h("code"),
                h(f"access-{index}"),
                h(f"refresh-{index}"),
                NOW + timedelta(hours=1),
                NOW,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(redeem, range(8)))
        winners = [r for r in results if r is not None]
        assert len(winners) == 1
        assert winners[0].code_expires_at is None and winners[0].code_challenge is None
        assert adapter.get_mcp_code(h("code"), NOW) is None

    def test_expired_code_is_neither_visible_nor_redeemable(self, adapter):
        pending(adapter)
        item = session()
        assert adapter.complete_mcp_auth_request(h("handle"), item, h("code"), NOW)
        later = item.code_expires_at
        assert adapter.get_mcp_code(h("code"), later) is None
        assert (
            adapter.redeem_mcp_code(h("code"), h("a"), h("r"), later + timedelta(hours=1), later)
            is None
        )

    def test_access_token_lookup_checks_expiry_and_environment(self, adapter):
        item = signed_in(adapter)
        found = adapter.get_mcp_session_by_access(h("access-a"), ENV, NOW)
        assert found.id == item.id and found.person_id == item.person_id
        assert adapter.get_mcp_session_by_access(h("access-a"), "misty:production", NOW) is None
        assert adapter.get_mcp_session_by_access(h("access-a"), ENV, item.access_expires_at) is None
        assert adapter.get_mcp_session_by_access(h("refresh-a"), ENV, NOW) is None
        assert adapter.get_mcp_session_by_access(h("unknown"), ENV, NOW) is None

    def test_rotation_replaces_the_pair_and_remembers_the_old_refresh(self, adapter):
        item = signed_in(adapter)
        later = NOW + timedelta(minutes=5)
        rotated = adapter.rotate_mcp_refresh(
            item.id,
            h("refresh-a"),
            h("access-b"),
            h("refresh-b"),
            later + timedelta(hours=1),
            later,
        )
        assert rotated.id == item.id
        assert adapter.get_mcp_session_by_access(h("access-a"), ENV, later) is None
        assert adapter.get_mcp_session_by_access(h("access-b"), ENV, later).id == item.id
        assert adapter.find_mcp_refresh(h("refresh-b"), ENV, later).spent_at is None
        old = adapter.find_mcp_refresh(h("refresh-a"), ENV, later)
        assert old.session.id == item.id and old.spent_at == later
        # The retired token can never rotate again.
        assert (
            adapter.rotate_mcp_refresh(item.id, h("refresh-a"), h("x"), h("y"), later, later)
            is None
        )

    def test_every_spent_refresh_token_is_kept_until_the_session_ends(self, adapter):
        item = signed_in(adapter)
        times = [NOW + timedelta(minutes=m) for m in (1, 2, 3)]
        tokens = ["refresh-a", "refresh-b", "refresh-c", "refresh-d"]
        for spent, new, at in zip(tokens, tokens[1:], times):
            assert adapter.rotate_mcp_refresh(
                item.id, h(spent), h(f"access-{new}"), h(new), at + timedelta(hours=1), at
            )
        for spent, at in zip(tokens, times):
            match = adapter.find_mcp_refresh(h(spent), ENV, times[-1])
            assert match.session.id == item.id and match.spent_at == at
        assert adapter.find_mcp_refresh(h("refresh-d"), ENV, times[-1]).spent_at is None
        assert adapter.revoke_mcp_session(item.id)
        for token in tokens:
            assert adapter.find_mcp_refresh(h(token), ENV, times[-1]) is None

    def test_spent_tokens_go_with_a_persons_sessions(self, adapter):
        item = signed_in(adapter)
        adapter.rotate_mcp_refresh(item.id, h("refresh-a"), h("x"), h("y"), NOW, NOW)
        assert adapter.revoke_mcp_person_sessions(item.person_id) == 1
        assert adapter.find_mcp_refresh(h("refresh-a"), ENV, NOW) is None

    def test_concurrent_rotation_has_one_winner(self, adapter):
        item = signed_in(adapter)
        barrier = Barrier(8)

        def rotate(index):
            barrier.wait()
            return adapter.rotate_mcp_refresh(
                item.id,
                h("refresh-a"),
                h(f"access-{index}x"),
                h(f"refresh-{index}x"),
                NOW + timedelta(hours=1),
                NOW,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(rotate, range(8)))
        assert sum(r is not None for r in results) == 1

    def test_refresh_lookup_checks_environment_and_session_expiry(self, adapter):
        item = signed_in(adapter)
        assert adapter.find_mcp_refresh(h("refresh-a"), "misty:staging", NOW) is None
        assert adapter.find_mcp_refresh(h("refresh-a"), ENV, item.expires_at) is None
        assert adapter.find_mcp_refresh(h("unknown"), ENV, NOW) is None

    def test_revoking_a_session_ends_all_its_tokens(self, adapter):
        item = signed_in(adapter)
        other = signed_in(adapter, "b", item.person_id)
        assert adapter.revoke_mcp_session(item.id)
        assert not adapter.revoke_mcp_session(item.id)
        assert adapter.get_mcp_session_by_access(h("access-a"), ENV, NOW) is None
        assert adapter.find_mcp_refresh(h("refresh-a"), ENV, NOW) is None
        assert adapter.get_mcp_session_by_access(h("access-b"), ENV, NOW).id == other.id

    def test_revoking_a_person_ends_only_their_sessions(self, adapter):
        person = uuid4()
        signed_in(adapter, "a", person)
        signed_in(adapter, "b", person)
        bystander = signed_in(adapter, "c")
        assert adapter.revoke_mcp_person_sessions(person) == 2
        assert adapter.revoke_mcp_person_sessions(person) == 0
        assert adapter.get_mcp_session_by_access(h("access-a"), ENV, NOW) is None
        assert adapter.get_mcp_session_by_access(h("access-b"), ENV, NOW) is None
        assert adapter.get_mcp_session_by_access(h("access-c"), ENV, NOW).id == bystander.id

    def test_new_requests_prune_expired_state(self, adapter):
        stale = pending(adapter, "stale")
        pending(adapter, "unused")
        unused = session()
        assert adapter.complete_mcp_auth_request(h("unused"), unused, h("unused-code"), NOW)
        live = signed_in(adapter)
        later = NOW + timedelta(minutes=11)
        pending(adapter, "fresh", later)
        assert adapter.get_mcp_auth_request(h("stale"), stale.created_at) is None
        # An unredeemed code's session is gone even if checked at its own time.
        assert adapter.get_mcp_code(h("unused-code"), NOW) is None
        assert adapter.find_mcp_refresh(h("refresh-a"), ENV, later).session.id == live.id
