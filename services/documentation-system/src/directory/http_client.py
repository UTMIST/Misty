from collections.abc import Sequence
from uuid import UUID
from urllib.parse import quote

import httpx
from platform_auth.telemetry import internal_request
from pydantic import BaseModel, Field, TypeAdapter
from typing import Literal

from contracts.directory import DirectoryUnavailable, TeamShareTarget, VerifiedMember

_TIMEOUT = httpx.Timeout(5.0)


class _ChannelTeams(BaseModel):
    guild_id: str
    channel_id: str
    team_ids: list[UUID]


class _GroupState(BaseModel):
    team_id: UUID
    group_email: str = Field(min_length=1)
    group_name: str | None = None
    status: Literal["synced", "needs_external_members", "failed"]


class HttpDirectoryClient:
    """Validates directory ids and fetches display labels over team-tracking's
    HTTP API. A 404 means 'no such record' (returns None); connection failure
    or 5xx means 'directory unavailable' (raises DirectoryUnavailable)."""

    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        # A single reused httpx.Client keeps connections alive/pooled across
        # calls. Tests inject their own (MockTransport) client; production
        # callers get one shared instance (see src.api.deps.get_directory,
        # which caches the adapter so this client is built once).
        self._client = client or httpx.Client(timeout=_TIMEOUT)

    def _get_label(self, path: str, label_field: str) -> str | None:
        try:
            resp = internal_request(
                self._client.get, f"{self._base_url}{path}", headers={"X-API-Key": self._api_key}
            )
        except httpx.HTTPError as e:
            raise DirectoryUnavailable(f"directory unreachable: {e}") from e
        if resp.status_code == 404:
            return None
        if not (200 <= resp.status_code < 300):
            raise DirectoryUnavailable(f"directory returned {resp.status_code}")
        return resp.json().get(label_field)

    def get_team_label(self, team_id: UUID) -> str | None:
        return self._get_label(f"/teams/{team_id}", "label")

    def get_person_id_by_discord(self, discord_id: str) -> UUID | None:
        return self._get_id(f"/people/by-identifier/discord/{quote(discord_id, safe='')}")

    def get_meeting_audience(self, guild_id: str, channel_id: str) -> dict[UUID, str]:
        try:
            response = internal_request(
                self._client.get,
                f"{self._base_url}/channels/{guild_id}/{channel_id}/teams",
                headers={"X-API-Key": self._api_key},
            )
            if response.status_code != 200:
                raise ValueError("channel unavailable")
            channel = _ChannelTeams.model_validate(response.json())
            if channel.guild_id != guild_id or channel.channel_id != channel_id:
                raise ValueError("wrong channel")
            if not channel.team_ids:
                return {}
            response = internal_request(
                self._client.get,
                f"{self._base_url}/teams/google-groups",
                headers={"X-API-Key": self._api_key},
            )
            if response.status_code != 200:
                raise ValueError("groups unavailable")
            groups = TypeAdapter(list[_GroupState]).validate_python(response.json())
            if len({g.team_id for g in groups}) != len(groups):
                raise ValueError("duplicate group")
            audience = {
                g.team_id: g.group_email.lower()
                for g in groups
                if g.team_id in channel.team_ids and g.status == "synced" and g.group_name
            }
            return audience if set(audience) == set(channel.team_ids) else {}
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise DirectoryUnavailable("meeting audience unavailable") from None

    def get_person_label(self, person_id: UUID) -> str | None:
        return self._get_label(f"/people/{person_id}", "display_name")

    def get_active_team_ids(self, person_id: UUID) -> frozenset[UUID]:
        try:
            resp = internal_request(
                self._client.get,
                f"{self._base_url}/memberships",
                params={"person_id": str(person_id), "active_only": "true"},
                headers={"X-API-Key": self._api_key},
            )
        except httpx.HTTPError as e:
            raise DirectoryUnavailable(f"directory unreachable: {e}") from e
        if not (200 <= resp.status_code < 300):
            raise DirectoryUnavailable(f"directory returned {resp.status_code}")
        try:
            return frozenset(UUID(m["team_id"]) for m in resp.json())
        except (KeyError, ValueError, TypeError) as e:
            raise DirectoryUnavailable(f"malformed memberships response: {e}") from e

    def _get_id(self, path: str, *, params: dict[str, str] | None = None) -> UUID | None:
        try:
            resp = internal_request(
                self._client.get,
                f"{self._base_url}{path}",
                params=params,
                headers={"X-API-Key": self._api_key},
            )
        except httpx.HTTPError as e:
            raise DirectoryUnavailable(f"directory unreachable: {e}") from e
        if resp.status_code == 404:
            return None
        if not (200 <= resp.status_code < 300):
            raise DirectoryUnavailable(f"directory returned {resp.status_code}")
        try:
            return UUID(resp.json()["id"])
        except (KeyError, ValueError, TypeError) as e:
            raise DirectoryUnavailable(f"malformed directory response: {e}") from e

    def _search_person_by_email(self, email: str, *, active_only: bool) -> dict | None:
        # POST /people/search matches both primary_email and provider="email"
        # verified aliases in the request body so outsider/member addresses
        # never appear in Team Tracking URLs, access logs, or audit logs.
        normalized = email.strip().lower()
        if not normalized or "\x00" in normalized:
            return None
        try:
            resp = internal_request(
                self._client.post,
                f"{self._base_url}/people/search",
                json={"email": normalized, "active_only": active_only, "limit": 2},
                headers={"X-API-Key": self._api_key},
            )
        except httpx.HTTPError as e:
            raise DirectoryUnavailable(f"directory unreachable: {e}") from e
        if not (200 <= resp.status_code < 300):
            raise DirectoryUnavailable(f"directory returned {resp.status_code}")
        try:
            body = resp.json()
            if not isinstance(body, dict) or not isinstance(body.get("matches"), list):
                raise ValueError("missing matches list")
            matches = body["matches"]
            has_more = bool(body.get("has_more", False))
            needs_disambiguation = bool(body.get("needs_disambiguation", False))
        except (KeyError, ValueError, TypeError) as e:
            raise DirectoryUnavailable(f"malformed directory response: {e}") from e
        if not matches:
            return None
        if len(matches) > 1 or has_more or needs_disambiguation:
            raise DirectoryUnavailable("ambiguous directory email match")
        item = matches[0]
        if not isinstance(item, dict) or "id" not in item:
            raise DirectoryUnavailable("malformed directory response: missing id")
        return item

    def get_person_id_by_verified_email(self, email: str) -> UUID | None:
        item = self._search_person_by_email(email, active_only=False)
        if item is None:
            return None
        try:
            return UUID(item["id"])
        except (KeyError, ValueError, TypeError) as e:
            raise DirectoryUnavailable(f"malformed directory response: {e}") from e

    def get_active_member_by_verified_email(self, email: str) -> VerifiedMember | None:
        item = self._search_person_by_email(email, active_only=True)
        if item is None:
            return None
        try:
            if not isinstance(item.get("active"), bool):
                raise ValueError("missing active flag")
            person_id = UUID(item["id"])
            primary_email = str(item["primary_email"]).strip().lower()
            if not primary_email:
                raise ValueError("missing primary_email")
            raw_name = item.get("display_name")
            display_name = str(raw_name).strip() if isinstance(raw_name, str) else None
        except (KeyError, ValueError, TypeError) as e:
            raise DirectoryUnavailable(f"malformed directory response: {e}") from e
        if not item["active"]:
            return None
        return VerifiedMember(
            person_id=person_id,
            display_name=display_name or None,
            primary_email=primary_email,
        )

    def is_person_active(self, person_id: UUID) -> bool:
        try:
            resp = internal_request(
                self._client.get,
                f"{self._base_url}/people/{person_id}",
                headers={"X-API-Key": self._api_key},
            )
        except httpx.HTTPError as e:
            raise DirectoryUnavailable(f"directory unreachable: {e}") from e
        if resp.status_code == 404:
            return False
        if not (200 <= resp.status_code < 300):
            raise DirectoryUnavailable(f"directory returned {resp.status_code}")
        try:
            body = resp.json()
            if not isinstance(body, dict) or not isinstance(body.get("active"), bool):
                raise ValueError("missing active flag")
            if UUID(body["id"]) != person_id:
                raise ValueError("person id mismatch")
            return body["active"]
        except (KeyError, ValueError, TypeError) as e:
            raise DirectoryUnavailable(f"malformed directory response: {e}") from e

    def resolve_teams_for_sharing(self, team_ids: Sequence[UUID]) -> dict[UUID, TeamShareTarget]:
        unique_ids = list(dict.fromkeys(team_ids))
        if not unique_ids:
            return {}
        try:
            groups_resp = internal_request(
                self._client.get,
                f"{self._base_url}/teams/google-groups",
                headers={"X-API-Key": self._api_key},
            )
            if groups_resp.status_code != 200:
                raise ValueError("groups unavailable")
            groups = TypeAdapter(list[_GroupState]).validate_python(groups_resp.json())
            if len({g.team_id for g in groups}) != len(groups):
                raise ValueError("duplicate group")
            synced_by_team = {
                g.team_id: g.group_email.strip().lower()
                for g in groups
                if g.status == "synced" and g.group_name and g.group_email.strip()
            }
            resolved: dict[UUID, TeamShareTarget] = {}
            for tid in unique_ids:
                t_resp = internal_request(
                    self._client.get,
                    f"{self._base_url}/teams/{tid}",
                    headers={"X-API-Key": self._api_key},
                )
                if t_resp.status_code == 404:
                    continue
                if t_resp.status_code != 200:
                    raise ValueError(f"team lookup returned {t_resp.status_code}")
                body = t_resp.json()
                if (
                    not isinstance(body, dict)
                    or UUID(body["id"]) != tid
                    or not isinstance(body.get("active"), bool)
                    or not isinstance(body.get("slug"), str)
                    or not isinstance(body.get("label"), str)
                ):
                    raise ValueError("malformed team response")
                resolved[tid] = TeamShareTarget(
                    team_id=tid,
                    slug=body["slug"].strip(),
                    label=body["label"].strip(),
                    active=body["active"],
                    synced_group_email=synced_by_team.get(tid),
                )
            return resolved
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise DirectoryUnavailable("team sharing resolution unavailable") from None

    def get_team_id_by_synced_google_group(self, email: str) -> UUID | None:
        encoded = quote(email.strip().lower(), safe="")
        # Preserve a source grant for individual checks. Channel and meeting
        # eligibility is resolved independently from the fully synced group list.
        return self._get_id(
            f"/teams/by-synced-google-group/{encoded}", params={"include_individual": "true"}
        )

    def get_source_access_team_ids(self, person_id: UUID) -> frozenset[UUID]:
        try:
            resp = internal_request(
                self._client.get,
                f"{self._base_url}/people/{person_id}/synced-google-teams",
                params={"include_individual": "true"},
                headers={"X-API-Key": self._api_key},
            )
        except httpx.HTTPError as e:
            raise DirectoryUnavailable(f"directory unreachable: {e}") from e
        if resp.status_code == 404:
            return frozenset()
        if not (200 <= resp.status_code < 300):
            raise DirectoryUnavailable(f"directory returned {resp.status_code}")
        try:
            return frozenset(UUID(item["team_id"]) for item in resp.json())
        except (KeyError, ValueError, TypeError) as e:
            raise DirectoryUnavailable(f"malformed synced Google teams response: {e}") from e

    def get_channel_source_team_ids(self, guild_id: str, channel_id: str) -> frozenset[UUID]:
        try:
            response = internal_request(
                self._client.get,
                f"{self._base_url}/channels/{guild_id}/{channel_id}/teams",
                headers={"X-API-Key": self._api_key},
            )
            # 404 is not the unconfigured contract (#238 returns 200 + []).
            if response.status_code != 200:
                raise DirectoryUnavailable("channel scope unavailable")
            channel = _ChannelTeams.model_validate(response.json())
            if channel.guild_id != guild_id or channel.channel_id != channel_id:
                raise ValueError("wrong channel scope")
            if not channel.team_ids:
                return frozenset()
            response = internal_request(
                self._client.get,
                f"{self._base_url}/teams/google-groups",
                headers={"X-API-Key": self._api_key},
            )
            if response.status_code != 200:
                raise DirectoryUnavailable("channel groups unavailable")
            groups = TypeAdapter(list[_GroupState]).validate_python(response.json())
            if len({group.team_id for group in groups}) != len(groups):
                raise ValueError("duplicate group state")
            return frozenset(
                group.team_id
                for group in groups
                if group.team_id in channel.team_ids
                and group.status == "synced"
                and group.group_name
            )
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise DirectoryUnavailable("channel scope unavailable") from None
