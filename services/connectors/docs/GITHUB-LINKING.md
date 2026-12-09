# Verified GitHub accounts

## Ownership and cross-service contract

Connectors owns authorization state, provider calls, encrypted tokens, refresh
and revocation. Team-tracking stores verified numeric account ID/current login
in `verified_github_identities`, separate from legacy unverified `github`
identifiers. The bot owns member UX through its existing authenticated commands.
No credential is stored in team-tracking, returned to the browser, or exposed as
an LLM tool. There is no personal repository retrieval in this foundation.

| Service / method | Endpoint | Scope |
|---|---|---|
| Connectors POST | `/github/oauth/start` | `github-links:write` |
| Connectors POST | `/github/oauth/confirm` | `github-links:write` |
| Connectors POST | `/github/oauth/status` | `github-links:read` |
| Connectors POST | `/github/oauth/unlink` | `github-links:write` |
| Connectors GET | `/github/oauth/callback?state=...&code=...` | Public, single-use state |
| Connectors POST | `/github/oauth/revoked` | Public, signed GitHub webhook |
| Directory GET | `/people/{uuid}/github` | `github-identities:read` |
| Directory PUT / DELETE | same | `github-identities:verify` (connector-only key) |

Connector POST bodies are strict `{person_id,discord_id}`; trusted bot/session
context supplies both. Callback state is unpredictable, hashed as a lookup key,
single-use, expires after five minutes, and stores the exact requester binding
and PKCE verifier encrypted. Starting again replaces previous pending state and invalidates any previous completion code immediately.
There is a global bound of 1,000 pending links. Callback failures consume state;
start again instead of replaying it. OAuth uses fixed callback and S256 PKCE.
UTMIST installs the GitHub App; members authorize it. No additional 2FA flow.

Directory PUT is strict `{discord_id,github_id,login,generation}`. `generation` is a
connector-issued UUID for this authorization. GET includes it; DELETE requires
`?generation=<uuid>` and clears only that generation. A delayed DELETE for an
older link returns 204 without changing its replacement. Missing or malformed
generations are 422, before storage is touched. Unlink and replacement permanently
retire the old generation. Cleanup can also retire a generation before its first
verification write arrives. A delayed PUT for a retired generation receives 409.
The connector requires HTTP 200 with the matching identity for verification
and HTTP 204 for cleanup. It does not follow redirects. The directory verifies
that the active person still owns the current Discord identifier. Duplicate
numeric accounts across people conflict, even after a login rename; an existing
verified ID can only change after explicit unlink. Reconnect may update a login
for the same ID. Unlink clears the current verified identity but preserves its audited directory
row, the person, and any legacy identifier. Provider tokens never pass through this endpoint.

After OAuth, the callback displays a private completion code. The member runs
`/github action:confirm code:<code>` from the original authenticated Discord
session before the identity becomes verified or credentials become usable. This
proves possession of both the browser result and original Misty session; merely
forwarding a connect URL cannot link someone else's GitHub account to the
requester. The code is hashed inside the encrypted vault, expires after five
minutes, permits at most five attempts, and is never echoed in bot receipts.
It is a flow-completion receipt, not an additional GitHub password/2FA challenge.
The confirm body adds `confirmation_code` to the subject fields. Incomplete
confirmations do not authorize synchronization and expire without holding another
member's account indefinitely.
The verification scope must not be granted to the ordinary bot/model consumer.

## Deployment and credential store decision

Merge PR #403 before the account-linking PR. Its directory migration 013
precedes the GitHub identity migrations 014–016. Apply the directory migrations
through 016 before enabling connectors or configuring the bot. Migration 016
records retired generations and backfills identities that were already unlinked.

The chosen store is SQLite owned exclusively by connectors on its own volume,
with Fernet authenticated encryption of each JSON record (tokens and PKCE state).
The encryption key lives in secret configuration, not the database. Person IDs
and hashed state lookup keys are metadata. Use one worker/replica with finite
HTTP timeouts; a process lock serializes lifecycle operations while SQLite
immediate transactions commit durable checkpoints. Do not run a second worker
or process against the vault, including during rolling deployments. This deliberately changes connectors from stateless-only to optionally
stateful; no other service may open this vault. The vault creates its table on
first enablement; it does not share the directory's database or migrations.
Back up the vault and encryption key separately and restrict volume access.

Before enabling staging linking, verify the runtime user owns or can write the
configured vault file and its directory, including SQLite's journal. Railway
mounts the volume at runtime as root. Configure ownership for the connector's
`appuser` or use an approved runtime configuration for the volume. When linking
is enabled, the connector opens the vault and rolls back a write probe before
serving `/health`. An inaccessible vault fails startup. See
[Railway's volume permissions](https://docs.railway.com/volumes#permissions).


Create a GitHub App under UTMIST, restrict installation availability to its owning
account, and install it on explicitly approved organization repositories. Enable
expiring user tokens. Configure the exact callback URL and a webhook secret for
`github_app_authorization` revocation. Configure a narrowly exposed HTTPS ingress
for callback and revocation paths only; keep all internal POST operations private.
This change does not itself publish an ingress or change a live App registration.
Disable query-string access logging at that ingress and run Uvicorn without
access logs on this listener: authorization codes/state must not enter request
logs. Audit middleware records paths, never queries, bodies or provider content.
Provider failures use static messages. Disable HTTP debug/trace logging.

The connector's directory key needs `identifiers:read`, `github-identities:verify`;
read consumers can use `github-identities:read` separately. The bot's connector
key needs only `github-links:read` and `github-links:write`. The App uses its
registered permissions, not broad OAuth `repo` scopes. Browser linking and `/user`
verify identity; they do not grant repository permissions. Future private reads
need approved App repository permissions and their own authorization checks.

## Status, failures and recovery

`status` checks the active person/Discord binding, refreshes near-expiry tokens
under the vault lock, fetches GitHub `/user`, and updates a renamed login. It
returns only status, ID and login. Directory outages and temporary GitHub errors
return an error while preserving the link and credentials. Only a definitive
GitHub 401 or identity mismatch invalidates an otherwise usable access token.

Before refreshing, the vault commits a `refreshing` marker without credentials.
Successful rotated tokens are committed before profile or directory calls. A
failed/ambiguous refresh, or a restart finding `refreshing`, discards the grant
and requires reauthorization; it never retries the potentially consumed token.
Expired confirmations also become terminal and discard credentials. An expired
claim that was never verified releases the GitHub account ID. If its directory
write succeeded but the response was lost, the next claimant retries cleanup
for the old generation before continuing. Reconnect
invalidates earlier pending completion codes.

Revocation verifies HMAC-SHA256 on the bounded raw webhook body and requires
`X-GitHub-Delivery`. Completed delivery IDs are stored as hashes for seven days
(up to 10,000; a full store returns an error rather than forgetting live entries).
GitHub's event identifies the account, not a token generation, so the connector
checks a still-valid access token before clearing the grant. A valid current
grant survives a delayed event. A 401 on an unexpired token clears the grant.
If GitHub cannot be checked or the token has expired, connectors persists an
outstanding check and retires the old directory generation before acknowledging
the delivery. A failed directory cleanup stays pending for delivery retry or
status. Status can refresh and check the current grant, then verify it with a
fresh directory generation. The webhook never rotates credentials. Keep the
webhook secret private since delivery headers alone are not proof.

Unlink invalidates pending callbacks by generation before attempting remote token
revocation. Missing/unverified links must block future membership sync; do not
infer identity from username/email or fall back to another person's credentials.

Directory and vault writes are separate transactions. If a crash or directory
outage leaves stale directory identity, consumers must require a fresh successful
connector status and matching directory identity before acting; a directory row
alone is not proof of a live authorization. Terminal vault states retain a durable directory-cleanup marker until the
generation-conditional directory DELETE succeeds. Status and reconnect retry this cleanup
under the vault lock before returning a terminal status or starting a new link.
A cleanup outage returns an error, preserving the marker across restarts. Never issue a second OAuth exchange for a consumed callback. A remote
revocation failure after unlink does not restore local credentials. The response
is `{status: "unlinked", remote_revocation: "pending"}` (including an ambiguous GitHub 404 or 422);
confirmed revocation uses `"complete"`. Misty saves the pending outcome before
calling GitHub, so status and repeated unlink requests still report uncertainty
after a failure or restart. The same pending outcome covers tokens discarded by
reconnect or an OAuth exchange that did not reach durable storage. A confirmed
single-token revocation clears only that token's outcome. If confirmation
expires, connectors discards the tokens and saves the pending outcome. A later unlink still tells the member to
revoke manually. The bot explains this privately. Revoke the App authorization
through GitHub settings if needed. If the member already removed Misty there,
the manual step is complete even if the saved outcome still reports pending.
Removed credentials are not retained in plaintext as a retry queue.

For normal key rotation, stop linking, back up, decrypt/re-encrypt every vault
record with old/new keys using a controlled offline operation, then switch the
configured key and restart. Do not change the key against an existing vault
without re-encryption. If the vault/key is lost, stop syncing, revoke affected
App authorizations, read and clear stale verified directory links using their
current generation and a recovery key with `github-identities:read/verify`, initialize a new vault/key, and have members authorize again. Tokens are
never recoverable from team-tracking. Disable the feature and revoke dedicated
consumer keys for rollback; retain the protected volume for recovery.

Test only with fake GitHub/directory responses. In staging, manually verify
connect, same-account reconnect, login rename, duplicate-account denial, unlink,
revocation and disabled handling before enabling any membership automation.

## Playground and upgrade safety

Both web entry points use an in-memory GitHub simulation, even if real connector
settings are present. They never call the real linking client: `actingAs` is a
persona selector, not authenticated ownership. Real linking is available only
through Discord's authenticated requester. A future authenticated web surface
must derive its requester from a verified server session before real linking can
be enabled. Playground reset clears its simulated links; no GitHub settings or
credentials are needed for it.

For upgrades, stop linking and all old connector workers first, back up the
vault/directory, apply migrations through 016, and deploy the generation-aware directory
and connector together before resuming. Migration 015 gives existing rows the
all-zero legacy UUID; legacy vault rows use that same fence until a new OAuth
confirmation writes a fresh UUID. Legacy unconfirmed completion codes are
invalidated on use. Those members must start OAuth again. Disable linking and
drain workers before downgrading 016, which removes retired-generation history.
Revoke or reconcile affected links before re-enabling.

Recreate disposable previews that applied the earlier GitHub migration IDs
before using this chain.

The authenticated `POST /github/oauth/status` response for a linked account
includes its `generation` UUID. Team-tracking compares it with the current
verified directory generation and numeric GitHub ID before treating it as
eligible for membership reconciliation.
