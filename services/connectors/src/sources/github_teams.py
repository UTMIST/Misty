"""Bounded administrative GitHub calls. Never imports FastAPI or logs payloads."""

import json
from time import monotonic
from uuid import UUID

import httpx

from contracts.github_teams import GitHubTeam, GitHubTeamError


def _secondary_rate_limit(response: httpx.Response, deadline: float | None) -> bool:
    # A 403 can carry a secondary limit only in its JSON message. Never expose the body.
    content = bytearray()
    for chunk in response.iter_bytes(chunk_size=4096):
        if deadline is not None and monotonic() >= deadline:
            raise GitHubTeamError("provider_timeout")
        if len(content) + len(chunk) > 65536:
            return False
        content.extend(chunk)
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        return False
    message = body.get("message") if isinstance(body, dict) else None
    return isinstance(message, str) and "secondary rate limit" in message.lower()


class GitHubTeamsProvider:
    def __init__(
        self,
        *,
        token: str,
        organization_id: int,
        organization: str,
        timeout: float = 15,
        client: httpx.Client | None = None,
    ):
        self.token = token
        self.organization_id = organization_id
        self.organization = organization
        self.timeout = timeout
        self.client = client or httpx.Client(base_url="https://api.github.com", timeout=timeout)

    def _request(self, method, path, **kwargs):
        return self._read_response(method, path, **kwargs)[0]

    def _get_token(self, *, deadline=None):
        return self.token

    def _read_response(
        self, method, path, *, expected=None, deadline=None, auth=None, max_bytes=65536, **kwargs
    ):
        if not self.organization_id:
            raise GitHubTeamError("not_configured")
        if deadline is not None and monotonic() >= deadline:
            raise GitHubTeamError("provider_timeout")
        token = auth or self._get_token(deadline=deadline)
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise GitHubTeamError("provider_timeout")
            kwargs["timeout"] = min(self.timeout, remaining)
        if not token:
            raise GitHubTeamError("not_configured")
        try:
            with self.client.stream(
                method,
                path,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                follow_redirects=False,
                **kwargs,
            ) as r:
                if r.status_code == 429 or (
                    r.status_code == 403
                    and (
                        r.headers.get("x-ratelimit-remaining") == "0"
                        or "retry-after" in r.headers
                        or _secondary_rate_limit(r, deadline)
                    )
                ):
                    raise GitHubTeamError("rate_limited")
                if r.status_code == 404:
                    raise GitHubTeamError("not_found")
                if r.status_code in (401, 403):
                    raise GitHubTeamError("provider_forbidden")
                if r.status_code == 422 and method in ("PUT", "DELETE"):
                    raise GitHubTeamError("membership_rejected")
                if not 200 <= r.status_code < 300:
                    raise GitHubTeamError(
                        "provider_unavailable", uncertain=method != "GET" and r.status_code != 422
                    )
                if expected is not None and r.status_code != expected:
                    raise GitHubTeamError("invalid_provider_response", uncertain=method != "GET")
                if r.status_code == 204 and expected == 204:
                    return None, False
                content = bytearray()
                for chunk in r.iter_bytes():
                    content.extend(chunk)
                    if deadline is not None and monotonic() >= deadline:
                        raise GitHubTeamError("provider_timeout", uncertain=method != "GET")
                    if len(content) > max_bytes:
                        raise GitHubTeamError(
                            "invalid_provider_response", uncertain=method != "GET"
                        )
                return json.loads(content), "next" in r.links
        except httpx.HTTPError:
            raise GitHubTeamError("provider_unavailable", uncertain=method != "GET") from None
        except ValueError:
            raise GitHubTeamError("invalid_provider_response", uncertain=method != "GET") from None

    def _org(self, organization_id, *, deadline=None):
        if not self.organization_id:
            raise GitHubTeamError("not_configured")
        if organization_id != self.organization_id:
            raise GitHubTeamError("organization_mismatch")
        data = self._request("GET", f"/orgs/{self.organization}", deadline=deadline, expected=200)
        if (
            not isinstance(data, dict)
            or type(data.get("id")) is not int
            or data["id"] != self.organization_id
        ):
            raise GitHubTeamError("organization_mismatch")

    def _model(self, data):
        try:
            organization_id = data["organization"]["id"]
            if type(organization_id) is not int or organization_id != self.organization_id:
                raise GitHubTeamError("organization_mismatch")
            if data.get("parent") is not None:
                raise GitHubTeamError("nested_team_unsupported")
            return GitHubTeam(
                organization_id=self.organization_id,
                team_id=data["id"],
                name=data["name"],
                slug=data["slug"],
                managed_marker=data.get("description"),
            )
        except (KeyError, TypeError, ValueError):
            raise GitHubTeamError("invalid_provider_response") from None

    def inspect(self, team_id: int, *, organization_id: int, deadline=None) -> GitHubTeam:
        try:
            self._org(organization_id, deadline=deadline)
        except GitHubTeamError as e:
            if e.code == "not_found":
                raise GitHubTeamError("inspection_unavailable") from None
            raise
        return self._inspect_team(team_id, organization_id, deadline=deadline)

    def _inspect_team(self, team_id: int, organization_id: int, *, deadline=None) -> GitHubTeam:
        path = f"/organizations/{organization_id}/team/{team_id}"
        model = self._model(self._request("GET", path, deadline=deadline, expected=200))
        if model.team_id != team_id:
            raise GitHubTeamError("invalid_provider_response")
        try:
            children, has_more = self._read_response(
                "GET", f"{path}/teams", params={"per_page": 1}, deadline=deadline, expected=200
            )
        except GitHubTeamError as e:
            if e.code == "not_found":
                raise GitHubTeamError("inspection_unavailable") from None
            raise
        if not isinstance(children, list):
            raise GitHubTeamError("invalid_provider_response")
        if children or has_more:
            raise GitHubTeamError("nested_team_unsupported")
        # Enterprise team-sync returns current IdP mappings. A 404 can also mean
        # the feature is unavailable; explicit owner review remains mandatory.
        try:
            sync = self._request(
                "GET", f"{path}/team-sync/group-mappings", deadline=deadline, expected=200
            )
        except GitHubTeamError as e:
            if e.code != "not_found":
                raise
        else:
            if not isinstance(sync, dict) or not isinstance(sync.get("groups"), list):
                raise GitHubTeamError("invalid_provider_response")
            if sync["groups"]:
                raise GitHubTeamError("idp_managed_team_unsupported")
        return model

    def provision(
        self,
        team_id: UUID,
        *,
        organization_id: int,
        attempt_id: UUID,
        reconcile_only: bool,
        recovery_team_id: int | None = None,
    ) -> GitHubTeam:
        try:
            self._org(organization_id)
        except GitHubTeamError as e:
            raise GitHubTeamError(e.code, retryable=not reconcile_only) from None
        # The stable slug locates the team; the per-attempt marker proves provenance.
        slug = f"misty-{team_id.hex}"
        marker = f"Misty managed team {team_id} attempt {attempt_id}"
        if recovery_team_id is not None:
            if not reconcile_only or recovery_team_id <= 0:
                raise GitHubTeamError("creation_unresolved")
            return self._recover(recovery_team_id, organization_id, marker)
        try:
            existing = self._request("GET", f"/orgs/{self.organization}/teams/{slug}")
        except GitHubTeamError as e:
            if e.code != "not_found":
                raise GitHubTeamError(e.code, retryable=not reconcile_only) from None
        else:
            if not reconcile_only:
                raise GitHubTeamError("name_conflict", retryable=True)
            candidate = self._model(existing)
            if candidate.managed_marker != marker:
                raise GitHubTeamError("name_conflict")
            return self._recover(candidate.team_id, organization_id, marker)
        if reconcile_only:
            raise GitHubTeamError("creation_unresolved", uncertain=True)
        try:
            data = self._request(
                "POST",
                f"/orgs/{self.organization}/teams",
                json={"name": slug, "description": marker, "privacy": "closed", "repo_names": []},
            )
        except GitHubTeamError as e:
            raise GitHubTeamError(
                e.code, uncertain=e.uncertain, retryable=not e.uncertain
            ) from None
        try:
            created_id = data["id"]
            if type(created_id) is not int or created_id <= 0:
                raise GitHubTeamError("invalid_provider_response")
            return self._recover(created_id, organization_id, marker)
        except (KeyError, TypeError, GitHubTeamError):
            raise GitHubTeamError("creation_unresolved", uncertain=True) from None

    def _recover(self, team_id: int, organization_id: int, marker: str) -> GitHubTeam:
        model = self._inspect_team(team_id, organization_id)
        if model.managed_marker != marker:
            raise GitHubTeamError("creation_unresolved", uncertain=True)
        return model
