"""Compare current team membership and reconcile explicitly enabled mappings."""

import hashlib
import json
from datetime import datetime, timezone
from time import monotonic

from contracts.github import GitHubProviderError, GitHubTeamMapping
from contracts.github_memberships import (
    MAX_ROSTER,
    FirstMembershipWrite,
    GitHubMember,
    GitHubMembershipClient,
    GitHubRoster,
    MembershipAuthorization,
    MembershipConflict,
    MembershipFailure,
    MembershipPreview,
    MembershipRetryCursor,
    MembershipRun,
    ProtectedGitHubMember,
    UnresolvedMember,
)
from contracts.storage import StorageAdapter

PLAN_TTL_SECONDS = 300
TEAM_BUDGET_SECONDS = 90
MAX_CHANGES = 5


def _utcnow():
    return datetime.now(timezone.utc)


def _check_time(deadline):
    if monotonic() >= deadline:
        raise GitHubProviderError("time_budget_exhausted")


def _plan(mapping, state, roster, members, preview, issued_at):
    return _fingerprint(
        [
            str(mapping.team_id),
            mapping.version,
            state.version,
            roster.revision,
            issued_at,
            [member.model_dump(mode="json") for member in members],
            preview.model_dump(mode="json"),
        ]
    )


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _check_plan_age(issued_at):
    age = int(_utcnow().timestamp()) - issued_at
    if not 0 <= age < PLAN_TTL_SECONDS:
        raise MembershipConflict("stale_plan")


def _clear_review(state):
    state.reviewed_fingerprint = None
    state.approved_add_ids = []
    state.first_write = None


def _pause_sync(state):
    state.enabled = False
    state.version += 1
    _clear_review(state)
    state.retry_cursor = None


class GitHubMembershipSync:
    def __init__(self, storage: StorageAdapter, provider: GitHubMembershipClient):
        self.storage = storage
        self.provider = provider

    def _active_mapping(self, team_id) -> GitHubTeamMapping:
        mapping = self.storage.get_github_mapping(team_id)
        if mapping is None or mapping.status != "active" or mapping.github_team_id is None:
            raise MembershipConflict("active_mapping_required")
        return mapping

    def _roster(self, team_id):
        roster = self.storage.github_membership_roster(
            team_id, as_of=_utcnow().date(), limit=MAX_ROSTER + 1
        )
        if len(roster) > MAX_ROSTER:
            raise GitHubProviderError("directory_roster_limit")
        return roster

    def _confirm_directory(self, mapping, members):
        current = self._active_mapping(mapping.team_id)
        if current.version != mapping.version or self._roster(mapping.team_id) != members:
            raise MembershipConflict("directory_changed")

    def _compare(
        self, mapping, members, roster, protected_github_ids, deadline, approved_add_ids=()
    ):
        # A later unavailable check must not erase a definitive loss of eligibility.
        approved_adds = set(approved_add_ids)
        desired = {}
        unresolved_ids = set()
        protected_ids = set(protected_github_ids)
        preview = MembershipPreview(
            complete=True, pending=roster.pending, protected_github_ids=sorted(protected_ids)
        )
        for member in members:
            _check_time(deadline)
            if member.github_id is None:
                preview.unresolved.append(
                    UnresolvedMember(person_id=member.person_id, reason="unlinked")
                )
            elif not self.provider.linked(member):
                if member.github_id in approved_adds:
                    raise MembershipConflict("reviewed_plan_changed")
                # An in-progress relink can still have a directory generation.
                # Leave its provider membership alone until the link is resolved.
                unresolved_ids.add(member.github_id)
                preview.unresolved.append(
                    UnresolvedMember(
                        person_id=member.person_id,
                        github_id=member.github_id,
                        reason="link_not_current",
                    )
                )
            else:
                desired[member.github_id] = member

        pending_logins = {item.login.lower() for item in roster.pending if item.login}
        observed_ids = {member.github_id for member in roster.members}
        observed_logins = {member.login.lower() for member in roster.members}
        for member in roster.members:
            if member.role == "maintainer":
                reason = "maintainer"
            elif member.github_id in protected_ids:
                reason = "operator_protected"
            elif member.github_id in unresolved_ids:
                reason = "link_not_current"
            else:
                reason = None
            if reason:
                preview.protected.append(
                    ProtectedGitHubMember(**member.model_dump(), reason=reason)
                )
            elif member.github_id in desired:
                preview.unchanged.append(member)
            else:
                preview.removals.append(member)

        for github_id, member in desired.items():
            if github_id in observed_ids or member.login.lower() in pending_logins:
                continue
            if member.login.lower() in observed_logins:
                raise GitHubProviderError("inconsistent_provider_roster")
            addition = GitHubMember(github_id=github_id, login=member.login, role="member")
            _check_time(deadline)
            try:
                if self.provider.eligible(mapping.organization_id, addition):
                    preview.adds.append(addition)
                    continue
                reason = "organization_membership_required"
            except GitHubProviderError as error:
                if error.code != "organization_owner":
                    raise
                reason = error.code
            if github_id in approved_adds:
                raise MembershipConflict("reviewed_plan_changed")
            preview.unresolved.append(
                UnresolvedMember(person_id=member.person_id, github_id=github_id, reason=reason)
            )
        return preview

    def _observe(self, mapping, protected_github_ids, deadline, state=None):
        _check_time(deadline)
        members = self._roster(mapping.team_id)
        roster = self.provider.snapshot(mapping)
        if state is not None and state.reviewed_fingerprint is not None:
            # A subsequent link or eligibility outage must not hide observed drift.
            if not _matches_reviewed_roster(mapping, state, members, roster):
                raise MembershipConflict("reviewed_plan_changed")
        approved_add_ids = state.approved_add_ids if state is not None else ()
        preview = self._compare(
            mapping, members, roster, protected_github_ids, deadline, approved_add_ids
        )
        self._confirm_directory(mapping, members)
        return members, roster, preview

    def preview(self, team_id, *, protected_github_ids=None):
        mapping = self._active_mapping(team_id)
        state = self.storage.get_github_membership_sync(team_id)
        if protected_github_ids is None:
            protected_github_ids = state.protected_github_ids if state.enabled else ()
        try:
            members, roster, preview = self._observe(
                mapping, protected_github_ids, monotonic() + TEAM_BUDGET_SECONDS
            )
        except (GitHubProviderError, MembershipConflict) as error:
            return MembershipPreview(error=str(error))
        issued_at = int(_utcnow().timestamp())
        fingerprint = _plan(mapping, state, roster, members, preview, issued_at)
        preview.plan = f"{issued_at}.{fingerprint}"
        return preview

    def enable(self, team_id, plan, *, protected_github_ids=(), actor):
        # Expired previews cannot trigger a provider scan.
        try:
            issued, fingerprint = plan.split(".", 1)
            issued_at = int(issued)
        except ValueError:
            raise MembershipConflict("stale_plan") from None
        _check_plan_age(issued_at)
        with self.storage.try_lock_github_membership(team_id, actor=actor) as lock:
            if lock is None:
                raise MembershipConflict("sync_busy")
            mapping = self._active_mapping(team_id)
            state = self.storage.get_github_membership_sync(team_id)
            if state.enabled:
                raise MembershipConflict("already_enabled")
            deadline = monotonic() + TEAM_BUDGET_SECONDS
            members, roster, preview = self._observe(mapping, protected_github_ids, deadline)
            if fingerprint != _plan(mapping, state, roster, members, preview, issued_at):
                raise MembershipConflict("stale_plan")
            _check_time(deadline)
            # OAuth and organization checks can outlive the original provider observation.
            if self.provider.snapshot(mapping).revision != roster.revision:
                raise MembershipConflict("stale_plan")
            self._confirm_directory(mapping, members)
            _check_time(deadline)
            _check_plan_age(issued_at)
            state.enabled = True
            state.version += 1
            state.protected_github_ids = preview.protected_github_ids
            state.approved_add_ids = [row.github_id for row in preview.adds]
            state.reviewed_fingerprint = _review_fingerprint(
                mapping, state, members, roster, preview
            )
            return lock.save(state)

    def pause(self, team_id, *, actor):
        with self.storage.try_lock_github_membership(team_id, actor=actor) as lock:
            if lock is None:
                raise MembershipConflict("sync_busy")
            if self.storage.get_github_mapping(team_id) is None:
                raise MembershipConflict("mapping_not_found")
            state = self.storage.get_github_membership_sync(team_id)
            _pause_sync(state)
            return lock.save(state)

    def authorize(self, team_id, person_id):
        mapping = self._active_mapping(team_id)

        def current_member():
            rows = self.storage.github_membership_roster(
                team_id, as_of=_utcnow().date(), person_id=person_id, limit=1
            )
            return rows[0] if rows else None

        member = current_member()
        if member is None or not self.provider.linked(member):
            raise MembershipConflict("current_linked_membership_required")
        if current_member() != member or self._active_mapping(team_id).version != mapping.version:
            raise MembershipConflict("directory_changed")
        return MembershipAuthorization(
            team_id=team_id,
            mapping_version=mapping.version,
            organization_id=mapping.organization_id,
            github_team_id=mapping.github_team_id,
            github_id=member.github_id,
            generation=member.generation,
        )

    def reconcile(self, team_id, *, actor, deadline=None):
        with self.storage.try_lock_github_membership(team_id, actor=actor) as lock:
            if lock is None:
                raise MembershipConflict("sync_busy")
            mapping = self._active_mapping(team_id)
            state = self.storage.get_github_membership_sync(team_id)
            if not state.enabled:
                raise MembershipConflict("sync_paused")
            team_deadline = monotonic() + TEAM_BUDGET_SECONDS
            deadline = min(deadline, team_deadline) if deadline is not None else team_deadline
            state.last_attempt_at = _utcnow()
            state.run = MembershipRun(status="running")
            lock.save(state)
            self._reconcile(mapping, state, deadline, lock)
            if state.run.status == "success":
                state.last_success_at = _utcnow()
            return lock.save(state)

    def _confirm_review(self, mapping, state, roster, matches, deadline):
        # Completed evidence invalidates approval even if the last read ran overtime.
        if matches:
            _check_time(deadline)
            matches = self.provider.snapshot(mapping).revision == roster.revision
        if not matches:
            _pause_sync(state)
            raise MembershipConflict("reviewed_plan_changed")

    def _reconcile(self, mapping, state, deadline, lock):
        run = state.run
        confirmed = 0
        try:
            members, roster, preview = self._observe(
                mapping, state.protected_github_ids, deadline, state
            )
            changes = [("remove", member) for member in preview.removals]
            changes.extend(("add", member) for member in preview.adds)
            run.drift = len(changes)
            run.pending = len(preview.pending)
            run.unresolved = len(preview.unresolved)
            if state.reviewed_fingerprint is not None:
                matches_review = (
                    _review_fingerprint(mapping, state, members, roster, preview)
                    == state.reviewed_fingerprint
                )
                recovered = not matches_review and _confirmed_first_write(
                    mapping, state, members, roster, preview
                )
                self._confirm_review(mapping, state, roster, matches_review or recovered, deadline)
                self._confirm_directory(mapping, members)
                if recovered:
                    _clear_review(state)
                    lock.save(state)
            attempt = state.first_write
            changes = _ordered_changes(changes, state.retry_cursor, attempt)
            members_by_id = {member.github_id: member for member in members}
            for action, member in changes[:MAX_CHANGES]:
                _check_time(deadline)
                self._confirm_directory(mapping, members)
                state.retry_cursor = MembershipRetryCursor(
                    action=action, github_id=member.github_id
                )
                if state.reviewed_fingerprint is not None:
                    state.first_write = _first_write(
                        mapping, state, members, roster, preview, action, member
                    )
                try:
                    _check_time(deadline)
                    lock.save(state)
                    _check_time(deadline)
                    # A relink can start during the upsert without changing the directory row.
                    if action == "add" and not self.provider.linked(
                        members_by_id[member.github_id]
                    ):
                        raise GitHubProviderError("link_not_current")
                    self._confirm_directory(mapping, members)
                    lock.check_session()
                    _check_time(deadline)
                    result = self.provider.change(mapping, roster.revision, member, action)
                except (GitHubProviderError, MembershipConflict) as error:
                    code = str(error)
                    definitive = isinstance(error, MembershipConflict) or not error.uncertain
                    if definitive:
                        state.first_write = None
                    run.failures.append(
                        MembershipFailure(github_id=member.github_id, action=action, code=code)
                    )
                    if not definitive:
                        raise
                    if code in (
                        "link_not_current",
                        "organization_membership_required",
                        "organization_owner",
                    ):
                        if state.reviewed_fingerprint is not None:
                            _pause_sync(state)
                            raise MembershipConflict("reviewed_plan_changed") from error
                        continue
                    if code == "membership_rejected":
                        continue
                    raise
                if result == "pending":
                    # Membership was not activated. Observe actual state on the next pass;
                    # avoid assuming any invitation represents an active or removable member.
                    run.error = "pending_provider_confirmation"
                    run.pending += 1
                    break
                try:
                    _check_time(deadline)
                    observed = self.provider.snapshot(mapping)
                    if not _matches_change(roster, observed, member, action):
                        # An unchanged read can be a delayed write. A conflicting
                        # observation must survive even if the drift is reversed.
                        if (
                            state.reviewed_fingerprint is not None
                            and observed.revision != roster.revision
                        ):
                            _pause_sync(state)
                            raise MembershipConflict("reviewed_plan_changed")
                        raise MembershipConflict("provider_changed")
                except (GitHubProviderError, MembershipConflict) as error:
                    run.failures.append(
                        MembershipFailure(
                            github_id=member.github_id, action=action, code=str(error)
                        )
                    )
                    raise
                roster = observed
                confirmed += 1
                run.drift -= 1
                self._confirm_directory(mapping, members)
                if state.reviewed_fingerprint is not None:
                    # Apply the same evidence check as recovery after a restart.
                    current = self._compare(
                        mapping,
                        members,
                        roster,
                        state.protected_github_ids,
                        deadline,
                        state.approved_add_ids,
                    )
                    matches = _confirmed_first_write(mapping, state, members, roster, current)
                    self._confirm_review(mapping, state, roster, matches, deadline)
                    self._confirm_directory(mapping, members)
                    _clear_review(state)
                    lock.save(state)
            run.status = "partial" if run.drift or run.failures else "success"
        except (GitHubProviderError, MembershipConflict) as error:
            run.status = "partial" if confirmed or run.failures else "failed"
            run.error = str(error)
            if (
                state.reviewed_fingerprint is not None
                and run.error in ("directory_changed", "stale_roster", "reviewed_plan_changed")
                and (isinstance(error, MembershipConflict) or not error.uncertain)
            ):
                _pause_sync(state)
                run.error = "reviewed_plan_changed"


def _ordered_changes(changes, cursor, first_write):
    # Rotate in a stable order even if the last attempted change has disappeared.
    after = (cursor.action == "add", cursor.github_id) if cursor else None

    def priority(change):
        action, member = change
        key = (action == "add", member.github_id)
        return (
            first_write is None or change != (first_write.action, first_write.member),
            after is not None and key <= after,
            key,
        )

    return sorted(changes, key=priority)


def _member_roles(roster: GitHubRoster):
    return {m.github_id: (m.login.lower(), m.role) for m in roster.members}


def _changed_member_roles(roster, member, action):
    expected = _member_roles(roster)
    if action == "remove":
        del expected[member.github_id]
    else:
        expected[member.github_id] = (member.login.lower(), "member")
    return expected


def _matches_change(before: GitHubRoster, after: GitHubRoster, member: GitHubMember, action):
    return (
        _roster_identity(before) == _roster_identity(after)
        and _changed_member_roles(before, member, action) == _member_roles(after)
        and before.pending == after.pending
    )


def _roster_identity(roster: GitHubRoster):
    return roster.organization_id, roster.team_id, roster.slug


def _roster_fingerprint(mapping, state, members, roster, member_roles=None, pending=None):
    # Keep the evidence available before OAuth checks as a separate digest
    # in both the approved and expected first-write fingerprints.
    # For recovery the provider revision is unknown until after dispatch.
    # Compare the expected roles and invitations directly in that case.
    evidence = roster.revision
    if member_roles is not None:
        evidence = [member_roles, [invite.model_dump(mode="json") for invite in pending]]
    return _fingerprint(
        [
            str(mapping.team_id),
            mapping.version,
            mapping.organization_id,
            mapping.github_team_id,
            mapping.slug,
            _roster_identity(roster),
            state.version,
            [member.model_dump(mode="json") for member in members],
            evidence,
        ]
    )


def _review_fingerprint(mapping, state, members, roster, preview):
    initial = _roster_fingerprint(mapping, state, members, roster)
    return f"{initial}.{_plan(mapping, state, roster, members, preview, 0)}"


def _recovery_fingerprint(mapping, state, members, roster, preview, member_roles):
    expected = _roster_fingerprint(mapping, state, members, roster, member_roles, preview.pending)
    remaining = preview.model_dump(
        mode="json", include={"adds", "removals", "unresolved", "protected_github_ids"}
    )
    return f"{expected}.{_fingerprint(remaining)}"


def _matches_reviewed_roster(mapping, state, members, roster):
    current = _roster_fingerprint(mapping, state, members, roster)
    if state.reviewed_fingerprint.startswith(f"{current}."):
        return True
    attempt = state.first_write
    if attempt is None:
        return False
    roles, pending = _recovery_roster(attempt, roster)
    recovered = _roster_fingerprint(mapping, state, members, roster, roles, pending)
    return attempt.expected_fingerprint.startswith(f"{recovered}.")


def _first_write(mapping, state, members, roster, preview, action, member):
    changed_list = "adds" if action == "add" else "removals"
    remaining = preview.model_copy(
        update={changed_list: [row for row in getattr(preview, changed_list) if row != member]}
    )
    return FirstMembershipWrite(
        action=action,
        member=member,
        expected_fingerprint=_recovery_fingerprint(
            mapping,
            state,
            members,
            roster,
            remaining,
            _changed_member_roles(roster, member, action),
        ),
    )


def _recovery_roster(attempt, roster):
    member_roles = _member_roles(roster)
    pending = roster.pending
    member = attempt.member
    if attempt.action == "add" and member.github_id not in member_roles:
        # A single matching invitation explains a pending add. Normalize it
        # for the comparison only, leaving the reported roster and counts intact.
        matching = [
            invite
            for invite in pending
            if invite.login and invite.login.lower() == member.login.lower()
        ]
        if len(matching) == 1 and matching[0].role == "direct_member":
            pending = [invite for invite in pending if invite != matching[0]]
            member_roles[member.github_id] = (member.login.lower(), "member")
    return member_roles, pending


def _confirmed_first_write(mapping, state, members, roster, preview):
    attempt = state.first_write
    if attempt is None:
        return False
    member_roles, pending = _recovery_roster(attempt, roster)
    preview = preview.model_copy(update={"pending": pending})
    return (
        _recovery_fingerprint(mapping, state, members, roster, preview, member_roles)
        == attempt.expected_fingerprint
    )
