import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from contracts.github_teams import GitHubTeamError, ProvisionTeam
from src.sources.github_teams import GitHubTeamsProvider


def test_uncertain_provision_reconciles_without_second_post():
    tid, attempt = uuid4(), uuid4()
    posted = []
    team = {
        "id": 77,
        "organization": {"id": 123},
        "slug": f"misty-{tid.hex}",
        "name": "Managed",
        "parent": None,
    }

    def handle(request):
        if request.method == "POST":
            posted.append(True)
            team["description"] = json.loads(request.content)["description"]
            raise httpx.ReadTimeout("secret response", request=request)
        if request.url.path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        if request.url.path.endswith("/team-sync/group-mappings"):
            return httpx.Response(404)
        if request.url.path.endswith("/teams"):
            return httpx.Response(200, json=[])
        if not posted:
            return httpx.Response(404)
        return httpx.Response(200, json=team)

    client = httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handle))
    provider = GitHubTeamsProvider(
        token="sensitive", organization_id=123, organization="UTMIST", client=client
    )
    with pytest.raises(GitHubTeamError) as e:
        provider.provision(tid, organization_id=123, attempt_id=attempt, reconcile_only=False)
    assert e.value.uncertain and "secret" not in str(e.value)
    assert (
        provider.provision(
            tid, organization_id=123, attempt_id=attempt, reconcile_only=True
        ).team_id
        == 77
    )
    assert len(posted) == 1


def test_wrong_org_and_nested_rejected():
    def handle(request):
        if request.url.path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        return httpx.Response(200, json={"id": 77, "organization": {"id": 999}})

    p = GitHubTeamsProvider(
        token="secret",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    with pytest.raises(GitHubTeamError, match="organization_mismatch"):
        p.inspect(77, organization_id=123)


@pytest.mark.parametrize("unsupported", ["nested", "idp"])
def test_unsupported_managed_team_is_rejected(unsupported):
    def handle(request):
        path = request.url.path
        if path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        if path.endswith("/team-sync/group-mappings"):
            return httpx.Response(200, json={"groups": [{"group_id": "external"}]})
        if path.endswith("/teams"):
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json={
                "id": 77,
                "organization": {"id": 123},
                "slug": "flat",
                "name": "Flat",
                "parent": {"id": 1} if unsupported == "nested" else None,
            },
        )

    provider = GitHubTeamsProvider(
        token="secret",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    with pytest.raises(
        GitHubTeamError,
        match="nested_team_unsupported"
        if unsupported == "nested"
        else "idp_managed_team_unsupported",
    ):
        provider.inspect(77, organization_id=123)


@pytest.mark.parametrize("failed_path", ["/orgs/UTMIST", "/organizations/123/team/77/teams"])
def test_auxiliary_404_does_not_report_team_deleted(failed_path):
    def handle(request):
        if request.url.path == failed_path:
            return httpx.Response(404)
        if request.url.path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        return httpx.Response(
            200, json={"id": 77, "organization": {"id": 123}, "slug": "live", "name": "Live"}
        )

    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    with pytest.raises(GitHubTeamError, match="inspection_unavailable"):
        provider.inspect(77, organization_id=123)


@pytest.mark.parametrize("failure", ["org", "lookup", "rejected", "timeout", "invalid", "server"])
def test_provision_retryability_tracks_whether_a_create_might_have_succeeded(failure):
    posts = []

    def handle(request):
        if request.url.path == "/orgs/UTMIST":
            return (
                httpx.Response(503) if failure == "org" else httpx.Response(200, json={"id": 123})
            )
        if request.method == "GET":
            return httpx.Response(503 if failure == "lookup" else 404)
        posts.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("ambiguous", request=request)
        if failure == "invalid":
            return httpx.Response(201, text="invalid JSON")
        return httpx.Response(503 if failure == "server" else 403)

    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    with pytest.raises(GitHubTeamError) as error:
        provider.provision(uuid4(), organization_id=123, attempt_id=uuid4(), reconcile_only=False)
    assert error.value.retryable is (failure in ("org", "lookup", "rejected"))
    assert error.value.uncertain is (failure in ("timeout", "invalid", "server"))
    assert bool(posts) is (failure not in ("org", "lookup"))


def test_mismatched_configured_org_blocks_all_github_calls():
    def unexpected(request):
        pytest.fail(f"unexpected GitHub request: {request.method}")

    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=456,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(unexpected)
        ),
    )
    with pytest.raises(GitHubTeamError, match="organization_mismatch"):
        provider.inspect(77, organization_id=123)
    for reconcile_only in (False, True):
        with pytest.raises(GitHubTeamError, match="organization_mismatch"):
            provider.provision(
                uuid4(), organization_id=123, attempt_id=uuid4(), reconcile_only=reconcile_only
            )


def test_existing_team_requires_explicit_adoption_unless_marker_matches_recovery():
    tid, attempt = uuid4(), uuid4()
    found = True
    posts = []

    def handle(request):
        path = request.url.path
        if path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        if path.endswith("/team-sync/group-mappings"):
            return httpx.Response(404)
        if request.method == "POST":
            posts.append(request)
            return httpx.Response(201, json={"id": 77})
        if path.endswith("/teams"):
            return httpx.Response(200, json=[])
        if path == "/organizations/123/team/77" or found:
            return httpx.Response(
                200,
                json={
                    "id": 77,
                    "organization": {"id": 123},
                    "name": "Existing",
                    "slug": f"misty-{tid.hex}",
                    "description": (
                        json.loads(posts[-1].content)["description"]
                        if posts
                        else f"Misty managed team {tid} attempt {uuid4()}"
                    ),
                },
            )
        return httpx.Response(404)

    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    for reconcile_only in (False, True):
        with pytest.raises(GitHubTeamError, match="name_conflict") as error:
            provider.provision(
                tid, organization_id=123, attempt_id=attempt, reconcile_only=reconcile_only
            )
        assert error.value.retryable is (not reconcile_only)
    assert posts == []
    found = False
    assert (
        provider.provision(
            tid, organization_id=123, attempt_id=uuid4(), reconcile_only=False
        ).team_id
        == 77
    )
    assert len(posts) == 1


@pytest.mark.parametrize("children", [None, {}, "", False])
def test_inspection_rejects_malformed_child_team_list(children):
    def handle(request):
        if request.url.path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        if request.url.path == "/organizations/123/team/77":
            return httpx.Response(
                200, json={"id": 77, "organization": {"id": 123}, "slug": "flat", "name": "Flat"}
            )
        assert request.url.path == "/organizations/123/team/77/teams"
        return httpx.Response(200, content=json.dumps(children))

    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    with pytest.raises(GitHubTeamError, match="invalid_provider_response"):
        provider.inspect(77, organization_id=123)


def test_inspection_uses_numeric_identity_for_every_team_lookup():
    paths = []

    def handle(request):
        path = request.url.path
        paths.append(path)
        if path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        if path.endswith("/team-sync/group-mappings"):
            return httpx.Response(200, json={"groups": []})
        if path.endswith("/teams"):
            return httpx.Response(200, json=[])
        return httpx.Response(
            200, json={"id": 77, "organization": {"id": 123}, "slug": "renamed", "name": "Renamed"}
        )

    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    assert provider.inspect(77, organization_id=123).slug == "renamed"
    assert paths == [
        "/orgs/UTMIST",
        "/organizations/123/team/77",
        "/organizations/123/team/77/teams",
        "/organizations/123/team/77/team-sync/group-mappings",
    ]


def test_recovery_can_find_renamed_team_by_id_without_adopting_wrong_attempt():
    misty_id, attempt_id = uuid4(), uuid4()
    posts = []

    def handle(request):
        path = request.url.path
        if request.method == "POST":
            posts.append(json.loads(request.content))
            raise httpx.ReadTimeout("lost response", request=request)
        if path == "/orgs/UTMIST":
            return httpx.Response(200, json={"id": 123})
        if path.startswith("/orgs/UTMIST/teams/"):
            return httpx.Response(404)
        if path.endswith("/team-sync/group-mappings"):
            return httpx.Response(200, json={"groups": []})
        if path.endswith("/teams"):
            return httpx.Response(200, json=[])
        team_id = int(path.rsplit("/", 1)[1])
        return httpx.Response(
            200,
            json={
                "id": team_id,
                "organization": {"id": 123},
                "slug": "renamed",
                "name": "Renamed",
                "description": posts[0]["description"] if team_id == 77 else "Unrelated team",
            },
        )

    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(handle)
        ),
    )
    kwargs = {"organization_id": 123, "attempt_id": attempt_id}
    with pytest.raises(GitHubTeamError) as failure:
        provider.provision(misty_id, reconcile_only=False, **kwargs)
    assert failure.value.uncertain
    with pytest.raises(GitHubTeamError, match="creation_unresolved"):
        provider.provision(misty_id, reconcile_only=True, **kwargs)
    with pytest.raises(GitHubTeamError, match="creation_unresolved"):
        provider.provision(misty_id, reconcile_only=True, recovery_team_id=88, **kwargs)
    team = provider.provision(misty_id, reconcile_only=True, recovery_team_id=77, **kwargs)
    assert team.team_id == 77 and team.slug == "renamed"
    assert len(posts) == 1


def test_reconciliation_failure_cannot_release_the_original_attempt():
    provider = GitHubTeamsProvider(
        token="fake",
        organization_id=123,
        organization="UTMIST",
        client=httpx.Client(
            base_url="https://api.github.com",
            transport=httpx.MockTransport(lambda _: httpx.Response(503)),
        ),
    )
    with pytest.raises(GitHubTeamError) as error:
        provider.provision(uuid4(), organization_id=123, attempt_id=uuid4(), reconcile_only=True)
    assert not error.value.retryable


def test_explicit_recovery_id_requires_read_only_request():
    fields = {
        "misty_team_id": uuid4(),
        "organization_id": 123,
        "attempt_id": uuid4(),
        "recovery_team_id": 77,
    }
    with pytest.raises(ValidationError, match="requires read-only reconciliation"):
        ProvisionTeam(**fields)
    assert ProvisionTeam(**fields, reconcile_only=True).recovery_team_id == 77
