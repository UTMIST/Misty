from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, Field

from contracts.github import GitHubProviderError
from contracts.github_memberships import GitHubRoster


class _ConnectorTeam(BaseModel):
    organization_id: int = Field(gt=0, strict=True)
    team_id: int = Field(gt=0, strict=True)
    slug: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9-]+$")
    name: str = Field(min_length=1, max_length=100)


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
                method,
                self.url + path,
                headers={"X-API-Key": self.key},
                follow_redirects=False,
                **kwargs,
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
            if r.status_code != 200:
                raise GitHubProviderError("provider_unavailable")
            team = _ConnectorTeam.model_validate(r.json())
            if team.organization_id != organization_id:
                raise GitHubProviderError("organization_mismatch")
            return team.model_dump()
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
        self,
        team_id: UUID,
        *,
        organization_id: int,
        attempt_id: UUID,
        reconcile_only: bool,
        recovery_team_id: int | None = None,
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
                **({"recovery_team_id": recovery_team_id} if recovery_team_id is not None else {}),
            },
        )


class _LinkStatus(BaseModel):
    status: str
    github_id: int | None = Field(default=None, gt=0, strict=True)
    login: str | None = None
    generation: UUID | None = None


class HttpGitHubMembershipsClient:
    def __init__(self, *, url: str, key: str, client: httpx.Client | None = None):
        self.url = url.rstrip("/")
        self.key = key
        self.client = client or httpx.Client(timeout=25)

    def _request(self, method, path, *, write=False, **kwargs):
        if not self.url or not self.key:
            raise GitHubProviderError("not_configured")
        try:
            response = self.client.request(
                method,
                self.url + path,
                headers={"X-API-Key": self.key},
                follow_redirects=False,
                **kwargs,
            )
            if response.status_code == 429:
                raise GitHubProviderError("rate_limited")
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError()
            if response.status_code == 200:
                return result
            detail = result.get("detail")
            if (
                path == "/github/oauth/status"
                and response.status_code == 409
                and detail == "directory_binding_rejected"
            ):
                return {"status": "unlinked"}
            code = detail.get("code") if isinstance(detail, dict) else None
            if code in {
                "stale_roster",
                "organization_owner",
                "organization_membership_required",
                "pagination_limit",
                "not_configured",
                "nested_team_unsupported",
                "idp_managed_team_unsupported",
                "not_found",
                "organization_mismatch",
                "provider_forbidden",
                "provider_timeout",
                "inconsistent_provider_roster",
                "invalid_app_key",
                "invalid_provider_response",
                "sync_busy",
                "membership_rejected",
            }:
                raise GitHubProviderError(
                    code, uncertain=write and detail.get("uncertain") is not False
                )
        except (httpx.HTTPError, ValueError):
            pass
        raise GitHubProviderError("provider_unavailable", uncertain=write)

    def linked(self, member):
        if (
            not member.discord_id
            or not member.github_id
            or not member.generation
            or not member.login
        ):
            return False
        try:
            status = _LinkStatus.model_validate(
                self._request(
                    "POST",
                    "/github/oauth/status",
                    json={"person_id": str(member.person_id), "discord_id": member.discord_id},
                    timeout=10,
                )
            )
        except ValueError:
            raise GitHubProviderError("invalid_link_status") from None
        if status.status == "linked":
            if status.generation is None or status.github_id is None or status.login is None:
                raise GitHubProviderError("invalid_link_status")
            return (status.github_id, status.generation, status.login.lower()) == (
                member.github_id,
                member.generation,
                member.login.lower(),
            )
        if status.status in ("unlinked", "reauthorization_required", "awaiting_confirmation"):
            return False
        raise GitHubProviderError("invalid_link_status")

    def snapshot(self, mapping):
        try:
            roster = GitHubRoster.model_validate(
                self._request(
                    "GET",
                    f"/github/teams/{mapping.github_team_id}/memberships",
                    params={"organization_id": mapping.organization_id},
                )
            )
        except ValueError:
            raise GitHubProviderError("invalid_provider_response") from None
        if (
            roster.organization_id != mapping.organization_id
            or roster.team_id != mapping.github_team_id
        ):
            raise GitHubProviderError("provider_identity_mismatch")
        return roster

    def eligible(self, organization_id, member):
        result = self._request(
            "POST",
            "/github/teams/membership-eligibility",
            json={
                "organization_id": organization_id,
                "github_id": member.github_id,
                "login": member.login,
            },
            timeout=8,
        )
        if type(result.get("eligible")) is not bool:
            raise GitHubProviderError("invalid_provider_response")
        return result["eligible"]

    def change(self, mapping, revision, member, action) -> Literal["active", "pending", "removed"]:
        state = self._request(
            "POST",
            f"/github/teams/{mapping.github_team_id}/memberships",
            write=True,
            json={
                "organization_id": mapping.organization_id,
                "expected_revision": revision,
                "github_id": member.github_id,
                "login": member.login,
                "action": action,
            },
        ).get("state")
        if (action == "add" and state in ("active", "pending")) or (
            action == "remove" and state == "removed"
        ):
            return state
        raise GitHubProviderError("invalid_provider_response", uncertain=True)
