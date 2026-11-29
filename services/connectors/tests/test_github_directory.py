import httpx
import pytest

from contracts.github_oauth import GitHubOAuthError
from src.sources.github_directory import HttpGitHubDirectory


def test_generation_is_sent_on_write_and_delete():
    requests = []

    def handler(request):
        requests.append(request)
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
