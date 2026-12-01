import json

import httpx
import pytest

from contracts.github_oauth import GitHubOAuthError
from src.sources.github_directory import HttpGitHubDirectory


def test_generation_is_sent_on_write_and_delete():
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "PUT":
            return httpx.Response(200, json={"person_id": "person", **json.loads(request.content)})
        return httpx.Response(204)

    directory = HttpGitHubDirectory(
        "https://directory.example",
        "key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    directory.verify("person", "123", 77, "name", "generation")
    assert b'"generation":"generation"' in requests[0].content
    directory.unlink("person", "generation")
    assert requests[1].url.params["generation"] == "generation"


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_directory_dependency_errors_are_not_revocations(status):
    directory = HttpGitHubDirectory(
        "https://directory.example",
        "key",
        client=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status))),
    )
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        directory.validate("person", "123")


@pytest.mark.parametrize("status", [202, 302, 307, 308])
@pytest.mark.parametrize("operation", ["verify", "unlink"])
def test_mutations_fail_on_unexpected_status_without_following_redirects(status, operation):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://other.example"})

    directory = HttpGitHubDirectory(
        "https://directory.example",
        "fake",
        client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
    )
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        if operation == "verify":
            directory.verify("person", "123", 77, "name", "generation")
        else:
            directory.unlink("person", "generation")
    assert len(requests) == 1


@pytest.mark.parametrize(
    "response",
    [{}, {"person_id": "person", "github_id": 77, "login": "name", "generation": "older"}, []],
)
def test_verification_requires_the_requested_identity_in_the_response(response):
    directory = HttpGitHubDirectory(
        "https://directory.example",
        "fake",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
        ),
    )
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        directory.verify("person", "123", 77, "name", "generation")
