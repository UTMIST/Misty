import httpx

from contracts.github_oauth import GitHubOAuthError


class HttpGitHubDirectory:
    def __init__(self, url, key, client=None):
        self.url, self.key = url.rstrip("/"), key
        self.client = client or httpx.Client(timeout=10)

    def _call(self, method, path, *, expected_status, **kwargs):
        try:
            r = self.client.request(
                method,
                self.url + path,
                headers={"X-API-Key": self.key},
                follow_redirects=False,
                **kwargs,
            )
            if r.status_code >= 500 or r.status_code in (401, 403, 429):
                raise GitHubOAuthError("directory_unavailable")
            if r.status_code >= 400:
                raise GitHubOAuthError("directory_binding_rejected")
            if r.status_code != expected_status:
                raise GitHubOAuthError("directory_unavailable")
            return r.json() if expected_status == 200 else None
        except (httpx.HTTPError, ValueError):
            raise GitHubOAuthError("directory_unavailable") from None

    def validate(self, person_id, discord_id):
        data = self._call("GET", f"/people/by-identifier/discord/{discord_id}", expected_status=200)
        if (
            not isinstance(data, dict)
            or data.get("id") != person_id
            or data.get("active") is not True
        ):
            raise GitHubOAuthError("directory_binding_rejected")

    def verify(self, person_id, discord_id, github_id, login, generation):
        data = self._call(
            "PUT",
            f"/people/{person_id}/github",
            expected_status=200,
            json=dict(
                discord_id=discord_id, github_id=github_id, login=login, generation=generation
            ),
        )

        expected = {
            "person_id": person_id,
            "github_id": github_id,
            "login": login,
            "generation": generation,
        }
        if not isinstance(data, dict) or any(
            data.get(key) != value for key, value in expected.items()
        ):
            raise GitHubOAuthError("directory_unavailable")

    def unlink(self, person_id, generation):
        self._call(
            "DELETE",
            f"/people/{person_id}/github",
            expected_status=204,
            params={"generation": generation},
        )
