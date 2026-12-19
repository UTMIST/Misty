import hashlib
from datetime import datetime, time, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from conftest import build_seed_providers, build_seed_role_kinds
from contracts.github import GitHubProviderError
from contracts.github_memberships import GitHubInvitation, GitHubMember, GitHubRoster
from contracts.types import (
    PersonCreate,
    PersonIdentifierCreate,
    PersonUpdate,
    TeamCreate,
    TeamMembershipCreate,
    TeamUpdate,
)
from src import github_memberships
from src.api.app import create_app
from src.api.deps import get_github_memberships, get_storage
from src.api.hashing import generate_key
from src.config import get_settings
from src.github_memberships import GitHubMembershipSync, MembershipConflict
from src.storage.in_memory import InMemoryStorageAdapter


def github_member(github_id, role="member"):
    return GitHubMember(github_id=github_id, login=f"user-{github_id}", role=role)


class Provider:
    def __init__(self):
        self.members = {11: github_member(11), 12: github_member(12, "maintainer")}
        self.invites = [GitHubInvitation(invitation_id=4, login="user-14", role="direct_member")]
        self.calls = []
        self.fail = None
        self.list_failure = None
        self.add_state = "active"
        self.slug = "github-ops"
        self.stale_links = set()
        self.unknown_accounts = {15}

    def snapshot(self, mapping):
        if self.list_failure:
            raise GitHubProviderError(self.list_failure)
        roster = GitHubRoster(
            organization_id=mapping.organization_id,
            team_id=mapping.github_team_id,
            slug=self.slug,
            revision="0" * 64,
            members=sorted(self.members.values(), key=lambda m: m.github_id),
            pending=self.invites,
        )
        roster.revision = hashlib.sha256(roster.model_dump_json().encode()).hexdigest()
        return roster

    def linked(self, member):
        return member.github_id is not None and member.github_id not in self.stale_links

    def eligible(self, org, member):
        assert org == 123
        return member.github_id not in self.unknown_accounts

    def change(self, mapping, revision, member, action):
        assert self.snapshot(mapping).revision == revision
        self.calls.append((action, member.github_id))
        if self.fail:
            self.fail(action, member)
        if action == "remove":
            del self.members[member.github_id]
            return "removed"
        if self.add_state == "pending":
            self.invites.append(
                GitHubInvitation(invitation_id=99, login=member.login, role="direct_member")
            )
            return "pending"
        self.members[member.github_id] = member
        return "active"


def setup_team(storage):
    team = storage.create_team(TeamCreate(slug="ops", label="Ops"), actor="test")
    storage.reserve_github_mapping(team.id, 123, github_team_id=77, actor="test")
    storage.finish_github_mapping(team.id, 123, 77, "github-ops", "Ops", actor="test")
    return team


def add_directory_member(storage, team, fixture_id, linked=True):
    person = storage.create_person(
        PersonCreate(
            display_name=f"Fixture {fixture_id}", primary_email=f"{fixture_id}@example.test"
        ),
        actor="test",
    )
    membership = storage.create_membership(
        TeamMembershipCreate(
            team_id=team.id,
            person_id=person.id,
            started_at=datetime.now(timezone.utc).date() - timedelta(days=1),
        ),
        actor="test",
    )
    if linked:
        discord_id = str(fixture_id)
        storage.create_person_identifier(
            person.id,
            PersonIdentifierCreate(provider="discord", external_id=discord_id),
            actor="test",
        )
        storage.set_verified_github(
            person.id,
            discord_id,
            fixture_id,
            f"user-{fixture_id}",
            generation=uuid4(),
            actor="test",
        )
    return person, membership


@pytest.fixture
def store():
    return InMemoryStorageAdapter(
        seed_providers=build_seed_providers(), seed_role_kinds=build_seed_role_kinds()
    )


@pytest.mark.parametrize("utc_membership_date", [True], indirect=True)
def test_membership_preview_and_authorize_use_utc_date(store, utc_membership_date, monkeypatch):
    now = datetime.combine(utc_membership_date, time(23, 30), tzinfo=timezone.utc)
    monkeypatch.setattr(github_memberships, "_utcnow", lambda: now)
    team = setup_team(store)
    person, membership = add_directory_member(store, team, 11)
    store.end_membership(membership.id, utc_membership_date + timedelta(days=1), actor="test")
    sync = GitHubMembershipSync(store, Provider())

    preview = sync.preview(team.id)
    assert preview.complete and preview.removals == []
    assert sync.authorize(team.id, person.id).github_id == 11

    now += timedelta(minutes=30)
    assert [member.github_id for member in sync.preview(team.id).removals] == [11]
    with pytest.raises(MembershipConflict, match="current_linked_membership_required"):
        sync.authorize(team.id, person.id)


def check_membership_reconciliation(store):
    team = setup_team(store)
    person, membership = add_directory_member(store, team, 13)
    add_directory_member(store, team, 14)
    add_directory_member(store, team, 15)
    add_directory_member(store, team, 16, linked=False)
    provider = Provider()
    provider.members[10] = github_member(10)
    sync = GitHubMembershipSync(store, provider)
    plan = sync.preview(team.id, protected_github_ids=[10])
    assert plan.complete and plan.plan
    assert [m.github_id for m in plan.adds] == [13]
    assert [m.github_id for m in plan.removals] == [11]
    assert [(m.github_id, m.reason) for m in plan.protected] == [
        (10, "operator_protected"),
        (12, "maintainer"),
    ]
    assert [m.login for m in plan.pending] == ["user-14"]
    assert {m.reason for m in plan.unresolved} == {"unlinked", "organization_membership_required"}
    assert provider.calls == []
    assert store.list_due_github_membership_sync(limit=20) == []
    with pytest.raises(MembershipConflict, match="stale_plan"):
        sync.enable(team.id, plan.plan, actor="admin")
    assert (
        sync.enable(team.id, plan.plan, protected_github_ids=[10], actor="admin").updated_by
        == "admin"
    )
    assert store.get_github_membership_sync(team.id).protected_github_ids == [10]
    assert store.list_due_github_membership_sync(limit=20) == [team.id]
    assert provider.calls == []

    state = sync.reconcile(team.id, actor="runner")
    assert state.run.status == "success"
    assert state.run.drift == 0 and state.run.pending == 1 and state.run.unresolved == 2
    assert state.last_success_at is not None
    assert provider.calls == [("remove", 11), ("add", 13)]
    assert sync.reconcile(team.id, actor="runner").run.status == "success"
    assert len(provider.calls) == 2

    authorization = sync.authorize(team.id, person.id)
    assert authorization.github_id == 13
    store.end_membership(membership.id, datetime.now(timezone.utc).date(), actor="test")
    with pytest.raises(MembershipConflict, match="current_linked_membership_required"):
        sync.authorize(team.id, person.id)
    assert 13 in provider.members
    provider.fail = lambda *_: (_ for _ in ()).throw(GitHubProviderError("provider_unavailable"))
    failure = sync.reconcile(team.id, actor="runner")
    assert failure.run.failures[0].github_id == 13
    assert failure.run.status == "partial"
    assert failure.last_success_at is not None
    assert 13 in provider.members
    with pytest.raises(MembershipConflict, match="current_linked_membership_required"):
        sync.authorize(team.id, person.id)

    provider.fail = None
    provider.members[19] = github_member(19)
    restarted = GitHubMembershipSync(store, provider)
    assert restarted.reconcile(team.id, actor="runner").run.status == "success"
    assert set(provider.members) == {10, 12}
    store.update_team(team.id, TeamUpdate(active=False), actor="test")
    assert store.list_due_github_membership_sync(limit=20) == []
    with pytest.raises(MembershipConflict, match="active_mapping_required"):
        restarted.reconcile(team.id, actor="runner")
    assert set(provider.members) == {10, 12}


def test_membership_reconciliation(store):
    check_membership_reconciliation(store)


def test_rejects_stale_approvals_and_pauses_if_first_run_changed(store, monkeypatch):
    team = setup_team(store)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    plan = sync.preview(team.id)

    import src.github_memberships as module

    now = module._utcnow()
    monkeypatch.setattr(module, "_utcnow", lambda: now + timedelta(seconds=301))
    provider.list_failure = "provider_unavailable"
    with pytest.raises(MembershipConflict, match="stale_plan"):
        sync.enable(team.id, plan.plan, actor="admin")
    provider.list_failure = None

    plan = sync.preview(team.id)
    provider.members[13] = github_member(13)
    with pytest.raises(MembershipConflict, match="stale_plan"):
        sync.enable(team.id, plan.plan, actor="admin")

    plan = sync.preview(team.id)
    add_directory_member(store, team, 17)
    with pytest.raises(MembershipConflict, match="stale_plan"):
        sync.enable(team.id, plan.plan, actor="admin")

    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    provider.members[18] = github_member(18)
    report = sync.reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"
    assert provider.calls == []


def test_rejected_first_write_does_not_authorize_new_drift(store):
    team = setup_team(store)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def change_before_write(*_):
        provider.members[19] = github_member(19)
        raise GitHubProviderError("stale_roster")

    provider.fail = change_before_write
    report = sync.reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"
    assert report.run.failures[0].code == "stale_roster"
    provider.fail = None
    with pytest.raises(MembershipConflict, match="sync_paused"):
        sync.reconcile(team.id, actor="runner")
    assert provider.calls == [("remove", 11)]
    assert set(provider.members) == {11, 12, 19}


def test_noop_run_keeps_approval_until_a_write_is_confirmed(store):
    team = setup_team(store)
    provider = Provider()
    provider.members.pop(11)
    sync = GitHubMembershipSync(store, provider)
    enabled = sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    report = sync.reconcile(team.id, actor="runner")
    assert report.run.status == "success"
    assert enabled.reviewed_fingerprint
    assert report.reviewed_fingerprint == enabled.reviewed_fingerprint

    provider.members[19] = github_member(19)
    report = GitHubMembershipSync(store, provider).reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"
    assert provider.calls == []


def test_incomplete_preview_and_rate_limit_stop_writes(store):
    team = setup_team(store)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    provider.list_failure = "pagination_limit"
    preview = sync.preview(team.id)
    assert not preview.complete and preview.plan is None and preview.removals == []
    assert sync.reconcile(team.id, actor="runner").run.error == "pagination_limit"
    assert provider.calls == []
    provider.list_failure = None

    def rate_limit(*_):
        raise GitHubProviderError("rate_limited")

    provider.fail = rate_limit
    result = sync.reconcile(team.id, actor="runner")
    assert result.run.error == "rate_limited"
    assert provider.calls == [("remove", 11)]
    provider.fail = None
    assert sync.reconcile(team.id, actor="runner").run.status == "success"


def check_first_write_restart(store, *, dispatched, drift):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    change = provider.change

    def crash(mapping, revision, member, action):
        if dispatched:
            change(mapping, revision, member, action)
        raise SystemExit(1)

    provider.change = crash
    with pytest.raises(SystemExit):
        sync.reconcile(team.id, actor="runner")
    state = store.get_github_membership_sync(team.id)
    assert state.run.status == "running" and state.reviewed_fingerprint
    assert state.first_write.action == "remove" and state.first_write.member.github_id == 11
    provider.change = change
    if drift == "roster":
        provider.members[19] = github_member(19)
    elif drift == "rename":
        mapping = store.get_github_mapping(team.id)
        revision = provider.snapshot(mapping).revision
        provider.slug = "renamed-on-github"
        assert provider.snapshot(mapping).revision != revision
        assert store.get_github_mapping(team.id).slug == "github-ops"

    restarted = GitHubMembershipSync(store, provider)
    report = restarted.reconcile(team.id, actor="runner")
    assert report.first_write is None and report.reviewed_fingerprint is None
    if drift:
        assert not report.enabled and report.run.error == "reviewed_plan_changed"
        assert provider.calls == ([("remove", 11)] if dispatched else [])
        assert 13 not in provider.members
    else:
        assert report.enabled and report.run.status == "success"
        assert provider.calls == [("remove", 11), ("add", 13)]


@pytest.mark.parametrize(
    ("dispatched", "drift"),
    [(False, None), (True, None), (False, "roster"), (True, "roster"), (True, "rename")],
)
def test_first_write_restart(store, dispatched, drift):
    check_first_write_restart(store, dispatched=dispatched, drift=drift)


def test_unchanged_plan_retries_the_uncertain_first_write(store):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def timeout(*_):
        raise GitHubProviderError("provider_timeout", uncertain=True)

    provider.fail = timeout
    report = sync.reconcile(team.id, actor="runner")
    assert report.reviewed_fingerprint and report.first_write is not None
    provider.fail = None
    assert sync.reconcile(team.id, actor="runner").run.status == "success"
    assert provider.calls == [("remove", 11), ("remove", 11), ("add", 13)]


def test_pending_add_is_reported_and_never_counted_as_active(store):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    provider.members.pop(11)
    provider.add_state = "pending"
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    report = sync.reconcile(team.id, actor="runner")
    assert report.run.status == "partial" and report.run.error == "pending_provider_confirmation"
    assert 13 not in provider.members
    assert report.reviewed_fingerprint and report.first_write is not None
    report = GitHubMembershipSync(store, provider).reconcile(team.id, actor="runner")
    assert report.enabled and report.run.status == "success" and report.run.pending == 2
    assert report.reviewed_fingerprint is None and report.first_write is None
    assert provider.calls == [("add", 13)]


def test_scope_pause_and_link_generation_invalidation(store, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-key")
    get_settings.cache_clear()
    team = setup_team(store)
    person, _ = add_directory_member(store, team, 13)
    provider = Provider()
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: store
    app.dependency_overrides[get_github_memberships] = lambda: provider
    reader, prefix, hashed = generate_key()
    store.create_api_key(
        name="reader",
        prefix=prefix,
        key_hash=hashed,
        scopes=["github-memberships:read"],
        actor="test",
    )
    with TestClient(app) as client:
        headers = {"X-API-Key": "test-key"}
        read_only = {"X-API-Key": reader}
        path = f"/teams/{team.id}/github-team/memberships"
        authorization = path + f"/authorization/{person.id}"
        assert client.get(path, headers=read_only).json()["enabled"] is False
        preview = client.get(
            path + "/preview", params={"protected_github_ids": 11}, headers=read_only
        ).json()
        assert preview["protected_github_ids"] == [11]
        approval = {"plan": preview["plan"], "protected_github_ids": [11]}
        assert client.post(path + "/enable", headers=read_only, json=approval).status_code == 403
        assert client.get(authorization, headers=read_only).status_code == 403
        assert client.post(path + "/enable", headers=headers, json=approval).json()["enabled"]
        assert client.post(path + "/pause", headers=headers).json()["enabled"] is False
        assert client.post(path + "/enable", headers=headers, json=approval).status_code == 409
        assert client.get(authorization, headers=headers).json()["github_id"] == 13
        identity = store.get_verified_github(person.id)
        store.unlink_verified_github(person.id, generation=identity.generation, actor="test")
        assert client.get(authorization, headers=headers).status_code == 409
    assert provider.calls == []


def test_definitive_member_failure_leaves_other_changes_retryable(store):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def refuse_removal(action, member):
        if action == "remove":
            raise GitHubProviderError("membership_rejected")

    provider.fail = refuse_removal
    report = sync.reconcile(team.id, actor="runner")
    assert report.run.status == "partial" and report.run.drift == 1
    assert [f.github_id for f in report.run.failures] == [11]
    assert provider.calls == [("remove", 11), ("add", 13)]
    provider.fail = None
    assert sync.reconcile(team.id, actor="runner").run.status == "success"
    assert provider.calls == [("remove", 11), ("add", 13), ("remove", 11)]


@pytest.mark.parametrize("reason", ["link_not_current", "organization_membership_required"])
@pytest.mark.parametrize("confirmed_first_write", [False, True])
def test_addition_loses_eligibility_during_reconciliation(store, reason, confirmed_first_write):
    team = setup_team(store)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    if confirmed_first_write:
        sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
        assert sync.reconcile(team.id, actor="runner").run.status == "success"
    add_directory_member(store, team, 13)
    add_directory_member(store, team, 16)
    if not confirmed_first_write:
        provider.members.pop(11)
        sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def revoke_eligibility():
        if reason == "link_not_current":
            provider.stale_links.add(13)
        else:
            provider.unknown_accounts.add(13)

    # Revoke after the initial comparison but before the addition preflight.
    eligible = provider.eligible

    def revoke_after_observation(org, member):
        result = eligible(org, member)
        if member.github_id == 13:
            revoke_eligibility()
        return result

    provider.eligible = revoke_after_observation

    def check_change(action, member):
        if not provider.eligible(123, member):
            raise GitHubProviderError("organization_membership_required")

    provider.fail = check_change
    report = sync.reconcile(team.id, actor="runner")
    assert report.run.status == "partial"
    assert [(f.github_id, f.code) for f in report.run.failures] == [(13, reason)]
    assert report.reviewed_fingerprint is None and report.first_write is None
    assert 13 not in provider.members
    rejected_calls = [("add", 13)] if reason == "organization_membership_required" else []
    if confirmed_first_write:
        assert report.enabled and report.run.error is None
        assert report.retry_cursor.github_id == 16
        assert provider.calls == [("remove", 11), *rejected_calls, ("add", 16)]
        assert 16 in provider.members
    else:
        assert not report.enabled and report.run.error == "reviewed_plan_changed"
        assert report.retry_cursor is None
        assert provider.calls == rejected_calls
        assert 16 not in provider.members
        with pytest.raises(MembershipConflict, match="sync_paused"):
            GitHubMembershipSync(store, provider).reconcile(team.id, actor="runner")
        preview = sync.preview(team.id)
        assert [(member.github_id, member.reason) for member in preview.unresolved] == [
            (13, reason)
        ]
        sync.enable(team.id, preview.plan, actor="admin")
        assert sync.reconcile(team.id, actor="runner").run.status == "success"
        assert provider.calls == [*rejected_calls, ("add", 16)]


def check_retry_cursor(store):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    rejected_ids = range(20, 30)
    provider.members.pop(11)
    provider.members.update({github_id: github_member(github_id) for github_id in rejected_ids})
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def refuse_removal(action, member):
        if action == "remove":
            raise GitHubProviderError("membership_rejected")

    provider.fail = refuse_removal
    for _ in range(3):
        restarted = GitHubMembershipSync(store, provider)
        assert restarted.reconcile(team.id, actor="runner").run.status == "partial"
    assert provider.calls[:11] == [
        *(("remove", github_id) for github_id in rejected_ids),
        ("add", 13),
    ]
    assert 13 in provider.members
    assert provider.calls[11:] == [("remove", github_id) for github_id in range(20, 24)]


def test_retry_cursor_survives_restart(store):
    check_retry_cursor(store)


@pytest.mark.parametrize("drift", ["link", "organization"])
def test_eligibility_changes_during_first_removal_pause_sync(store, drift):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def revoke_during_removal(action, member):
        assert action == "remove"
        if drift == "link":
            provider.stale_links.add(13)
        else:
            provider.unknown_accounts.add(13)

    provider.fail = revoke_during_removal
    report = sync.reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"
    assert report.run.status == "partial"
    provider.members[19] = github_member(19)
    with pytest.raises(MembershipConflict, match="sync_paused"):
        GitHubMembershipSync(store, provider).reconcile(team.id, actor="runner")
    assert provider.calls == [("remove", 11)]


def check_first_write_conflict_and_restore(store, conflict):
    team = setup_team(store)
    person, _ = add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def change_during_removal(action, member):
        assert action == "remove"
        if conflict == "directory_changed":
            store.update_person(person.id, PersonUpdate(active=False), actor="test")
        else:
            provider.slug = "renamed"
            if conflict == "stale_roster":
                raise GitHubProviderError("stale_roster", uncertain=False)

    provider.fail = change_during_removal
    report = sync.reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"
    assert report.first_write is None and report.reviewed_fingerprint is None
    if conflict == "directory_changed":
        store.update_person(person.id, PersonUpdate(active=True), actor="test")
    provider.slug = "github-ops"
    provider.fail = None
    assert (11 in provider.members) == (conflict == "stale_roster")
    restarted = GitHubMembershipSync(store, provider)
    with pytest.raises(MembershipConflict, match="sync_paused"):
        restarted.reconcile(team.id, actor="runner")
    assert provider.calls == [("remove", 11)]
    restarted.enable(team.id, restarted.preview(team.id).plan, actor="admin")
    assert restarted.reconcile(team.id, actor="runner").run.status == "success"
    attempts = 2 if conflict == "stale_roster" else 1
    assert provider.calls == [("remove", 11)] * attempts + [("add", 13)]


@pytest.mark.parametrize("conflict", ["rename", "stale_roster", "directory_changed"])
def test_first_write_conflict_and_restore(store, conflict):
    check_first_write_conflict_and_restore(store, conflict)


def test_rejected_binding_protects_member_without_blocking_removal(store):
    import httpx

    from src.providers.github_teams import HttpGitHubMembershipsClient

    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    assert sync.reconcile(team.id, actor="runner").run.status == "success"

    def rejected(request):
        assert request.url.path == "/github/oauth/status"
        return httpx.Response(409, json={"detail": "directory_binding_rejected"})

    provider.linked = HttpGitHubMembershipsClient(
        url="https://connector.example",
        key="fake",
        client=httpx.Client(transport=httpx.MockTransport(rejected)),
    ).linked
    provider.members[19] = github_member(19)
    preview = sync.preview(team.id)
    assert [m.reason for m in preview.unresolved] == ["link_not_current"]
    assert (13, "link_not_current") in [(m.github_id, m.reason) for m in preview.protected]
    assert sync.reconcile(team.id, actor="runner").run.status == "success"
    assert provider.calls[-1] == ("remove", 19)
    assert 13 in provider.members


def test_owner_needs_manual_review_and_cannot_be_added(store):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    provider.members.pop(11)
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def owner(*_):
        raise GitHubProviderError("organization_owner")

    provider.fail = owner
    report = sync.reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"
    provider.eligible = owner
    preview = sync.preview(team.id)
    assert preview.complete and not preview.adds
    assert [(m.github_id, m.reason) for m in preview.unresolved] == [(13, "organization_owner")]


def test_unchanged_confirmation_can_recover_delayed_removal(store):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    change = provider.change

    def delayed_change(mapping, revision, member, action):
        assert action == "remove" and member.github_id == 11
        return "removed"

    provider.change = delayed_change
    report = sync.reconcile(team.id, actor="runner")
    assert report.enabled and report.first_write and report.reviewed_fingerprint
    assert report.run.error == "provider_changed"
    provider.members.pop(11)
    provider.change = change
    recovered = GitHubMembershipSync(store, provider).reconcile(team.id, actor="runner")
    assert recovered.run.status == "success"
    assert provider.calls == [("add", 13)]


def test_uncertain_stale_roster_retains_restart_recovery(store):
    team = setup_team(store)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def uncertain(*_):
        raise GitHubProviderError("stale_roster", uncertain=True)

    provider.fail = uncertain
    report = sync.reconcile(team.id, actor="runner")
    assert report.enabled and report.first_write and report.reviewed_fingerprint
    assert report.run.error == "stale_roster"
    provider.fail = None
    restarted = GitHubMembershipSync(store, provider)
    assert restarted.reconcile(team.id, actor="runner").run.status == "success"


def test_rate_limit_stops_pass_before_second_team(store, monkeypatch):
    import httpx

    from src import github_memberships_cli as cli
    from src.providers.github_teams import HttpGitHubMembershipsClient

    first = setup_team(store)
    second = store.create_team(TeamCreate(slug="other", label="Other"), actor="test")
    store.reserve_github_mapping(second.id, 123, github_team_id=78, actor="test")
    store.finish_github_mapping(second.id, 123, 78, "other", "Other", actor="test")
    sync = GitHubMembershipSync(store, Provider())
    for team in (first, second):
        sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    queued = store.list_due_github_membership_sync(limit=2)
    assert len(queued) == 2
    requests = []

    def limited(request):
        requests.append(request.url.path)
        return httpx.Response(429, json={"detail": {"code": "rate_limited"}})

    client = HttpGitHubMembershipsClient(
        url="https://connector.example",
        key="fake",
        client=httpx.Client(transport=httpx.MockTransport(limited)),
    )
    monkeypatch.setenv("GITHUB_MEMBERSHIP_CONNECTORS_KEY", "fake")
    monkeypatch.setattr(cli, "get_settings", get_settings.__wrapped__)
    monkeypatch.setattr(cli, "get_storage", lambda: store)
    monkeypatch.setattr(cli, "get_github_memberships", lambda: client)
    assert cli.main([]) == 1
    assert len(requests) == 1
    assert store.get_github_membership_sync(queued[0]).run.error == "rate_limited"
    assert store.get_github_membership_sync(queued[1]).last_attempt_at is None


@pytest.mark.parametrize("after_dispatch", [False, True])
@pytest.mark.parametrize("drift", [False, True])
def test_completed_evidence_at_deadline(store, monkeypatch, after_dispatch, drift):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    now = 0
    monkeypatch.setattr(github_memberships, "monotonic", lambda: now)
    eligible = provider.eligible
    snapshot = provider.snapshot

    def slow_eligibility(org, member):
        nonlocal now
        if bool(provider.calls) == after_dispatch:
            now = github_memberships.TEAM_BUDGET_SECONDS
            return not drift
        return eligible(org, member)

    def bounded_snapshot(mapping):
        assert now < github_memberships.TEAM_BUDGET_SECONDS
        return snapshot(mapping)

    provider.eligible = slow_eligibility
    provider.snapshot = bounded_snapshot
    report = sync.reconcile(team.id, actor="runner")
    assert provider.calls == ([("remove", 11)] if after_dispatch else [])
    assert report.enabled == (not drift)
    if drift:
        assert report.run.error == "reviewed_plan_changed"
        provider.eligible = eligible
        with pytest.raises(MembershipConflict, match="sync_paused"):
            sync.reconcile(team.id, actor="runner")
    else:
        assert report.run.error == "time_budget_exhausted"
        assert report.reviewed_fingerprint


def check_partial_first_write_confirmation(store, monkeypatch, failure, phase, loss):
    team = setup_team(store)
    for github_id in (13, 16):
        add_directory_member(store, team, github_id)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    enabled = store.get_github_membership_sync(team.id)
    assert sorted(enabled.approved_add_ids) == [13, 16]
    assert "approved_add_ids" not in enabled.model_dump()
    now = 0
    monkeypatch.setattr(github_memberships, "monotonic", lambda: now)
    eligible = provider.eligible
    checks = []
    initial = phase == "initial"
    recovering = False

    def interrupted(org, member):
        nonlocal now
        if not initial and not provider.calls:
            return eligible(org, member)
        checks.append(member.github_id)
        if len(checks) == 2:
            raise GitHubProviderError("rate_limited")
        if failure == "time_budget_exhausted":
            now += github_memberships.TEAM_BUDGET_SECONDS
        return not loss or (phase == "recovery" and not recovering)

    provider.eligible = interrupted
    report = sync.reconcile(team.id, actor="runner")
    assert provider.calls == ([] if initial else [("remove", 11)])
    assert report.run.status == ("failed" if initial else "partial")
    restarted = GitHubMembershipSync(store, provider)
    if phase == "recovery":
        assert report.enabled and report.run.error == failure
        recovering = True
        checks.clear()
        report = restarted.reconcile(team.id, actor="runner")
    provider.eligible = eligible
    if loss:
        assert len(checks) == 1
        assert report.run.error == "reviewed_plan_changed"
        assert not report.enabled and report.first_write is None
        with pytest.raises(MembershipConflict, match="sync_paused"):
            restarted.reconcile(team.id, actor="runner")
        assert provider.calls == ([] if initial else [("remove", 11)])
    else:
        assert report.run.error == failure
        assert report.enabled and report.reviewed_fingerprint
        assert report.approved_add_ids == enabled.approved_add_ids
        assert (report.first_write is None) == initial
        assert restarted.reconcile(team.id, actor="runner").run.status == "success"
        assert provider.calls == [("remove", 11), ("add", 13), ("add", 16)]
    assert store.get_github_membership_sync(team.id).approved_add_ids == []


@pytest.mark.parametrize("failure", ["rate_limited", "time_budget_exhausted"])
@pytest.mark.parametrize("phase", ["initial", "confirmation", "recovery"])
@pytest.mark.parametrize("loss", [True, False])
def test_partial_first_write_confirmation(store, monkeypatch, failure, phase, loss):
    check_partial_first_write_confirmation(store, monkeypatch, failure, phase, loss)


def check_roster_drift_before_rate_limit(store, recovery):
    team = setup_team(store)
    add_directory_member(store, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    def limited(*_):
        raise GitHubProviderError("rate_limited")

    eligible = provider.eligible
    if recovery:
        # The removal succeeded, but confirmation was interrupted.
        def interrupt_confirmation(*_):
            provider.eligible = limited

        provider.fail = interrupt_confirmation
        report = sync.reconcile(team.id, actor="runner")
        assert report.enabled and report.first_write and report.run.error == "rate_limited"
        provider.fail = None

    provider.members[99] = github_member(99)
    provider.eligible = limited
    report = GitHubMembershipSync(store, provider).reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"

    del provider.members[99]
    provider.eligible = eligible
    with pytest.raises(MembershipConflict, match="sync_paused"):
        GitHubMembershipSync(store, provider).reconcile(team.id, actor="runner")
    assert provider.calls == ([("remove", 11)] if recovery else [])


@pytest.mark.parametrize("recovery", [False, True])
def test_roster_drift_before_rate_limit(store, recovery):
    check_roster_drift_before_rate_limit(store, recovery)


def test_legacy_review_requires_fresh_approval(store):
    team = setup_team(store)
    provider = Provider()
    sync = GitHubMembershipSync(store, provider)
    state = sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    with store.try_lock_github_membership(team.id, actor="admin") as lock:
        state.reviewed_fingerprint = state.reviewed_fingerprint.split(".")[-1]
        lock.save(state)

    report = sync.reconcile(team.id, actor="runner")
    assert not report.enabled and report.run.error == "reviewed_plan_changed"
    assert provider.calls == []
    sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    assert sync.reconcile(team.id, actor="runner").run.status == "success"
