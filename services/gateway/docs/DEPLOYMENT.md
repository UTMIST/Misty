# Deploy the external gateway

Deploy to staging first, using the [platform branch flow](../../../docs/RAILWAY-DEPLOYMENT.md#branching--auto-deploy-model).
The steps below provision a new service; the repository alone does not create it.

## Database and internal access

1. Provision a separate Neon project for `gateway`, with independent staging and
   production branches. It holds external API keys, login challenges, and abuse counters. Use the matching branch's
   `postgresql+psycopg://` URL with `sslmode=require` as `DATABASE_URL`.
   Keep any URL-encoded credentials as supplied (for example `%40` for `@`).
   The migration runner handles Alembic's interpolation escaping internally.
2. Issue a team-tracking key against the matching environment's directory DB.
   With that service's `DATABASE_URL` loaded securely, run from the repo root:

   ```bash
   uv --directory services/team-tracking --project . run python -m src.cli issue \
     --name gateway --scopes identifiers:read
   ```

   Capture the one-time `tt_` key as the gateway's `DIRECTORY_API_KEY` in Railway.
   Use a separate key in each environment. A duplicate name means the key already
   exists; reuse the securely stored value or rotate it deliberately.

## Railway service

Add `gateway` to the existing Misty project. Configure each environment:

| Setting | Value |
|---|---|
| Source branch | `staging` for staging; `main` for production |
| Root Directory | `/` |
| Railway Config File | `/services/gateway/railway.json` |
| `DATABASE_URL` | Gateway's own Neon branch URL |
| `DIRECTORY_BASE_URL` | `http://${{team-tracking.RAILWAY_PRIVATE_DOMAIN}}:${{team-tracking.PORT}}` |
| `DIRECTORY_API_KEY` | Issued internal `tt_` key above |
| `GATEWAY_ENV` | `staging` or `production` |
| `PORT` | `8000` |
| `TRUST_PROXY_HEADERS` | `true` for the public gateway after preparing the [authenticated relay](#public-ingress). Use `false` for direct/private-only instances. |
| `GATEWAY_INGRESS_SECRET` | Per-environment random secret shared only with the relay; minimum 32 printable non-space ASCII characters when trust is enabled. |
| Replicas / workers | One replica, one Uvicorn worker |

Ensure team-tracking explicitly sets `PORT=8000` so the variable reference resolves.
Deploy in the same region as the directory. `railway.json` runs migrations before
starting and checks `/health/ready`. Empty/default internal keys fail startup;
an unavailable or unmigrated gateway database fails readiness.
The image runs the API, migrations, and key CLI as the unprivileged `gateway` user.

Generate a Railway HTTPS origin for gateway, targeting port 8000. Other Misty
services retain private networking. The public client domain belongs to the relay.

The local commands pin the service directory and invoke its Python module because
workspace console scripts share the `src.cli` import name. In the isolated deployed
container, `gateway-keys` and `team-tracking-keys` work directly.

## Public ingress

Railway's public edge overwrites `X-Real-IP`, but other services in the same
environment can send headers directly to a private port. A gateway sharing the
Misty environment therefore needs an authenticated relay for public traffic.
Keep the gateway and its internal upstream services in their existing environment.

Before enabling a separate relay hostname, deploy the [gateway slash-redirect fix](https://github.com/UTMIST/Misty/pull/487)
and verify non-canonical API paths return 404. Older revisions can construct
a redirect from the origin hostname and internal HTTP scheme.

1. Create a separate Railway environment or project with **only the relay**.
   Expose it solely through Railway HTTP networking. Do not add a raw TCP proxy,
   peer its private network, or allow other services to share that environment.
   These conditions are what make the edge-supplied `X-Real-IP` at the relay
   trustworthy. Keep the gateway's generated HTTPS origin fixed and distinct
   from the public client domain.
2. Generate a high-entropy value (e.g. 32 random bytes encoded as hex). Store it
   as `GATEWAY_INGRESS_SECRET` on the relay and gateway. Use independent values
   for staging and production. Keep both the ingress key and consumer keys out
   of headers captured in logs, metrics and error reports.
3. For a Caddy relay, mount the following Caddyfile, set `PORT`, and replace
   `gateway-origin.example` with the gateway's generated Railway hostname.
   Caddy sets both private headers on every request. Consumers continue to send
   their usual gateway keys. The global logger excludes HTTP request/error
   dumps, including sensitive headers on upstream failure. Leave HTTP access
   and debug logging off.

   ```caddyfile
   {
       log default {
           exclude http
       }
   }
   :{$PORT} {
       reverse_proxy https://gateway-origin.example {
           header_up Host {upstream_hostport}
           header_up X-Misty-Client-IP {http.request.header.X-Real-IP}
           header_up X-Misty-Ingress-Key {env.GATEWAY_INGRESS_SECRET}
       }
   }
   ```

4. **Before merging into either auto-deploy branch**, prepare the relay,
   both copies of the secret and `TRUST_PROXY_HEADERS=true`. Plan a coordinated
   cutover of the existing public hostname to the relay as the new revision
   becomes active. Allow a maintenance window during this change: the old build
   sees the relay's IP and the new build rejects unsigned public traffic with
   403. Preserve consumer-visible hostnames and login issuers. Validate in
   staging before promoting to production.
5. Check the relay path with ordinary authenticated requests from two known
   clients. Verify distinct `remote` addresses in gateway audit entries and a
   separate `peer` for the transport. Direct private calls use their own peer;
   the native public origin returns 403 on API calls without relay proof. Health
   checks on either path remain available and cannot verify relay setup.
   Keep `--no-proxy-headers` in any Uvicorn start-command override. Coordinate
   key rotation on both sides. On rollback restore the matching gateway
   revision, public domain routing and relay configuration together.

The native gateway accepts exactly one key and one valid client IP from the
relay. Missing, invalid or duplicate attestation on a forwarded request returns
403 before credential lookup. Direct private requests omit both headers.
Operational details of the managed edge are in [Railway's networking specs](https://docs.railway.com/networking/public-networking/specs-and-limits)
and [ingress trust guidance](https://station.railway.com/questions/supported-proxy-trust-configuration-for-198549e9).

## External consumer keys

No current integration consumes the resolver. For a deployment check, use a
temporary test consumer and revoke its key afterward. When integrating a real
consumer, replace `example-consumer` with its name. With the gateway environment's
`DATABASE_URL` loaded securely, use these key-management commands (revoke only
after verification):

```bash
uv --directory services/gateway --project . run python -m src.cli issue \
  --name example-consumer --scopes resolve:discord
uv --directory services/gateway --project . run python -m src.cli list --active-only
uv --directory services/gateway --project . run python -m src.cli revoke <key-id>
```

Store the one-time `gw_` token in the consumer's secret store. `list` includes the
ID needed to revoke plus `created_at`, `updated_at`, `created_by`, and `updated_by`;
it never shows key material. To record the operator, put `--actor <operator-name>`
before `issue` or `revoke`; otherwise the actor is `cli`. This is operator-supplied
metadata for a CLI that already requires direct database access, not HTTP identity.
Revocation takes effect on the
next request and preserves the original revocation audit metadata on repeat calls.
To rotate, issue a new uniquely named key, update the consumer, then revoke the old
key. The CLI rejects missing scopes, unknown scopes, and `admin`.

The compute backend receives `auth:email` and `auth:status` for email login.
`resolve:discord` remains independent; never grant unused scopes.

### Website CMS access

Provision the [directory roles and grants](../../team-tracking/docs/DEPLOYMENT.md#provision-website-cms-roles)
in the matching environment. Rotate the gateway's team-tracking consumer key
to include `cms:read` along with its existing scopes. With email login enabled,
issue a separate gateway backend key for the website:

```bash
uv --directory services/gateway --project . run python -m src.cli issue \
  --name website --scopes auth:email auth:status cms:read
```

Store the key in the website backend's secret store. Include expected CMS
lookups in the sizing for `LOGIN_STATUS_PER_MINUTE` and
`EDGE_REQUESTS_PER_MINUTE`. Using an approved test member, link a website
session, grant the test role in Discord, and verify the intended Payload edit
and draft access. Revoke the role and verify the next protected request is
denied. Follow the [website CMS access contract](API.md#website-cms-access).

## Website recruitment access

After the [directory migration and key changes](../../team-tracking/docs/DEPLOYMENT.md#recruitment-permissions),
include `recruitment:read` on the website gateway key in that environment,
alongside `auth:email`, `auth:status` and `cms:read` where used. Keep the
delegated write scope exclusive to the bot's directory key. Verify the
[website response](API.md#website-recruitment-access) for a synthetic linked
member before and after an owning-team admin grants and revokes a department role.

## Verify the deployment

Check that the deployment reports success and that `/health/ready` returns 200.
Readiness caches successes and failures for five seconds; retry after that window
following a migration or recovery. See the [health contract](API.md#health).
From a test client or the intended consumer, call the resolver with its external
key and a synthetic or approved linked login; expect only `discord_id`. Verify a
missing key returns 401 and an unknown login returns the generic 404. Confirm the
audit records the consumer name and status without response data or key material.

Readiness verifies only the gateway DB. A resolver 503 means the private URL,
internal key, directory availability, or upstream response needs investigation.
Never downgrade a live key database as a deployment check; the migration round trip
belongs to disposable test databases only.

## Enable MCP sign-in

Requires [email login](#enable-email-login) to be working first; sign-in routes
exist only when `MCP_ENABLED` and `EMAIL_LOGIN_ENABLED` are both true.

1. Apply gateway migration **003** via the normal pre-deploy step. It adds the
   `mcp_auth_requests`, `mcp_sessions` and `mcp_spent_refresh` tables and
   changes nothing else. Readiness checks them. If a staging database is ever
   restored from a production copy, delete their rows; sessions are bound to
   `misty:production` and would not authenticate in staging, but they should not
   be carried around.
2. Set `GATEWAY_PUBLIC_URL` to the client-facing `https://` origin (no path).
   With the [authenticated relay](#public-ingress), use the relay's public hostname
   so discovery, redirects and browser form submissions all pass through it.
   Startup refuses a non-https value outside local when MCP is enabled. Agents
   connect to `<GATEWAY_PUBLIC_URL>/mcp`.
3. Leave `MCP_ALLOWED_CLIENTS` unset for Claude Code only. To add a client, copy
   its client ID metadata document URL and loopback redirect URIs into the JSON
   object; the gateway never fetches the document, so re-check it when a client
   changes its sign-in.
4. Check that no key is named `mcp`: the login page files its challenges and
   quotas under that name, so the gateway refuses `/v1/auth` to such a key
   (`403`), and `gateway-keys issue` no longer accepts it. If `gateway-keys list`
   shows one, issue its consumer a replacement under another name, switch the
   consumer over, then `gateway-keys revoke` the old key.
5. Set `MCP_ENABLED=true` (with the `DOC_*` settings) and redeploy.

To end all of one person's MCP sessions (their agents get `401` and must sign in
again):

```bash
uv --directory services/gateway --project . run python -m src.cli --actor <operator> \
  revoke-sessions <person_id>
```

It prints the number of sessions removed and one JSON audit line on stderr.
Retiring a member in the directory also ends their sessions at the next refresh.

To stop new sign-ins, set `EMAIL_LOGIN_ENABLED=false`; existing access tokens
keep working until they expire, and refreshes are refused. Set `MCP_ENABLED=false`
to remove `/mcp` entirely. Migration 003 downgrades cleanly; it discards every
session, which signs every agent out.

## Enable email login

The feature is off by default; existing resolver deployments continue to work.
Use the same environment for all three services and keep verification private.
Set `GATEWAY_ENV=staging` or `production` explicitly: successful auth responses
attest this value, and compute requires the matching `MISTY_ENVIRONMENT`.
Use separate gateway keys and compute databases for staging and production.
Set `LOGIN_STATUS_PER_MINUTE` (default 600) and `EDGE_REQUESTS_PER_MINUTE`
(default 1200) for expected status refreshes and total traffic from each backend
IP. Keep at least 120 requests/minute of edge headroom above the status budget.
The default status budget accommodates roughly 300 continuously active members
with a 30-second cache; allow margin for issuer checks and monitor upstream load.
See [the capacity contract](API.md#limits-and-failures).

1. Deploy verification with the cooldown `Retry-After` response before rolling
   out the gateway retry. Older verification deployments are safe but cannot
   recover a deferred send. Provision a dedicated `vf_` consumer key named `gateway`, scoped
   only `verification:write`, using its [provisioning guide](../../verification/docs/DEPLOYMENT.md#scoped-consumer-keys).
   Keep the bot's existing bootstrap credential until it is separately migrated.
2. Issue a new team-tracking key with `people:read` and `identifiers:read`, using a
   fresh name (for example `gateway-email-login`). Update `DIRECTORY_API_KEY` and
   revoke the replaced key after verification. Never broaden an external key into
   a team-tracking key or pass it to compute.
3. Apply gateway migration **002** via the normal pre-deploy step. It adds two
   tables without changing existing external keys. Readiness checks all tables.
4. Set `VERIFICATION_BASE_URL=http://${{verification.RAILWAY_PRIVATE_DOMAIN}}:${{verification.PORT}}`
   and set gateway `VERIFICATION_API_KEY` to the dedicated plaintext `vf_` key.
   Ensure verification explicitly sets `PORT=8000`. Then set `EMAIL_LOGIN_ENABLED=true`.
   Non-local startup rejects blank/dev verification keys when enabled.
5. Issue the compute backend's external key:

   ```bash
   uv --directory services/gateway --project . run python -m src.cli issue \
     --name compute --scopes auth:email auth:status
   ```

6. Store the `gw_` key only in compute's backend secret store. Implement the
   [compute integration responsibilities](API.md#compute-integration-responsibilities),
   including an authenticated `/v1/auth/issuer` startup check and durable issuer/origin
   binding, explicit UUID mappings for existing accounts, trusted client-IP
   derivation, browser-session challenge binding,
   secure sessions, and fail-closed active-status checks. Keep one gateway replica
   and worker. Login counters are durable; the edge flood guard still is not.
7. Verify with an approved active test member: request a code, confirm once,
   reject replay, retire/reactivate the test member and check status. Verify that
   inactive/unknown emails deliver no code and that a resolver-only key is refused.
   Do not log codes or enable an inbox endpoint. The local Docker smoke check uses
   a fake sender and a deterministic generator only inside its disposable container.

Monitor static `email login delivery failed` messages and confirm/status 503s.
Generic start responses deliberately cannot diagnose mail failures. A timed-out
send is not retried automatically. Cooldown and delivery failures retain quotas;
replacement failure leaves the previous code usable until expiry.

The verification table gets a new opaque subject per delivered login. Schedule
its documented retention cleanup before enabling sustained traffic; gateway
pruning does not delete another service's rows. Gateway prunes expired login
records/counters on authenticated auth requests, so idle environments retain them
until activity resumes.

To disable new authentication, set `EMAIL_LOGIN_ENABLED=false` and redeploy; all
auth routes then fail closed. Revoke the compute key for immediate API access
removal. Compute must end/reject its own sessions when status checks fail. Do not
reset counters during routine deploys. For rollback, disable login and stop
in-flight requests first; migration002 can be downgraded on a backup-protected
maintenance window, discarding pending challenges/counters but preserving keys.
Do not downgrade a live database merely to test reversibility.

Deploy team-tracking with `POST /people/by-email` before rolling out the gateway
login client that uses it. The endpoint uses the existing `people:read` scope.
The gateway sends the email in the request body to keep it out of access logs.
