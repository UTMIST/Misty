"""GitHub membership reads and guarded writes for one configured organization."""

import base64
import hashlib
import json
from datetime import datetime
from threading import Lock
from time import monotonic, time

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pydantic import ValidationError

from contracts.github_teams import (
    GitHubTeamError,
    TeamInvitation,
    TeamMember,
    TeamMembershipChange,
    TeamMembershipSnapshot,
)
from src.sources.github_teams import GitHubTeamsProvider

PAGE_SIZE = 50
MAX_PAGES = 5
READ_BUDGET = 15
MAX_CONCURRENT_WRITES = 16


class GitHubMembershipsProvider(GitHubTeamsProvider):
    def __init__(self, *, app_id, installation_id, private_key, **kwargs):
        super().__init__(token="", **kwargs)
        self.app_id = app_id
        self.installation_id = installation_id
        self.private_key = private_key
        self.token_expires = 0
        self._token_lock = Lock()
        # Stripe by stable team ID so overlapping attempts cannot interleave in
        # this worker, including after a directory-side timeout or restart.
        self._write_locks = [Lock() for _ in range(MAX_CONCURRENT_WRITES)]

    def _get_token(self, *, deadline=None):
        if not self.app_id or not self.installation_id or not self.private_key:
            raise GitHubTeamError("not_configured")
        if deadline is None:
            deadline = monotonic() + READ_BUDGET
        if not self._token_lock.acquire(timeout=max(0, deadline - monotonic())):
            raise GitHubTeamError("provider_timeout")
        try:
            now = int(time())
            if self.token and self.token_expires > now + 60:
                return self.token
            jwt = self._sign_app_jwt(now)
            path = f"/app/installations/{self.installation_id}"
            installation, _ = self._read_response(
                "GET", path, expected=200, auth=jwt, deadline=deadline
            )
            try:
                account_id = installation["account"]["id"]
                if (
                    type(account_id) is not int
                    or account_id != self.organization_id
                    or installation["id"] != self.installation_id
                    or installation["target_type"] != "Organization"
                ):
                    raise GitHubTeamError("organization_mismatch")
            except (KeyError, TypeError):
                raise GitHubTeamError("invalid_provider_response") from None
            result, _ = self._read_response(
                "POST",
                f"{path}/access_tokens",
                expected=201,
                auth=jwt,
                deadline=deadline,
                json={"permissions": {"members": "write"}},
            )
            try:
                expiry = datetime.fromisoformat(result["expires_at"]).timestamp()
                token = result["token"]
                if (
                    result["permissions"]["members"] != "write"
                    or not isinstance(token, str)
                    or not token.isascii()
                    or not token
                    or any(character.isspace() for character in token)
                    or expiry <= now + 60
                ):
                    raise ValueError()
            except (KeyError, TypeError, ValueError, OverflowError):
                raise GitHubTeamError("invalid_provider_response") from None
            self.token, self.token_expires = token, expiry
            return self.token
        finally:
            self._token_lock.release()

    def _sign_app_jwt(self, now):
        def encode(value):
            return base64.urlsafe_b64encode(value).rstrip(b"=")

        try:
            key = serialization.load_pem_private_key(self.private_key.encode(), password=None)
            if not isinstance(key, rsa.RSAPrivateKey):
                raise ValueError()
            header = encode(b'{"alg":"RS256","typ":"JWT"}')
            claims = encode(
                json.dumps({"iat": now - 60, "exp": now + 300, "iss": str(self.app_id)}).encode()
            )
            unsigned = header + b"." + claims
            signature = key.sign(unsigned, padding.PKCS1v15(), hashes.SHA256())
        except (ValueError, TypeError, UnsupportedAlgorithm):
            raise GitHubTeamError("invalid_app_key") from None
        return (unsigned + b"." + encode(signature)).decode()

    def _pages(self, path, deadline, *, max_bytes=65536, **params):
        rows = []
        for page in range(1, MAX_PAGES + 1):
            if monotonic() >= deadline:
                raise GitHubTeamError("provider_timeout")
            data, has_next = self._read_response(
                "GET",
                path,
                expected=200,
                deadline=deadline,
                max_bytes=max_bytes,
                params={**params, "page": page, "per_page": PAGE_SIZE},
            )
            if not isinstance(data, list) or len(data) > PAGE_SIZE:
                raise GitHubTeamError("invalid_provider_response")
            rows.extend(data)
            if not has_next:
                return rows
        raise GitHubTeamError("pagination_limit")

    def snapshot(self, team_id, *, organization_id, deadline=None):
        if deadline is None:
            deadline = monotonic() + READ_BUDGET
        team = self.inspect(team_id, organization_id=organization_id, deadline=deadline)
        path = f"/organizations/{organization_id}/team/{team_id}"
        try:
            member_rows = self._pages(f"{path}/members", deadline, role="all")
            if any(not isinstance(row, dict) for row in member_rows):
                raise GitHubTeamError("invalid_provider_response")
            if any(row.get("inherited", False) is not False for row in member_rows):
                raise GitHubTeamError("nested_team_unsupported")
            members = [
                TeamMember(github_id=row["id"], login=row["login"], role="member")
                for row in member_rows
            ]
            maintainer_rows = [
                TeamMember(github_id=row["id"], login=row["login"], role="maintainer")
                for row in self._pages(f"{path}/members", deadline, role="maintainer")
            ]
            maintainers = {m.github_id: m.login.lower() for m in maintainer_rows}
            # Each invitation embeds a full inviter profile. Allow 4 KiB per row.
            pending = [
                TeamInvitation(invitation_id=row["id"], login=row["login"], role=row["role"])
                for row in self._pages(f"{path}/invitations", deadline, max_bytes=PAGE_SIZE * 4096)
            ]
        except (KeyError, TypeError, ValidationError):
            raise GitHubTeamError("invalid_provider_response") from None
        member_ids = {m.github_id: m.login.lower() for m in members}
        if (
            len(member_ids) != len(members)
            or len(set(member_ids.values())) != len(members)
            or len(maintainers) != len(maintainer_rows)
            or not maintainers.items() <= member_ids.items()
            or len({p.invitation_id for p in pending}) != len(pending)
            or any(
                "role" in row
                and row["role"] != ("maintainer" if member.github_id in maintainers else "member")
                for row, member in zip(member_rows, members, strict=True)
            )
        ):
            raise GitHubTeamError("inconsistent_provider_roster")
        # Recheck team eligibility after paginating. A rename, nesting or IdP change
        # during collection invalidates the observation.
        if monotonic() >= deadline:
            raise GitHubTeamError("provider_timeout")
        if self._inspect_team(team_id, organization_id, deadline=deadline) != team:
            raise GitHubTeamError("inconsistent_provider_roster")
        for member in members:
            if member.github_id in maintainers:
                member.role = "maintainer"
        members.sort(key=lambda m: m.github_id)
        pending.sort(key=lambda p: p.invitation_id)
        revision = hashlib.sha256(
            json.dumps(
                [
                    organization_id,
                    team_id,
                    team.slug,
                    [row.model_dump() for row in members],
                    [row.model_dump() for row in pending],
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return TeamMembershipSnapshot(
            organization_id=organization_id,
            team_id=team_id,
            slug=team.slug,
            revision=revision,
            members=members,
            pending=pending,
        )

    def eligible(self, organization_id, github_id, login, *, deadline=None):
        if not self.organization_id:
            raise GitHubTeamError("not_configured")
        if organization_id != self.organization_id:
            raise GitHubTeamError("organization_mismatch")
        try:
            row = self._request(
                "GET",
                f"/orgs/{self.organization}/memberships/{login}",
                deadline=deadline,
                expected=200,
            )
        except GitHubTeamError as error:
            if error.code == "not_found":
                return False
            raise
        try:
            actual_organization_id = row["organization"]["id"]
            if type(actual_organization_id) is not int or actual_organization_id != organization_id:
                raise GitHubTeamError("organization_mismatch")
            account_id = row["user"]["id"]
            if type(account_id) is not int or account_id != github_id:
                return False
            if row["state"] not in ("active", "pending"):
                raise GitHubTeamError("invalid_provider_response")
            if row["state"] == "pending":
                return False
            if row["role"] == "admin":
                raise GitHubTeamError("organization_owner")
            if row["role"] != "member":
                raise GitHubTeamError("invalid_provider_response")
            return True
        except (KeyError, TypeError):
            raise GitHubTeamError("invalid_provider_response") from None

    def change(self, team_id, change: TeamMembershipChange):
        lock = self._write_locks[team_id % MAX_CONCURRENT_WRITES]
        if not lock.acquire(blocking=False):
            raise GitHubTeamError("sync_busy")
        try:
            return self._change(team_id, change, monotonic() + READ_BUDGET)
        finally:
            lock.release()

    def _change(self, team_id, change, deadline):
        roster = self.snapshot(team_id, organization_id=change.organization_id, deadline=deadline)
        if roster.revision != change.expected_revision:
            raise GitHubTeamError("stale_roster")
        member = next((m for m in roster.members if m.github_id == change.github_id), None)
        path = f"/organizations/{change.organization_id}/team/{team_id}/memberships/{change.login}"
        if change.action == "remove":
            if (
                not member
                or member.role != "member"
                or member.login.lower() != change.login.lower()
            ):
                raise GitHubTeamError("stale_roster")
            self._check_account(change, deadline)
            state = self._request("GET", path, deadline=deadline, expected=200)
            if not isinstance(state, dict) or (state.get("state"), state.get("role")) != (
                "active",
                "member",
            ):
                raise GitHubTeamError("stale_roster")
            self._read_response("DELETE", path, expected=204, deadline=deadline)
            return "removed"
        if member or any(
            p.login and p.login.lower() == change.login.lower() for p in roster.pending
        ):
            raise GitHubTeamError("stale_roster")
        # An add may grow either collection. Keep the next snapshot readable.
        if max(len(roster.members), len(roster.pending)) >= PAGE_SIZE * MAX_PAGES:
            raise GitHubTeamError("pagination_limit")
        if not self.eligible(
            change.organization_id, change.github_id, change.login, deadline=deadline
        ):
            raise GitHubTeamError("organization_membership_required")
        try:
            self._request("GET", path, deadline=deadline, expected=200)
        except GitHubTeamError as error:
            if error.code != "not_found":
                raise
        else:
            raise GitHubTeamError("stale_roster")
        result, _ = self._read_response(
            "PUT", path, expected=200, json={"role": "member"}, deadline=deadline
        )
        if (
            not isinstance(result, dict)
            or result.get("state") not in ("active", "pending")
            or result.get("role") != "member"
        ):
            raise GitHubTeamError("invalid_provider_response", uncertain=True)
        return result["state"]

    def _check_account(self, change, deadline):
        # The provider's mutation route takes a login. Confirm it still names
        # the same account after collecting the numeric-ID roster.
        row = self._request("GET", f"/users/{change.login}", deadline=deadline, expected=200)
        if (
            not isinstance(row, dict)
            or type(row.get("id")) is not int
            or row["id"] != change.github_id
        ):
            raise GitHubTeamError("stale_roster")
