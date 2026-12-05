# Gateway architecture

External consumers call the gateway with per-consumer keys. The gateway calls
private services over authenticated HTTP and returns explicitly selected fields.
Each private service remains responsible for its own database and business rules.
See the platform's [access architecture](../../../docs/ARCHITECTURE.md#access-architecture-two-doors-not-one-gateway).

The gateway's Postgres database contains its external key registry, short-lived
login challenges, and abuse counters. Its outbound `DIRECTORY_API_KEY` needs
`identifiers:read` for resolution and `people:read` for email login/status.
Inbound keys use `gw_`; the internal key uses `tt_`. The shared auth library
verifies the envelope, hash, revocation state, and scope. No environment bootstrap
key is accepted, and the CLI allows only explicitly supported external scopes.

The resolver path is audit middleware → IP limit → authentication → consumer quota
→ endpoint scope → upstream client → curated response. Login wraps the IP limit
with no-store headers, then reads at most 4096 body bytes within one five-second
deadline before JSON parsing, scope checks, and durable login quotas. Throttled
requests are rejected before any body read; incoming chunks cannot extend the
deadline. A disconnect during upload ends the HTTP observation as cancelled
with audit status 499. Login 408/413/429 responses close HTTP/1 connections so unfinished
uploads cannot outlive rejection by cancelling the server's idle timeout.
`deps.py` supplies the pooled HTTP client through the `DirectoryClient` Protocol.
Each app lifespan owns
its client, constructed lazily after scope checks under a lock so concurrent first
requests share one pool. Shutdown closes that pool after requests drain; an unused
app creates no client, and separate apps never share or close each other's pool.
JSON and response-shape
failures become `DirectoryUnavailable`, mapped to a static 503 without upstream
content. Authentication failures never construct the directory dependency.

The rate-limit counter synchronizes concurrent worker threads, has bounded
capacity, and lives in one process. Run one replica and one worker; a shared
counter is required before horizontal scaling. At capacity it evicts the oldest
window, which can reset that identity's quota under pressure. These limits are
application safeguards, not a replacement for edge traffic protection.

Railway overwrites forwarding headers at its public edge. A private-network
caller reaches the same listener without that edge. Railway provides neither a
signed edge identity nor stable origin-side proxy ranges. Source-address family,
observed subnets and Railway headers cannot establish trust on this listener.
See [Railway's ingress clarification](https://station.railway.com/questions/supported-proxy-trust-configuration-for-198549e9).

An isolated, authenticated relay overwrites `X-Misty-Client-IP` with the address
from its trusted ingress and sets `X-Misty-Ingress-Key` on the HTTPS request to
the gateway. With trust enabled, the gateway requires exactly one of each,
compares the secret in constant time, and canonicalizes the IP. This identity
drives both the flood guard and audit attribution. All gateway launch commands
disable Uvicorn proxy-header processing so the ASGI client preserves the socket
peer. Direct callers use that peer; unsigned Railway public requests fail with
403. A caller can supply a Railway marker only to trigger rejection. Health
checks use the peer and skip attestation and quotas. See [public ingress](DEPLOYMENT.md#public-ingress).

Readiness has a per-app cache that bounds database work independently of client
identity or request rate. It caches both outcomes for five seconds after a probe
completes. A nonblocking lock permits at most one database probe at a time;
concurrent requests use an unexpired result or receive 503 without waiting.
This keeps probes accessible after quota exhaustion without letting a public
readiness flood occupy the database pool or fill worker threads with lock waiters.
The [health contract](API.md#health) describes the resulting detection delay.

## Email login ownership and concurrency

The [email-login contract](API.md#email-login) implements compute's sign-in
requirements. The gateway owns eligibility orchestration and app-bound challenges;
verification owns code generation, HMAC storage, email delivery, and code checking.
Directory records remain in team-tracking. Communication is scoped private HTTP.

A start atomically reserves mailbox quotas and a pending challenge before any
lookup or delivery. A background task looks up the active primary email, requests
verification for the opaque `gateway-login:<challenge UUID>` subject, then binds
the original person ID. Background failures log only a static message; they never
change the already-sent generic response. Tasks are not a durable delivery queue.
On process loss, the user retries after the cooldown; budgets are retained and no
ambiguous send is retried automatically. The one safe exception is verification
429 `rate_limited` with a valid 1–60 second `Retry-After`: no send occurred. The
gateway waits asynchronously and retries once on the existing challenge, without
spending another mailbox reservation. It rechecks eligibility and challenge
expiry first. The shared mailbox throttle remains intact across Discord and
compute, and a second throttle is terminal. Monitor delivery-failure logs.

Status capacity and the pre-authentication flood guard are configured together;
see [capacity and limits](API.md#limits-and-failures). Compute retains its
30-second eligibility cache. Larger status quotas increase the allowed auth and
directory workload, so size the one-worker deployment and monitor latency/errors
before raising them; do not remove the pre-authentication guard.

Before confirmation reaches verification, the gateway atomically reserves a
challenge attempt. Three attempts per challenge and five deliveries per mailbox
window bound guesses against codes issued in that window to fifteen; no shared
guess counter lets an attacker block a different challenge. New delivery does
not invalidate an earlier challenge. It then rechecks the original person's
active flag and email. A final compare-and-set permits exactly one redemption.
Private verification's existing correct-code replay remains available for the
Discord flow; the public login boundary is strictly single-use. There is no
cross-service transaction with directory changes: status checks on compute requests
close the eligibility gap after authentication.

Both adapters implement the same storage protocol. Postgres serializes short
login-state transactions with a transaction-scoped advisory lock, never held during
HTTP. This intentionally simple design fits the one-worker, low-volume deployment.
Attempt admission also checks owner, expiry, redemption, and the remaining guess
budget in a single conditional update, enforcing the cap in SQL independently of
the advisory lock.
Expiry indexes support pruning on each authenticated login/status request. Gateway
challenges retain email/UUID until expiry and the next request; rate buckets retain
hashes of email/IP (pseudonymous, not anonymous) for at most their one-day window
and the next request. Verification retains separate HMAC/email rows; follow its
[data-retention procedure](../../verification/docs/DEPLOYMENT.md#data-retention).

The authenticated compute backend attests `client_ip`; it must derive that value
from trusted ingress. Gateway rate limits use the separately verified ingress identity. Mailbox and
application quotas do not depend on the attestation. A persistent hourly start
limit per client bounds how much of an app's hourly capacity a few clients can
consume; it is shared across apps and by users behind the same NAT or IPv6 /64.
See the [limits and remaining abuse trade-offs](API.md#limits-and-failures).
Keep the existing one-replica, one-worker limit because the pre-authentication
flood guard and resolver quotas
are still process-local. Persistent login quotas alone do not authorize scaling.

Successful auth responses attest `misty:<GATEWAY_ENV>`. The authenticated issuer
endpoint supports compute's startup check; compute also checks each successful
response and durably pins issuer plus gateway origin to its database. Explicit
operator mappings are required before existing compute accounts can be claimed;
email equality alone does not establish continuity of account ownership.

## MCP endpoint

`/mcp` uses the official Python SDK, [`mcp`](https://github.com/modelcontextprotocol/python-sdk)
2.x, not `fastmcp` or a hand-written transport: it is the reference
implementation and ships the OAuth server pieces sign-in builds on.

`src/mcp_server/endpoint.py` mounts it only when `MCP_ENABLED` is true (`404`
otherwise), as a plain route so the audit log and edge limit apply. The
transport is stateless with JSON responses, and `GET` answers `405` because
there is never a server-initiated stream. The SDK's localhost Host check is off
because auth is by bearer token. Bearer tokens are checked against the session
store, below.

`src/documents/http_client.py` calls documentation-system's `POST /search` and
`GET /docs/{id}` as the member (`X-On-Behalf-Of`), with a `doc_` key scoped only
`docs:read` and `act-as-user`. Only documentation-system's own `doc not found`
404 means "not visible"; other failures, including any other 404, raise
`DocumentsUnavailable`. Bad search input raises `ValueError` before any call.

## MCP sign-in and sessions

The gateway is both the MCP resource server and its OAuth authorization server.
`src/mcp_server/oauth.py` implements the SDK's `OAuthAuthorizationServerProvider`
over the storage Protocol; the SDK's handlers parse requests, enforce S256 PKCE,
and format errors. The gateway adds its own: the discovery documents (built from
strings, because the SDK would advertise the issuer with a trailing `/`),
`/revoke` (the SDK's handler requires a `client_secret` that public clients never
send), a check in front of `/token` that refuses a `resource` other than this
`/mcp` (the SDK's handler ignores the parameter), and `MistyClient`, which accepts
a registered loopback redirect on any port (RFC 8252) and ignores requested
scopes. The provider validates the S256 challenge and bounds `state` before
storing a pending request. `LOOPBACK_REDIRECT_HOSTS` in `src/config.py` is the
single list of callback hosts: client configuration is checked against it and the
login page's `form-action` policy is built from it.

Identity only ever comes from the session. `src/mcp_server/login.py` is the one
place a session is created: after #331's `confirm_login` succeeds under app name
`mcp`. The email-login start/confirm logic lives in
`src/api/routers/email_login.py` as `start_login`/`confirm_login`, which take the
app name directly; the `/v1/auth` handlers are thin wrappers that pass `key.name`.
They still raise `HTTPException`, which the login page turns into HTML. The
browser handle from `/authorize` is spent on first use and replaced by a cookie
value (`rekey_mcp_auth_request`), so the copy in the address bar, browser history
or a proxy log is worthless; Uvicorn's access log also drops the query for
`/mcp/login`. Forms carry the pending request's ID so a stale tab cannot act on
a newer authorization that replaced its cookie.

Storage keeps a pending row per `/authorize` (`mcp_auth_requests`) and one row per
sign-in (`mcp_sessions`), holding SHA-256 hashes of the browser handle, the
authorization code and the current access and refresh tokens. Every refresh
token a session rotates away goes into `mcp_spent_refresh` with its rotation time,
and is deleted with the session (`ON DELETE CASCADE`), so reuse of any spent
token, however old, is traced to its session. Random 32-byte values do not need a slow hash, and every `/mcp`
call looks one up. Each transition is a single conditional statement: completing
a pending request deletes it in the same transaction that inserts the session;
redeeming a code and rotating a refresh token are compare-and-set updates (the
winning rotation records its spent token in the same transaction), so two
concurrent attempts cannot both get tokens. Deleting the session row is the
only revocation mechanism and ends everything it issued. New `/authorize`
requests prune expired requests, expired sessions and unredeemed codes.

Sessions bind the environment (`misty:<GATEWAY_ENV>`), so a session row copied
into another environment's database authenticates nothing there. The resource
is `GATEWAY_PUBLIC_URL` + `/mcp`, from configuration rather than the `Host`
header. Per-member authorization on tool calls is #442.

## Future compute-platform access

Compute receives only the scopes it uses (`auth:email`, `auth:status`). Login
proves identity and current eligibility, not compute roles or general directory
access. Additional data access still requires explicit operations and permissions,
following the [contribution guide](CONTRIBUTING.md). Never expose database access
or allow a claimed user identity to bypass a private service's authorization.

### Email login telemetry

The gateway starts a fresh trace for public traffic. The generic start response
and the background delivery have separate observations. Delivery keeps the
start span as its parent and records directory eligibility, safe pre-send
cooldown, and the verification request. Confirmation records the code check,
identity recheck and single-use redemption. An upstream transport deadline or
HTTP 408/504 records `timeout` on the dependency and its enclosing operation.
A verification check that returns 410 or 429 records `expired` or `rate_limited`
on `login.check`. Both remain generic denials on the public confirmation.
A successful send requires verification’s HTTP 202 with a `sent` acknowledgement.
A missing or contradictory acknowledgement leaves the challenge pending and
records `unavailable`, as do other upstream outages. Contradictory fields in
a verification receipt also record `unavailable`. Only an explicit pre-send
cooldown can trigger a delivery retry. A follow-up HTTP request has its own
trace. Login challenges, code values, addresses, account IDs, network addresses
and API key values are absent from the typed events. The local three-service
check uses synthetic input and fake email delivery.

Gateway login sends the address in the body of an authenticated
`POST /people/by-email`. Both services' HTTP access logs and ordinary
request audits can record the path without exposing the address.
