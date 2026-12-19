# gateway

The **public** external API gateway — a thin, scoped, rate-limited door onto UTMIST's
internal directory for third-party consumers (GitHub Actions, external integrations)
that should never see the internal `team-tracking` API directly.

## What this service does

team-tracking is the internal source of truth for the org, but not every consumer of
that data is inside the org's trust boundary. A future GitHub Action could
turn a GitHub login into a Discord id (to @-mention a reviewer) without holding a
team-tracking key or seeing anything else in the directory.

The resolver is a working example for future gateway operations. No current
integration consumes it: the existing Discord notifications display GitHub
reviewer logins, but do not call the gateway or mention reviewers on Discord.

The gateway exists for exactly that shape of consumer:

- It holds **one internal team-tracking key** (scoped `identifiers:read`, plus `people:read` for email login) for its own
  outbound calls — external callers never see it.
- It issues and manages its **own, separate registry of external API keys** (via the
  `gateway-keys` CLI), scoped to gateway-specific permissions like `resolve:discord`.
- It exposes a **narrow, curated surface**: Discord resolution, optional email
  login for active Misty members, and optional MCP sign-in for members' coding agents. Responses contain only the fields each operation needs.
- It rate-limits and audit-logs every request, since (unlike the internal services)
  its callers are outside UTMIST's control.

This is the "external door" half of the [access architecture](../../docs/ARCHITECTURE.md):
internal services trust each other via the shared `packages/auth` library and their own
keys; anything reaching in from outside the org goes through the gateway instead.

See [API](docs/API.md), [architecture](docs/ARCHITECTURE.md),
[contributing](docs/CONTRIBUTING.md), and the [deployment runbook](docs/DEPLOYMENT.md).
See [contribution checks](docs/CONTRIBUTING.md#before-pushing) for API, database,
packaging and cross-service verification.

## Quick start

Prerequisites: Docker, Python 3.11+, [uv](https://github.com/astral-sh/uv).

```bash
# 0. From the repo root, enter the service directory (all commands below run here)
cd services/gateway

# 1. Copy environment config and start Postgres
cp .env.example .env
docker compose up -d postgres

# 2. Install dependencies (including dev tools)
uv sync --extra dev

# 3. Apply database migrations (key registry and login state)
uv run python -m alembic upgrade head

# 4. Start the API server
uv run uvicorn src.api.app:app --no-proxy-headers --reload --port 8006
```

> The repo is a single [uv workspace](https://docs.astral.sh/uv/concepts/workspaces/) (root `pyproject.toml` with `[tool.uv.workspace] members = ["services/*", "packages/*"]`, one root `uv.lock`). gateway depends on the shared `platform-auth` package (`[tool.uv.sources] platform-auth = { workspace = true }`) but the commands above are unchanged — `uv sync`, `uv run pytest`, `uv run python -m alembic` still work exactly as shown when run from this directory.

The API is now at `http://localhost:8006` (8000–8005 are the internal services).
Interactive Swagger UI is at `http://localhost:8006/docs`; the machine-readable
schema is at `http://localhost:8006/openapi.json`.

### Configuration (`.env`)

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | The gateway's **own** Postgres — it holds external keys, short-lived login challenges, and abuse counters. Directory records remain in team-tracking. |
| `DIRECTORY_BASE_URL` | team-tracking's base URL — where the gateway makes its **outbound** call. |
| `DIRECTORY_API_KEY` | The gateway's **one internal** team-tracking key, scoped `identifiers:read`, plus `people:read` for email login. Follow the [directory-pinned provisioning procedure](docs/DEPLOYMENT.md#database-and-internal-access). |
| `LOGIN_STATUS_PER_MINUTE` | Status/issuer requests per consumer per minute; default 600, range 1–10000. |
| `EDGE_REQUESTS_PER_MINUTE` | Pre-authentication requests per IP per minute; default 1200, range 120–20000. Must exceed the status quota by at least 120. |
| `EMAIL_LOGIN_ENABLED` | `false` by default. Enable after provisioning private verification and directory access. |
| `VERIFICATION_BASE_URL` | Private verification URL; local default `http://localhost:8003`. |
| `VERIFICATION_API_KEY` | A distinct scoped `vf_` key; blank/dev values are refused outside local mode when login is enabled. |
| `MCP_ENABLED` | `false` by default; while off, `/mcp` is not mounted and answers `404`. See [the MCP endpoint](docs/ARCHITECTURE.md#mcp-endpoint). |
| `DOC_BASE_URL` | documentation-system's private URL, used by the MCP document client; local default `http://localhost:8001`. |
| `DOC_API_KEY` | A distinct `doc_` key scoped only `docs:read` and `act-as-user`, never `docs:read:all`; blank/dev values are refused outside local mode when MCP is enabled. |
| `GATEWAY_PUBLIC_URL` | Client-facing origin without a path (the relay hostname on Railway). Local default `http://localhost:8006`. The MCP OAuth issuer is this URL and the protected resource is `<this URL>/mcp`. Must be `https` outside local when MCP is enabled. Never derived from the `Host` header. |
| `MCP_ACCESS_TOKEN_TTL_SECONDS` | MCP access-token lifetime; default 3600, range 60–86400. |
| `MCP_SESSION_TTL_DAYS` | MCP session (and refresh-token) lifetime, fixed from sign-in; default 30, range 1–90. |
| `MCP_REFRESH_GRACE_SECONDS` | Window after a rotation in which reusing the spent refresh token is refused without ending the session; default 10, range 0–300. Later reuse of any spent token revokes the session. |
| `MCP_ALLOWED_CLIENTS` | JSON object mapping each allowlisted client ID metadata document URL to its pinned redirect URIs, on `http://localhost` or `http://127.0.0.1` only. Defaults to Claude Code only. The gateway never fetches the documents. See [MCP sign-in](docs/API.md#mcp-sign-in). |
| `GATEWAY_ENV` | `local` / `staging` / `production`; determines the attested login issuer. In non-`local` envs, startup refuses to boot if `DIRECTORY_API_KEY` is blank or still the built-in dev default. |
| `TRUST_PROXY_HEADERS` | Set `true` only with the [authenticated relay](docs/DEPLOYMENT.md#public-ingress). Local/private direct clients use the connection peer. |
| `GATEWAY_INGRESS_SECRET` | Secret shared only with that relay. Required when proxy trust is enabled. Use a separate random value per environment. |

**There is deliberately no `API_KEY`.** Every other service in this repo carries
one to feed `platform_auth`'s env-bootstrap path, which authenticates you as a
key holding `admin` — a wildcard scope. On the internal services that is a
sanctioned grace path, reachable only from the private network, and it is how
you authenticate to the admin API that issues the first real key. The gateway
has neither justification: its keys are issued straight into the database by
`gateway-keys`, and it is the only service exposed to the internet. Setting
`API_KEY` here does nothing — `src/api/auth.py` passes `get_env_key=lambda:
None`, and `tests/test_auth.py` pins that it stays that way.

## Email login

The compute backend can request and confirm codes for an active person’s registered
primary email. Misty owns code delivery, verification, challenges, and abuse limits.
The compute backend owns its sessions and must check current eligibility. See the
[API and integration contract](docs/API.md#email-login) and
[enablement steps](docs/DEPLOYMENT.md#enable-email-login).

## The resolver endpoint

```http
GET /v1/resolve/discord/{github_login}
```

Resolves a GitHub login to the Discord id linked to the same person in team-tracking's
directory. Requires `X-API-Key` on a key scoped `resolve:discord`.

**Response — `200 OK`:**

```json
{ "discord_id": "123456789012345678" }
```

Only the Discord id is returned — no name, no team, no other identifiers. That's the
whole point of the curated surface: the gateway composes two internal calls
(`get_person_by_github` → `list_identifiers`) and hands back exactly one field.

**Error responses:**

| Status | Meaning |
|---|---|
| `401` | Missing or invalid `X-API-Key`. |
| `403` | Key valid but lacks the `resolve:discord` scope. |
| `404` | No Discord id for that GitHub login. |
| `429` | Rate limit exceeded — either the caller's key quota or the per-IP flood guard (see below). |
| `503` | team-tracking (the internal directory) is unreachable, or answered in a shape we don't recognise — the gateway doesn't guess; it fails closed. |

The `404` is deliberately one message for two different situations: "that login
isn't in the directory" and "it is, but there's no Discord account linked". Told
apart, they let anyone holding a `resolve:discord` key feed in a list of GitHub
logins and learn which of them are UTMIST members — a membership oracle on a
public endpoint. The audit records the requested login and status without directory response data.
`tests/test_resolve.py` pins that the two responses are byte-identical.

### Two things to know about this endpoint

**The lookup is case-sensitive, and GitHub logins are not.** team-tracking
matches `person_identifiers.external_id` exactly for every provider except
`email`, so a person stored as `octocat` will **not** be found by a request for
`OctoCat`. Whoever links the identifier and whoever calls the endpoint have to
agree on casing. The gateway does not lowercase the login, because that would
only help if stored values were already lowercase and would break the mixed-case
links that currently work. The real fix belongs upstream — normalise `github`
identifiers on write in team-tracking, plus a migration for existing rows — and
is tracked separately. Until then, link GitHub identifiers using the exact login
GitHub reports.

**The GitHub login appears in the audit log.** It's a path segment, and
`AuditLogMiddleware` records `request.url.path`, so every call writes the login
the caller asked about to stdout. That's intentional: an audit trail for the
public door that omitted *what was requested* would be close to useless for
investigating abuse, and a GitHub login is public, pseudonymous, and supplied by
the caller in the first place. What is never logged is anything the directory
answered back — no person id, no name, no other identifiers, and not the Discord
id itself.

### Rate limiting

This section describes the resolver and shared flood guard; email login has
[additional durable quotas](docs/API.md#limits-and-failures).

Two layers, because they defend different things:

| Layer | Where | Limit | Keyed on |
|---|---|---|---|
| Per-consumer quota | Router dependency, **after** auth | 60 / 60s | `AuthedKey.name` — an issued key |
| Flood guard | Middleware, **in front of** auth | `EDGE_REQUESTS_PER_MINUTE` (default 1200 / 60s) | Client IP (health routes exempt) |

The quota is the one a consumer notices. It runs after `require_api_key`, so it
can only ever be keyed on the name of a key we issued — the set is bounded by
our own key registry, no plaintext key sits in process memory, and nobody
outside can grow it.

The flood guard exists because authentication is itself the expensive step: a
well-formed `gw_` key forces an argon2 verification, which is slow by design.
Per-key limiting can't bound that — an attacker just varies the key — so
something in front of auth has to. Its limit is loose on purpose; it is a
floodgate, not a quota.

The flood guard and audit log use the same authenticated client address. The
gateway ignores caller-supplied `X-Real-IP` and `X-Forwarded-For`. Direct private
callers use the socket peer. Public Railway requests require a relay attestation.
Health probes remain available after quota exhaustion. Readiness bounds database
work with a short cache and one in-flight probe; see [health behavior](docs/API.md#health).

Both are in-memory and process-local, with synchronized updates across request
threads. Run one replica and one worker. A
shared store (Redis) is needed only if the gateway is ever scaled past one.

## Managing external keys (`gateway-keys`)

The gateway keeps its own key registry, separate from team-tracking's. Manage it with
the bundled CLI from the repository root, with the gateway database configured:

```bash
# Issue a key for a test consumer; replace the name when integrating a real consumer
uv --directory services/gateway --project . run python -m src.cli issue --name example-consumer --scopes resolve:discord
# Prints: gw_<prefix>_<secret>  (shown ONCE — capture it now)

# List existing keys (IDs and metadata only, never plaintext)
uv --directory services/gateway --project . run python -m src.cli list --active-only

# Revoke a compromised key (soft-delete; history preserved)
uv --directory services/gateway --project . run python -m src.cli revoke <api_key_id>

# End all of one person's MCP sessions (their agents must sign in again)
uv --directory services/gateway --project . run python -m src.cli revoke-sessions <person_id>
```

The key name `mcp` is reserved: MCP browser sign-ins use it as their app name,
so `issue` refuses it.

In the shared workspace, use the module commands above: `uv --project` alone
does not resolve collisions between services named `src`. The isolated gateway
container can use `gateway-keys` directly.

Listing includes creation/update timestamps and actors as well as the key ID,
name, prefix, status, and scopes. See the [deployment runbook](docs/DEPLOYMENT.md#external-consumer-keys)
for recording an operator name with `--actor` and preserving revocation history.

Scopes recognized today:

- `resolve:discord` — Discord resolution.
- `auth:email` — start and confirm email login.
- `auth:status` — environment issuer and active-person status.
- `cms:read` — [website roles](docs/API.md#website-cms-access), including analytics.
- `recruitment:read` — [current recruitment department grants](docs/API.md#website-recruitment-access).

`platform_auth` also treats `admin` as a wildcard that satisfies every scope
check. The CLI rejects `admin`, unknown scopes, and missing scopes. There is no bootstrap path that
needs one here (see the note on `API_KEY` above), and on a service reachable
from the internet a wildcard key is a standing invitation. Scope every external
key to exactly the endpoint its consumer calls.

## Repo layout

```text
gateway/
├── contracts/               The domain boundary — no framework imports
│   ├── types.py              Pydantic ApiKey type
│   ├── storage.py            StorageAdapter Protocol
│   ├── directory.py           DirectoryClient Protocol + DirectoryUnavailable
│   └── documents.py           DocumentsClient Protocol + DocumentsUnavailable
│
├── src/
│   ├── api/
│   │   ├── app.py             App factory; mounts the resolver router + flood guard + audit middleware
│   │   ├── auth.py            Thin shim over `platform_auth`: require_scope, get_actor — env-bootstrap path OFF
│   │   ├── hashing.py         Thin shim over `platform_auth`: argon2 key hashing + gw_<prefix>_<secret> generation
│   │   ├── middleware.py      Thin shim over `platform_auth`: AuditLogMiddleware
│   │   ├── ratelimit.py       Bounded fixed-window counter; per-key quota + per-IP flood guard
│   │   ├── readiness.py       Cached database readiness; one nonblocking probe at a time
│   │   ├── deps.py            get_storage() / get_directory() dependencies (pooled directory client)
│   │   └── routers/resolve.py `GET /v1/resolve/discord/{github_login}`
│   │
│   ├── directory/http_client.py  HTTP DirectoryClient — calls team-tracking with DIRECTORY_API_KEY
│   ├── documents/http_client.py  HTTP DocumentsClient — searches/reads documentation-system as one member
│   ├── mcp_server/endpoint.py    `/mcp`, mounted only when MCP_ENABLED (no tools yet)
│   ├── mcp_server/oauth.py       MCP OAuth provider, discovery, /authorize, /token, /revoke
│   ├── mcp_server/login.py       MCP browser login page over #331's email login
│   ├── storage/               StorageAdapter implementations (in-memory + Postgres) for keys, login challenges, and abuse counters
│   ├── cli.py                 gateway-keys CLI (issue / list / revoke external keys)
│   └── config.py               Settings (DATABASE_URL, DIRECTORY_*, GATEWAY_ENV, TRUST_PROXY_HEADERS, GATEWAY_INGRESS_SECRET)
│
├── migrations/                Alembic — 001_api_keys
├── tests/                     pytest — auth, cli, config guards, directory client, health, rate limit, resolver, storage
├── Dockerfile, railway.json   Production image + Railway config (repo-root Docker context)
└── docker-compose.yml         Local Postgres on port 5435
```

## Testing

From `services/gateway`, run the fast suite:

```bash
uv run pytest --ignore=tests/test_postgres_adapter.py
```

For the full suite, start the local Compose Postgres and create a separate,
disposable `gateway_test` database. The adapter tests clear its key and login tables:

```bash
docker compose up -d postgres
docker compose exec postgres createdb -U gateway gateway_test
export GATEWAY_TEST_DATABASE_URL=postgresql+psycopg://gateway:dev_password@localhost:5435/gateway_test
DATABASE_URL="$GATEWAY_TEST_DATABASE_URL" uv run python -m alembic upgrade head
DATABASE_URL="$GATEWAY_TEST_DATABASE_URL" uv run python -m alembic downgrade base
DATABASE_URL="$GATEWAY_TEST_DATABASE_URL" uv run python -m alembic upgrade head
RUN_PG_TESTS=1 uv run pytest
```

From the repo root, verify the actual HTTP integration with the current directory and verification service:

```bash
docker build -f services/team-tracking/Dockerfile -t team-tracking:ci .
docker build -f services/gateway/Dockerfile -t gateway:ci .
docker build -f services/verification/Dockerfile -t verification:ci .
python3 services/gateway/tests/smoke_stack.py
```

The smoke script creates and removes its own Docker network, containers, and
separate databases, using generated test keys and synthetic records. It verifies
that the gateway runs the API, migrations, and key CLI as an unprivileged user.
[CI](../../.github/workflows/ci.yml) runs both the Postgres suite and this HTTP check,
plus an isolated wheel install outside the checkout to catch missing runtime
packages. `make check` includes the fast gateway suite; `make test-full` includes
Postgres when the test variables above are set.

Lint and format with ruff:

```bash
uv run ruff check .
uv run ruff format --check .
```

The health endpoints are documented in [API.md](docs/API.md#health). Railway uses
`/health/ready` to verify the key database before admitting a deployment.

## Status

Public gateway with external keys and durable login state (migration002).
The resolver and optional active-member email login use explicit scopes, private
HTTP, quotas, and audit logging. Every caller presents an issued `gw_` key;
there is no bootstrap admin path. Code delivery and checking remain in Misty's
private verification service. Enabling and connecting compute requires the
[deployment procedure](docs/DEPLOYMENT.md#enable-email-login).

**Not implemented (by design):**

- **More endpoints** — the gateway only exposes what an external consumer has an
  actual need for; new endpoints are added deliberately, not by mirroring
  team-tracking's surface.
- **Multi-replica rate limiting** — the in-memory limiter is correct for a single
  Railway replica; a shared store (Redis) would be needed to scale horizontally.

**Known constraint:** GitHub logins resolve case-sensitively, because that is how
team-tracking matches identifiers. See "Two things to know about this endpoint"
above — the fix belongs upstream, not here.

The shared telemetry pilot is opt-in through process environment variables.
[Producer settings and collection runbook](../../docs/OBSERVABILITY-COLLECTION.md)
