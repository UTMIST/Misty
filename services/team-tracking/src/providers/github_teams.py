from uuid import UUID

import httpx

from contracts.github import GitHubProviderError


class HttpGitHubTeamsClient:
    def __init__(self, *, url: str, key: str, organization_id: int, client=None):
        self.organization_id = organization_id
        self.url = url.rstrip("/")
        self.key = key
        self.client = client or httpx.Client(timeout=20)

    def _call(self, method, path, *, organization_id, **kwargs):
        if not self.url or not self.key or not self.organization_id:
            raise GitHubProviderError("not_configured")
        try:
            r = self.client.request(
                method, self.url + path, headers={"X-API-Key": self.key}, **kwargs
            )
            if r.status_code >= 400:
                error = r.json()
                detail = error.get("detail") if isinstance(error, dict) else None
                # These exact responses come from connector auth before the handler runs.
                if (r.status_code, detail) in (
                    (401, "Invalid or missing X-API-Key"),
                    (403, "missing scope: github-teams:manage"),
                ):
                    raise GitHubProviderError("connector_auth_rejected", retryable=True)
                code = detail.get("code") if isinstance(detail, dict) else None
                if code not in (
                    "not_found",
                    "not_configured",
                    "organization_mismatch",
                    "nested_team_unsupported",
                    "idp_managed_team_unsupported",
                    "name_conflict",
                    "inspection_unavailable",
                ):
                    code = "provider_unavailable"
                retryable = (
                    isinstance(detail, dict)
                    and detail.get("retryable") is True
                    and detail.get("uncertain") is False
                )
                raise GitHubProviderError(code, retryable=retryable)
            data = r.json()
            if data["organization_id"] != organization_id or not isinstance(data["team_id"], int):
                raise GitHubProviderError("organization_mismatch")
            return data
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise GitHubProviderError("provider_unavailable") from None

    def inspect(self, team_id: int, *, organization_id: int):
        return self._call(
            "GET",
            f"/github/teams/{team_id}",
            organization_id=organization_id,
            params={"organization_id": organization_id},
        )

    def provision(
        self, team_id: UUID, *, organization_id: int, attempt_id: UUID, reconcile_only: bool
    ):
        return self._call(
            "POST",
            "/github/teams",
            organization_id=organization_id,
            json={
                "misty_team_id": str(team_id),
                "organization_id": organization_id,
                "attempt_id": str(attempt_id),
                "reconcile_only": reconcile_only,
            },
        )
