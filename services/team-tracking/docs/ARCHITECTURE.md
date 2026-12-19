# Architecture

Orientation for contributors: how `team-tracking` is put together and *why* it is shaped this way. Read this after the [README](../README.md) and before [CONTRIBUTING.md](CONTRIBUTING.md) (which turns these ideas into step-by-step tasks).

For the consumer-facing endpoint reference, see [API.md](API.md).

## The big picture

team-tracking is the **source of truth** for UTMIST's directory. Every consumer — the docs catalog, Discord bot, dashboards — talks to it over HTTP and treats its internals as a black box. Optional [managed Google Groups reconciliation](#managed-google-groups) runs inside the service after directory writes; the consumer boundary still keeps the internals swappable.

Internally the code is three layers with a strict dependency direction:

```
contracts/          Pure Python. Pydantic models + StorageAdapter Protocol.
                    No framework imports. The domain boundary.
        │
        ▼
src/api/            FastAPI routers + auth + audit middleware + DI wiring.
                    Imports contracts/ only. Never imports src/storage/ directly.
        │
        ▼
src/storage/        Concrete adapters (InMemory, Postgres).
                    Imports contracts/ for types; owns the DB schema.
```

The invariant: `contracts/` knows nothing about FastAPI, SQLAlchemy, or Postgres; the API layer knows nothing about which storage adapter is running. The single place they are wired together is `src/api/deps.py`, via FastAPI dependency injection.

## The Protocol boundary

`contracts/storage.py` defines `StorageAdapter` as a `typing.Protocol` — a structural interface listing every method the API needs from persistence (create/get/list/update people, teams, memberships, identifiers, and API keys). The API layer types its dependency as `StorageAdapter` and never imports a concrete class.

This boundary does two jobs:

- **Portability.** Any class implementing these methods with the same semantics *is* a valid backend — no inheritance required (Python structural typing). Swapping Postgres for SQLite, a mock, or a read-replica wrapper touches only `deps.py`.
- **A written contract.** The Protocol's docstrings are the spec for adapter behavior (e.g. "`list_*` returns every match; pagination is not implemented", "records are never hard-deleted", "`create_person_identifier` raises `ValueError` on a duplicate link"). Both adapters must honor them identically.

`contracts/types.py` defines every domain model as a Pydantic `BaseModel`. All directory records inherit from `DirectoryBase`, which carries the four audit fields (`created_at`, `updated_at`, `created_by`, `updated_by`). Input DTOs (`PersonCreate`, `PersonUpdate`, `TeamCreate`, `PersonIdentifierCreate`, …) live here too — they are what the API deserializes from request bodies, and they use `extra="forbid"` so unknown fields are rejected rather than silently dropped.

## Two storage adapters, and why

Both implement `StorageAdapter`; the app picks one at the wiring point.

- **`InMemoryStorageAdapter`** (`src/storage/in_memory.py`) keeps everything in plain Python dicts. It enforces the *same* invariants as Postgres (email uniqueness, slug uniqueness, FK checks on membership create, identifier-link uniqueness). It is not thread-safe and not persistent — it exists so the entire test suite can run in-process, with no database, in a few seconds. Tests inject it via `app.dependency_overrides[get_storage]`.
- **`PostgresStorageAdapter`** (`src/storage/postgres.py`) is the production backend. It takes a SQLAlchemy `Engine` at construction (it never creates its own), opens a connection per method, runs a typed SQL expression, and converts each result row to a Pydantic model via a `_*_row_to_model` helper.

Having two adapters behind one Protocol is the payoff of the boundary: fast, deterministic tests against the in-memory adapter, plus a smaller integration suite (`tests/test_postgres_adapter.py`) that replays the same behavioral assertions against real Postgres to catch anything dict-land can't model (real FK enforcement, `citext`, unique constraints).

Bounded [person search](API.md#post-peoplesearch) is a separate read contract
from roster listing and primary-email identity lookup. It returns a minimal
candidate projection and detects ambiguity with one extra row beyond the
requested limit. Postgres applies all filters and an `EXISTS` alternate-email
check before ordering and `LIMIT`, so identifiers cannot duplicate candidates
or consume the bound. No total-count query, fuzzy ranking, identity store, or
migration is needed. Email filters require identifier read access as well as
people read access. A POST body keeps the filters out of URL audit logs.

### SQLAlchemy Core, not the ORM

The Postgres adapter uses **SQLAlchemy Core** — `Table` objects and SQL expression constructs — not the ORM. There are no mapped classes, no session/identity-map, no lazy loading. Each method is an explicit `select`/`insert`/`update`/`delete` against the tables in `src/storage/schema.py`, and the result is hand-converted to a Pydantic model. The reasons:

- The Pydantic models in `contracts/` are already the domain objects; an ORM layer would be a second, redundant object model.
- Explicit SQL keeps behavior obvious and debuggable for contributors who may be new to SQLAlchemy — what you read is what runs.
- `schema.py` stays the single, readable source of truth for the columns.

`schema.py` defines the tables but does **not** create them at runtime. Alembic migrations create the schema; `schema.py` and the migrations must be kept in sync by hand (see [CONTRIBUTING.md](CONTRIBUTING.md)).

## Temporal memberships

`team_memberships` rows are **never hard-deleted**. A membership has `started_at` (defaults to the current UTC date) and a nullable `ended_at`. When someone leaves a team, `ended_at` is set to a date rather than the row being removed. Consequences:

- The full membership history survives leadership transitions — essential for a rotating org.
- Point-in-time queries work off the main table with no separate audit log: `GET /memberships?...&as_of=2024-12-15` returns rows where `started_at <= as_of AND (ended_at IS NULL OR ended_at > as_of)`.
- `POST /memberships/{id}/end` exists as a semantic helper over `PATCH` because *closing* a membership is a distinct intent from *editing* one.

Multiple rows for `(person_id, team_id)` preserve role transitions, but their half-open ranges `[started_at, ended_at)` must not overlap, regardless of role. Adjacent ranges are allowed: a membership ending on December 1 can be followed by a lead membership starting that day. Both adapters reject overlaps; Postgres enforces this with an exclusion constraint. See the [temporal-integrity notes](../README.md#behavior-notes).

The same "never hard-delete" rule applies to `people` and `teams` (soft-retire with `active = false`) and `api_keys` (revoke sets `revoked_at`). The deliberate exceptions are `person_identifiers` and `channel_team_access`: unlinking an identity or replacing/clearing a channel's teams hard-deletes rows, because both are *current state*, not history.

## Level-2 authentication

The auth machinery itself lives in the shared `platform_auth` package (`packages/auth/`) — a pure leaf package with no imports of any service's `src/` or `contracts/`, shared with documentation-system. `src/api/auth.py` and `src/api/hashing.py` are thin (~15-line) shims that call `platform_auth`'s `build_auth(...)` factory, binding team-tracking's `tt_` key envelope and config (`enable_dev_spoof=True`, `bootstrap_honors_x_actor=True`, `dev_spoof_reject_log_fields={"tt_env": "production"}`), and re-export the same names (`require_api_key`, `require_scope`, `get_actor`). `AuditLogMiddleware` binds nothing per-service, so `app.py` imports it from `platform_auth` directly. The auth behavior and contract are unchanged by this move. The model is still "Level 2": DB-issued, per-consumer, scoped keys with a cryptographically attested actor and an audit log.

**Key format and storage.** A key is `tt_<prefix>_<secret>` — an 8-char public prefix plus a secret. Only an **argon2 hash** of the full key is stored (in the `api_keys` table), alongside the plaintext prefix. On a request, `require_api_key` parses the prefix, looks up the row, and argon2-verifies the candidate against the stored hash. The plaintext is shown once at issuance (by the `team-tracking-keys` CLI) and is never recoverable. All auth failures return an identical `401` — the code never leaks which check failed.

**Scoped access.** Each key carries a list of scopes (`people:read`, `memberships:write`, …; `admin` is a wildcard). Endpoints declare their requirement with the `require_scope("<scope>")` dependency factory; a valid key that lacks the scope gets `403`. This bounds the blast radius of a leaked key — a `people:read`-only Discord-bot key cannot create memberships or mutate anything.

**Attested actor.** `get_actor` returns the **name of the key** that made the request, and that is what gets stamped into `created_by`/`updated_by`. Callers do not (and cannot) self-declare identity: the legacy `X-Actor` header is honored *only* for the deprecated env bootstrap key and ignored for DB-issued keys, so a leaked key cannot impersonate someone else.

**Env bootstrap key.** The `API_KEY` setting is a deprecated grace-period key: if set and matched (constant-time compare), it grants `admin` scope so a brand-new deployment can reach the API before any DB keys exist. Every real consumer should have its own DB-issued key.

**Audit middleware.** `AuditLogMiddleware` (from the shared `platform_auth` package, wired in directly in `src/api/app.py`) emits exactly one JSON line to stdout per request — method, path, status, duration, the resolved `key_name`, `is_bootstrap`, and the real client IP (read from `X-Real-IP`/`X-Forwarded-For` set by the reverse proxy). Auth stashes the resolved key on `request.state.auth_key`; the middleware reads it after the handler runs. Logging never fails the request. Ship stdout to any aggregator; grep by `key_name`/`status` for investigations (see [DEPLOYMENT.md](DEPLOYMENT.md)).

**Self-introspection.** `GET /api-keys/self` returns the calling key's `{name, scopes}` sorted alphabetically. No additional scope required.

**The legacy `dev:spoof` scope.** No directory endpoint requires it.
[Production](DEPLOYMENT.md) retains two guards for any key with this scope:

1. The `team-tracking-keys issue` CLI refuses to grant `dev:spoof` on issuance.
2. Request-time auth (enforced in the shared `platform_auth` package, bound with team-tracking's `dev_spoof_reject_log_fields={"tt_env": "production"}` via `src/api/auth.py`) 403s any request whose key has literal `dev:spoof` scope — the `admin` wildcard does NOT satisfy this literal check, precisely so an accidental admin+dev:spoof key against production is trapped, not bypassed.

The result: a `dev:spoof` key cannot be created against a production directory, and if one leaks in via a copied backup or bug, every request it makes is refused at the door. Local dev (`TT_ENV=local` or unset) permits the scope freely.

## Managed Google Groups

Each team gets a Google Group so Drive documents and channel access can be granted to a team, not to individuals one by one. Team Tracking membership is the source of truth. Joining a Discord channel never changes Google membership.

**Layering.** `contracts/groups.py` defines the `GroupProvider` Protocol. `src/providers/google_groups.py` implements it with the Cloud Identity Groups and Groups Settings APIs, and `src/google_groups.py` holds the reconciler (`sync_team`), which depends only on the two Protocols. Routers schedule syncs and never call Google. `src/api/deps.py` wires the provider, or `None` when the five `GOOGLE_*` settings are unset; with `None`, every sync trigger is a no-op.

**Who is in a team's group.** Every *active* person whose membership is current today (`started_at <= today < ended_at`), with **all** of their addresses: `primary_email` plus every verified `email` identifier. People sign into Drive with whichever Google account they use, so adding every verified address is what makes a share to the group actually work for them. Misty still attempts each verified address. If Google rejects a secondary `@mail.utoronto.ca` mailbox with membership error 4002 or 2028, the group can be used only after a fresh Google read confirms the same member’s primary address, all other required members, and all removals. The sync records a note to use the primary account for Drive. A missing primary blocks team-wide use. Uncertain writes and unexpected Google errors also block individual use of the failed mapping. Parent teams do not inherit their sub-teams' members. A retired team keeps its group and existing Drive shares; reconciliation removes managed MEMBER-only memberships. Owners and managers remain, as described below, so retirement alone is not complete access revocation.

**Reconcile, not replay.** A sync adds desired addresses missing from Google's roster and removes only plain MEMBER memberships outside the desired set. OWNER and MANAGER memberships count as present, including when confirming the primary account for a rejected university address. Misty leaves those memberships under Google-side management. Because every run converges from current state, a retry is just another run, and a missed event is fixed by the next one.

**Triggers.**

1. After a write that can change a group (team create/update, membership create/update/end, verified-email add, person `active`/`primary_email` change), the router schedules `sync_team` for the affected teams as a FastAPI background task. It runs after the response is sent, and failures are recorded, never raised.
2. `POST /teams/{id}/google-group/sync` runs a sync immediately: the recovery path after fixing whatever the mapping's `last_error` describes.
3. `team-tracking-groups sync` (CLI) syncs every team. It does the initial backfill, and run on a schedule it also applies changes no write triggers: a future `started_at` arriving or a future `ended_at` passing. See [DEPLOYMENT.md](DEPLOYMENT.md#managed-google-groups).

The CLI continues through recorded provider failures and finishes the pass
with a warning if any team is incomplete. A rejected address leaves its
mapping failed while the process completes normally with exit code 0. This
does not change reconciliation, pending-write recovery or access decisions.
Unexpected execution failures still fail the process. See the
[scheduled-run contract](DEPLOYMENT.md#backfill-and-the-scheduled-sync).

**No duplicate groups.** The group's address is `<slug>@<domain>`. Each group is created with the description `Managed by Misty team-tracking (team <uuid>)`. If creation hits `409 already exists`, the provider looks the address up, adopts the group only if its description is exactly that marker (a previous attempt that succeeded but was never recorded), and otherwise fails with "already in use". So a retry never duplicates a group or takes over a stranger's. Until creation succeeds the address follows the current slug, so a taken address can be fixed by renaming the team. After that the address never changes, even if the slug does.

**External members.** For every active managed group, the provider reads the
[Groups Settings resource](https://developers.google.com/workspace/admin/groups-settings/v1/reference/groups),
PATCHes only the required differences (`allowExternalMembers: "true"` and
`whoCanAddExternalMembers: "END_USERS_CAN_ADD_EXTERNAL_MEMBERS"`), then verifies
with a fresh read. Requests explicitly select JSON (`alt=json`); Google can return
XML otherwise. Fresh groups can omit `whoCanAddExternalMembers` while
`allowExternalMembers` is `"false"`; that initial omission is accepted, but both
enabled values must be present on verification. This runs before additions,
including for empty groups; retired groups skip settings changes. The persisted
group address survives team renames.

No other settings are sent. Live validation preserved active privacy, joining,
posting, and moderation settings. Google normalized the deprecated
`whoCanMarkFavoriteReplyOnOwnTopic` alias during the PATCH; its replacement
`whoCanAssistContent` stayed unchanged. Do not compare every legacy response field
as if it represented an independent active permission.

Settings calls use a separate authorized session scoped to `apps.groups.settings`,
with the same refresh token as Cloud Identity membership calls. This lets existing
membership authorization continue to remove members when the Settings grant is
missing. The reconciler persists the confirmed group identity and marks the mapping
`failed` before settings calls; unsuccessful verification holds additions, still
attempts removals, and cannot publish a `synced` mapping. Settings failures store
sanitized diagnostics, never response bodies or credentials. If settings verify
but Google still rejects an external address, the mapping records
`needs_external_members` unless another error requires `failed`.

A Settings PATCH is idempotent and does not use membership `pending_changes`.
After a lost response, the next sync reads the effect before deciding to PATCH
again. Unconfirmed membership writes keep their separate recovery rules below.
UTMIST's own administrator handles authorization/policy recovery; the old external
Workspace dependency is resolved. See the [credentials and rollout runbook](DEPLOYMENT.md#managed-google-groups).

**Independent changes, confirmed completion.** A sync applies removals before additions and attempts every one even when another fails, so a persistently rejected newcomer can't keep a departed member in the group. Any failure makes the whole sync `failed` with every error in `last_error`. Membership create/delete return an Operation; the provider counts a change as made only when the Operation is `done` with no `error`, or an idempotent already-exists/already-gone result confirms it.

**Unconfirmed writes survive retries.** Before each membership call, the sync stores its intent in `team_google_groups.pending_changes` and marks the mapping `failed`. A confirmed completion or rejection clears a new intent. An unfinished Operation, uncertain transport/server failure, or process crash leaves it persisted, including the operation name when available. Cloud Identity's [API surface](https://docs.cloud.google.com/identity/docs/reference/rest) has no operation-polling method, so the next sync checks for the write's effect: an added address appears, or the exact membership resource being removed disappears. Pending additions are never replayed: the original request could outlive a successful retry and a later revocation. A pending removal can retry against its exact resource while the person remains unwanted; a rejected retry preserves the original pending intent. If the person rejoins, sync waits for the removal's effect before adding them again. Unrelated changes continue, but the mapping cannot become `synced` while anything is pending. Once an effect is observed, sync reconciles against the latest directory membership; a delayed addition for a departed person is removed. Pending changes never expire automatically. See [recovery](DEPLOYMENT.md#pending-membership-changes).

Shared audiences require a `synced` mapping. Drive determines access to
each file from its effective permissions.

```text
Skip an unknown team or a retired team without an existing group.
Get or create the managed group and read its current roster. If either fails, finish as failed.
Track plain MEMBER memberships separately from OWNER and MANAGER addresses.

Desired addresses = primary and verified emails of active people with current
                    memberships in this active team (empty for a retired team).
For each desired address, track the primary emails of all people it belongs to.

Resolve pending writes whose effects are visible and honor the remaining retry guards.
For an active team, configure and verify both external-member settings.
Attempt permitted removals of plain MEMBER addresses outside the desired set.
If settings verified, attempt permitted additions of missing desired addresses.

Eligible rejections = additions classified as identity errors (HTTP 400 / 4002
  or HTTP 403 / 2028) for verified secondary @mail.utoronto.ca addresses
  that are primary for none of their linked people.

If settings failed, any write remains pending, or an unrelated error occurred, finish as failed.
If Google blocked an external addition, finish as failed when identity rejections
  also occurred, otherwise needs_external_members.
If there are no identity rejections, finish as synced with confirmed changes.

Read a fresh roster including MEMBER, OWNER and MANAGER. If the read fails, finish as failed.
If any plain MEMBER address is outside the desired set, finish as failed.
For each missing desired address, require an eligible rejection and every linked
  person's unambiguous primary address in the fresh roster. If coverage fails, record
  the confirmed identity rejections for individual lookups when they explain every omission,
  and finish as failed.
Finish as synced.
Add the primary-account sign-in note only if a covered alias is still missing.
```

#### Individual access after rejected additions

After a definite membership-add refusal (Google HTTP 400/4002 or 403/2028), sync
reads the complete managed roster again. It can record the missing addresses for
individual access only when every omission has a matching refusal, all removals
have taken effect, settings were verified and there are no pending writes or other
errors. The mapping retains `failed` when a member lacks coverage. A channel or
meeting therefore cannot use it as a shared audience.

For an individual lookup, Team Tracking checks the active person's current team
membership and looks for their verified address on the live Google roster. It
withholds the group if the roster contains an unexpected member, a new omission,
or the sync result changes during the lookup. Each sync write replaces the
recorded evidence. The evidence timestamp must match the row update, so a write
from an older API or cron also invalidates it.

**Concurrency.** `sync_team` holds a per-team lock from reading membership until it records the result, so a slow sync started before a membership ended can't finish after a newer sync and re-add the person. The lock is `StorageAdapter.lock_team_google_group`: in Postgres a session-level `pg_advisory_lock(hashtext('google-group:<team id>'))` on a dedicated connection, which covers every API worker *and* the separately running `team-tracking-groups sync` cron. A process-local lock in front of it keeps queued syncs in one process from each holding a pool connection while they wait. Both processes must use a direct database endpoint: [Neon's transaction pooler does not support session advisory locks](https://neon.com/docs/connect/connection-pooling#connection-pooling-in-transaction-mode). SQLAlchemy's application connection pool is compatible because the dedicated connection remains checked out for the whole sync.

## The data model (9 tables)

All tables carry the four audit columns (`created_at`, `updated_at` as `timestamptz`; `created_by`, `updated_by` as text). Only the distinguishing columns are shown below.

### `people`
| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | `gen_random_uuid()` default |
| `display_name` | text NOT NULL | Free-form; handles all name conventions |
| `primary_email` | citext NOT NULL UNIQUE | Case-insensitive; normalized to lowercase on write |
| `active` | boolean NOT NULL | Default `true`; soft-retirement only |
| `access_level` | text NOT NULL | `member` (default), `admin`, or `superuser`; [writes require `people:elevate` as documented](API.md#patch-peopleperson_id) |

`citext` (a Postgres extension enabled by migration 001) makes email equality/uniqueness case-insensitive at the DB level; the Pydantic validator also lowercases on write, and the in-memory adapter normalizes manually — belt and suspenders.

### `teams`
| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | `gen_random_uuid()` default |
| `slug` | text NOT NULL UNIQUE | Pattern `[a-z0-9_.]+`, enforced by the Pydantic DTO |
| `label` | text NOT NULL | Human-readable name |
| `description` | text NULL | One-line summary |
| `parent_id` | UUID NULL FK → teams.id | Self-reference for hierarchy; null = top-level |
| `active` | boolean NOT NULL | Default `true` |

### `role_kinds`
| Column | Type | Notes |
|--------|------|-------|
| `id` | text PK | Slug, e.g. `executive`, `director`, `lead`, `member` |
| `label` | text NOT NULL | Display label |
| `active` | boolean NOT NULL | Default `true` |

Slug-as-PK because downstream rules read `role_kind_id = 'lead'` directly; a surrogate key would force a join to reach the meaningful value. Seed rows come from migration 002.

### `team_memberships`
| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | `gen_random_uuid()` default |
| `person_id` | UUID NOT NULL FK → people.id | |
| `team_id` | UUID NOT NULL FK → teams.id | |
| `role_kind_id` | text NOT NULL FK → role_kinds.id | Default `'member'` |
| `is_team_admin` | boolean NOT NULL | Default `false`; orthogonal to role |
| `started_at` | date NOT NULL | Default `CURRENT_DATE` |
| `ended_at` | date NULL | Null = currently active |

Indexes: `(team_id, ended_at)`, `(person_id, ended_at)`, `(started_at, ended_at)`. `is_team_admin` is a separate boolean because admin authority (can edit the team) is orthogonal to seniority (`role_kind`) — the Partnerships lead may not be its admin, and a member might be.

### `api_keys`
| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | |
| `name` | text NOT NULL UNIQUE | Becomes the attested actor |
| `prefix` | text NOT NULL UNIQUE | Public 8-char lookup key |
| `key_hash` | text NOT NULL | argon2 hash of the full key; never returned by any API |
| `scopes` | text[] NOT NULL | e.g. `{people:read, memberships:read}` |
| `active` | boolean NOT NULL | Default `true` |
| `revoked_at` | timestamptz NULL | Set on revoke (soft-delete) |
| `last_used_at` | timestamptz NULL | Best-effort touch on each successful auth |

### `providers`
| Column | Type | Notes |
|--------|------|-------|
| `id` | text PK | Slug, e.g. `discord`, `github`, `uoft_email`, `email` |
| `label` | text NOT NULL | Display label |
| `active` | boolean NOT NULL | Default `true` |

The controlled vocabulary of external-identity types. Read-only through the API; the first four are seeded by migration 004, `email` by migration 006.

### `person_identifiers`

| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | |
| `person_id` | UUID NOT NULL FK → people.id | |
| `provider` | text NOT NULL FK → providers.id | |
| `external_id` | text NOT NULL | The stable external identifier (snowflake, username, email); lowercased before storage when `provider = 'email'` |
| `handle` | text NULL | Optional human-readable handle |

Two unique constraints: a partial index named `uq_person_identifiers_person_provider` on `(person_id, provider) WHERE provider <> 'email'` — one account per provider per person, for every provider *except* `email` — and `(provider, external_id)` — one external account maps to one person. That second index also powers the Discord-bot hot path `GET /people/by-identifier/{provider}/{external_id}`. External identifiers live in this table, *not* as columns on `people`, so adding a new integration is a data change (insert a provider row), not a schema migration.

**The `email` provider is multi-valued.** Every other provider keeps the "one link per person" invariant; `email` is the deliberate exception, because a person legitimately owns several verified addresses (personal, alumni, work) beyond their single `primary_email` on `people`. The partial index above is what makes this possible without weakening the invariant for any other provider: it is the *same constraint name* as the original table-wide unique constraint, just scoped with a `WHERE` clause, so no application code needs to know the shape changed. New `email` identifiers are created only through `add_person_email` / `POST /people/{id}/emails` (see [API.md](API.md)), which normalizes (lowercases) the address and checks it against both `primary_email` and existing `email` identifiers before insert; adding an already-linked address for the same person is idempotent (returns the existing row) rather than erroring. The generic `create_person_identifier` / `update_person_identifier` / `delete_person_identifier` methods — and their `POST`/`PATCH`/`DELETE /people/{id}/identifiers/{provider}` endpoints — explicitly reject `provider = 'email'`.

### `channel_team_access`

| Column | Type | Notes |
|--------|------|-------|
| `guild_id` | text PK | Discord guild snowflake |
| `channel_id` | text PK | Discord channel snowflake |
| `team_id` | UUID PK FK → teams.id | |
| `created_at` | timestamptz NOT NULL | |
| `created_by` | text NOT NULL | Attested key name of whoever last configured the channel |

The teams whose documents may inform answers in a channel (consumed by the bot and by retrieval). One row per `(guild, channel, team)`; the composite PK doubles as the lookup index. A replace deletes and reinserts the channel's rows in one transaction, so there is no `updated_*` pair. Retired teams stay referenced but are filtered out on read, which is what makes retirement take effect without touching this table. No row means no access.

Two trade-offs worth knowing:

- **Writers serialize on an advisory lock, not a row lock.** Replace, append, and clear take `pg_advisory_xact_lock(hashtext(guild_id || ':' || channel_id))` first. A row lock can't work here: an unconfigured channel has no rows, so two concurrent first-time PUTs would both delete nothing, both insert, and commit the union of two requests. Append holds that lock across its read-merge-write so a bot-side GET-then-PUT cannot resurrect teams a concurrent clear already removed. A hash collision between two channels only makes them wait on each other; it can never let two writers to one channel through together.
- **The API's `version` is a content hash of the active `team_ids`, not a timestamp.** It's a `computed_field` on `ChannelTeams`, so both adapters get it without computing it. A timestamp-based version (e.g. the latest of the rows' and teams' `updated_at`) looks equivalent but isn't: `update_team` stamps its time before it commits, so a retirement that started first and committed last carries an older timestamp than an edit that has already been read, and the revocation goes unnoticed. A hash of what's actually granted can't be fooled by commit order.

### `team_google_groups`

| Column | Type | Notes |
|--------|------|-------|
| `team_id` | UUID PK FK → teams.id | One managed group per team |
| `group_email` | text NOT NULL | Fixed once `group_name` is set |
| `group_name` | text NULL | Cloud Identity `groups/{id}`; null until creation succeeds |
| `status` | text NOT NULL | `synced` / `needs_external_members` / `failed` (check constraint) |
| `last_error` | text NULL | Sync failure details or a sign-in note for a covered university address |
| `last_synced_at` | timestamptz NULL | Last fully converged sync |
| `rejected_additions` | text[] DEFAULT `{}` | Confirmed omissions eligible for individual checks |
| `roster_checked_at` | timestamptz NULL | Identifies the row update that verified these omissions |
| `pending_changes` | jsonb NOT NULL DEFAULT `[]` | Unconfirmed membership writes; shape is in [API.md](API.md#team-google-groups) |

Written before settings and membership calls and after every sync attempt (upsert on `team_id`). It records the mapping, unconfirmed writes, and last outcome. Google's membership list remains the record of who is actually in the group. See [Managed Google Groups](#managed-google-groups).

### Convention: named exec seats

UTMIST has titles like "President", "VP Partnerships", "Treasurer". The schema models these through `team_memberships`, not a `positions` table. A **team-scoped** seat (VP Partnerships) is a membership on that team with `role_kind_id = 'executive'`; an **org-wide** seat (President) is a membership on a top-level `leadership` team. The title is derived from the `(role_kind, team)` composite — the string is never stored — so adding a position is a data operation, not a migration.

### Website CMS roles

`cms_roles` binds each website collection or global's role ID to an owning
team UUID. An active superuser can assign an owner via the Discord bot, which
holds the literal `cms:configure:delegated` scope. Owner transfers preserve
editor grants and serialize with grant writes so managers are checked against
the current owner. `cms_grants` records editor assignments separately from team
membership. Active superusers can manage grants across all owning teams.
Active directory admins with current membership on the owning team
can grant or revoke the matching CMS role. This check trusts the directory's
membership records, which directory admins can manage across teams, including
their own memberships. Changes to an admin's directory membership can therefore
change which CMS roles they manage. Editors receive each permission through an
explicit grant.
Revocation closes the assignment and records the requester alongside the
attested API-key actor. A partial unique index permits one open grant per
person and role while retaining history across regrants.

## Migrations layout

Alembic manages the Postgres schema; migrations are written by hand and kept in sync with `schema.py`:

- **`001_initial_schema.py`** — enables `citext`; creates `people`, `teams`, `role_kinds`, `team_memberships` and their indexes.
- **`002_seed_role_kinds.py`** — inserts `executive`, `director`, `lead`, `member`.
- **`003_api_keys.py`** — creates the `api_keys` table (Level-2 auth).
- **`004_person_identifiers.py`** — creates `providers` and `person_identifiers`; seeds the initial providers; migration `011` removes the retired provider.
- **`005_person_access_level.py`** — adds `people.access_level` (`member`/`admin`/`superuser`, default `member`) with a check constraint.
- **`006_email_provider_multivalued.py`** — seeds the `email` provider (five seed providers total) and swaps the table-wide `UNIQUE(person_id, provider)` constraint for a same-named partial unique index (`WHERE provider <> 'email'`), so every provider except `email` still gets "one link per person" while `email` becomes multi-valued. Downgrade fails loud (raises `RuntimeError`) when any `provider='email'` identifiers exist, rather than silently deleting verified addresses to make room for the strict constraint.
- **`007_membership_no_overlap.py`** — adds the `btree_gist` `EXCLUDE` constraint that stops a person holding overlapping memberships in the same team, after deduplicating existing overlaps.
- **`008_channel_team_access.py`** — creates `channel_team_access`.
- **`009_team_google_groups.py`** — creates `team_google_groups`.
- **`010_pending_group_changes.py`** — persists unconfirmed membership changes. Downgrade refuses to discard pending changes; resolve them first.
- **`011_remove_retired_provider.py`** — removes the retired provider and its identifiers. Downgrade restores only the provider vocabulary; see the [backup/recovery caveat](DEPLOYMENT.md#registry-cleanup-migration-011).
- **`013_group_rejected_additions.py`** — records verified omissions for individual access.

Apply with `uv run python -m alembic upgrade head`; roll back with `uv run python -m alembic downgrade base`.

## Extending the system

Concrete, step-by-step walkthroughs — add an endpoint, add a storage-adapter method, write a migration, run the two-mode test suite, lint — live in [CONTRIBUTING.md](CONTRIBUTING.md). The one rule to internalize first: **define the contract before the implementation**. Add the method to the `StorageAdapter` Protocol, implement it in *both* adapters, then expose it through a router. The Protocol is the hinge everything else turns on.

## Non-goals

Explicitly out of scope:

- No Discord/GitHub sync jobs — connectors are separate processes that speak the HTTP API. The one exception is pushing team membership *out* to managed Google Groups (above), because team-tracking owns that mapping; it never reads directory data back from Google.
- No general policy engine — the API enforces scopes and privileged writes; downstream systems derive application permissions from directory data.
- No standalone web admin UI — the [Discord bot](../../../discord-bot/README.md#commands) already supports officer edits through this API.
- No content storage — the directory is identity and structure only.
- No pagination — list endpoints return all matching rows; add limit/offset if the roster grows past a few hundred.

## Verified GitHub accounts (#406)

See [the identity/OAuth contract and operations guide](../../connectors/docs/GITHUB-LINKING.md).

## Managed GitHub team mappings (#405)

See [the HTTP contract, adoption policy and recovery guide](GITHUB-TEAMS.md).

## GitHub team membership sync

The directory owns the approval state and intended membership. Connectors
verifies GitHub identities and supplies complete observations and guarded
team writes. Reconciliation uses the same per-team lock in the API and cron,
rechecking local changes between provider calls. Run status persists across
process restarts. Current local grant eligibility is derived from the live
directory, so it does not depend on successful provider reconciliation.
See the [membership policy and contract](GITHUB-TEAMS.md#membership-preview-and-managed-writes).

## Recruitment permissions

The website owns hiring department UUIDs. Each UUID is the primary key of a
`recruitment_roles` row with one owning team. A team can own multiple roles.
A superuser can transfer ownership without changing recipients. The directory
serializes transfers with assignments and checks the same current admin,
membership and superuser rules as CMS. This trusts admins who can change
directory memberships, including their own. The policy does not check VP titles.

`recruitment_grants` records each grant and soft revocation with the human
requester and the service actor. One open grant per person and department
permits posting and review. Membership determines who manages grants. Only
explicit grants for active people and active owning teams reach the
[gateway](../../gateway/docs/API.md#website-recruitment-access). Changes to a
recipient's team membership do not revoke an explicit grant. Review grants
when moving a department or offboarding someone.
