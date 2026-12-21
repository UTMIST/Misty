# API Reference

Full endpoint reference for `team-tracking` v1.

See [ARCHITECTURE.md](ARCHITECTURE.md) for design decisions. The machine-readable OpenAPI schema is at `GET /openapi.json`. Interactive Swagger UI is at `GET /docs`.

## Base URL and auth

`GET /health` is an unauthenticated liveness check. It returns `{"status":"ok"}`
without contacting Postgres. `GET /health/ready` is an unauthenticated readiness
check: it runs `SELECT 1` against this service's database, returning the same
body on success or `503` with
`{"detail":"team-tracking database unavailable"}` on failure. Railway uses
`/health/ready` for deployment health checks.

Local development: `http://localhost:8000`. In staging/production the API is deployed to Railway and reachable **only over Railway's private network** (no public domain) — consumers (bot, docs-system) hit it at `http://team-tracking.railway.internal:8000`. External access is a one-click "add public domain" in Railway if ever needed.

Other requests — read or write — must include a valid **scoped API key** in the `X-API-Key` header:

```
X-API-Key: tt_<prefix>_<secret>
```

Keys are issued by an operator via the `team-tracking-keys` CLI (see [DEPLOYMENT.md](DEPLOYMENT.md)) and have the format `tt_<prefix>_<secret>`: an 8-char public prefix used for lookup, and a secret verified against a stored argon2 hash. The plaintext is shown once at issuance and never recoverable. A legacy env bootstrap key (the `API_KEY` setting) is also accepted with `admin` scope, but is deprecated — real consumers get their own scoped key.

If the key is missing, malformed, or unrecognized, the endpoint returns `401 Unauthorized`. Every failure mode returns the same 401 body — the API never leaks which check failed.

### Scopes

Each endpoint requires a specific scope. A key only reaches an endpoint if its scopes include the required one (or the wildcard `admin`); otherwise the response is `403 Forbidden`.

| Domain | Scopes |
|--------|--------|
| People | `people:read`, `people:write`, `people:elevate` (additional gate for privileged creation / access-level updates) |
| Teams | `teams:read`, `teams:write` |
| Role kinds | `role_kinds:read` |
| Memberships | `memberships:read`, `memberships:write` |
| Providers | `providers:read` |
| Identifiers | `identifiers:read`, `identifiers:write` |
| Channels | `channels:read`, `channels:write` |
| Recruitment access | `recruitment:read`, `recruitment:write:delegated` |
| Compute access | `compute:read`, `compute:write:delegated` |
| CMS access | `cms:read`, `cms:write`, `cms:configure:delegated` |
| Dev-only | `dev:spoof` — legacy marker; refused against `TT_ENV=production` at both issuance and request time |
| Wildcard | `admin` — grants every scope, but does NOT satisfy the `dev:spoof` guard |

The required scope for each endpoint is listed in its section below.

The legacy `dev:spoof` scope grants no permissions. Production refuses
issuance and rejects requests bearing keys with that scope.

### Attested actor (`created_by` / `updated_by`)

Writes stamp `created_by` and `updated_by` with the **name of the key that made the request** — cryptographically attested, not self-declared. There is no need to send an actor header: if you issue a key named `discord-bot`, every write it makes is recorded as `discord-bot`.

> The `X-Actor` header exists only for backward compatibility with the deprecated env bootstrap key, and is **ignored for DB-issued keys**. A leaked key can no longer impersonate someone else by setting a header. The `X-Actor` values shown in some curl examples below are inert for scoped keys — they document the legacy behavior only.

```bash
# Read request — the key must carry the endpoint's :read scope
curl -sS http://localhost:8000/people \
  -H "X-API-Key: tt_ab12cd34_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"

# Write request — actor is taken from the key name; no header needed
curl -sS -X POST http://localhost:8000/people \
  -H "X-API-Key: tt_ab12cd34_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"display_name": "Alex Chen", "primary_email": "alex@utmist.ca"}'
```

## Error conventions

| Status | When |
|--------|------|
| `400 Bad Request` | Invalid FK on membership create/update (person_id, team_id, or role_kind_id not found); unknown provider on identifier create |
| `401 Unauthorized` | Missing, malformed, or unrecognized `X-API-Key` |
| `403 Forbidden` | Key is valid but lacks the scope the endpoint requires |
| `404 Not Found` | Resource with the given ID or slug does not exist; unknown person/identifier link, or unlinked reverse lookup |
| `409 Conflict` | Uniqueness violation: `primary_email` already taken, team `slug` already taken, person already has that provider linked, or (provider, external_id) belongs to another person |
| `422 Unprocessable Entity` | Pydantic validation failure: wrong type, missing required field, or field rejected by validator (e.g., slug contains uppercase) |

Error responses always include a `detail` field in the JSON body describing the problem.

> The curl examples below use the dev bootstrap key `dev-api-key-change-me` so they work against a fresh local `.env`. In production, substitute a real issued `tt_<prefix>_<secret>` key with the scope the endpoint requires.

---

## Recruitment access

Each website hiring department UUID identifies one recruitment role. The role
covers posting and applicant review in that department.

| Operation under `/recruitment-access` | Result |
|---|---|
| `GET /people/{person_id}` | Requires `recruitment:read`. Returns `active` and a sorted `department_ids` array. |
| `PUT /roles/{department_id}/owner` | Send `{"team_slug":"engineering"}` to register a department or transfer its grants to another active team's management. Only active superusers can assign owners. |
| `GET /roles` | Returns up to 25 manageable `department_id` and `team_slug` pairs. Filter by `q` and set `grant=false` for revocations. |
| `GET /roles/{department_id}/grants` | Returns up to 25 unrevoked grants by person ID, including retired recipients. Filter by partial name or person UUID in `q`. Each result contains only `person_id` and `display_name`. Returns an empty list outside the caller's manageable departments. |
| `PATCH /assignments` | Send `person_id`, `department_id` and a boolean `grant` to grant or revoke both capabilities together. |

The last four operations require the literal `recruitment:write:delegated` scope
on an issued bot key. The bot supplies the linked caller's Misty UUID in
`X-On-Behalf-Of`. A missing requester returns 400, insufficient authority
returns 403 and an unknown or ineligible target returns 404. A concurrent
registration to a different owner returns 409. Repeating a completed write
returns `{"changed":false}`.

## Compute access

A compute ban removes one person's access to UTMIST compute and leaves their
Misty account active.

| Operation under `/compute-access` | Result |
|---|---|
| `GET /people/{person_id}` | Requires `compute:read`. Returns `active`, `banned`, and the `reason` and `expires_at` of the ban in force, both `null` when there is none. An unknown person is inactive and not banned. |
| `PATCH /bans` | Send `person_id`, a boolean `banned`, and for a ban a `reason` of up to 200 characters, with no NUL, and optional `days` from 1 to 365. Omit `days` to ban until lifted. |

`PATCH /bans` requires the literal `compute:write:delegated` scope on an issued
bot key, with the linked caller's Misty UUID in `X-On-Behalf-Of`. An active
admin can ban or unban members. Acting on an admin or superuser takes an active
superuser. A missing requester returns 400, insufficient authority returns 403
and an unknown person returns 404. A new ban replaces the one in force. Lifting
a ban that is not in force returns `{"changed":false}`. A ban stops applying
when its expiry passes, without a write.

The picker and the write both check current authority. Active superusers can
manage every registered role. Active directory admins need current membership
on its owning team, from its start date up to but excluding its end date in UTC.
The team-admin flag and job title grant no authority here. Any active person can
receive an explicit grant. An admin can also revoke a retired person's grant or
a grant for a retired team. Missing and retired people return `active:false` and
an empty array. Retired teams suppress their roles until reactivation. Revoke
any grants that should stay closed.

## CMS access

| Operation | Scope | Result |
|---|---|---|
| `GET /cms-access/roles` | `cms:read` | `200` with up to 25 manageable role IDs |
| `GET /cms-access/role-options` | `cms:configure:delegated` and an attested superuser | `200` with every supported website role ID |
| `PUT /cms-access/roles/{role_id}/owner` | `cms:configure:delegated` and an attested superuser | `200` with `{"changed":true}` or `{"changed":false}` |
| `PATCH /cms-access/assignments` | `cms:write` | `200` with `{"changed":true}` or `{"changed":false}` |
| `GET /cms-access/people/{person_id}` | `cms:read` | `200` with `{"active":true,"roles":["engineering-page"]}` |

The Discord bot uses the two delegated endpoints and supplies the linked
requester's Misty UUID in `X-On-Behalf-Of`. This requires the literal
`cms:configure:delegated` scope on an issued key and an active superuser. Send
`{"team_slug":"engineering"}` to the owner endpoint to register or transfer
a role. A missing or inactive team returns `404`. Repeating an assignment to
its current owner returns `changed:false`. A transfer changes who can manage
the role's grants and preserves existing editor grants.

The Discord role picker calls `GET /cms-access/roles` with the authenticated
`requester_id`, optional `q` for a case-insensitive substring, and `grant=false`
when revoking. Active superusers can select roles across all teams.
Active directory admins can select roles owned by teams where
they have a current membership. The lookup returns role IDs, and the write
endpoint checks authority again when the command runs. Both use the UTC calendar
date. A membership counts from its start date up to, but excluding, its end
date. An open-ended membership has no cutoff.

To change an assignment, send
`{"requester_id":"<admin UUID>","person_id":"<editor UUID>","role_id":"engineering-page","grant":true}`.
Use `grant:false` to revoke. Only a trusted service that authenticates the human
requester may hold `cms:write`. Misty's Discord bot supplies `requester_id` from
its authenticated principal. At write time, team-tracking requires the
requester to be an active superuser or an active directory admin with current
membership on the role's owning team.
An unauthorized requester gets `403`. An unknown role or target gets `404`.
New grants also require an active target and owning team. Authorized requesters
can revoke grants for retired teams or people. Repeating a change when access
is already in the requested state returns `changed:false`. The API key supplies
`created_by` and `updated_by`.

Reads return the sorted current role IDs backed by active teams. Missing and
retired people both return `{"active":false,"roles":[]}`. Active people with
no current grants receive `{"active":true,"roles":[]}`. Reactivation makes
unrevoked grants eligible again. Revoke grants that should stay closed. See the
[website gateway contract](../../gateway/docs/API.md#website-cms-access).

---

## API keys (self-introspection)

### GET /api-keys/self

Return the calling key's own name and scopes. **Scope:** none beyond a valid
API key — any authenticated caller can introspect its own key.

Consumers can use it to verify a key and inspect its permissions.

**Response** (`200 OK`):

```json
{
  "name": "discord-bot",
  "scopes": ["identifiers:read", "identifiers:write", "people:read", "people:write"]
}
```

`scopes` is sorted alphabetically. `name` is the exact string used when the
key was issued via `team-tracking-keys issue --name ...`.

**Example:**

```bash
curl -sS http://localhost:8000/api-keys/self \
  -H "X-API-Key: dev-api-key-change-me"
```

Returns `401` if the key is missing or invalid. No additional scope is required,
but the production `dev:spoof` guard still returns `403` for a key carrying that
literal scope.

---

## People

### POST /people

Create a new person. **Scope:** `people:write`, plus `people:elevate` when
`access_level` is not `member` (the `admin` wildcard satisfies both).

**Request body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `display_name` | string | yes | Free-form; handles any name convention |
| `primary_email` | string | yes | Normalized to lowercase; must be unique |
| `access_level` | string | no | `member` (default), `admin`, or `superuser`; non-`member` requires `people:elevate` |

**Response:** `Person` object, HTTP 201.

**Errors:** 403 if a non-`member` `access_level` is supplied without `people:elevate`. 409 if `primary_email` already exists. 422 if required fields are missing or `access_level` is invalid.

```bash
curl -sS -X POST http://localhost:8000/people \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: bootstrap-script" \
  -H "Content-Type: application/json" \
  -d '{"display_name": "Alex Chen", "primary_email": "alex@utmist.ca"}'
```

**Response shape:**

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "display_name": "Alex Chen",
  "primary_email": "alex@utmist.ca",
  "active": true,
  "access_level": "member",
  "created_at": "2026-06-30T12:00:00Z",
  "updated_at": "2026-06-30T12:00:00Z",
  "created_by": "bootstrap-script",
  "updated_by": "bootstrap-script"
}
```

---

### POST /people/search

Find bounded directory candidates without downloading the roster. **Scope:**
`people:read`; supplying `email` additionally requires `identifiers:read`, even
when the address matches a primary email. The `admin` wildcard satisfies both.
Scope checks and input validation finish before search storage is called.

**Request body** (unknown fields are rejected):

| Field | Type | Default | Notes |
|-------|------|---------|-------|
| `name` | string or null | `null` | 1–200 characters; case-insensitive literal substring of `display_name` |
| `email` | string or null | `null` | 1–320 characters; exact primary or registered alternate email |
| `active_only` | boolean | `true` | Set `false` to include retired people |
| `limit` | integer | `5` | 1–10; strings, booleans and fractional values are rejected |

At least one non-null filter is required. Supplied strings are stripped of
surrounding whitespace and lowercased; blank strings and NUL characters are
rejected with 422, as are oversized strings and invalid limits. Internal spaces
remain literal. `%`, `_`, and backslashes have no wildcard meaning. Email
matching includes only `primary_email` and registered `provider="email"`
identifiers, excluding legacy `uoft_email` identifiers and unverified claims.

When both filters are supplied, **the same person must match both**. Conflicting
filters return no matches; the server never falls back to a name-only or
email-only result. Matching several identifiers or both primary and alternate
email returns a person once. If an address occurs on different people across
primary and alternate storage, both are candidates.

Results are ordered by lowercase display name in code-point order, then UUID
ascending, with at most `limit` candidates. **Response:** HTTP 200, including
when there are no matches:

```json
{
  "matches": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "display_name": "Alex Chen",
      "primary_email": "alex@utmist.ca",
      "active": true
    }
  ],
  "has_more": false,
  "needs_disambiguation": false
}
```

`has_more` means additional candidates were omitted. `needs_disambiguation`
means multiple people match **before truncation**, including when `limit=1`.
Ask for more detail when it is true; never take the first partial-name match
as a unique identity. With zero matches both flags are false. A single candidate
is a directory lookup result, not proof of the caller's identity or email ownership.

Candidates contain only stable ID, display name, primary email, and active status;
alternate addresses, identifiers, access levels, and audit fields are omitted.
People without Discord identifiers are included. Search does not create, link,
or reactivate accounts. Existing list, primary-email lookup, reverse-identifier
lookup, and login/linking behavior are unchanged.

```bash
curl -sS -X POST http://localhost:8000/people/search \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "Content-Type: application/json" \
  -d '{"name": "Alex", "email": "alex@utmist.ca", "limit": 5}'
```

**Errors:** 401 for missing/invalid credentials, 403 for missing scopes, 422 for
invalid input. Search uses a POST body so query names and addresses do not enter
request URL audit logs.

---

### POST /people/by-email

With `people:read`, send `{"email":"alex@example.org"}` to look up the
exact primary email. The response and 404 match the GET lookup below.
The gateway uses this body-based form to keep email addresses out of URLs
and access logs. Invalid bodies, including additional fields, return a fixed
422 validation error that omits submitted values and field names. A storage
failure returns 503 with the fixed detail `lookup unavailable`. The API database
engine also hides bound parameters and suppresses debug row dumps in SQLAlchemy logs.

### GET /people/by-email/{email}

Resolve a person by their `primary_email` (case-insensitive). Declared before
`GET /people/{person_id}` so the literal path is not parsed as a UUID.

- **Scope:** `people:read`
- **200** → `Person`
- **404** → no person with that email

Used by the Discord bot to resolve a member's email to their directory Person
during `/link`.

```bash
curl -sS "http://localhost:8000/people/by-email/alex@utmist.ca" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### GET /people

List all people. **Scope:** `people:read`.

**Query parameters:**

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `active_only` | boolean | `false` | If `true`, returns only people with `active = true` |

**Response:** Array of `Person` objects, HTTP 200.

```bash
# All people
curl -sS "http://localhost:8000/people" \
  -H "X-API-Key: dev-api-key-change-me"

# Active people only
curl -sS "http://localhost:8000/people?active_only=true" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### GET /people/{person_id}

Get a single person by UUID. **Scope:** `people:read`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `person_id` | UUID | |

**Response:** `Person` object, HTTP 200.

**Errors:** 404 if not found.

```bash
curl -sS "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### PATCH /people/{person_id}

Update one or more fields on a person. Only fields present in the request body are changed (standard partial-update semantics). **Scope:** `people:write`, plus `people:elevate` for any non-null `access_level`, including demotion or restating the current value. The `admin` wildcard satisfies both.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `person_id` | UUID | |

**Request body (all fields optional):**

| Field | Type | Notes |
|-------|------|-------|
| `display_name` | string | |
| `primary_email` | string | Normalized to lowercase; must be unique |
| `active` | boolean | Set to `false` to soft-retire a person |
| `access_level` | string | `member`, `admin`, or `superuser`; any non-null value requires `people:elevate` |

**Response:** Updated `Person` object, HTTP 200.

**Errors:** 403 if a non-null `access_level` is supplied without `people:elevate`. 404 if not found. 409 if new `primary_email` conflicts with an existing record. 422 if a field fails validation.

```bash
# Soft-retire a person
curl -sS -X PATCH "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: admin" \
  -H "Content-Type: application/json" \
  -d '{"active": false}'

# Update display name and email together
curl -sS -X PATCH "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "Content-Type: application/json" \
  -d '{"display_name": "Alexandra Chen", "primary_email": "alexandra@utmist.ca"}'
```

---

## Teams

### POST /teams

Create a new team. **Scope:** `teams:write`.

**Request body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `slug` | string | yes | Pattern `[a-z0-9_.]+`; must be unique |
| `label` | string | yes | Human-readable name |
| `description` | string | no | One-line summary |
| `parent_id` | UUID | no | FK → teams.id; null = top-level team |

**Response:** `Team` object, HTTP 201.

**Errors:** 409 if `slug` already exists. 422 if slug format is invalid or required fields are missing.

```bash
curl -sS -X POST http://localhost:8000/teams \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: bootstrap-script" \
  -H "Content-Type: application/json" \
  -d '{"slug": "partnerships", "label": "Partnerships", "description": "External relations and sponsorships"}'
```

**Response shape:**

```json
{
  "id": "660e8400-e29b-41d4-a716-446655440001",
  "slug": "partnerships",
  "label": "Partnerships",
  "description": "External relations and sponsorships",
  "parent_id": null,
  "active": true,
  "created_at": "2026-06-30T12:00:00Z",
  "updated_at": "2026-06-30T12:00:00Z",
  "created_by": "bootstrap-script",
  "updated_by": "bootstrap-script"
}
```

---

### GET /teams

List all teams. **Scope:** `teams:read`.

**Query parameters:**

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `active_only` | boolean | `false` | If `true`, returns only teams with `active = true` |

**Response:** Array of `Team` objects, HTTP 200.

```bash
curl -sS "http://localhost:8000/teams?active_only=true" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### GET /teams/{team_id}

Get a single team by UUID. **Scope:** `teams:read`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `team_id` | UUID | |

**Response:** `Team` object, HTTP 200.

**Errors:** 404 if not found.

```bash
curl -sS "http://localhost:8000/teams/660e8400-e29b-41d4-a716-446655440001" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### GET /teams/by-slug/{slug}

Get a team by its slug. Useful when you know the slug but not the UUID. **Scope:** `teams:read`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `slug` | string | |

**Response:** `Team` object, HTTP 200.

**Errors:** 404 if no team has that slug.

Note: FastAPI routes are matched in declaration order. `GET /teams/by-slug/{slug}` is declared before `GET /teams/{team_id}` in the router, so the literal segment `by-slug` is matched first and never interpreted as a UUID.

```bash
curl -sS "http://localhost:8000/teams/by-slug/partnerships" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### PATCH /teams/{team_id}

Update one or more fields on a team. **Scope:** `teams:write`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `team_id` | UUID | |

**Request body (all fields optional):**

| Field | Type | Notes |
|-------|------|-------|
| `slug` | string | Pattern `[a-z0-9_.]+`; must be unique |
| `label` | string | |
| `description` | string | Pass `null` to clear |
| `parent_id` | UUID | FK → teams.id; pass `null` to make top-level |
| `active` | boolean | Set to `false` to retire a team |

**Response:** Updated `Team` object, HTTP 200.

**Errors:** 404 if not found. 409 if new `slug` conflicts. 422 if slug format is invalid.

```bash
curl -sS -X PATCH "http://localhost:8000/teams/660e8400-e29b-41d4-a716-446655440001" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "Content-Type: application/json" \
  -d '{"description": "Sponsors, alumni, and external partnerships"}'
```

---

## Team Google Groups

When Google Groups is configured (see [DEPLOYMENT.md](DEPLOYMENT.md#managed-google-groups)), every team gets a managed group at `<slug>@<GOOGLE_GROUPS_DOMAIN>`, and team-tracking keeps its members equal to the team's current membership. Consumers use the mapping to share Drive documents with a team, or to map a group address back to a team.

Syncing happens after the response, never inside it: `POST`/`PATCH /teams`, `POST`/`PATCH /memberships`, `POST /memberships/{id}/end`, `POST /people/{id}/emails`, and a `PATCH /people/{id}` that changes `active` or `primary_email` each sync the affected teams. Those endpoints' responses and status codes are unchanged, and a Google failure never fails them; it is recorded on the mapping instead. Who belongs in a group, and how retries work, is in [ARCHITECTURE.md](ARCHITECTURE.md#managed-google-groups).

**`TeamGoogleGroup` shape:**

| Field | Type | Notes |
|-------|------|-------|
| `team_id` | UUID | |
| `group_email` | string | The group's address. Fixed once `group_name` is set. |
| `group_name` | string \| null | Cloud Identity resource (`groups/{id}`); `null` until creation succeeds |
| `status` | string | `synced`, `needs_external_members`, or `failed` |
| `last_error` | string \| null | Sync failure details, or a Drive sign-in note for a covered secondary university address |
| `last_synced_at` | datetime \| null | Last time a sync fully converged |
| `pending_changes` | array | Unconfirmed membership writes: `action` (`add`/`remove`), `email`, nullable `membership_name` and `operation_name`; defaults to `[]` |
| `created_at`, `updated_at`, `created_by`, `updated_by` | | `updated_by` is the key whose write triggered the last sync |

`status` meanings:

- `synced`: Google membership covers Team Tracking as of `last_synced_at`. A secondary university address refused by Google can be covered by the same person’s confirmed primary membership under the [group reconciliation rules](ARCHITECTURE.md#managed-google-groups). For active teams, both external-member settings were also verified, even when the group is empty. Retired teams only require membership removal; their settings are left unchanged. A stored result from an older deployment needs a new sync to establish settings verification.
- `needs_external_members`: settings were verified, but Google still rejected an external addition. Other additions and removals were attempted. Follow the [recovery runbook](DEPLOYMENT.md#external-member-setup-and-recovery) and retry sync.
- `failed`: group creation/read, settings verification, or a membership change failed or remains unconfirmed. A settings failure holds all new additions but still attempts removals and preserves pending membership writes. `last_error` lists failures separated by `; `. `last_synced_at` remains the historical last success, not evidence the current attempt succeeded. Retry with the sync endpoint.

An unfinished or uncertain membership write stays in `pending_changes` across retries and restarts. A pending addition is not replayed until Google shows its effect. A pending removal can retry against the same membership resource while the person remains unwanted; if they rejoin, sync waits for the original removal to finish before adding them again. The sync then reconciles against current directory membership. An empty Google group alone cannot clear a pending addition or make its mapping `synced`. See [pending-change recovery](DEPLOYMENT.md#pending-membership-changes).

A team with no row has never been synced, either because Google Groups is unconfigured or because no write or backfill has touched the team yet.

### GET /teams/google-groups

Every team's mapping (including retired teams, whose groups are kept and reconciled to remove managed MEMBER-only memberships). Owners and managers remain; see [the reconciliation contract](ARCHITECTURE.md#managed-google-groups). **Scope:** `teams:read`.

### GET /teams/{team_id}/google-group

One team's mapping. **Scope:** `teams:read`. **Errors:** 404 if the team has no mapping.

### GET /teams/by-synced-google-group/{email}

The team (same body as `GET /teams/{team_id}`) whose managed group has this address, matched case-insensitively. By default the lookup requires the team's last sync to be `synced`. Retired teams still resolve (check `active` in the body); sync removes managed MEMBER-only memberships but retains owners/managers and existing Drive shares. Retirement alone is not complete access revocation; see [the reconciliation contract](ARCHITECTURE.md#managed-google-groups). **Scope:** `teams:read`.

For catalog ACL resolution, `?include_individual=true` also maps an active team
whose sync verified that the only missing memberships were definitively rejected
additions. This retains a candidate grant for a subsequent person check. Channel
and meeting audiences still require `synced`.

**Errors:** 404 for an unknown or ineligible mapping. This lookup reads the
recorded sync state and makes no Google call.

### GET /people/{person_id}/synced-google-teams

Mappings (same shape as `GET /teams/google-groups`) for the `synced` teams whose Google Group currently contains this person as a MEMBER under their `primary_email` or any verified `email` identifier. Membership is read live from Google, one call per synced team, so it reflects Google even when the directory disagrees. Owners and managers don't count. **Scope:** `people:read`.

With `?include_individual=true`, an active current team member can also receive a
`failed` mapping if the [individual access checks](ARCHITECTURE.md#individual-access-after-rejected-additions)
succeed. The person response omits other members' rejection details.

**Errors:** 404 if the person does not exist. 503 if Google Groups is not configured or Google can't be read; there is no partial answer.

### POST /teams/{team_id}/google-group/sync

Create the group if it is missing, configure and verify external-member settings for active teams, reconcile members, and return the resulting mapping. Safe to repeat. **Scope:** `teams:write`.

**Errors:** 404 if the team does not exist. 409 if the team is retired and never had a group. 503 if Google Groups is not configured. A Google failure is still a 200, with `status: "failed"` in the body.

```bash
curl -sS -X POST "http://localhost:8000/teams/660e8400-e29b-41d4-a716-446655440001/google-group/sync" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

## Role kinds

Role kinds are the controlled vocabulary for the seniority axis of team roles. The four seed values are `executive`, `director`, `lead`, and `member`. Role kinds are read-only through the API (no create/update endpoints). Both endpoints require scope `role_kinds:read`.

### GET /role_kinds

List all role kinds.

**Query parameters:**

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `active_only` | boolean | `false` | If `true`, returns only active role kinds |

**Response:** Array of `RoleKind` objects, HTTP 200.

```bash
curl -sS "http://localhost:8000/role_kinds" \
  -H "X-API-Key: dev-api-key-change-me"
```

**Response shape (one item):**

```json
{
  "id": "lead",
  "label": "Lead",
  "description": null,
  "active": true,
  "created_at": "2026-06-30T12:00:00Z",
  "updated_at": "2026-06-30T12:00:00Z",
  "created_by": "system",
  "updated_by": "system"
}
```

---

### GET /role_kinds/{role_kind_id}

Get a single role kind by its slug ID.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `role_kind_id` | string | e.g. `lead`, `executive` |

**Response:** `RoleKind` object, HTTP 200.

**Errors:** 404 if not found.

```bash
curl -sS "http://localhost:8000/role_kinds/lead" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

## Providers

Providers are the controlled vocabulary of identity provider types. The four seed values are `discord`, `github`, `uoft_email`, and `email`. They are read-only through the API (no create/update endpoints). Both endpoints require scope `providers:read`.

The `email` provider is special-cased: it is **multi-valued** (a person may have many `email` identifiers, unlike the "one link per provider" rule that governs every other provider) and is managed through its own dedicated endpoint, `POST /people/{id}/emails`, rather than the generic identifier `POST`/`PATCH`/`DELETE` endpoints below. See that section for details.

### GET /providers

List all providers.

**Query parameters:**

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `active_only` | boolean | `false` | If `true`, returns only active providers |

**Response:** Array of `Provider` objects, HTTP 200.

```bash
curl -sS "http://localhost:8000/providers" \
  -H "X-API-Key: dev-api-key-change-me"

# Active providers only
curl -sS "http://localhost:8000/providers?active_only=true" \
  -H "X-API-Key: dev-api-key-change-me"
```

**Response shape (one item):**

```json
{
  "id": "discord",
  "label": "Discord",
  "description": "Discord server member ID",
  "active": true,
  "created_at": "2026-06-30T12:00:00Z",
  "updated_at": "2026-06-30T12:00:00Z",
  "created_by": "system",
  "updated_by": "system"
}
```

---

### GET /providers/{provider_id}

Get a single provider by its ID.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `provider_id` | string | e.g. `discord`, `github`, `uoft_email` |

**Response:** `Provider` object, HTTP 200.

**Errors:** 404 if not found.

```bash
curl -sS "http://localhost:8000/providers/discord" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

## Person identifiers

A `PersonIdentifier` row records that a person holds an external account on a given provider (e.g., Discord account snowflake, GitHub username). Each person can have at most one link per provider — **except `email`**, which is multi-valued (see [`POST /people/{id}/emails`](#post-peopleperson_idemails) below) and is not addressable through the generic endpoints on this page. Identity mappings are current state, not history: unlinking hard-deletes the row via the DELETE endpoint (a deliberate exception to the "never hard-delete" convention for people/teams/memberships). Re-linking requires unlink-then-relink.

Identity operations require scopes `identifiers:read` (for GET) and `identifiers:write` (for POST/PATCH/DELETE).

### GET /people/by-identifier/{provider}/{external_id}

Reverse lookup: find the person who owns a given external identifier on a provider. This is the primary identity call for external systems (e.g., Discord bot looking up a user by their snowflake). Returns 404 if the identifier is unlinked.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `provider` | string | Provider ID (e.g. `discord`) |
| `external_id` | string | The external identifier (e.g. snowflake, username, email) |

**Response:** `Person` object, HTTP 200.

**Errors:** 404 if the identifier is not linked or the provider does not exist.

```bash
curl -sS "http://localhost:8000/people/by-identifier/discord/123456789" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### GET /people/{person_id}/identifiers

List all linked external identifiers for a person.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `person_id` | UUID | |

**Response:** Array of `PersonIdentifier` objects, HTTP 200.

**Errors:** 404 if person not found.

```bash
curl -sS "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000/identifiers" \
  -H "X-API-Key: dev-api-key-change-me"
```

**Response shape:**

```json
[
  {
    "id": "880e8400-e29b-41d4-a716-446655440003",
    "person_id": "550e8400-e29b-41d4-a716-446655440000",
    "provider": "discord",
    "external_id": "123456789",
    "handle": "alexchen",
    "created_at": "2026-06-30T12:00:00Z",
    "updated_at": "2026-06-30T12:00:00Z",
    "created_by": "discord-bot",
    "updated_by": "discord-bot"
  }
]
```

---

### POST /people/{person_id}/emails

Add a **verified additional email** to a person, as an `email`-provider `PersonIdentifier`. Unlike every other provider, `email` is **multi-valued**: a person can have many `email` identifiers (e.g. an alumni address, a work address, a secondary school address), on top of their single `primary_email` on the `Person` record. This is the only endpoint that can create an `email` identifier — the generic `POST/PATCH/DELETE /people/{id}/identifiers/{provider}` endpoints below reject `provider="email"`.

**Scope:** `identifiers:write`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `person_id` | UUID | |

**Request body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `email` | string | yes | Normalized to lowercase before storage and comparison |

**Response:** `PersonIdentifier` object (`provider: "email"`), HTTP 201.

**Uniqueness — one person per email.** The submitted address is checked against **both** namespaces before it is accepted: every person's `primary_email`, and every existing `email` identifier (belonging to anyone). If the (normalized) address already belongs to a *different* person in either namespace, the request fails with `409 Conflict` (`email_registered_to_another`).

**Idempotent.** If the address is already linked as an `email` identifier for the *same* person, the call succeeds and returns the existing identifier unchanged rather than erroring or creating a duplicate.

**Errors:**
- 404 if person not found
- 409 if the email belongs to a different person (as `primary_email` or as another person's `email` identifier)
- 422 if `email` is missing

```bash
curl -sS -X POST "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000/emails" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: discord-bot" \
  -H "Content-Type: application/json" \
  -d '{"email": "alex.chen@alumni.utoronto.ca"}'
```

---

### POST /people/{person_id}/identifiers

Link an external account to a person.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `person_id` | UUID | |

**Request body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `provider` | string | yes | Must be an existing provider ID; `active` is not checked. **Not** `email` (rejected — use [`POST /people/{id}/emails`](#post-peopleperson_idemails)) |
| `external_id` | string | yes | The stable external identifier (e.g. snowflake, numeric id) |
| `handle` | string | no | Optional human-readable handle or display name |

**Response:** `PersonIdentifier` object, HTTP 201.

**Errors:** 
- 400 if `provider` does not exist (an inactive provider can still receive new links)
- 404 if person not found
- 409 if person already has that provider linked, if (provider, external_id) is linked to a different person, or if `provider="email"` (rejected — use [`POST /people/{id}/emails`](#post-peopleperson_idemails) instead)
- 422 if required fields are missing or validation fails

```bash
curl -sS -X POST "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000/identifiers" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: discord-bot" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "discord",
    "external_id": "123456789",
    "handle": "alexchen"
  }'
```

---

### PATCH /people/{person_id}/identifiers/{provider}

Update an existing link (change `external_id` and/or `handle`).

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `person_id` | UUID | |
| `provider` | string | Provider ID |

**Request body (all fields optional):**

| Field | Type | Notes |
|-------|------|-------|
| `external_id` | string | New external identifier |
| `handle` | string | New handle; pass `null` to clear |

**Response:** Updated `PersonIdentifier` object, HTTP 200.

**Errors:**
- 404 if person or identifier link not found
- 409 if new `external_id` is already linked to a different person, or if `provider="email"` (rejected — `email` identifiers are managed via [`POST /people/{id}/emails`](#post-peopleperson_idemails), not PATCH)
- 422 if validation fails

```bash
curl -sS -X PATCH "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000/identifiers/discord" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: discord-bot" \
  -H "Content-Type: application/json" \
  -d '{
    "handle": "alexchen2024"
  }'
```

---

### DELETE /people/{person_id}/identifiers/{provider}

Unlink an external account from a person.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `person_id` | UUID | |
| `provider` | string | Provider ID |

**Response:** HTTP 204 (No Content).

**Errors:** 404 if person or identifier link not found. 409 if `provider="email"` (rejected — the generic DELETE cannot remove an `email` identifier).

```bash
curl -sS -X DELETE "http://localhost:8000/people/550e8400-e29b-41d4-a716-446655440000/identifiers/discord" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: admin"
```

---

## Channel team access

The teams whose documents may inform answers in a Discord channel. A channel is addressed by its guild and channel snowflakes; both must be all digits, or the request is a 422. **An unconfigured channel, or one configured with no teams, has no document access.** Thread scope is the caller's decision: pass whichever channel id should govern.

Like person identifiers, this is current state, not history: a replace or clear hard-deletes the previous configuration.

Scopes: `channels:read` for GET, `channels:write` for PUT/DELETE.

**`ChannelTeams` shape:**

```json
{
  "guild_id": "111111111111111111",
  "channel_id": "222222222222222222",
  "team_ids": ["660e8400-e29b-41d4-a716-446655440001"],
  "updated_by": "discord-bot",
  "version": "edad6e056c0095ff"
}
```

- `team_ids` lists **active** teams only, sorted. Retiring a team (`PATCH /teams/{id}` with `active: false`) removes it from every channel immediately, without a write here.
- `version` is a fingerprint of `team_ids` (a truncated SHA-256 of the sorted ids). It changes exactly when the channel's effective access changes, including a retirement, and is not derived from timestamps, so the order concurrent writes commit in cannot hide a change. Use it as a cache key; if it differs from the value you cached, drop what you cached. An unconfigured channel and one configured with no teams share the same version, because both grant nothing.
- `updated_by` is the key that last configured the channel. `null` when unconfigured.

Concurrent PUTs, append POSTs, and DELETEs on the same channel are serialized. Replace and clear: the last one to commit wins outright, never a mix of two requests. Append unions under the same lock, so concurrent appends accumulate and an append cannot resurrect teams a concurrent clear already removed.

### GET /channels/{guild_id}/{channel_id}/teams

Read a channel's teams. Always 200. An unconfigured channel returns `team_ids: []` with `updated_by` null, so there is no 404 to special-case.

```bash
curl -sS "http://localhost:8000/channels/111111111111111111/222222222222222222/teams" \
  -H "X-API-Key: dev-api-key-change-me"
```

### PUT /channels/{guild_id}/{channel_id}/teams

Replace the channel's whole team set. `{"team_ids": []}` clears it.

**Request body:**

```json
{ "team_ids": ["660e8400-e29b-41d4-a716-446655440001", "660e8400-e29b-41d4-a716-446655440002"] }
```

**Response:** `ChannelTeams`, HTTP 200.

**Errors:** 400 if any id is not an active team; the existing configuration is left unchanged. 422 for duplicate ids, unknown fields, or non-numeric guild/channel ids.

```bash
curl -sS -X PUT "http://localhost:8000/channels/111111111111111111/222222222222222222/teams" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "Content-Type: application/json" \
  -d '{"team_ids": ["660e8400-e29b-41d4-a716-446655440001"]}'
```

### POST /channels/{guild_id}/{channel_id}/teams/append

Atomically union `team_ids` onto the channel's current active set. Same body shape as PUT. An empty list is a true no-op: it returns the current configuration without rewriting rows (so `updated_by` and mappings for retired teams are unchanged). Holds the same per-channel write lock as PUT/DELETE for the whole read-merge-write.

**Response:** `ChannelTeams`, HTTP 200.

**Errors:** 400 if any id is not an active team; the existing configuration is left unchanged. 422 for duplicate ids, unknown fields, or non-numeric guild/channel ids.

```bash
curl -sS -X POST "http://localhost:8000/channels/111111111111111111/222222222222222222/teams/append" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "Content-Type: application/json" \
  -d '{"team_ids": ["660e8400-e29b-41d4-a716-446655440002"]}'
```

### DELETE /channels/{guild_id}/{channel_id}/teams

Clear the channel's configuration. HTTP 204, idempotent: clearing an unconfigured channel is also 204.

```bash
curl -sS -X DELETE "http://localhost:8000/channels/111111111111111111/222222222222222222/teams" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

## Memberships

A `TeamMembership` row records that a person holds a role on a team for a date range. Rows are never deleted; when someone leaves, the row gains an `ended_at` date.

### POST /memberships

Create a new membership. **Scope:** `memberships:write`.

**Request body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `person_id` | UUID | yes | FK → people.id; must exist |
| `team_id` | UUID | yes | FK → teams.id; must exist |
| `role_kind_id` | string | no | FK → role_kinds.id; defaults to `"member"` |
| `is_team_admin` | boolean | no | Default `false` |
| `started_at` | date | no | ISO 8601 date (e.g. `"2026-01-15"`). Defaults to the current UTC date. |
| `ended_at` | date | no | ISO 8601 date; exclusive upper bound; null = no end date |

**Response:** `TeamMembership` object, HTTP 201.

**Errors:** 400 if `person_id`, `team_id`, or `role_kind_id` does not exist, or the date range overlaps another membership for the same person and team (regardless of role). Adjacent half-open ranges are allowed; see [temporal integrity](../README.md#behavior-notes). 422 if required fields are missing or types are wrong.

```bash
curl -sS -X POST http://localhost:8000/memberships \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: bootstrap-script" \
  -H "Content-Type: application/json" \
  -d '{
    "person_id": "550e8400-e29b-41d4-a716-446655440000",
    "team_id": "660e8400-e29b-41d4-a716-446655440001",
    "role_kind_id": "executive",
    "is_team_admin": true,
    "started_at": "2026-01-01"
  }'
```

**Response shape:**

```json
{
  "id": "770e8400-e29b-41d4-a716-446655440002",
  "person_id": "550e8400-e29b-41d4-a716-446655440000",
  "team_id": "660e8400-e29b-41d4-a716-446655440001",
  "role_kind_id": "executive",
  "is_team_admin": true,
  "started_at": "2026-01-01",
  "ended_at": null,
  "created_at": "2026-06-30T12:00:00Z",
  "updated_at": "2026-06-30T12:00:00Z",
  "created_by": "bootstrap-script",
  "updated_by": "bootstrap-script"
}
```

---

### GET /memberships

List memberships, with optional filters. All filters are AND-combined. **Scope:** `memberships:read`.

**Query parameters:**

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `team_id` | UUID | — | Filter to memberships on this team |
| `person_id` | UUID | — | Filter to memberships held by this person |
| `active_only` | boolean | `false` | If `true`, returns rows where `ended_at IS NULL OR ended_at > today`; does not check `started_at` |
| `as_of` | date | — | ISO 8601 date; returns rows where `started_at <= as_of AND (ended_at IS NULL OR ended_at > as_of)` |
| `is_team_admin` | boolean | — | If provided, filters to rows matching this admin flag |

`active_only` and `as_of` can be combined with `team_id` and `person_id` but should not both be used together (they express different active-at conditions).

**Response:** Array of `TeamMembership` objects, HTTP 200.

```bash
# Current members of the Partnerships team
curl -sS "http://localhost:8000/memberships?team_id=660e8400-e29b-41d4-a716-446655440001&as_of=$(date +%F)" \
  -H "X-API-Key: dev-api-key-change-me"

# All memberships Alex currently holds
curl -sS "http://localhost:8000/memberships?person_id=550e8400-e29b-41d4-a716-446655440000&as_of=$(date +%F)" \
  -H "X-API-Key: dev-api-key-change-me"

# Roster as of a past date
curl -sS "http://localhost:8000/memberships?team_id=660e8400-e29b-41d4-a716-446655440001&as_of=2024-12-15" \
  -H "X-API-Key: dev-api-key-change-me"

# Current admins of a team
curl -sS "http://localhost:8000/memberships?team_id=660e8400-e29b-41d4-a716-446655440001&is_team_admin=true&as_of=$(date +%F)" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### GET /memberships/{membership_id}

Get a single membership by UUID. **Scope:** `memberships:read`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `membership_id` | UUID | |

**Response:** `TeamMembership` object, HTTP 200.

**Errors:** 404 if not found.

```bash
curl -sS "http://localhost:8000/memberships/770e8400-e29b-41d4-a716-446655440002" \
  -H "X-API-Key: dev-api-key-change-me"
```

---

### PATCH /memberships/{membership_id}

Update one or more fields on a membership. Use this for general edits (changing role, toggling admin flag, or setting `ended_at`). For the specific action of closing a membership, `POST /memberships/{id}/end` is more semantically explicit. **Scope:** `memberships:write`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `membership_id` | UUID | |

**Request body (all fields optional):**

| Field | Type | Notes |
|-------|------|-------|
| `role_kind_id` | string | FK → role_kinds.id; must exist |
| `is_team_admin` | boolean | |
| `ended_at` | date | ISO 8601 date; set to close the membership |

**Response:** Updated `TeamMembership` object, HTTP 200.

**Errors:** 404 if not found. 400 if `role_kind_id` does not exist or the resulting date range overlaps another membership for the same person and team.

```bash
# Promote to lead
curl -sS -X PATCH "http://localhost:8000/memberships/770e8400-e29b-41d4-a716-446655440002" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: admin" \
  -H "Content-Type: application/json" \
  -d '{"role_kind_id": "lead"}'

# Grant team admin
curl -sS -X PATCH "http://localhost:8000/memberships/770e8400-e29b-41d4-a716-446655440002" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "Content-Type: application/json" \
  -d '{"is_team_admin": true}'
```

---

### POST /memberships/{membership_id}/end

End a membership by setting its `ended_at` date. This is a semantic shortcut over `PATCH /memberships/{id}` with only `ended_at` — it is clearer at the call site that you are closing the membership, not making a general edit. **Scope:** `memberships:write`.

**Path parameters:**

| Param | Type | Notes |
|-------|------|-------|
| `membership_id` | UUID | |

**Request body:**

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `ended_at` | date | yes | ISO 8601 date; the first excluded day (exclusive upper bound) |

**Response:** Updated `TeamMembership` object with `ended_at` set, HTTP 200.

**Errors:** 404 if not found. 400 if the resulting date range overlaps another membership for the same person and team.

To include April 30 as the last day of membership, set `ended_at` to May 1:

```bash
curl -sS -X POST "http://localhost:8000/memberships/770e8400-e29b-41d4-a716-446655440002/end" \
  -H "X-API-Key: dev-api-key-change-me" \
  -H "X-Actor: admin" \
  -H "Content-Type: application/json" \
  -d '{"ended_at": "2026-05-01"}'
```

---

## Common queries recipe book

These examples use placeholder UUIDs. Substitute real IDs from your data.
Current-roster queries use `as_of` with today's date to check both date bounds.

**Who is currently on the Partnerships team?**

```bash
curl -sS "http://localhost:8000/memberships?team_id=<partnerships-uuid>&as_of=$(date +%F)" \
  -H "X-API-Key: dev-api-key-change-me"
```

Returns that team's membership rows where `started_at <= today AND (ended_at IS NULL OR ended_at > today)`. To resolve person details, call `GET /people/{person_id}` for each `person_id` in the results.

**Who are the current team admins of Partnerships?**

```bash
curl -sS "http://localhost:8000/memberships?team_id=<partnerships-uuid>&is_team_admin=true&as_of=$(date +%F)" \
  -H "X-API-Key: dev-api-key-change-me"
```

**What was the Partnerships roster as of December 15, 2024?**

```bash
curl -sS "http://localhost:8000/memberships?team_id=<partnerships-uuid>&as_of=2024-12-15" \
  -H "X-API-Key: dev-api-key-change-me"
```

Returns rows where `started_at <= 2024-12-15` AND (`ended_at IS NULL` OR `ended_at > 2024-12-15`).

**What teams is Alex currently on?**

```bash
curl -sS "http://localhost:8000/memberships?person_id=<alex-uuid>&as_of=$(date +%F)" \
  -H "X-API-Key: dev-api-key-change-me"
```

**Historical list of VP Partnerships (everyone who has ever held the executive role on Partnerships):**

The schema does not store the string "VP Partnerships." The title is the composite of `role_kind_id = 'executive'` on the Partnerships team. To retrieve the list:

```bash
curl -sS "http://localhost:8000/memberships?team_id=<partnerships-uuid>" \
  -H "X-API-Key: dev-api-key-change-me"
```

Then filter client-side on `role_kind_id == "executive"`. There is no server-side `role_kind_id` filter on `GET /memberships` in v1; if this query is frequent, it is a good candidate for a future query parameter.

**Which person owns this Discord account?**

```bash
curl -sS "http://localhost:8000/people/by-identifier/discord/<snowflake>" \
  -H "X-API-Key: dev-api-key-change-me"
```

This is the reverse-lookup endpoint: given an external identifier (Discord snowflake, GitHub username, UofT email), it returns the `Person` who owns it. Returns 404 if the identifier is not linked. This is the Discord bot's primary identity call.

---

## OpenAPI

The service generates an OpenAPI 3.x schema automatically from the FastAPI routes and Pydantic models.

- `GET /openapi.json` — machine-readable schema (JSON)
- `GET /docs` — Swagger UI (interactive browser)
- `GET /redoc` — ReDoc UI (alternative browser)

The schema reflects the live code and is always up to date. For integration code generation (e.g., a typed client library), use `/openapi.json` as the source.

## Verified GitHub accounts (#406)

See [the identity/OAuth contract and operations guide](../../connectors/docs/GITHUB-LINKING.md).

## Managed GitHub team mappings (#405)

See [the HTTP contract, adoption policy and recovery guide](GITHUB-TEAMS.md).
