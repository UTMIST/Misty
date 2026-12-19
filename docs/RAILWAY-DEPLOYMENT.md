# Railway Deployment (staging + production)

Deploys the platform's seven backend services plus the discord-bot to Railway,
backed by Neon Postgres (a branch per environment) for the four services that
own a database. Repo-side config lives in each service's `Dockerfile` +
`railway.json`; the steps below are the account-side setup you run in the
Railway + Neon dashboards / CLIs.

| Railway service | Root dir | Database | Pre-deploy | Notes |
|---|---|---|---|---|
| `team-tracking` | `/` | Neon (own project) | `alembic upgrade head` | Deploy first — everything references it. |
| `documentation-system` | `/` | Neon (own project) | `alembic upgrade head` | Consumes team-tracking (hard dependency) and connectors (soft — recommended to deploy connectors first, not required). |
| `verification` | `/` | Neon (own project) | `alembic upgrade head` | Email one-time codes. |
| `llm` | `/` | **none** | — | Stateless OpenAI chat/embedding API with optional Bedrock chat; keys from `CONSUMER_KEYS`. |
| `meeting` | `/` | **none** | — | **Stateful in-memory**; keys from `CONSUMER_KEYS`. See the single-replica warning in step 2, and the WebSocket keepalive note in the Notes section — its `startCommand` is the one that isn't the plain template. |
| `connectors` | `/` | **none** | — | Stateless outbound adapter (Google Drive/Docs); keys from `CONSUMER_KEYS`. Recommended to deploy before `documentation-system` (not required) — see its `CONNECTORS_API_KEY` note in step 3. |
| `gateway` | `/` | Neon (own project) | `alembic upgrade head` | Public scoped reads and optional email login; one replica. See [gateway setup](../services/gateway/docs/DEPLOYMENT.md). |
| `discord-bot` | `discord-bot` | none | `node src/registerCommands.js` | Node Discord frontend. Pre-deploy registers the slash commands with Discord (step 5). |

The gateway receives a public HTTPS domain. All other services remain **private**
and reach each other as `<service>.railway.internal:<PORT>`. Gateway credentials,
consumer keys, proxy settings, and verification are covered in its
[deployment runbook](../services/gateway/docs/DEPLOYMENT.md).
Email login requires gateway migration002, `EMAIL_LOGIN_ENABLED`, private
`VERIFICATION_BASE_URL`/`VERIFICATION_API_KEY`, a scoped `vf_` entry in verification
`CONSUMER_KEYS`, directory `people:read`, and compute `auth:email`/`auth:status`.
Set gateway `GATEWAY_ENV` explicitly; compute verifies the matching issuer and
pins its gateway origin/environment to a separate database per environment.
Deploy verification’s cooldown `Retry-After` support before gateway retry support.
Size `LOGIN_STATUS_PER_MINUTE` and `EDGE_REQUESTS_PER_MINUTE` together using
[enablement](../services/gateway/docs/DEPLOYMENT.md#enable-email-login); keep the
one-worker limit and the compute eligibility cache unchanged.
MCP sign-in additionally needs migration 003, `MCP_ENABLED`, and an `https`
`GATEWAY_PUBLIC_URL`; see [MCP sign-in](../services/gateway/docs/DEPLOYMENT.md#enable-mcp-sign-in).

[Misty Dev](pr-previews.md) runs selected branch code in the persistent `dev`
environment, uses a dedicated Discord application, and shares the Misty Staging
databases. Its runbook covers branch selection, credentials and the bot volume.

## Prerequisites
- A Railway account + the `railway` CLI (`railway login`).
- A Neon account.
- `uv` locally (for the key-provisioning script and the key-minting CLIs).
- An AWS account with Amazon Transcribe enabled in your `AWS_REGION` for meeting.
  Bedrock access/credentials are needed only if you select a Bedrock chat backend.
- An OpenAI API key for the default chat backend and embeddings, configured before
  the target environment auto-deploys; embeddings require it even with Bedrock chat.

## Branching + auto-deploy model
Each Railway environment is wired to a git branch. Merging a PR flips a deploy.

```
feature branch  ──PR──▶  staging  ──PR──▶  main
                          │                  │
                          ▼                  ▼
                    Railway staging   Railway production
                    (auto-deploy)     (auto-deploy)
```

- **`staging`** is the integration branch. Feature PRs target it (it's the repo
  default). Every merge auto-deploys to the `staging` Railway environment
  (staging Neon branch + staging Discord app).
- **`main`** is the release branch. **PRs to `main` may only come from
  `staging`** — enforced by the `main-source-guard` workflow
  ([`.github/workflows/main-source-guard.yml`](../.github/workflows/main-source-guard.yml)),
  which fails any PR to `main` whose head is not `staging`. Every merge to
  `main` auto-deploys to the `production` Railway environment.
- Keep branch-protection requirements aligned with the current CI job inventory;
  `main` also needs `main-source-guard`. Verify the actual GitHub settings. See
  [the CI inventory](DEVELOPMENT.md#continuous-integration) for what each job covers.
- CI supports a merge queue on `staging`; enable it only after the workflow
  support has landed. See the [rollout guide](DEVELOPMENT.md#merge-queue-on-staging).

For release numbers, notes, the 1.0.0 baseline, tagging the verified main
commit and publishing the separate user wiki, follow [Misty releases](RELEASING.md).
Version checks do not verify a Railway rollout; retain per-service deployment
evidence before publication. This runbook covers deployment and recovery.

## 1. Neon: databases + branches
Create **four Neon projects** — `team-tracking`, `documentation-system`,
`verification`, and `gateway` (each service owns its own DB). In each project you get a `main`
branch (= production); create a second branch named `staging` (copy-on-write
from main). Copy the eight connection strings (4 projects × 2 branches). Use the
`postgresql+psycopg://…` form (append `?sslmode=require` if not present).

`llm`, `meeting`, and `connectors` have no database — nothing to provision for them here.

The documentation-system database also requires the `vector` extension for chunk
storage. Its pre-deploy migration enables it; verify availability and the migration
role's permissions on the target Neon branch as described in the service's
[Postgres prerequisites](../services/documentation-system/docs/DEPLOYMENT.md#postgres).

## 2. Railway: project, environments, services
1. Create a Railway project; it starts with a `production` environment — add a
   `staging` environment too.
2. Add eight services from this repo:
   - The seven Python services (`team-tracking`, `documentation-system`,
     `verification`, `llm`, `meeting`, `connectors`, `gateway`). Their Dockerfiles build from the **repo
     root** as context (so `packages/` is reachable) and install their workspace
     member with `uv sync --frozen --no-dev --package <name>` into a venv at
     `/app/.venv`. So each one's Railway **root directory is `/`**, with
     `railway.json` → `dockerfilePath` pointing at
     `services/<name>/Dockerfile`.
   - `discord-bot` — Node, unaffected by the workspace change; its root
     directory stays `discord-bot`.

   Railway picks up each service's `railway.json` (Dockerfile build, start
   command, health check, and the pre-deploy step: `alembic upgrade head` for
   the four DB-backed services, `node src/registerCommands.js` for the bot).
   `llm`, `meeting`, and `connectors` have no `preDeployCommand` because they
   have no schema.
3. Generate a public domain for `gateway` only. The other services stay private.
4. **Pin `meeting` to a single replica.** It keeps each live meeting's session
   entirely in process memory, so a given `session_id`'s WebSocket,
   `/transcript` polls, and `/stop` call must all land on the same process.
   Scaling it horizontally without sticky routing on `session_id` misroutes
   `/stop` to a process that never saw the meeting, and the recording is lost.
   The gateway also requires one replica and one worker for its in-memory rate
   limits; see its deployment runbook. Other services are stateless.

## 3. Environment variables
Set these per environment (staging vs production) per service.

**The internal DB-backed services** (gateway variables are in its
[deployment runbook](../services/gateway/docs/DEPLOYMENT.md#railway-service)):

| Var | team-tracking | documentation-system | verification |
|---|---|---|---|
| `DATABASE_URL` | tt Neon branch | docs Neon branch | verification Neon branch |
| `API_KEY` | a strong random secret | a strong random secret | a strong random secret |
| env tier | `TT_ENV` = `staging`/`production` | `DOCS_ENV` = `staging`/`production` | `VF_ENV` = `staging`/`production` |
| `PORT` | `8000` | `8000` | `8000` |
| `DIRECTORY_BASE_URL` | — | `http://${{team-tracking.RAILWAY_PRIVATE_DOMAIN}}:${{team-tracking.PORT}}` | — |
| `DIRECTORY_API_KEY` | — | *(set by the provisioning script — step 4)* | — |
| `CONNECTORS_BASE_URL` | — | `http://${{connectors.RAILWAY_PRIVATE_DOMAIN}}:${{connectors.PORT}}` | — |
| `CONNECTORS_API_KEY` | — | a `connectors` consumer key with the `fetch` scope — see step 4b | — |
| `LLM_BASE_URL` | — | `http://${{llm.RAILWAY_PRIVATE_DOMAIN}}:${{llm.PORT}}` | — |
| `LLM_API_KEY` | — | an `llm` consumer key with the `embed` scope — see step 4b | — |
| Search diagnostics | — | `SEARCH_OUTCOME_AUDIT_ENABLED=false` by default. Enable for the selected catalog deployment. | — |
| retrieval model | — | `SEARCH_EMBED_MODEL=openai-embed-3-small`, `SEARCH_MIN_COSINE=0.3`; indexing defaults to the search model — see [retrieval rollout](../services/documentation-system/docs/DEPLOYMENT.md#authorized-retrieval) | — |
| source ACL cadence | — | `SOURCE_ACCESS_REFRESH_AFTER_HOURS=24`, `SOURCE_ACCESS_MAX_AGE_HOURS=48` | — |
| `CODE_HMAC_SECRET` | — | — | a strong random secret |
| `EMAIL_BACKEND` | — | — | `resend` (or `gmail`) — **not** `fake` |
| `EMAIL_FROM` | — | — | `UTMIST <noreply@utmist.ca>` |
| `RESEND_API_KEY` | — | — | required for `EMAIL_BACKEND=resend` |
| `GMAIL_SENDER`, `GMAIL_CREDENTIALS_JSON` | — | — | both required for `EMAIL_BACKEND=gmail`; see [Gmail setup](../services/verification/docs/DEPLOYMENT.md) |
| `GOOGLE_GROUPS_CUSTOMER_ID`, `GOOGLE_GROUPS_DOMAIN`, `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_OAUTH_REFRESH_TOKEN` | optional, all-or-nothing; OAuth grant needs `cloud-identity.groups` and `apps.groups.settings` for automatic group settings; enables managed team Google Groups, plus a daily `team-tracking-groups sync` cron — see [team-tracking DEPLOYMENT.md](../services/team-tracking/docs/DEPLOYMENT.md#managed-google-groups) | — | — |

> **documentation-system boots fine without `CONNECTORS_API_KEY`.** Unlike
> `API_KEY`/`DIRECTORY_API_KEY`, `verify_production_secrets()` only logs a
> startup warning if it's still on the dev default outside `local` — it does
> not fail the deploy. Without it, GitHub and Google-source fetches (`github`,
> `gdocs`, `gsheets`, `gslides`, `gdrive`) fail and are recorded as per-doc ingest warnings; the
> catalog itself still works. Deploying connectors before documentation-system
> is still recommended so those fetches work from the start, but it is not
> required — see the deploy order below.

**The three DB-free services:**

| Var | llm | meeting | connectors |
|---|---|---|---|
| env tier | `LLM_ENV` = `staging`/`production` | `MEETING_ENV` = `staging`/`production` | `CONNECTORS_ENV` = `staging`/`production` |
| `API_KEY` | a strong random secret | a strong random secret | a strong random secret |
| `CONSUMER_KEYS` | JSON array — see step 4b | JSON array — see step 4b | JSON array — see step 4b |
| `PORT` | `8000` | `8000` | `8000` |
| `AWS_REGION` | e.g. `us-east-1` (Bedrock) | e.g. `us-east-1` (Transcribe) | — |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | for Bedrock chat only | for Transcribe (or another supported AWS credential-chain source) | — |
| `LLM_PROVIDER` / `LLM_MODEL` | default `openai` / `gpt-6.1-sol`; optional `bedrock-converse` / `claude-sonnet-4-6`; see [provider configuration](../services/llm/README.md) | — | — |
| `EMBED_MODEL` | `openai-embed-3-small` → `text-embedding-3-small`, **1536 dimensions** | — | — |
| `OPENAI_API_KEY` | required outside `local` | — | — |
| `EMBED_MAX_REQUEST_CHARS` | optional; default `400000` total characters, a coarse input guard | — | — |
| `LLM_BASE_URL` | — | `http://${{llm.RAILWAY_PRIVATE_DOMAIN}}:${{llm.PORT}}` | — |
| `LLM_API_KEY` | — | an `llm` consumer key with the `chat` scope | — |
| `MAX_MEETING_MS` | — | optional; defaults to a 4h audio-ingestion cutoff, which does not finalize the session | — |
| `DISCONNECT_GRACE_S` | — | optional; defaults to 60s. How long a disconnected session is held so `POST /stop` can still finalize it | — |
| `GOOGLE_CREDENTIALS_JSON` | — | — | base64 Google service-account key; empty is a valid running state (Google fetches 503, rest of the service works) |
| `GITHUB_TOKEN` | — | — | optional fine-grained read-only PAT; empty fetches public repositories only (private ones 404) |
| `MAX_FILE_BYTES` | — | — | optional; defaults to 25 MiB. Pre-download limit for uploaded PDF, `.docx`, `text/*`, and GitHub files |
| `GOOGLE_GMAIL_ADDRESS`, `GOOGLE_GMAIL_OAUTH_CLIENT_ID`, `GOOGLE_GMAIL_OAUTH_CLIENT_SECRET`, `GOOGLE_GMAIL_OAUTH_REFRESH_TOKEN`, `MAX_EMAIL_BYTES`, `MAX_EMAIL_TEXT_CHARS` | — | — | optional, all-or-nothing OAuth mailbox for forwarded emails (`email-read,email-send` scopes on `documentation-system`'s key); see [Gmail forwarding mailbox setup](../services/connectors/docs/DEPLOYMENT.md#gmail-forwarding-mailbox-setup) |

> **Before merging or deploying llm**, configure a real `OPENAI_API_KEY` in the target
> Railway environment, even for chat-only consumers. The boot check verifies presence,
> not credential validity; follow the
> [llm rollout prerequisites](../services/llm/docs/DEPLOYMENT.md#embeddings-post-embed).

> If selected, Bedrock chat usage bills as **Amazon Bedrock** (credits apply) — do *not* point
> `llm` at Claude Platform on AWS. Embeddings use **OpenAI billing**, not AWS
> credits.

**discord-bot:**

| Var | Value |
|---|---|
| `DISCORD_TOKEN` | staging app / prod app token |
| `DISCORD_CLIENT_ID` | per app |
| `DISCORD_GUILD_ID` | test guild (staging) / blank (prod) |
| `ENABLE_DISCORD` | `true` |
| `HELPER_USER_MAX_REQUESTS` / `HELPER_USER_WINDOW_SECONDS` | optional helper allowance overrides; see [bot configuration and reset semantics](../discord-bot/README.md#helper-bot-request-limits) |
| `HELPER_TOOLS_ENABLED` | defaults to `false`; literal `true` enables Discord document tools after retrieval/channel setup; see [helper configuration and access checks](../discord-bot/README.md#helper-document-tools) |
| `PORT` | Railway-injected port for the Discord readiness listener; defaults to `3002` locally |
| `DIRECTORY_BASE_URL` / `DIRECTORY_API_KEY` | team-tracking; key set by the provisioning script |
| `DOC_BASE_URL` / `DOC_API_KEY` | documentation-system; key scopes `docs:read docs:write act-as-user`, literal `act-as-channel` for shared-channel helper retrieval, and `meetings:read meetings:write` for saved meeting link delivery (see its [key docs](../services/documentation-system/docs/DEPLOYMENT.md#issuing-api-keys-doc-keys-cli)) |
| `VERIFICATION_BASE_URL` / `VERIFICATION_API_KEY` | verification |
| `LLM_BASE_URL` / `LLM_API_KEY` | required; llm URL and the bot’s own `chat`-scoped consumer key (step 4b) |
| `INFRASTRUCTURE_DISCORD_USERNAME` | *optional* — Discord username or ID shown by `/bug` for infrastructure support |
| `MEETING_BASE_URL` / `MEETING_API_KEY` | meeting; a `meetings`-scoped consumer key |
| `RECORDING_TRACE_ENABLED` | Bot only. Set to `true` for a recording pilot in the selected environment. Unset and redeploy to disable. Use restricted service logs for investigation. |
| `MEETING_WS_URL` | *optional* — derived from `MEETING_BASE_URL` if unset |

Each `*_BASE_URL` follows the same private-network template shape, e.g.
`http://${{meeting.RAILWAY_PRIVATE_DOMAIN}}:${{meeting.PORT}}`.

> **`MEETING_BASE_URL` is the `/record` kill switch.** Leave it unset and the
> bot boots normally; `/record` just answers "not configured". That's the
> intended way to register commands in an environment where `meeting` isn't
> provisioned yet.

> **Why `PORT=8000` explicitly?** `${{team-tracking.PORT}}` in the consumers'
> `DIRECTORY_BASE_URL` only resolves when `PORT` is an explicit Railway variable.
> Railway's dynamically-injected `PORT` isn't visible to cross-service template
> refs. Without this, `DIRECTORY_BASE_URL` resolves to `http://…railway.internal:`
> (empty port) and every bot → team-tracking call fails with "directory
> temporarily unavailable." Keep service ports and consumer references aligned.

Generate the `API_KEY` values locally so nothing sensitive appears in a shell
transcript:
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```
Twelve of them — one per backend service per environment (plus
`CODE_HMAC_SECRET` for verification). Paste into Railway's variable dashboard,
never into a file.

**Deploy order matters for the hard dependencies below; connectors is a
recommended-but-not-required exception.** In each environment:

1. **team-tracking first** — its `preDeployCommand` runs `alembic upgrade head`
   against the environment's Neon branch, which the provisioning script (next)
   depends on.
2. **connectors** — recommended before documentation-system so Google-source
   fetches work immediately, but not required: documentation-system boots
   fine without connectors reachable or `CONNECTORS_API_KEY` set (see step 4b
   and the warning above) — it just can't fetch Google content until then.
3. **documentation-system + verification** — they migrate the same way as
   team-tracking.
4. **`llm` before `meeting`** — `meeting` needs `LLM_BASE_URL` pointing at a
   running `llm`, and refuses to boot without it outside `local`.
5. **discord-bot last** — it consumes all of the above.

## 4a. Provision the directory keys
Once team-tracking is up + migrated in an environment, mint + wire the scoped
consumer keys:

```bash
railway login          # once
TT_DATABASE_URL="<team-tracking Neon branch DATABASE_URL for this env>" \
  ./scripts/provision-directory-key.sh staging      # then: production
```

This issues scoped `team-tracking-keys` for discord-bot + documentation-system
and sets each service's `DIRECTORY_API_KEY`. The discord-bot key's scopes
include `people:elevate` (alongside its `people:*`/`teams:*`/`memberships:*`/
`channels:read`/`channels:write` scopes) so its `/seed` can create people with
`admin`/`superuser` access — plain `people:write` cannot set a non-`member`
`access_level` — and so `/channel-access` can read and replace channel team
settings. The documentation-system key stays read-only (`people:read teams:read
memberships:read identifiers:read channels:read`) so it can resolve verified
emails, active memberships, channel configuration, and the synced-group
mapping supplied by team-tracking. Re-running issues a fresh key and
repoints the consumer; the previous key stays active until you revoke it
manually (`team-tracking-keys revoke <id>`).

Website CMS access requires `cms:read`, `cms:write`, and the literal
`cms:configure:delegated` on the Discord bot's directory key. The gateway's
directory key needs `cms:read`. Use
[`/cms-assign-team`](../services/team-tracking/docs/DEPLOYMENT.md#provision-website-cms-roles)
in each migrated environment before enabling CMS access. Follow the
[gateway rollout](../services/gateway/docs/DEPLOYMENT.md#website-cms-access)
to provision the website backend credential.

For MISTMatch, apply team-tracking migration 018 and provision
`recruitment:write:delegated` on the Discord directory key. Both the gateway
directory key and the website gateway key need `recruitment:read`. Follow the
[environment-specific rollout](../services/gateway/docs/DEPLOYMENT.md#website-recruitment-access)
separately in staging and production.

The dedicated staging `doc-source-refresh` cron uses
`/services/documentation-system/railway.source-refresh.json` and the same deployed
revision as documentation-system. Its staging command uses `--meeting-records`
and an hourly schedule, so its key needs both `docs:write` and `meetings:write`,
without database or Google credentials. Apply the current API migration head first: the runner acquires a persistent guard through HTTP before heartbeats,
so a duplicate cannot mask a stuck run. Deploy documentation-system's refresh
disconnect handling before the runner's automatic time-budget guard release;
see the [timeout recovery contract](../services/documentation-system/docs/DEPLOYMENT.md#recovery-credential-rotation-and-disablerollback).
Set `DOCS_BASE_URL`,
`DOCS_API_KEY`, and the secret `SOURCE_REFRESH_MONITOR_URL` on that service only.
The config disables migrations, HTTP healthchecks, failure restarts, and PR-preview
schedules; production remains disabled. Review/merge precedes deployment, and manual
plus scheduled staging evidence precedes release acceptance. See the service's
[refresh runbook](../services/documentation-system/docs/DEPLOYMENT.md#source-access-refresh-schedule)
for provisioning, Railway webhook and heartbeat alerts, limits, rotation, recovery,
and the pending acceptance record. The 24-hour freshness / 48-hour expiry contract
is unchanged.

> **Gotcha — `src` package collision when minting keys.** Both
> `services/team-tracking` and `services/documentation-system` declare a top-level
> `src` package, each with a console script pointing at `src.cli:main`
> (`team-tracking-keys` and `doc-keys` respectively — see their
> `[project.scripts]`). In the shared workspace venv these collide, so a bare
> `team-tracking-keys …` can resolve **documentation-system's** CLI and mint a
> `doc_`-envelope key. team-tracking's auth rejects that: `parse_prefix`
> ([`packages/auth/platform_auth/hashing.py`](../packages/auth/platform_auth/hashing.py))
> returns `None` for any token that doesn't start with the `tt_` envelope, so the
> key is dead on arrival. This actually bit us during key provisioning. Always
> pin the service directory and invoke its module —
> `uv --directory services/team-tracking --project . run python -m src.cli …`.
> Project selection alone does not pin imports after all workspace members are
> installed. **Verify the token prefix is `tt_` before wiring `DIRECTORY_API_KEY`.**
> Gateway provisioning uses the same pattern; see its deployment runbook.

## 4b. Provision the `llm` + `meeting` + `connectors` consumer keys (manual)

`llm`, `meeting`, and `connectors` have **no `api_keys` table** — their keys live in a
`CONSUMER_KEYS` JSON array env var, parsed into an in-memory store at boot. So
`provision-directory-key.sh` does not cover them; this step is manual, and you
repeat it per environment.

Provision the separate consumers below, plus the catalog embedding key described afterward:

```bash
# 1. A key for meeting -> llm (scope: chat)
uv --directory services/llm --project . run python -m src.mint_key --name meeting --scopes chat

# 2. A key for discord-bot -> meeting (scope: meetings)
uv --directory services/meeting --project . run python -m src.mint_key --name discord-bot --scopes meetings

# 3. A key for documentation-system -> connectors (scope: fetch)
uv --directory services/connectors --project . run python -m src.mint_key --name documentation-system --scopes fetch

# 4. A separate key for discord-bot -> llm (scope: chat)
uv --directory services/llm --project . run python -m src.mint_key --name discord-bot --scopes chat
```

Each CLI prints the **plaintext key to stdout** (shown exactly once — it is
argon2-hashed, never recoverable) and the `CONSUMER_KEYS` **JSON entry to
stderr**. Wire them like this:

| Printed to stderr (the JSON entry) | Printed to stdout (the plaintext key) |
|---|---|
| append meeting’s entry to `llm`’s `CONSUMER_KEYS` array | set as `meeting`’s `LLM_API_KEY` |
| append the bot’s entry to `llm`’s `CONSUMER_KEYS` array | set as `discord-bot`’s `LLM_API_KEY` |
| append to `meeting`'s `CONSUMER_KEYS` array | set as `discord-bot`'s `MEETING_API_KEY` |
| append to `connectors`'s `CONSUMER_KEYS` array | set as `documentation-system`'s `CONNECTORS_API_KEY` |

Then redeploy the service whose `CONSUMER_KEYS` you changed — the store is
built at boot, so the new key isn't live until it restarts.

documentation-system indexes stored content through llm's `/embed`, so mint it an
embedding key from the repo root:

```bash
uv --directory services/llm --project . run python -m src.mint_key --name documentation-system --scopes embed
```

Append the JSON entry to `llm`'s `CONSUMER_KEYS` and set the plaintext key as
`documentation-system`'s `LLM_API_KEY` (see
[llm's consumer-key steps](../services/llm/docs/DEPLOYMENT.md#consumer-keys)).
`chat` does not grant `embed`; grant both only when needed. Like `CONNECTORS_API_KEY`,
a missing key only logs a warning: docs are catalogued but not indexed until it is set,
then `POST /docs/index` backfills them.

**Revocation is a redeploy.** There is no `revoke` command; drop the entry from
`CONSUMER_KEYS` and redeploy. `CONSUMER_KEYS` must stay a JSON **array** —
both services reject any other shape at boot, deliberately, so a malformed
variable fails the deploy rather than silently disabling auth.

Before deploying the Discord bot, enable **Message Content Intent** for both the
staging and production Discord applications in Developer Portal → **Bot** →
**Privileged Gateway Intents**. The bot requests it at startup so members can
use helper threads with full recent-message context, including messages that did
not mention Misty. Without the portal toggle, Discord rejects the gateway
connection or omits that content.

## 5. Register Discord slash commands
The bot has to tell Discord which slash commands it supports. **This happens
automatically on every deploy**: `discord-bot/railway.json` sets
`preDeployCommand` to `node src/registerCommands.js`, so Railway runs the
registration in the freshly built image — with that environment's variables —
between build and start, exactly the way the DB-backed services run
`alembic upgrade head`. Merging to `staging` registers the staging bot; merging
to `main` registers the production bot. It's idempotent, so re-running on a
deploy that changed no commands is harmless.

If registration fails, the deploy fails and the previous deployment keeps
running. `preDeployTimeoutSeconds` caps the step at 120 s (it normally takes a
few seconds) so a hung Discord API call fails the deploy instead of holding it
in progress forever. The success signal is the step's exit code, not a log
line: on staging a clean run prints **both** `Registered N stable commands
globally` and `Registered N beta commands to testing guild …`, and the deploy
proceeds to start the new process. Verify the service uses the intended
`railwayConfigFile` and that deploy logs show its pre-deploy command and
healthcheck path; a successful image build alone does not verify that wiring.

**A failure can leave Discord half-updated.** The script does two sequential
bulk overwrites: global commands first, then the testing guild's. A failure
*before* the first call — a rejected command definition, a bad token — changes
nothing. A failure *between* the two (global succeeded, guild rejected) leaves
the global set already overwritten while the old bot process keeps running,
so members may see new commands the running code can't serve, and the guild
set is stale. The `Registered N stable commands globally` line prints before
the guild step, so it does not by itself mean the step succeeded. To recover,
pick one:

- **Finish the deployment.** Fix the cause and push again; the next successful
  pre-deploy overwrites both sets. This is the normal path.
- **Restore the running revision's command set.** Find the commit the live
  deployment was built from (`railway status`, or the deployment's page in the
  dashboard), check it out, and run the manual wrapper for that environment
  (below). Both overwrites then match the code that is actually serving.

The script partitions commands into **stable** (registered globally — visible
in every server the bot is in) and **beta** (registered only to
`DISCORD_GUILD_ID` if set). Because we set `DISCORD_GUILD_ID` on staging and
leave it blank in production, staging gets `beta` commands in the test guild
only, and production correctly skips them.

Global registrations can take up to ~1 hour to propagate through Discord's
cache. Guild-scoped (staging) commands appear instantly. Because registration
runs *before* the new bot process starts, a brand-new command can be visible for
a few seconds while the old process is still serving — it answers "application
did not respond" in that window, then works once the new deployment is live.

### Registering by hand

You only need this when you want to re-register **without** a deploy — to
restore the running revision's commands after a failed pre-deploy (above), or
to check what a branch would register before merging it. The manual wrappers
run the same script via `railway run`, which injects that environment's
secrets:

```bash
cd discord-bot
npm run register:staging      # or register:production, or register:all
../scripts/register.sh all    # repo-root wrapper; prompts before production
```

> **Not** `npm run register` — that hardcodes `--env-file=.env` and only hits
> your **local test bot**.

### Moving the testing guild (changing `DISCORD_GUILD_ID`)

`registerCommands.js` only ever writes to the guild that is *currently*
configured. Changing `DISCORD_GUILD_ID` from guild A to guild B and
re-registering (by deploy or by hand) populates B and leaves A's command set
exactly as it was — stale beta commands in A stay visible to that server and
fail when invoked. Clear A explicitly, with its old id, as a separate step:

```bash
cd discord-bot
OLD_GUILD_ID=<guild A id> railway run --service discord-bot --environment staging -- \
  node --input-type=module -e '
const { REST, Routes } = await import("discord.js");
await new REST({ version: "10" }).setToken(process.env.DISCORD_TOKEN)
  .put(Routes.applicationGuildCommands(process.env.DISCORD_CLIENT_ID, process.env.OLD_GUILD_ID), { body: [] });
console.log(`cleared guild commands for ${process.env.OLD_GUILD_ID}`);'
```

`railway run` injects the environment's `DISCORD_TOKEN` / `DISCORD_CLIENT_ID`
and passes your shell's `OLD_GUILD_ID` through. An empty bulk overwrite
removes every command the bot had registered in that guild and nothing else.
Then set the new `DISCORD_GUILD_ID` on the service and register into B — a
redeploy does it, or `npm run register:staging`.

> **Provision `meeting` before deploying the bot to an environment.** `/record`
> is stable and registers globally, so it becomes visible to every member the
> moment the bot deploys. If `meeting` isn't deployed there (or
> `MEETING_BASE_URL` is unset on the bot) the command answers "not configured"
> — visible but useless. Either provision `meeting` first, or accept the
> degraded state knowingly.

## 6. Seed the first admin
Nobody is a directory admin on a fresh production DB. Seed yourself as a
`superuser` so you can grant others. Two ways:

**Option A — Neon SQL editor** (fastest for a one-off):
```sql
INSERT INTO people (display_name, primary_email, access_level, created_by, updated_by)
VALUES ('Your Name', 'you@example.com', 'superuser', 'manual-seed', 'manual-seed')
ON CONFLICT (primary_email) DO UPDATE
  SET access_level = 'superuser',
      updated_by   = 'manual-seed',
      updated_at   = now()
RETURNING id, display_name, primary_email, access_level;
```
Idempotent (upserts on `primary_email`). Run in the **team-tracking → main
branch** for production, or `staging` branch for staging.

**Option B — the seed CLI** (more auditable / scriptable):
```bash
TT_DB="<team-tracking Neon branch URL for this env>"
DATABASE_URL="$TT_DB" \
  uv --directory services/team-tracking --project . run python -m src.seed_cli seed-person \
    --name "Your Name" --email you@example.com --level superuser
```

After that, use `/link` in Discord (staging test guild or the real server) to
attach your Discord account to the seeded person record. New admins get added
by an existing admin running `/seed` from Discord.

## 7. Verify

Configure and test ongoing alerts through the
[readiness-monitoring runbook](READINESS-MONITORING.md). Deployment health
checks and external monitoring verify different parts of service availability.

- **APIs:** verify each deployed service from inside its container or an
  authorized host that can reach the same-environment private network. From
  the service container, request `http://localhost:$PORT/health`; from another
  host, use that service’s reachable address. Expect `{"status":"ok"}`.
  `railway run` executes **locally** with injected variables, so a localhost
  probe through it does not verify the deployment. Health is unauthenticated.
  For team-tracking, documentation-system and gateway, also check
  `/health/ready` for their database connections. Confirm `alembic upgrade head`
  succeeded in all four DB-backed services’ pre-deploy logs.
- **Bot:** Railway checks `/health/ready` on its injected `PORT`. It returns
  `503` before Discord is ready or after a disconnect, and 200 once connected.
  The pre-deploy step exits 0 and its log shows `Registered N stable commands
  globally` (and, on staging, `Registered N beta commands to testing guild …`
  — both lines, see step 5); the deploy log shows `Bot ready as …`. Staging bot appears in the test guild and prod bot
  registers globally.
- **End-to-end (directory):** run a bot command (e.g. `/whoami`) in the staging guild → reaches staging team-tracking → staging Neon branch. If it returns "directory is temporarily unavailable," the two most common causes are (1) `DIRECTORY_BASE_URL` template not resolving (see the `PORT=8000` note above), or (2) `DIRECTORY_API_KEY` missing on the consumer (re-run the provisioning script).
- **End-to-end (`/record`):** join a staging voice channel, `/record start
  name:Smoke-Test`, talk for ~30s, `/record stop`. Within roughly 30–60s a
  named PDF should be posted to the text channel. This exercises the whole chain —
  bot → `meeting` (WS) → Transcribe → `llm` → configured chat provider → PDF. Failure modes to
  check in order: `MEETING_API_KEY` wrong (WS closes with code 1008),
  `LLM_API_KEY`/`LLM_BASE_URL` wrong on `meeting` (PDF arrives with degraded,
  unsummarized minutes rather than failing), or AWS credentials missing
  (transcript comes back empty).

## Redeploy and rollback

Merges deploy through the [branching model](#branching--auto-deploy-model).
For a manual redeploy of the current revision, target the intended service and
environment explicitly:

```bash
railway service redeploy --service <name> --environment <staging|production> --yes
```

For a code rollback, create a revert branch from current `staging`, revert the
change, and open a PR into `staging`. Verify the resulting deployment before
promoting `staging` to `main`. Keep rollback work in the normal review/CI flow;
do not push a revert directly to either deployment branch.

Review schema compatibility and the service's recovery instructions before
running Alembic against the target database. A code revert does not reverse an
applied migration, and a schema downgrade does not necessarily restore data:

- Directory [migration 011](../services/team-tracking/docs/DEPLOYMENT.md#registry-cleanup-migration-011)
  and catalog [migration 009](../services/documentation-system/docs/DEPLOYMENT.md#registry-cleanup-migration-009)
  restore registry entries but preserve their data cleanup on downgrade.
- Catalog migration `017` refuses downgrade while multiple embedding model sets
  exist; follow the [model-change procedure](../services/documentation-system/docs/DEPLOYMENT.md#re-embedding-after-a-model-change-209).
- Use a database backup or point-in-time recovery for lost data. Validate the
  restore and preserve unrelated records before switching the service connection.

Run database commands from the owning service directory. `railway run` executes
locally with the selected environment's variables; the database must be reachable
from that machine. For meeting deployments, wait until live sessions and pending
[record hand-offs](../services/meeting/docs/DEPLOYMENT.md#durable-record-hand-off)
are finished: restarting the process discards in-memory state.

## Notes
- All seven Python Dockerfiles build with the repo root as context and
  `uv sync --frozen --no-dev --package <name>` to install just that workspace
  member (plus the shared `platform_auth` leaf from `packages/auth`) — that's
  why their Railway root directory is `/` while `discord-bot`'s stays
  `discord-bot`.
- **`meeting`'s image needs no `ffmpeg` binary.** Opus decode runs in-process
  via PyAV, which bundles its own ffmpeg libraries, and nothing shells out.
- **Audio is not persisted by the platform.** Saved recordings default to
  `save:true`: transcript/minutes can persist in the catalog and Google Doc,
  in addition to the Discord PDF. Meeting temporarily retains pending text
  handoffs for retry; the catalog owns the configured retention/removal policy.
  See [meeting record persistence](#meeting-record-persistence), including
  `save:false` for PDF-only delivery and the handoff crash-loss limits.
- APIs bind **`--host 0.0.0.0`**. Railway's IPv6 private network routes to the
  container's port regardless of the bind family, and `0.0.0.0` is what
  Railway's healthcheck reaches (an IPv6-only bind like `::` fails healthcheck
  on Debian's default kernel config). If service-to-service calls
  (bot → team-tracking) fail, check the `DIRECTORY_BASE_URL` reference next.
- Staging uses the **separate staging Discord application** + private test guild,
  so staging commands never touch the real UTMIST server.
- The `sh -c` wrapper on the API `startCommand` expands `${PORT}` before
  starting uvicorn. Without the shell wrapper, uvicorn receives the literal
  placeholder and rejects it as a port number.
- **`meeting` carries extra WebSocket keepalive flags** on its `startCommand`:
  `--ws-ping-interval 60 --ws-ping-timeout 60`. uvicorn defaults to a 20 s ping
  with a 20 s pong deadline, which closes the socket on a client that is briefly
  slow to answer — mid-recording, and cleanly enough that neither side logs an
  error. 60 s is still well inside any proxy idle timeout. It's the one service
  whose `startCommand` isn't the plain `uvicorn … --port ${PORT}` template, so
  don't "normalize" it, and keep `railway.json` and the Dockerfile `CMD` in step
  with each other. Railway reads `railway.json`, so that file is what actually
  governs the deploy.

## Automatic sharing discovery

The optional dedicated `doc-discover` cron service uses
`services/documentation-system/railway.discovery.json` and the documentation-system
image. It requires a persistent checkpoint volume, an environment/connector identity
label, a catalog `docs:write` key and a connectors `discover` key. The staging command
adds `--require-monitor`: provision `DISCOVERY_MONITOR_URL` and the separate
`DISCOVERY_COMPLETION_MONITOR_URL` as secrets using the
[monitoring runbook](../services/documentation-system/docs/DISCOVERY.md#failure-stuck-run-and-completion-alerts).
It has no migrations,
HTTP healthcheck or automatic failure restart. Keep `DISCOVERY_ENABLED=false` until
operators configure and approve staging acceptance. Do not enable PR-preview cron
copies. Follow the [service runbook](../services/documentation-system/docs/DISCOVERY.md)
for all settings, schedule, monitoring, recovery, member instructions and the separate
production activation gate. Keep #292's existing-document refresh scheduled as well.

## Weekly transcription vocabulary

The documentation-system image also supports the optional staging
[weekly vocabulary candidate job](../services/documentation-system/docs/DEPLOYMENT.md#weekly-transcription-vocabulary-candidates).
Configure it as a dedicated scheduled service after verifying the first run.

## Meeting record persistence

Deploy order for the durable Google Doc path:

1. Configure the connector [Workspace OAuth writer and restricted root](../services/connectors/docs/DEPLOYMENT.md#meeting-writer-setup).
   Use `drive.file`, explicitly grant the root to this OAuth app, and list the
   owning/inherited infra admin principals. Keep the existing read account separate.
2. Apply documentation-system migrations with `alembic upgrade head` and deploy its
   [meeting endpoints](../services/documentation-system/docs/API.md#meeting-records).
   Its connector key needs `meeting-write,meeting-fetch` plus existing scopes.
   Its directory key must read identifiers, channel teams and Google Group state.
3. Issue a catalog key named for `meeting` with `meetings:write`; configure
   `DOCS_BASE_URL`, `DOCS_API_KEY`, and optionally `RECORD_HANDOFF_HOLD_S` on meeting.
4. Add `meetings:write` to the source-refresh cron key before deploying its
   `--meeting-records` start command. The same monitored hourly staging job now
   retries, reconciles and expires records. Production scheduling remains gated.
5. Deploy the bot/meeting stop-context wire change together. The bot announces
   persistence/consent before capture; `/record start save:false` opts out.
   Configure voice-channel teams through `/channel-access` and healthy synced
   Google Groups for member access. Missing coverage saves admin-only.
6. For link delivery, add `meetings:read meetings:write` to the bot's
   `DOC_API_KEY`. In each originating text channel/thread grant the bot View
   Channel, Read Message History and Send Messages/Send Messages in Threads.
   On Discord readiness the bot recovers saved records with pending/failed
   delivery, then uses [adaptive recovery polling](../discord-bot/docs/meeting-delivery.md#recovery).
   No new cron or Google key is needed.

Rollout checks use a consented staging meeting: explicit and empty-channel stop,
Doc sections and full transcript, native MIME type and configured destination,
team commenter access, catalog source grants, repeat stop/persistence, recovery
from a connector outage, and catalog visibility after a restart. Real Google
credentials are never used by automated tests. Keep the PDF behavior; the bot posts
the already-created Doc link and records its Discord message ID for recovery
and the existing admin-owned removal workflow. Test delivery failures separately
from save failures and recover after a bot restart; see the bot's
[delivery runbook](../discord-bot/docs/meeting-delivery.md). Follow the
[record removal runbook](../services/documentation-system/docs/DEPLOYMENT.md#meeting-record-persistence)
for failed, inaccessible or unsafe-ACL records. Meeting removal uses an internal
atomic catalog purge with restoration guards; no public generic catalog-purge
endpoint is exposed.

## Verified GitHub linking (#406)

Apply directory migrations 014 through 016 after PR #403's migration 013.
Stop linking and drain old workers before deploying the directory and connector
together. Attach a connector-owned persistent
volume, provision its encryption key and GitHub App OAuth credentials, then enable
linking and register `/github`. Expose only the fixed callback and signed webhook
paths through an HTTPS ingress with query logging disabled. Keep one worker.
See [the complete setup and recovery guide](../services/connectors/docs/GITHUB-LINKING.md).

## Managed GitHub team mapping (#405)

Apply directory migration 012, then configure the separate connector/admin keys
and stable organization ID before enabling management. See the
[service runbook](../services/team-tracking/docs/GITHUB-TEAMS.md).

## Telemetry pilot

The private collector reads environment logs by service UUID. Configure its
viewer credential, checkpoints and expiry separately from the application.
[Collection runbook](OBSERVABILITY-COLLECTION.md)

## GitHub membership reconciliation

Use one separate `github-membership-sync` Railway cron service pointed at
`/services/team-tracking/railway.github-memberships.json` and the same
team-tracking image. The repository config schedules staging every ten
minutes and disables the cron in production and PR previews. Use the
stage's direct directory database connection and a dedicated connector key
with membership write scope. Apply directory migration 019 on the API
deployment first. See the
[connector App setup](../services/connectors/docs/DEPLOYMENT.md#github-team-membership-sync)
and [directory rollout and recovery](../services/team-tracking/docs/DEPLOYMENT.md#github-team-membership-sync).
