"""OAuth lifecycle. Vendor and durable-store implementations are injected at wiring."""

import base64
import hashlib
import hmac
import secrets
import threading
import time
from functools import wraps
from uuid import uuid4

from contracts.github_oauth import (
    GitHubCredentialVault,
    GitHubDirectory,
    GitHubOAuthError,
    GitHubOAuthProvider,
)

LEGACY_GENERATION = "00000000-0000-0000-0000-000000000000"


def challenge(verifier):
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )


def state_key(state):
    return "state:" + hashlib.sha256(state.encode()).hexdigest()


def serialized(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        # One worker owns this vault. Keep split durable transactions serialized
        # while allowing the refresh marker to commit before the external call.
        with self._lock:
            return fn(self, *args, **kwargs)

    return call


class GitHubLinking:
    def __init__(
        self,
        vault: GitHubCredentialVault,
        provider: GitHubOAuthProvider,
        directory: GitHubDirectory,
        *,
        clock=time.time,
    ):
        self.vault, self.provider, self.directory, self.clock = vault, provider, directory, clock
        self._lock = threading.RLock()

    def _generations(self, row):
        return row.get("directory_generations", [LEGACY_GENERATION])

    def _confirmation_expired(self, row):
        return (
            "link_generation" not in row
            or row["confirmation_expires_at"] <= self.clock()
            or row["confirmation_attempts"] >= 5
        )

    def _has_verified_claim(self, row):
        return bool(row.get("github_id")) and (
            row.get("status") != "awaiting_confirmation" or row.get("previously_verified", False)
        )

    def _terminal(self, row, status):
        result = dict(
            generation=row.get("generation", 0) + 1,
            status=status,
            directory_generations=self._generations(row),
            directory_cleanup_pending=True,
        )
        if row.get("remote_revocation") == "pending" or (
            status != "revoked" and (row.get("access_token") or row.get("status") == "refreshing")
        ):
            # Discarding credentials locally does not establish remote revocation.
            result["remote_revocation"] = "pending"
        if status != "unlinked" and self._has_verified_claim(row):
            result["github_id"] = row["github_id"]
        elif row.get("github_id"):
            # Keep a cleanup target without continuing to reserve the account.
            result["cleanup_github_id"] = row["github_id"]
        elif row.get("directory_cleanup_pending") and row.get("cleanup_github_id"):
            result["cleanup_github_id"] = row["cleanup_github_id"]
        return result

    def _cleanup_directory(self, tx, person_id, row):
        if row.get("status") in ("unlinked", "revoked", "reauthorization_required") and row.get(
            "directory_cleanup_pending", True
        ):
            for generation in self._generations(row):
                self.directory.unlink(person_id, generation)
            row["directory_cleanup_pending"] = False
            row.pop("cleanup_github_id", None)
            tx.set("person:" + person_id, row)

    def _retry_directory_cleanup(self, person_id):
        with self.vault.transaction() as tx:
            row = tx.get("person:" + person_id)
            if row:
                self._cleanup_directory(tx, person_id, row)

    def _cleanup_revocation_check(self, tx, person_id, row):
        generations = row.get("revocation_check")
        if not generations:
            return
        for generation in generations:
            self.directory.unlink(person_id, generation)
        # An empty list means attestation was withdrawn and proof is still outstanding.
        row["revocation_check"] = []
        tx.set("person:" + person_id, row)

    def _hold_for_revocation_check(self, person_id, row):
        if "revocation_check" not in row:
            old_generations = self._generations(row)
            new_generation = str(uuid4())
            row.update(
                revocation_check=old_generations,
                link_generation=new_generation,
                directory_generations=[*old_generations, new_generation],
            )
            # Persist the check before remote cleanup. Retiring the old UUID fences
            # delayed directory writes; successful verification uses the new UUID.
            with self.vault.transaction() as tx:
                tx.set("person:" + person_id, row)
        with self.vault.transaction() as tx:
            self._cleanup_revocation_check(tx, person_id, row)

    @serialized
    def start(self, person_id, discord_id):
        self.directory.validate(person_id, discord_id)
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        with self.vault.transaction() as tx:
            for key in tx.keys("state:"):
                row = tx.get(key)
                if row["expires_at"] <= self.clock() or row["person_id"] == person_id:
                    tx.delete(key)
            if len(tx.keys("state:")) >= 1000:
                raise GitHubOAuthError("link_capacity_reached")
            current = tx.get("person:" + person_id) or {"generation": 0}
            if current.get("status") in ("awaiting_confirmation", "refreshing"):
                current = self._terminal(current, "reauthorization_required")
            self._cleanup_directory(tx, person_id, current)
            self._cleanup_revocation_check(tx, person_id, current)
            current["generation"] += 1
            tx.set("person:" + person_id, current)
            tx.set(
                state_key(state),
                dict(
                    person_id=person_id,
                    discord_id=discord_id,
                    generation=current["generation"],
                    verifier=verifier,
                    expires_at=self.clock() + 300,
                ),
            )
        return dict(
            authorize_url=self.provider.authorize_url(state, challenge(verifier)), expires_in=300
        )

    @serialized
    def callback(self, state, code):
        with self.vault.transaction() as tx:
            pending = tx.get(state_key(state))
            tx.delete(state_key(state))
        if not pending or pending["expires_at"] <= self.clock() or not code:
            raise GitHubOAuthError("link_expired_or_consumed")
        person_id, discord_id = pending["person_id"], pending["discord_id"]
        with self.vault.transaction() as tx:
            current = tx.get("person:" + person_id)
            if not current or current["generation"] != pending["generation"]:
                raise GitHubOAuthError("link_binding_changed")
            prior_uncertainty = current.get("remote_revocation") == "pending"
            # An exchange can issue a token even if the response or later steps fail.
            # Persist uncertainty before sending it. Clear only this exchange's
            # marker once its token is durably tracked.
            current["remote_revocation"] = "pending"
            tx.set("person:" + person_id, current)
        tokens = self.provider.exchange(code, pending["verifier"])
        profile = self.provider.profile(tokens["access_token"])
        with self.vault.transaction() as tx:
            old = tx.get("person:" + person_id) or {"generation": 0}
            self._cleanup_directory(tx, person_id, old)
            self._cleanup_revocation_check(tx, person_id, old)
            if old["generation"] != pending["generation"]:
                raise GitHubOAuthError("link_binding_changed")
            if old.get("github_id") and old["github_id"] != profile["github_id"]:
                raise GitHubOAuthError("unlink_before_switching_accounts")
            for key in tx.keys("person:"):
                other_person = key.split(":", 1)[1]
                if other_person == person_id:
                    continue
                other = tx.get(key)
                if other.get("github_id") == profile["github_id"]:
                    if (
                        other.get("status") != "awaiting_confirmation"
                        or not self._confirmation_expired(other)
                        or self._has_verified_claim(other)
                    ):
                        raise GitHubOAuthError("github_account_already_linked")
                    other = self._terminal(other, "reauthorization_required")
                if other.get("cleanup_github_id") == profile["github_id"]:
                    # A timed-out confirmation may have written the directory identity.
                    self._cleanup_directory(tx, other_person, other)
            self.directory.validate(person_id, discord_id)
            confirmation = secrets.token_urlsafe(24)
            link_generation = str(uuid4())
            prior_access = old.get("access_token")
            lost_prior_token = prior_access is not None and prior_access != tokens["access_token"]
            row = dict(
                **tokens,
                **profile,
                discord_id=discord_id,
                generation=old["generation"] + 1,
                link_generation=link_generation,
                directory_generations=list(
                    dict.fromkeys([*self._generations(old), link_generation])
                ),
                status="awaiting_confirmation",
                previously_verified=self._has_verified_claim(old),
                confirmation_digest=hashlib.sha256(confirmation.encode()).hexdigest(),
                confirmation_expires_at=self.clock() + 300,
                confirmation_attempts=0,
            )
            if prior_uncertainty or lost_prior_token:
                row["remote_revocation"] = "pending"
            tx.set("person:" + person_id, row)
        return {"status": "awaiting_confirmation", "confirmation_code": confirmation}

    @serialized
    def confirm(self, person_id, discord_id, code):
        self.directory.validate(person_id, discord_id)
        failure = None
        with self.vault.transaction() as tx:
            row = tx.get("person:" + person_id)
            if (
                not row
                or row.get("status") != "awaiting_confirmation"
                or row["discord_id"] != discord_id
            ):
                raise GitHubOAuthError("confirmation_unavailable")
            if self._confirmation_expired(row):
                row = self._terminal(row, "reauthorization_required")
                failure = "confirmation_expired"
            else:
                row["confirmation_attempts"] += 1
                if not hmac.compare_digest(
                    row["confirmation_digest"], hashlib.sha256(code.encode()).hexdigest()
                ):
                    failure = "confirmation_invalid"
                else:
                    self._cleanup_revocation_check(tx, person_id, row)
                    profile = self.provider.profile(row["access_token"])
                    if profile["github_id"] != row["github_id"]:
                        raise GitHubOAuthError("github_identity_changed")
                    generation = row["link_generation"]
                    # Fence even a generation whose verification never reached
                    # the directory. Its delayed write must not replace this one.
                    for superseded in self._generations(row):
                        if superseded != generation:
                            self.directory.unlink(person_id, superseded)
                    self.directory.verify(person_id, discord_id, **profile, generation=generation)
                    row.update(profile, status="linked", directory_generations=[generation])
                    for key in (
                        "confirmation_digest",
                        "confirmation_expires_at",
                        "confirmation_attempts",
                        "revocation_check",
                    ):
                        row.pop(key, None)
            tx.set("person:" + person_id, row)
        if failure:
            if failure == "confirmation_expired":
                self._retry_directory_cleanup(person_id)
            raise GitHubOAuthError(failure)
        return {"status": "linked", "github_id": row["github_id"], "login": row["login"]}

    def _retire(self, person_id, row, status):
        with self.vault.transaction() as tx:
            tx.set("person:" + person_id, self._terminal(row, status))
        self._retry_directory_cleanup(person_id)
        return {"status": status}

    @serialized
    def status(self, person_id, discord_id):
        self.directory.validate(person_id, discord_id)
        with self.vault.transaction() as tx:
            row = tx.get("person:" + person_id)
            if row:
                self._cleanup_revocation_check(tx, person_id, row)
        if row and (
            row.get("status") == "refreshing"
            or (row.get("status") == "awaiting_confirmation" and self._confirmation_expired(row))
        ):
            return self._retire(person_id, row, "reauthorization_required")
        if not row or row.get("status") != "linked":
            self._retry_directory_cleanup(person_id)
            status = "unlinked" if not row else row.get("status", "unlinked")
            if status == "unlinked" and row and row.get("remote_revocation") == "pending":
                return {"status": status, "remote_revocation": "pending"}
            return {"status": status}
        if row["discord_id"] != discord_id:
            raise GitHubOAuthError("directory_binding_rejected")
        if row["expires_at"] <= self.clock() + 60:
            if row["refresh_expires_at"] <= self.clock():
                return self._retire(person_id, row, "reauthorization_required")
            # Persist uncertainty BEFORE consuming a single-use refresh token.
            with self.vault.transaction() as tx:
                tx.set(
                    "person:" + person_id,
                    dict(
                        status="refreshing",
                        generation=row["generation"],
                        github_id=row["github_id"],
                        directory_generations=self._generations(row),
                    ),
                )
            try:
                tokens = self.provider.refresh(row["refresh_token"])
            except GitHubOAuthError:
                return self._retire(person_id, row, "reauthorization_required")
            row.update(tokens)
            # A later profile/directory outage must never roll this rotation back.
            with self.vault.transaction() as tx:
                tx.set("person:" + person_id, row)
        try:
            profile = self.provider.profile(row["access_token"])
            if profile["github_id"] != row["github_id"]:
                raise GitHubOAuthError("github_identity_changed")
        except GitHubOAuthError as error:
            if str(error) not in ("reauthorization_required", "github_identity_changed"):
                raise
            return self._retire(person_id, row, "reauthorization_required")
        generation = row.get("link_generation", LEGACY_GENERATION)
        self.directory.verify(person_id, discord_id, **profile, generation=generation)
        row.update(profile)
        if "revocation_check" in row:
            row.pop("revocation_check")
            row["directory_generations"] = [generation]
        with self.vault.transaction() as tx:
            tx.set("person:" + person_id, row)
        return {
            "status": "linked",
            "github_id": row["github_id"],
            "login": row["login"],
            "generation": generation,
        }

    @serialized
    def unlink(self, person_id, discord_id):
        self.directory.validate(person_id, discord_id)
        with self.vault.transaction() as tx:
            old = tx.get("person:" + person_id) or {"generation": 0}
            prior_uncertainty = old.get("remote_revocation") == "pending"
            terminal = self._terminal(old, "unlinked")
            remote = terminal.get("remote_revocation", "complete")
            terminal["remote_revocation"] = remote
            tx.set("person:" + person_id, terminal)
            for key in tx.keys("state:"):
                if tx.get(key)["person_id"] == person_id:
                    tx.delete(key)
        try:
            self._retry_directory_cleanup(person_id)
        finally:
            if old.get("access_token"):
                try:
                    self.provider.revoke(old["access_token"])
                except GitHubOAuthError:
                    pass  # The persisted pending outcome tells the member to revoke manually.
                else:
                    # GitHub confirms revocation of this token only.
                    if not prior_uncertainty:
                        remote = "complete"
                        with self.vault.transaction() as tx:
                            row = tx.get("person:" + person_id)
                            row["remote_revocation"] = remote
                            tx.set("person:" + person_id, row)
        return {"status": "unlinked", "remote_revocation": remote}

    @serialized
    def revoked(self, github_id, delivery_id):
        delivery_key = "delivery:" + hashlib.sha256(delivery_id.encode()).hexdigest()
        with self.vault.transaction() as tx:
            if tx.get(delivery_key):
                return
            keys = tx.keys("person:")
        for key in keys:
            with self.vault.transaction() as tx:
                row = tx.get(key)
            if row.get("github_id") != github_id:
                continue
            person_id = key.split(":", 1)[1]
            if row.get("status") == "refreshing":
                self._retire(person_id, row, "reauthorization_required")
                continue
            if row.get("status") in ("revoked", "reauthorization_required"):
                self._retry_directory_cleanup(person_id)
                continue
            if row["expires_at"] <= self.clock():
                # Expiry cannot identify the grant from the event. Withdraw the
                # directory attestation and let status check the current grant.
                self._hold_for_revocation_check(person_id, row)
                continue
            # GitHub sends an account ID, not a grant ID. Validate the CURRENT
            # token before applying a delayed/replayed event to a newer grant.
            try:
                self.provider.profile(row["access_token"])
            except GitHubOAuthError as error:
                if str(error) != "reauthorization_required":
                    self._hold_for_revocation_check(person_id, row)
                    raise  # Preserve credentials when GitHub is temporarily unavailable.
                self._retire(person_id, row, "revoked")
        with self.vault.transaction() as tx:
            for key in tx.keys("delivery:"):
                if tx.get(key)["expires_at"] <= self.clock():
                    tx.delete(key)
            if len(tx.keys("delivery:")) >= 10000:
                raise GitHubOAuthError("link_capacity_reached")
            tx.set(delivery_key, {"expires_at": self.clock() + 7 * 86400})
