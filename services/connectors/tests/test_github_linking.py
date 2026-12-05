from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from contracts.github_oauth import GitHubOAuthError
from src.github_linking import GitHubLinking
from src.sources.github_vault import GitHubVault


class Provider:
    github_id = 77
    login = "before-rename"
    failure = False
    calls = 0
    clock = staticmethod(lambda: 1000)

    def authorize_url(self, state, challenge):
        return f"https://github.com/login/oauth/authorize?state={state}&code_challenge={challenge}"

    def exchange(self, code, verifier):
        self.calls += 1
        return dict(
            access_token="VERY-SECRET-ACCESS",
            refresh_token="VERY-SECRET-REFRESH",
            expires_at=self.clock() + 1000,
            refresh_expires_at=self.clock() + 2000,
        )

    def profile(self, token):
        if self.failure:
            raise GitHubOAuthError("reauthorization_required")
        return dict(github_id=self.github_id, login=self.login)

    def refresh(self, token):
        if self.failure:
            raise GitHubOAuthError("reauthorization_required")
        return self.exchange("code", "verifier")

    def revoke(self, token):
        self.calls += 1


class Directory:
    valid = True
    cleanup_failure = False
    records = {}

    def __init__(self):
        self.records = {}
        self.retired = set()

    def validate(self, person_id, discord_id):
        if not self.valid:
            raise GitHubOAuthError("directory_binding_rejected")

    def verify(self, person_id, discord_id, **profile):
        generation = profile["generation"]
        if (person_id, generation) in self.retired:
            raise GitHubOAuthError("directory_binding_rejected")
        if any(
            owner != person_id and existing["github_id"] == profile["github_id"]
            for owner, existing in self.records.items()
        ):
            raise GitHubOAuthError("github_account_already_linked")
        old = self.records.get(person_id)
        if old and old["generation"] != generation:
            self.retired.add((person_id, old["generation"]))
        self.records[person_id] = profile

    def unlink(self, person_id, generation):
        if self.cleanup_failure:
            raise GitHubOAuthError("directory_unavailable")
        self.retired.add((person_id, generation))
        if self.records.get(person_id, {}).get("generation") == generation:
            self.records.pop(person_id, None)


@pytest.fixture
def system(tmp_path):
    path = tmp_path / "vault.sqlite"
    key = Fernet.generate_key().decode()
    vault = GitHubVault(str(path), key)
    provider, directory, now = Provider(), Directory(), [1000]
    provider.clock = lambda: now[0]
    service = GitHubLinking(vault, provider, directory, clock=lambda: now[0])
    return service, provider, directory, now, path, key


def begin(service, person):
    result = service.start(person, "123")
    return parse_qs(urlsplit(result["authorize_url"]).query)["state"][0]


def link(service, person):
    result = service.callback(begin(service, person), "code")
    return service.confirm(person, "123", result["confirmation_code"])


def test_encrypted_persistent_link_rename_and_single_use(system):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    state = begin(service, person)
    result = service.callback(state, "code")
    assert result["status"] == "awaiting_confirmation"
    assert not directory.records
    service.confirm(person, "123", result["confirmation_code"])
    with pytest.raises(GitHubOAuthError, match="consumed"):
        service.callback(state, "code")
    assert provider.calls == 1
    provider.login = "after-rename"
    restarted = GitHubLinking(
        GitHubVault(str(path), key), provider, directory, clock=lambda: now[0]
    )
    assert restarted.status(person, "123")["login"] == "after-rename"
    assert directory.records[person]["github_id"] == 77
    raw = path.read_bytes()
    assert b"VERY-SECRET" not in raw and state.encode() not in raw


def test_expiry_duplicate_and_explicit_account_switch(system):
    service, provider, directory, now, path, key = system
    a, b = str(uuid4()), str(uuid4())
    expired = begin(service, a)
    now[0] += 301
    with pytest.raises(GitHubOAuthError, match="expired"):
        service.callback(expired, "code")
    link(service, a)
    with pytest.raises(GitHubOAuthError, match="already_linked"):
        service.callback(begin(service, b), "code")
    provider.github_id = 88
    with pytest.raises(GitHubOAuthError, match="unlink_before"):
        link(service, a)
    service.unlink(a, "123")
    link(service, a)
    assert service.status(a, "123")["github_id"] == 88


def test_binding_change_and_unlink_cancel_pending_callback(system):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    state = begin(service, person)
    directory.valid = False
    with pytest.raises(GitHubOAuthError, match="binding_rejected"):
        service.callback(state, "code")
    directory.valid = True
    state = begin(service, person)
    service.unlink(person, "123")
    with pytest.raises(GitHubOAuthError, match="expired_or_consumed"):
        service.callback(state, "code")
    assert not directory.records


def test_refresh_failure_and_revocation_remove_verified_identity(system):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    now[0] = 1990
    provider.failure = True
    assert service.status(person, "123")["status"] == "reauthorization_required"
    assert not directory.records
    provider.failure = False
    link(service, person)
    provider.failure = True
    service.revoked(77, "delivery-1")
    assert service.status(person, "123")["status"] == "revoked"
    assert not directory.records


def test_confirmation_requires_original_discord_and_browser_code(system):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    result = service.callback(begin(service, person), "code")
    assert service.status(person, "123")["status"] == "awaiting_confirmation"
    with pytest.raises(GitHubOAuthError, match="confirmation_unavailable"):
        service.confirm(person, "456", result["confirmation_code"])
    for _ in range(5):
        with pytest.raises(GitHubOAuthError, match="confirmation_invalid"):
            service.confirm(person, "123", "wrong")
    with pytest.raises(GitHubOAuthError, match="confirmation_expired"):
        service.confirm(person, "123", result["confirmation_code"])
    assert not directory.records


@pytest.mark.parametrize("operation", ["unlink", "refresh", "revocation"])
@pytest.mark.parametrize("recovery", ["status", "reconnect"])
def test_directory_cleanup_survives_outage_and_restart(system, operation, recovery):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    directory.cleanup_failure = True
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        if operation == "unlink":
            service.unlink(person, "123")
        elif operation == "refresh":
            now[0] = 1990
            provider.failure = True
            service.status(person, "123")
        else:
            provider.failure = True
            service.revoked(77, "delivery-1")
    assert person in directory.records
    with service.vault.transaction() as tx:
        row = tx.get("person:" + person)
        assert row["directory_cleanup_pending"] is True
        assert "access_token" not in row and "refresh_token" not in row
    restarted = GitHubLinking(
        GitHubVault(str(path), key), provider, directory, clock=lambda: now[0]
    )
    # A terminal status must not silently claim cleanup succeeded during the outage.
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        restarted.status(person, "123")
    directory.cleanup_failure = False
    provider.failure = False
    if recovery == "status":
        result = restarted.status(person, "123")
        assert (
            result["status"]
            == {
                "unlink": "unlinked",
                "refresh": "reauthorization_required",
                "revocation": "revoked",
            }[operation]
        )
    else:
        begin(restarted, person)
    assert person not in directory.records
    with restarted.vault.transaction() as tx:
        assert tx.get("person:" + person)["directory_cleanup_pending"] is False
    # Explicit unlink releases the GitHub identity for a different directory person.
    if operation == "unlink":
        assert link(restarted, str(uuid4()))["status"] == "linked"


def test_delayed_cleanup_does_not_delete_a_new_confirmed_link(system):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    service.unlink(person, "123")
    link(service, person)
    service._retry_directory_cleanup(person)
    assert directory.records[person]["github_id"] == 77
    assert service.status(person, "123")["status"] == "linked"


@pytest.mark.parametrize("rotated", [False, True])
@pytest.mark.parametrize("site", ["directory", "profile"])
def test_dependency_outage_preserves_link_and_rotated_credentials(
    system, monkeypatch, rotated, site
):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    if rotated:
        now[0] = 1990

        def refresh(token):
            assert token == "VERY-SECRET-REFRESH"
            return dict(
                access_token="rotated",
                refresh_token="new-refresh",
                expires_at=5000,
                refresh_expires_at=6000,
            )

        monkeypatch.setattr(provider, "refresh", refresh)
    target, method = (directory, "verify") if site == "directory" else (provider, "profile")
    original = getattr(target, method)

    def unavailable(*args, **kwargs):
        raise GitHubOAuthError("directory_unavailable")

    monkeypatch.setattr(target, method, unavailable)
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        service.status(person, "123")
    with service.vault.transaction() as tx:
        row = tx.get("person:" + person)
        assert row["status"] == "linked"
        assert row["access_token"] == ("rotated" if rotated else "VERY-SECRET-ACCESS")
    assert person in directory.records
    monkeypatch.setattr(target, method, original)
    assert service.status(person, "123")["status"] == "linked"


def test_transient_profile_failure_preserves_credentials(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)

    def unavailable(token):
        raise GitHubOAuthError("github_unavailable")

    monkeypatch.setattr(provider, "profile", unavailable)
    with pytest.raises(GitHubOAuthError, match="github_unavailable"):
        service.status(person, "123")
    with service.vault.transaction() as tx:
        assert tx.get("person:" + person)["access_token"] == "VERY-SECRET-ACCESS"
    assert person in directory.records


def test_replacement_start_invalidates_old_confirmation_and_expiry_is_terminal(system):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    old = service.callback(begin(service, person), "code")
    state = begin(service, person)
    with pytest.raises(GitHubOAuthError, match="confirmation_unavailable"):
        service.confirm(person, "123", old["confirmation_code"])
    current = service.callback(state, "code")
    now[0] += 301
    assert service.status(person, "123")["status"] == "reauthorization_required"
    with pytest.raises(GitHubOAuthError, match="confirmation_unavailable"):
        service.confirm(person, "123", current["confirmation_code"])
    with service.vault.transaction() as tx:
        row = tx.get("person:" + person)
        assert "access_token" not in row and "confirmation_digest" not in row


def test_refresh_crash_is_durable_and_never_retries_consumed_token(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    now[0] = 1990
    attempts = []

    def interrupted(token):
        attempts.append(token)
        raise SystemExit("simulate process exit after GitHub consumed token")

    monkeypatch.setattr(provider, "refresh", interrupted)
    with pytest.raises(SystemExit):
        service.status(person, "123")
    restarted = GitHubLinking(
        GitHubVault(str(path), key), provider, directory, clock=lambda: now[0]
    )
    assert restarted.status(person, "123")["status"] == "reauthorization_required"
    assert len(attempts) == 1 and person not in directory.records


def test_delayed_and_replayed_revocation_preserves_new_grant(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    provider.failure = True
    service.revoked(77, "original")
    provider.failure = False
    link(service, person)
    # Redelivery and a previously unseen old delivery both preserve a valid grant.
    service.revoked(77, "original")
    service.revoked(77, "delayed-old-event")
    assert service.status(person, "123")["status"] == "linked"

    def unavailable(token):
        raise GitHubOAuthError("github_unavailable")

    monkeypatch.setattr(provider, "profile", unavailable)
    with pytest.raises(GitHubOAuthError, match="github_unavailable"):
        service.revoked(77, "retry-me")
    with service.vault.transaction() as tx:
        row = tx.get("person:" + person)
        assert row["status"] == "linked" and row["access_token"]
        assert row["revocation_check"] == []
    assert person not in directory.records


def test_remote_revocation_uncertain_does_not_restore_local_link(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)

    def uncertain(token):
        raise GitHubOAuthError("github_revocation_pending")

    monkeypatch.setattr(provider, "revoke", uncertain)
    assert service.unlink(person, "123") == {"status": "unlinked", "remote_revocation": "pending"}
    reopened = GitHubLinking(GitHubVault(str(path), key), provider, directory, clock=lambda: now[0])
    assert reopened.status(person, "123") == {"status": "unlinked", "remote_revocation": "pending"}
    assert reopened.unlink(person, "123") == {"status": "unlinked", "remote_revocation": "pending"}
    assert person not in directory.records
    with service.vault.transaction() as tx:
        assert "access_token" not in tx.get("person:" + person)


def test_expired_unconfirmed_claim_is_released_after_status(system):
    service, provider, directory, now, path, key = system
    original, other = str(uuid4()), str(uuid4())
    service.callback(begin(service, original), "code")
    now[0] += 301
    assert service.status(original, "123")["status"] == "reauthorization_required"
    assert link(service, other)["github_id"] == 77


def test_delayed_delete_executing_after_reconnection_cannot_clear_new_link(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    original_unlink = directory.unlink
    delayed = []

    def timeout(person_id, generation):
        delayed.append((person_id, generation))
        raise GitHubOAuthError("directory_unavailable")

    monkeypatch.setattr(directory, "unlink", timeout)
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        service.unlink(person, "123")
    monkeypatch.setattr(directory, "unlink", original_unlink)
    link(service, person)
    newer = directory.records[person]["generation"]
    for person_id, generation in delayed:
        original_unlink(person_id, generation)
    assert directory.records[person]["generation"] == newer
    assert service.status(person, "123")["status"] == "linked"


def test_delayed_revocation_does_not_rotate_expired_current_access_token(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    original_generation = directory.records[person]["generation"]
    now[0] = 2001
    refreshes = []

    def refresh(token):
        refreshes.append(token)
        return dict(
            access_token="fresh",
            refresh_token="fresh-refresh",
            expires_at=5000,
            refresh_expires_at=6000,
        )

    def profile(token):
        if token != "fresh":
            raise GitHubOAuthError("reauthorization_required")
        return dict(github_id=77, login="renewed")

    monkeypatch.setattr(provider, "refresh", refresh)
    monkeypatch.setattr(provider, "profile", profile)
    service.revoked(77, "old-event")
    assert not refreshes
    assert person not in directory.records
    with service.vault.transaction() as tx:
        row = tx.get("person:" + person)
        assert row["revocation_check"] == []
        assert row["link_generation"] != original_generation
    reopened = GitHubLinking(GitHubVault(str(path), key), provider, directory, clock=lambda: now[0])
    assert reopened.status(person, "123")["login"] == "renewed"
    assert len(refreshes) == 1
    assert directory.records[person]["generation"] == row["link_generation"]
    reopened.revoked(77, "old-event")
    assert directory.records[person]["generation"] == row["link_generation"]
    with reopened.vault.transaction() as tx:
        assert "revocation_check" not in tx.get("person:" + person)


def test_revocation_deduplication_survives_restart(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    provider.failure = True
    service.revoked(77, "revoked-once")
    provider.failure = False
    link(service, person)
    restarted = GitHubLinking(
        GitHubVault(str(path), key), provider, directory, clock=lambda: now[0]
    )

    def must_not_call(token):
        raise AssertionError("completed delivery must not touch the current grant")

    monkeypatch.setattr(provider, "profile", must_not_call)
    restarted.revoked(77, "revoked-once")
    assert directory.records[person]["github_id"] == 77


def test_upgrade_discards_legacy_pending_confirmation_safely(system):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    result = service.callback(begin(service, person), "code")
    with service.vault.transaction() as tx:
        row = tx.get("person:" + person)
        row.pop("link_generation")
        row.pop("directory_generations")
        tx.set("person:" + person, row)
    with pytest.raises(GitHubOAuthError, match="confirmation_expired"):
        service.confirm(person, "123", result["confirmation_code"])
    assert service.status(person, "123")["status"] == "reauthorization_required"


def test_delayed_revocation_checks_still_valid_token_without_attempting_refresh(
    system, monkeypatch
):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    now[0] = 1990

    def unexpected_refresh(token):
        pytest.fail("revocation should check the current token, which has not expired")

    monkeypatch.setattr(provider, "refresh", unexpected_refresh)
    service.revoked(77, "stale-delivery")
    assert directory.records[person]["github_id"] == 77
    with service.vault.transaction() as tx:
        assert tx.get("person:" + person)["status"] == "linked"


@pytest.mark.parametrize("failed_status_cleanup", [False, True])
def test_expired_confirmation_releases_identity_after_lost_directory_response(
    system, monkeypatch, failed_status_cleanup
):
    service, provider, directory, now, path, key = system
    first, second = str(uuid4()), str(uuid4())
    pending = service.callback(begin(service, first), "code")
    verify = directory.verify

    def wrote_then_failed(*args, **kwargs):
        verify(*args, **kwargs)
        raise GitHubOAuthError("directory_unavailable")

    monkeypatch.setattr(directory, "verify", wrote_then_failed)
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        service.confirm(first, "123", pending["confirmation_code"])
    assert first in directory.records
    now[0] += 301
    if failed_status_cleanup:
        directory.cleanup_failure = True
        with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
            service.status(first, "123")
        directory.cleanup_failure = False
    monkeypatch.setattr(directory, "verify", verify)
    assert link(service, second)["github_id"] == 77
    assert first not in directory.records


@pytest.mark.parametrize("directory_outage", [False, True])
def test_genuine_revocation_with_expired_token_withdraws_attestation(system, directory_outage):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    generation = directory.records[person]["generation"]
    provider.failure = True
    now[0] = 2001

    if directory_outage:
        directory.cleanup_failure = True
        with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
            service.revoked(77, "expired-revocation")
        with service.vault.transaction() as tx:
            assert tx.get("person:" + person)["revocation_check"] == [generation]
        directory.cleanup_failure = False
    else:
        service.revoked(77, "expired-revocation")
        assert person not in directory.records

    reopened = GitHubLinking(GitHubVault(str(path), key), provider, directory, clock=lambda: now[0])
    assert reopened.status(person, "123")["status"] == "reauthorization_required"
    assert person not in directory.records
    reopened.revoked(77, "expired-revocation")
    assert person not in directory.records


@pytest.mark.parametrize("expire_with", ["status", "confirm"])
def test_expired_confirmation_keeps_revocation_pending_for_later_unlink(
    system, monkeypatch, expire_with
):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    result = service.callback(begin(service, person), "code")
    now[0] += 301
    attempted_revocations = []
    monkeypatch.setattr(provider, "revoke", attempted_revocations.append)
    if expire_with == "confirm":
        with pytest.raises(GitHubOAuthError, match="confirmation_expired"):
            service.confirm(person, "123", result["confirmation_code"])
    else:
        assert service.status(person, "123")["status"] == "reauthorization_required"

    with service.vault.transaction() as tx:
        row = tx.get("person:" + person)
        assert row["remote_revocation"] == "pending"
        assert "access_token" not in row and "refresh_token" not in row
        assert not row["directory_cleanup_pending"]

    reopened = GitHubLinking(GitHubVault(str(path), key), provider, directory, clock=lambda: now[0])
    expected = {"status": "unlinked", "remote_revocation": "pending"}
    assert reopened.unlink(person, "123") == expected
    assert reopened.status(person, "123") == expected
    assert reopened.unlink(person, "123") == expected
    assert attempted_revocations == []


def test_unlink_keeps_pending_when_reconnect_replaces_unrevoked_token(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    issued = []
    revoked = []
    exchange = provider.exchange

    def issue_distinct_token(code, verifier):
        tokens = exchange(code, verifier)
        token = f"access-{len(issued) + 1}"
        issued.append(token)
        return {**tokens, "access_token": token}

    monkeypatch.setattr(provider, "exchange", issue_distinct_token)
    monkeypatch.setattr(provider, "revoke", revoked.append)
    link(service, person)
    link(service, person)

    reopened = GitHubLinking(GitHubVault(str(path), key), provider, directory, clock=lambda: now[0])
    expected = {"status": "unlinked", "remote_revocation": "pending"}
    assert reopened.unlink(person, "123") == expected
    assert issued == ["access-1", "access-2"]
    assert revoked == ["access-2"]
    assert reopened.status(person, "123") == expected
    assert reopened.unlink(person, "123") == expected


def test_unlink_keeps_pending_when_profile_fails_after_token_exchange(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    revoked = []

    def unavailable(token):
        assert token == "VERY-SECRET-ACCESS"
        raise GitHubOAuthError("github_unavailable")

    monkeypatch.setattr(provider, "profile", unavailable)
    monkeypatch.setattr(provider, "revoke", revoked.append)
    with pytest.raises(GitHubOAuthError, match="github_unavailable"):
        service.callback(begin(service, person), "code")
    assert provider.calls == 1
    reopened = GitHubLinking(GitHubVault(str(path), key), provider, directory, clock=lambda: now[0])
    assert reopened.unlink(person, "123") == {"status": "unlinked", "remote_revocation": "pending"}
    assert not revoked


def test_unlink_reports_completion_after_revoking_only_issued_token(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    revoked = []
    monkeypatch.setattr(provider, "revoke", revoked.append)
    link(service, person)
    assert service.unlink(person, "123") == {"status": "unlinked", "remote_revocation": "complete"}
    assert revoked == ["VERY-SECRET-ACCESS"]


def test_reconnect_retires_generation_from_delayed_status_write(system, monkeypatch):
    service, provider, directory, now, path, key = system
    person = str(uuid4())
    link(service, person)
    now[0] += 1001
    service.revoked(77, "expired-token")
    verify = directory.verify
    delayed = []

    def timeout(person_id, discord_id, **profile):
        delayed.append((person_id, discord_id, profile))
        raise GitHubOAuthError("directory_unavailable")

    monkeypatch.setattr(directory, "verify", timeout)
    with pytest.raises(GitHubOAuthError, match="directory_unavailable"):
        service.status(person, "123")
    assert person not in directory.records
    monkeypatch.setattr(directory, "verify", verify)
    link(service, person)
    new_generation = directory.records[person]["generation"]

    [(person_id, discord_id, profile)] = delayed
    assert profile["generation"] != new_generation
    with pytest.raises(GitHubOAuthError, match="directory_binding_rejected"):
        verify(person_id, discord_id, **profile)
    assert directory.records[person]["generation"] == new_generation
    service.unlink(person, "123")
    assert person not in directory.records
