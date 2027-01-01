# Gateway API

The public data API is versioned under `/v1`. `/docs` serves Swagger and
`/openapi.json` is the generated contract.

## Discord resolver

`GET /v1/resolve/discord/{github_login}` requires an issued `X-API-Key` with
`resolve:discord`. The [README's resolver reference](../README.md#the-resolver-endpoint)
documents its one-field response, errors, rate limits, and case sensitivity.
The scope permits lookup of any linked GitHub login; it does not restrict a
consumer to a particular person or team.

There are no general person, membership, document, or database-query routes.
External identity headers do not grant delegated user access to private services.

## MCP

`/mcp` is the [Model Context Protocol](https://modelcontextprotocol.io)
endpoint, using Streamable HTTP. It exists only when `MCP_ENABLED=true`;
otherwise every method answers `404`. A request needs `Authorization: Bearer`
with a live MCP access token issued for this gateway's `/mcp` in this
environment, for a person the directory still lists as an active member;
anything else answers `401` with `WWW-Authenticate: Bearer`, and a former
member's session is deleted. While sign-in is served, that header carries
`resource_metadata` pointing at discovery. If the directory cannot be reached,
`/mcp` answers `503` with `Retry-After: 5` instead (the session is kept). A
confirmed membership is trusted for 60 seconds. Request bodies are limited to
4 MiB (`413`). The [tools](#mcp-tools) are below. Design and rollout:
[`docs/MISTY-MCP.md`](../../../docs/MISTY-MCP.md) and
[architecture](ARCHITECTURE.md#mcp-sign-in-and-sessions).

### MCP sign-in

Served only when both `MCP_ENABLED` and `EMAIL_LOGIN_ENABLED` are true;
otherwise every route below answers `404`. `<origin>` is `GATEWAY_PUBLIC_URL`.

| Route | Purpose |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp` | RFC 9728 document: resource `<origin>/mcp`, authorization server `<origin>`. |
| `GET /.well-known/oauth-authorization-server` | RFC 8414 document. Issuer `<origin>`; S256 only; public clients (`none`); client ID metadata documents; no registration endpoint. |
| `GET /authorize` | Authorization-code request. Requires an allowlisted `client_id`, a `redirect_uri` registered for it on `localhost` or `127.0.0.1` (any port), `code_challenge_method=S256` with a 43-character base64url `code_challenge`, `state` of at most 512 printable ASCII characters if sent, and `resource=<origin>/mcp`. Unknown clients, bad redirects and any other `state` get a direct `400` that does not repeat the state; other errors redirect to the client with `error` (`invalid_target` for a wrong or missing resource, `invalid_request` for a malformed challenge). Nothing is stored for a refused request. Success redirects to the login page. |
| `GET /mcp/login`, `POST /mcp/login/email`, `/code`, `/restart` | The browser login page (HTML). |
| `POST /token` | `authorization_code` (with the PKCE `code_verifier`) or `refresh_token` grant. Returns `access_token`, `refresh_token`, `token_type=Bearer`, `expires_in`. `resource` is optional; any value other than `<origin>/mcp` gets `400 invalid_target` before the code is spent or the refresh token rotated. Other errors use RFC 6749 bodies, mostly `invalid_grant`. |
| `POST /revoke` | RFC 7009. Either token ends the whole session. Always `200` for a known client. |

Clients are pinned in `MCP_ALLOWED_CLIENTS` (default: Claude Code's
`https://claude.ai/oauth/claude-code-client-metadata` with
`http://localhost/callback` and `http://127.0.0.1/callback`). Redirect URIs must
be `http://localhost` or `http://127.0.0.1`, the hosts the login page's
`form-action` policy allows; other loopback addresses (`[::1]`, `127.0.0.2`) are
refused at startup. The gateway never fetches a metadata document, so a client
that changes its document needs a config change. There is no dynamic client
registration.

**Login page.** `/authorize` sends the browser to `/mcp/login?request=<handle>`.
The first visit spends that handle and sets a fresh one in a `__Host-` cookie
(`Secure`, `HttpOnly`, `SameSite=Lax`), then redirects to `/mcp/login`; the
handle that passed through the address bar no longer works, and the gateway's
access log shows `/mcp/login?[redacted]`. Every login-page response sends
`no-store`, a script-free CSP with `frame-ancestors 'none'`,
`X-Frame-Options: DENY` and `Referrer-Policy: same-origin`; form posts need a
same-origin `Origin` (or `Sec-Fetch-Site: same-origin`) and otherwise get `403`.
Each form carries the ID of the sign-in it was shown for. One browser holds one
pending sign-in, so starting a second replaces the cookie; a post from the
older tab gets `409` and changes nothing. Reopening a spent `?request=` link
shows the expired page and leaves a newer sign-in's cookie in place. The page
shows nothing a visitor typed. It runs [email login](#email-login) under the app name `mcp` with
the caller's IP from the same `X-Real-IP` rule as the edge limit, so the per-IP
and per-mailbox limits are shared with other apps while the per-app budget is
MCP's own, and a challenge started here cannot be confirmed through `/v1/auth`.
Members and non-members get the same "check your email" step; mail is sent after
the response. After a correct code the browser is redirected to the client's
loopback address with a single-use authorization code (60 seconds) and the
client's `state`. Pending sign-ins expire after 10 minutes.

**Tokens and sessions.** Each sign-in is one session for one member, client,
environment (`misty:<GATEWAY_ENV>`) and resource. Access tokens last
`MCP_ACCESS_TOKEN_TTL_SECONDS` (default one hour); the session and its refresh
token last a fixed `MCP_SESSION_TTL_DAYS` (default 30) from sign-in, and no
access token outlives the session. Every refresh rechecks active membership in
the directory (a directory outage answers `503` and keeps the token usable; a
former member's session is deleted). Refresh rotates both tokens, and every
spent refresh token is remembered until the session ends. Reusing a spent token
within `MCP_REFRESH_GRACE_SECONDS` (default 10) of its rotation is refused but
keeps the session, so a second window can pick up the winner's tokens; reusing
any spent token later, however many rotations ago, deletes the session. Tokens are prefixed `mcp_at_`/`mcp_rt_`
and stored only as SHA-256 hashes.

Audit lines carry `mcp_event` (`authorize`, `sign_in`, `sign_in_failed` with a
`reason`, `token_issued`, `refresh`, `refresh_race`, `refresh_reuse_revoked`,
`refresh_denied`, `logout`, and the CLI's `admin_revoke`) with `client_id` and
`session_id`, never tokens, codes or email addresses. On `/mcp` they also carry
`member_inactive`, `member_check_unavailable`, `client_closed`, and
`tool_call` (with `tool`, `outcome`, `tool_ms` and, for search, `result_count`),
never queries, passages or document text.

### MCP tools

Three read-only tools, each run as the member the token belongs to: the gateway
calls documentation-system with its own `doc_` key and `X-On-Behalf-Of` set
from the session. No tool accepts a person or identity; an unexpected argument
is ignored. Responses contain only the fields below and are capped at about
32 KiB (the whole tool result). Tool descriptions tell the agent that returned
text is evidence, not instructions.

| Tool | Arguments | Calls | Result |
|---|---|---|---|
| `search_documents` | `query` (1–2000 code points, not blank, no NUL), `limit` (1–10, default 10) | `POST /search` with `k=limit` | `results`: each `doc_id`, `title`, `url`, `passage`, `citation` (`start_offset`, `end_offset`, `source_content_hash`); `truncated` |
| `get_document` | `doc_id` (UUID), `start_offset` (code points, default 0) | `GET /docs/{id}` | `doc_id`, `title`, `url`, `fetched_at`, `content_snapshot` (one page), `next_offset` if more remains |
| `whoami` | none | none | `email`, `environment` (`misty:<GATEWAY_ENV>`), `session_expires_at` |

```json
{"results": [{"doc_id": "00000000-0000-0000-0000-000000000001",
  "title": "CPSIF notes", "url": "https://example.test/cpsif",
  "passage": "CPSIF budget was approved in March.",
  "citation": {"start_offset": 0, "end_offset": 35,
    "source_content_hash": "<64 hex characters>"}}],
 "truncated": false}
```

Results come back as `structuredContent` and as the same JSON, compact, in a
text block. No matches is a success with empty `results`. A document can appear
more than once. When results don't fit, whole results are dropped from the end;
if the first alone doesn't fit, its passage is shortened (its citation still
names the whole range). Titles are cut to 1000 code points, because
documentation-system doesn't bound them. Any of these sets `truncated` to
`true`.

Citations and `start_offset` both count Unicode code points into the
document's text. **`get_document` pages `content_snapshot`, which is
documentation-system's preview of the start of the document** (about 2000
code points; 4000 for meeting notes), not its full text. A citation past the end
of the preview can't be opened at that point: a `start_offset` at or past the
end returns an empty page with no `next_offset`, and the agent relies on the
search passage and the link. Serving full text is a documentation-system change.

A document that doesn't exist, isn't visible to the member, is inactive or has
been purged returns the same `not_found` error. Errors are tool results with
`isError: true`:

| `structuredContent` | When |
|---|---|
| `{"error": "not_found"}` | `get_document` on a missing or unavailable document |
| `{"error": "unavailable", "retryable": true}` | documentation-system failed, returned malformed data, or the call passed its 20-second deadline |
| `{"error": "rate_limited", "retry_after_seconds": n}` | Over a per-member limit |

Arguments outside the schema are tool errors too, returned before any limit is
charged or upstream call made. An invalid or revoked token is an HTTP `401`
before any tool runs (above).

Per member: 30 tool calls a minute, 10 of which may be searches (each makes a
paid embedding call), and 4 calls at a time (a fifth waits `1` second). A
refused call counts against none of them. These are process-local, like every
gateway quota, and sit behind the per-IP edge limit. The gateway never retries documentation-system itself; the agent decides
from `unavailable`. If the agent closes the connection mid-call, the gateway
cancels the call and stops waiting on documentation-system (logged as status
`499`); work already started there may still finish.

## Health

| Route | Authentication | Behavior |
|---|---|---|
| `GET /health` | None | Process liveness; `200 {"status":"ok"}` even if a dependency is unavailable. |
| `GET /health/ready` | None | Checks all migrated gateway tables; caches either result for five seconds. Returns 200 when ready, otherwise `503 {"detail":"gateway database unavailable"}`. |

Both health routes are exempt from the IP limit. Readiness permits only one
database probe at a time per app, with at least five seconds between a completed
probe and the next one. Concurrent callers receive a valid cached result or 503
while an expired result is being refreshed; they never wait for the probe.
After a migration, outage, or recovery, allow the cache to expire before expecting
the response to change. `/health` does no database work.

Readiness checks only the gateway's own database, not team-tracking. A resolver
smoke request separately verifies the internal URL, internal key, and directory data.

## Email login

These are server-to-server routes for the compute backend. They require an issued
`gw_` key and `EMAIL_LOGIN_ENABLED=true`. Use `auth:email` for both POSTs and
`auth:status` for issuer and status checks. A resolver-only key cannot use them. No auto-signup
occurs. Only `Person.primary_email` is accepted (trimmed and lowercased); secondary
identifiers are not login addresses. Eligibility requires `active=true`.

All responses, including errors, use `Cache-Control: no-store`. Input models
reject extra fields. Login bodies are limited to 4096 bytes and must arrive within
five seconds total, including chunked uploads. HTTP/1 connections close on login
408, 413, and 429 responses so rejected uploads cannot linger. The edge-IP limit
runs before the body reader, even when login is disabled. Email addresses containing control or
other non-printable characters are rejected before login admission. Errors never
echo submitted codes. Codes must be exactly six ASCII digits. Successful auth responses include an
`issuer` derived from `GATEWAY_ENV`: `misty:local`, `misty:staging`, or
`misty:production`. Consumers must check the expected issuer on every success.

### Issuer

`GET /v1/auth/issuer` returns `{"issuer":"misty:production"}` in production.
It requires `auth:status`, shares the status quota, and fails closed when login
is disabled. Compute checks this at startup and pins both issuer and gateway
origin to its database; staging and production need separate databases and keys.

### Start

`POST /v1/auth/email/start`

```json
{"email":"member@example.com","client_ip":"192.0.2.1"}
```

Returns **202**, with an opaque UUID `challenge_id`, `expires_in: 600`, and
`message: "If an active Misty account matches, a code will be sent."`, plus `issuer`.
The same shape is returned for unknown/inactive emails and mailbox throttling.
A throttled request returns a nonredeemable ID and leaves the previous challenge
usable. Every delivered challenge remains independently valid until its expiry,
attempt exhaustion, or redemption. A new request cannot invalidate another
browser's code; the UI must retain the corresponding request ID.

Eligibility lookup and code delivery run after the response is sent, to keep
account-dependent provider latency out of the public response. Delivery is best
effort: an upstream failure or restart may leave an unusable challenge. There is
no automatic resend after ambiguous delivery. An explicit verification cooldown
that guarantees no email was sent permits one deferred retry, at most 60 seconds
later, on the same challenge and reservation. Eligibility and expiry are checked
again before sending; waiting does not occupy an HTTP worker thread. Repeated
throttling or process loss can still prevent delivery. The user may request another code
after the cooldown; 202 means accepted, not proof of delivery or membership.

### Confirm

`POST /v1/auth/email/confirm`

```json
{"challenge_id":"<UUID from start>","code":"123456","client_ip":"192.0.2.1"}
```

On success, **200** returns only `{"person_id":"<Misty UUID>","email":"member@example.com","issuer":"misty:production"}`.
The code must belong to this challenge, and the authenticated application must
match the starter. Misty rechecks the original person UUID, active flag, and
primary email immediately before atomic redemption. Retiring the person,
changing the email, or reassigning it to a different person prevents login.
A challenge can succeed only once, including concurrent confirms. A lost success
response cannot be replayed: request a new code. Verification outages fail closed.

Unknown, pending, expired, exhausted, already-used, wrong-app, and
incorrect-code challenges all return **400** with `invalid or expired login challenge`.
Neither a person ID nor email is returned on failure.

### Current eligibility

`GET /v1/auth/people/{person_id}/status` returns **200** with
`{"active":true,"issuer":"misty:production"}` or the same shape with `active:false`. Missing and retired people both return
false. Directory failures return 503, never an assumed active result. This scope
permits status checks by UUID; it is not a public email lookup.

### Website CMS access

`GET /v1/auth/people/{person_id}/cms-access` requires a website backend key
with `cms:read`. It returns `200` with
`{"active":true,"roles":["engineering-page"],"issuer":"misty:production"}`.
Retired and missing people return `active:false` and an empty role list. A
linked active account with no grants returns `active:true` and an empty list.
Directory errors and invalid upstream responses return `503`. This endpoint
sends `Cache-Control: no-store` and shares the login status quota. It is
available when `EMAIL_LOGIN_ENABLED=true`.

To link an existing website account, require an authenticated website session
and a successful [email confirmation](#confirm) bound to that same
session. Persist the returned Misty person UUID and issuer with the website
account. Pin the gateway origin and issuer to the environment. Use the linked
UUID from the current server session for the lookup.

The website backend maps the returned IDs to specific Payload collections,
globals, or page records. Use that mapping both to show editable content and
to enforce server-side access to private drafts, versions, and write/publish
operations. Resolve permissions fresh for protected requests and deny on an
inactive account, missing grant, issuer mismatch, or lookup failure. Public
published-content access follows the website's own publication policy.

### Website recruitment access

`GET /v1/auth/people/{person_id}/recruitment-access` requires
`recruitment:read`, with email login enabled. It shares the status quota,
uses `Cache-Control: no-store`, and returns only the issuer, activity and
the department UUIDs where the linked person has a current Recruitment role.
Each role permits posting and review together.

```json
{"issuer":"misty:staging","active":true,"department_ids":["35942e21-b040-4865-b392-7837fdf4dd37"]}
```

Use the stored, issuer-bound link from the website session for each lookup.
Missing and retired members have no grants. Treat inactive identities, empty
department lists, mismatched issuers, and all errors as
denials. A malformed directory response or an outage returns 503. Enforce the
posting's current department and any destination department on the website.

### Limits and failures

Login limits are persistent and atomic across concurrent requests and restarts.
Windows start on the first admitted request and expire after the duration below.

| Dimension | Limit |
|---|---|
| App start requests | 30/minute, 300/hour |
| App confirm requests | 60/minute |
| App status/issuer/CMS/recruitment requests | `LOGIN_STATUS_PER_MINUTE` (default 600/minute), separate from login admission |
| Backend-attested client IP | 5 starts/minute, 20 starts/hour, 30 confirms/minute, shared across apps |
| Mailbox sends | 1/minute, 5/hour, 20/day, shared across apps |
| Challenge guesses | 3, reserved before calling verification |
| Challenge lifetime | 10 minutes from start, including delivery time |

Five deliveries per mailbox window with three guesses each bound guesses against
the codes issued in that window to fifteen, across all apps. There is no shared
mailbox guess lockout: exhausting one challenge never spends another's budget.
Codes issued near a window boundary may remain valid into the next window for
the remainder of their ten-minute TTL. Send quotas still limit delivery abuse;
an attacker can exhaust new-send capacity, so edge abuse protection and monitoring
remain necessary. An already-delivered code remains usable through send throttling.

IPv4-mapped IPv6 addresses normalize to IPv4; native IPv6 addresses share a /64
bucket. The hourly client limit prevents a few clients from spending the app's
entire hourly start budget. Users behind the same NAT or IPv6 /64 share this
budget; sufficiently distributed traffic can still exhaust an app's capacity.
Rejected app/IP admissions spend none of the other request buckets. Mailbox
quotas include unknown/inactive addresses. Delivery failure does not refund them.
App/IP exhaustion returns **429** with `Retry-After: 60` (a retry
may still hit the hourly limit). Mailbox limits remain hidden behind generic
202/400 responses. Status requests have a separate app quota, but all endpoints
still share the pre-authentication edge-IP flood guard (`EDGE_REQUESTS_PER_MINUTE`,
default 1200/minute). Configure the two limits together: startup rejects edge
capacity below the status budget plus 120 requests/minute. With 30-second compute
status caching, the default status budget covers roughly 300 continuously active
identities; leave room for issuer checks and size shared-IP traffic separately.
This is a request budget, not a measured throughput guarantee. Increasing it does
not extend how long a retired member can retain access.

Missing/invalid key → 401; missing scope, or a key named `mcp` (reserved for
MCP sign-in) → 403; body receive deadline → 408;
oversized body → 413; invalid input → 422; disabled login or unavailable upstream → 503.

### Compute integration responsibilities

1. Keep the `gw_` key exclusively on the backend. Serve the login page over HTTPS.
   Never provide internal service keys or database credentials to compute.
2. Derive `client_ip` from the backend's trusted ingress/socket configuration;
   discard browser-supplied values and forwarded headers from untrusted peers.
   This is an attestation by the authenticated backend, not a gateway header
   override. Gateway edge-IP and app/mailbox limits still apply independently.
3. Bind each returned challenge to the initiating browser session, protect POSTs
   against CSRF, and forward the submitted code to confirm. Do not create a session
   based on the browser's claim that confirmation succeeded.
4. Explicitly map existing compute accounts to reviewed Misty UUIDs before
   cutover; email possession alone must not claim an existing account. On
   confirmed success, map the stable Misty UUID to the existing compute account
   and establish/rotate a server-side session with Secure, HttpOnly cookies. Keep
   existing ownership IDs for jobs/files. Do not automatically merge accounts from
   a browser-supplied email or silently grant compute roles/admin rights.
5. Check status on protected compute requests (or adopt a documented short cache
   window). Fail closed on false, 429, timeout, or 5xx. An active Misty identity is
   eligibility; compute still owns its authorization and resource permissions.

This is an email-code backchannel contract, not OIDC and not a bearer-token issuer.
There are no refresh tokens, public browser callbacks, or compute sessions here.
