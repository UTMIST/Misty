import base64
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from contracts.github_teams import GitHubTeamError, TeamMembershipChange
from src.sources.github_memberships import GitHubMembershipsProvider

TEAM = "/organizations/123/team/77"


class GitHub:
    def __init__(self):
        self.members = {1: "maintainer", 2: "member"}
        self.pages = []
        self.mutations = []
        self.pending = [{"id": 42, "login": "user-3", "role": "direct_member", "email": "secret"}]
        self.fail_page = False
        self.rate_limit = False
        self.wrong_identity = False
        self.org_membership = "active"
        self.org_role = "member"
        self.inherited = False

    def handle(self, request):
        path = request.url.path
        if request.method in ("PUT", "DELETE"):
            self.mutations.append((request.method, path))
            if request.method == "DELETE":
                assert path == TEAM + "/memberships/user-2"
                del self.members[2]
                return httpx.Response(204)
            assert json.loads(request.content) == {"role": "member"}
            return httpx.Response(200, json={"state": "pending", "role": "member"})
        if path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        if path == TEAM:
            return httpx.Response(
                200,
                json={"organization": {"id": 123}, "id": 77, "slug": "flat", "name": "Flat"},
            )
        if path == TEAM + "/teams":
            return httpx.Response(200, json=[])
        if path == TEAM + "/team-sync/group-mappings":
            return httpx.Response(404)
        if path == TEAM + "/invitations":
            return httpx.Response(200, json=self.pending)
        if path == TEAM + "/members":
            role = request.url.params["role"]
            page = request.url.params["page"]
            self.pages.append((role, page))
            if self.rate_limit:
                return httpx.Response(403, headers={"retry-after": "60"}, text="sensitive body")
            if role == "maintainer":
                return httpx.Response(
                    200,
                    json=[
                        {"id": member_id, "login": f"user-{member_id}"}
                        for member_id, member_role in self.members.items()
                        if member_role == "maintainer"
                    ],
                )
            rows = [
                {
                    "id": mid,
                    "login": f"user-{mid}",
                    "role": member_role,
                    "inherited": self.inherited and mid == 2,
                }
                for mid, member_role in self.members.items()
            ]
            if not self.fail_page and len(rows) < 2:
                return httpx.Response(200, json=rows if page == "1" else [])
            if page == "1":
                # The URL in Link is deliberately hostile. Only its relation is used.
                return httpx.Response(
                    200,
                    json=rows[:1],
                    headers={"Link": '<https://example.invalid/token-leak?page=2>; rel="next"'},
                )
            if self.fail_page:
                return httpx.Response(503, text="sensitive body")
            return httpx.Response(200, json=rows[1:])
        if path == "/users/user-2":
            return httpx.Response(200, json={"id": 99 if self.wrong_identity else 2})
        if path == TEAM + "/memberships/user-2":
            return httpx.Response(200, json={"state": "active", "role": self.members[2]})
        if path == "/orgs/UTMIST/memberships/user-4":
            return httpx.Response(
                200,
                json={
                    "organization": {"id": 123},
                    "user": {"id": 4},
                    "state": self.org_membership,
                    "role": self.org_role,
                },
            )
        if path == TEAM + "/memberships/user-4":
            return httpx.Response(404)
        raise AssertionError(path)


def make_provider(handler):
    return GitHubMembershipsProvider(
        app_id=11,
        installation_id=22,
        private_key="unused",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handler)
        ),
    )


def change(revision, github_id=2, action="remove"):
    return TeamMembershipChange(
        organization_id=123,
        expected_revision=revision,
        github_id=github_id,
        login=f"user-{github_id}",
        action=action,
    )


def test_pagination_roles_pending_stale_guard_and_numeric_identity(monkeypatch):
    github = GitHub()
    provider = make_provider(github.handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    snapshot = provider.snapshot(77, organization_id=123)
    assert snapshot.slug == "flat"
    assert [(m.github_id, m.role) for m in snapshot.members] == [(1, "maintainer"), (2, "member")]
    assert ("all", "2") in github.pages
    assert snapshot.pending[0].model_dump() == {
        "invitation_id": 42,
        "login": "user-3",
        "role": "direct_member",
    }
    github.members[2] = "maintainer"
    with pytest.raises(GitHubTeamError, match="stale_roster"):
        provider.change(77, change(snapshot.revision))
    github.members[2] = "member"
    github.wrong_identity = True
    with pytest.raises(GitHubTeamError, match="stale_roster"):
        provider.change(77, change(snapshot.revision))
    assert github.mutations == []
    github.wrong_identity = False
    assert provider.change(77, change(snapshot.revision)) == "removed"
    with pytest.raises(GitHubTeamError, match="stale_roster"):
        provider.change(77, change(snapshot.revision))
    assert github.mutations == [("DELETE", TEAM + "/memberships/user-2")]


def full_profile(login, github_id):
    url = f"https://api.github.com/users/{login}"
    row = {
        "id": github_id,
        "login": login,
        "node_id": "U_kgDOB12345",
        "avatar_url": f"https://avatars.githubusercontent.com/u/{github_id}?v=4",
        "gravatar_id": "",
        "url": url,
        "html_url": f"https://github.com/{login}",
        "type": "User",
        "site_admin": False,
        "user_view_type": "public",
    }
    for field in ("followers", "subscriptions", "repos", "received_events"):
        row[f"{field}_url"] = f"{url}/{field}"
    row["organizations_url"] = url + "/orgs"
    row["following_url"] = url + "/following{/other_user}"
    row["gists_url"] = url + "/gists{/gist_id}"
    row["starred_url"] = url + "/starred{/owner}{/repo}"
    row["events_url"] = url + "/events{/privacy}"
    return row


@pytest.mark.parametrize("collection", ["members", "invitations"])
@pytest.mark.parametrize("member_count", [250, 251])
def test_membership_snapshot_at_pagination_limit(monkeypatch, member_count, collection):
    github = GitHub()
    pages = []

    def handle(request):
        if (
            request.url.path != f"{TEAM}/{collection}"
            or request.url.params.get("role") == "maintainer"
        ):
            return github.handle(request)
        page = int(request.url.params["page"])
        per_page = int(request.url.params["per_page"])
        pages.append(page)
        headers = {}
        if page * per_page < member_count:
            headers["Link"] = f'<{request.url.copy_set_param("page", page + 1)}>; rel="next"'
        rows = [
            {"id": member_id, "login": f"user-{member_id}"}
            for member_id in range(
                (page - 1) * per_page + 1, min(page * per_page, member_count) + 1
            )
        ]
        if collection == "invitations":
            inviter = full_profile("inviter-account-test", 500)
            for row in rows:
                row.update(
                    role="direct_member",
                    inviter=inviter,
                    email="invited-member@example.test",
                    team_count=1,
                    created_at="2026-01-01T00:00:00Z",
                    failed_at=None,
                    failed_reason=None,
                    invitation_teams_url=f"https://api.github.com/orgs/UTMIST/invitations/{row['id']}/teams",
                    invitation_source="member",
                    invitee_id=row["id"],
                    node_id="fixture-invitation-id",
                )
            assert len(httpx.Response(200, json=rows).content) > 65536
        return httpx.Response(200, json=rows, headers=headers)

    provider = make_provider(handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    if member_count == 250:
        snapshot = provider.snapshot(77, organization_id=123)
        if collection == "members":
            assert [member.github_id for member in snapshot.members] == list(range(1, 251))
        else:
            assert [invite.invitation_id for invite in snapshot.pending] == list(range(1, 251))
            assert "inviter" not in snapshot.model_dump_json()
    else:
        with pytest.raises(GitHubTeamError, match="^pagination_limit$"):
            provider.snapshot(77, organization_id=123)
    assert pages == [1, 2, 3, 4, 5]


def test_partial_pagination_and_rate_limits_never_mutate(monkeypatch):
    github = GitHub()
    provider = make_provider(github.handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    snapshot = provider.snapshot(77, organization_id=123)
    github.fail_page = True
    with pytest.raises(GitHubTeamError, match="^provider_unavailable$"):
        provider.change(77, change(snapshot.revision))
    github.rate_limit = True
    with pytest.raises(GitHubTeamError, match="^rate_limited$"):
        provider.change(77, change(snapshot.revision))
    assert github.mutations == []


def test_inherited_member_cannot_be_removed(monkeypatch):
    github = GitHub()
    provider = make_provider(github.handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    revision = provider.snapshot(77, organization_id=123).revision

    github.inherited = True
    with pytest.raises(GitHubTeamError, match="nested_team_unsupported"):
        provider.change(77, change(revision))
    assert github.mutations == []


def test_add_requires_current_org_membership_and_preserves_pending_state(monkeypatch):
    github = GitHub()
    provider = make_provider(github.handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    revision = provider.snapshot(77, organization_id=123).revision
    github.org_membership = "pending"
    with pytest.raises(GitHubTeamError, match="organization_membership_required"):
        provider.change(77, change(revision, 4, "add"))
    assert github.mutations == []
    github.org_membership = "active"
    assert provider.change(77, change(revision, 4, "add")) == "pending"
    assert github.mutations == [("PUT", TEAM + "/memberships/user-4")]


def test_installation_mints_org_only_credentials_and_renews(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    mints = []

    def handle(request):
        if request.method == "POST":
            assert request.url.path == "/app/installations/22/access_tokens"
            assert json.loads(request.content) == {"permissions": {"members": "write"}}
            header, claims, signature = request.headers["authorization"].split()[1].split(".")
            decoded = json.loads(base64.urlsafe_b64decode(claims + "=="))
            assert decoded["iss"] == "11"
            key.public_key().verify(
                base64.urlsafe_b64decode(signature + "=="),
                f"{header}.{claims}".encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            mints.append(True)
            return httpx.Response(
                201,
                json={
                    "permissions": {"members": "write"},
                    "token": "fixture-installation-token",
                    "expires_at": (now + timedelta(hours=1)).isoformat(),
                },
            )
        if request.url.path == "/app/installations/22":
            return httpx.Response(
                200,
                json={
                    "id": 22,
                    "target_type": "Organization",
                    "account": {"id": 123},
                },
            )
        assert request.headers["authorization"] == "Bearer fixture-installation-token"
        return httpx.Response(
            200,
            json={
                "organization": {"id": 123},
                "user": {"id": 4},
                "state": "active",
                "role": "member",
            },
        )

    provider = make_provider(handle)
    provider.private_key = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    import src.sources.github_memberships as module

    monkeypatch.setattr(module, "time", lambda: now.timestamp())
    assert provider.eligible(123, 4, "user-4")
    assert provider.eligible(123, 4, "user-4") and len(mints) == 1
    provider.token_expires = now.timestamp() + 59
    assert provider.eligible(123, 4, "user-4") and len(mints) == 2


@pytest.mark.parametrize("full", ["members", "pending"])
def test_full_collection_blocks_add_but_allows_removal(monkeypatch, full):
    github = GitHub()
    if full == "pending":
        github.members.pop(1)
        github.pending.append({"id": 43, "login": None, "role": "direct_member"})
    monkeypatch.setattr("src.sources.github_memberships.PAGE_SIZE", 1 if full == "members" else 2)
    monkeypatch.setattr("src.sources.github_memberships.MAX_PAGES", 2 if full == "members" else 1)
    provider = make_provider(github.handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    snapshot = provider.snapshot(77, organization_id=123)
    with pytest.raises(GitHubTeamError, match="pagination_limit"):
        provider.change(77, change(snapshot.revision, 4, "add"))
    assert github.mutations == []
    assert provider.change(77, change(snapshot.revision)) == "removed"


@pytest.mark.parametrize(
    "role,code", [("admin", "organization_owner"), ("unknown", "invalid_provider_response")]
)
def test_organization_role_checked_in_preview_and_before_put(monkeypatch, role, code):
    github = GitHub()
    provider = make_provider(github.handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    revision = provider.snapshot(77, organization_id=123).revision
    assert provider.eligible(123, 4, "user-4")
    github.org_role = role
    with pytest.raises(GitHubTeamError, match=code):
        provider.eligible(123, 4, "user-4")
    with pytest.raises(GitHubTeamError, match=code):
        provider.change(77, change(revision, 4, "add"))
    assert github.mutations == []


def test_invitation_response_still_has_a_byte_limit(monkeypatch):
    github = GitHub()
    github.pending[0]["inviter"] = {"login": "x" * (201 * 1024)}
    provider = make_provider(github.handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    with pytest.raises(GitHubTeamError, match="invalid_provider_response"):
        provider.snapshot(77, organization_id=123)


@pytest.mark.parametrize(
    "body,code,status",
    [
        (
            {"message": "You have exceeded a secondary rate limit. Please wait."},
            "rate_limited",
            429,
        ),
        ({"message": "Resource not accessible by integration"}, "provider_forbidden", 502),
        ({"other": "secondary rate limit"}, "provider_forbidden", 502),
        ({"message": "secondary rate limit" + "x" * 65536}, "provider_forbidden", 502),
        (None, "provider_forbidden", 502),
    ],
)
def test_forbidden_with_remaining_quota(monkeypatch, body, code, status, caplog):
    from fastapi import HTTPException

    from src.api.routers.github_teams import membership_snapshot

    def handle(request):
        content = json.dumps({**body, "private": "sensitive fixture"}) if body else "invalid JSON"
        return httpx.Response(403, headers={"X-RateLimit-Remaining": "999"}, content=content)

    provider = make_provider(handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    with pytest.raises(HTTPException) as caught:
        membership_snapshot(team_id=77, organization_id=123, provider=provider)
    assert caught.value.status_code == status
    assert caught.value.detail["code"] == code
    assert "sensitive fixture" not in str(caught.value.detail) + caplog.text


@pytest.mark.parametrize("oversized", [False, True])
def test_full_member_and_maintainer_profiles(monkeypatch, oversized):
    github = GitHub()
    rows = []
    for index in range(50):
        login = "a" * 37 + f"{index:02d}"
        row = full_profile(login, 123456789 + index)
        row.update(role="maintainer", inherited=False)
        rows.append(row)
    assert 65536 < len(httpx.Response(200, json=rows).content) < 200 * 1024
    if oversized:
        rows[0]["extra"] = "x" * (200 * 1024)

    def handle(request):
        if request.url.path == TEAM + "/members":
            return httpx.Response(200, json=rows)
        return github.handle(request)

    provider = make_provider(handle)
    monkeypatch.setattr(provider, "_get_token", lambda **_: "test")
    if oversized:
        with pytest.raises(GitHubTeamError, match="invalid_provider_response"):
            provider.snapshot(77, organization_id=123)
    else:
        roster = provider.snapshot(77, organization_id=123)
        assert len(roster.members) == 50
        assert all(member.role == "maintainer" for member in roster.members)
