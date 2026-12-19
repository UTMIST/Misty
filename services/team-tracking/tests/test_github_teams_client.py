from uuid import uuid4

import httpx
import pytest

from contracts.github import GitHubProviderError
from src.providers.github_teams import HttpGitHubTeamsClient


@pytest.mark.parametrize(
    "detail,retryable",
    [
        ({"code": "provider_unavailable", "uncertain": False, "retryable": True}, True),
        ({"code": "provider_unavailable", "uncertain": True, "retryable": True}, False),
        ({"code": "provider_unavailable", "uncertain": False}, False),
        ("invalid", False),
    ],
)
def test_only_explicit_definitive_errors_allow_retry(detail, retryable):
    client = HttpGitHubTeamsClient(
        url="https://connector.example",
        key="fake",
        organization_id=123,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(502, json={"detail": detail})
            )
        ),
    )
    with pytest.raises(GitHubProviderError) as error:
        client.provision(uuid4(), organization_id=123, attempt_id=uuid4(), reconcile_only=False)
    assert error.value.retryable is retryable


def test_lost_connector_response_cannot_allow_retry():
    def handle(request):
        raise httpx.ReadTimeout("ambiguous", request=request)

    client = HttpGitHubTeamsClient(
        url="https://connector.example",
        key="fake",
        organization_id=123,
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    with pytest.raises(GitHubProviderError) as error:
        client.provision(uuid4(), organization_id=123, attempt_id=uuid4(), reconcile_only=False)
    assert not error.value.retryable


@pytest.mark.parametrize(
    "status,body",
    [
        (200, {"organization_id": 123, "team_id": 77}),
        (200, {"organization_id": 123, "team_id": True, "name": "Name", "slug": "name"}),
        (307, {"organization_id": 123, "team_id": 77, "name": "Name", "slug": "name"}),
    ],
)
def test_invalid_connector_success_is_not_a_retry_or_a_mapping(status, body):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, json=body, headers={"Location": "https://elsewhere.example"})

    client = HttpGitHubTeamsClient(
        url="https://connector.example",
        key="fake",
        organization_id=123,
        client=httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True),
    )
    with pytest.raises(GitHubProviderError, match="provider_unavailable") as error:
        client.provision(uuid4(), organization_id=123, attempt_id=uuid4(), reconcile_only=False)
    assert not error.value.retryable
    assert len(requests) == 1


def test_membership_link_requires_matching_current_generation():
    from contracts.github_memberships import DirectoryMember
    from src.providers.github_teams import HttpGitHubMembershipsClient

    generation = uuid4()
    report = {
        "status": "linked",
        "github_id": 44,
        "login": "current",
        "generation": str(generation),
    }
    member = DirectoryMember(
        person_id=uuid4(), github_id=44, login="current", generation=generation, discord_id="566"
    )

    def handle(request):
        assert request.url.path == "/github/oauth/status"
        return httpx.Response(200, json=report)

    client = HttpGitHubMembershipsClient(
        url="https://connector.example",
        key="fake",
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    assert client.linked(member)
    report["generation"] = str(uuid4())
    assert not client.linked(member)
    del report["generation"]
    with pytest.raises(GitHubProviderError, match="invalid_link_status"):
        client.linked(member)


@pytest.mark.parametrize(
    "status,detail", [(503, "directory_binding_rejected"), (409, "unknown_binding_error")]
)
def test_unknown_binding_errors_fail_closed(status, detail):
    from contracts.github_memberships import DirectoryMember
    from src.providers.github_teams import HttpGitHubMembershipsClient

    client = HttpGitHubMembershipsClient(
        url="https://connector.example",
        key="fake",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(status, json={"detail": detail}))
        ),
    )
    member = DirectoryMember(
        person_id=uuid4(), github_id=44, login="current", generation=uuid4(), discord_id="566"
    )
    with pytest.raises(GitHubProviderError, match="provider_unavailable"):
        client.linked(member)
