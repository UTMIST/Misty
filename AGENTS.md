# AGENTS.md

Instructions for AI coding agents working in this repository. Humans should read [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) instead — it's the onboarding guide. This file is the compressed version plus the things an agent gets wrong.

## What this repo is

The UTMIST ops platform: seven Python HTTP services, a Node Discord bot, and one shared auth library, in a single uv workspace. It's deployed and running in production — **changes here reach a live system.** Merges to `staging` auto-deploy to Railway staging; merges to `main` auto-deploy to production.

```
services/team-tracking/         directory (people/teams/roles) — 8000, Postgres 5433
services/documentation-system/  docs catalog                   — 8001, Postgres 5434
services/llm/                   chat / embedding proxy         — 8002, no DB
services/verification/          email one-time codes           — 8003, Postgres 5434 ⚠
services/meeting/               live transcription → minutes   — 8004, no DB, STATEFUL
services/connectors/            Google/GitHub fetch, discovery, meeting-Doc writer — 8005, optional encrypted OAuth vault
services/gateway/               public external API            — 8006, Postgres 5435
packages/auth/                  platform_auth — shared API-key auth library
discord-bot/                    Discord frontend + web playground
```

## Before you start

1. **Read the service's own `docs/CONTRIBUTING.md`** before changing it. Every service has one, and each ends with a pre-push checklist specific to that service. They are not boilerplate — `verification`'s opens with a warning about the confirm-code state machine, `meeting`'s explains why you must not buffer audio.
2. **Copy the nearest existing example.** The codebase is intentionally repetitive so patterns are easy to imitate. Find the closest existing case and mirror its shape rather than inventing a new one.
3. **Prefer the smallest change that works.** This is a student org with rotating maintainers; clever is a liability.
4. **Justify every changed file.** Explain why each created, edited, or deleted file is necessary in the PR description.

## Hard invariants

Violating any of these is a bug even if tests pass.

### Architecture

- **The `contracts/` Protocol boundary is one-way.** `contracts/` imports nothing from `src/`. Application code depends on Protocols, never on a concrete implementation. `src/api/deps.py` (or `wiring.py` in `meeting`) is the **single wiring point** where concrete implementations get attached — that's what makes tests able to inject fakes.
- **Every storage Protocol method exists in BOTH adapters** (`in_memory.py` and `postgres.py`) with identical behavior. Adding one to only the Postgres adapter breaks the fast test suite silently. Define the Protocol first, then implement twice.
- **Adapters and providers never import FastAPI.** If you want `HTTPException` inside `src/storage/`, `src/providers/`, `src/sources/`, or `src/email/`, you actually want a domain error the router maps. Conversely, `src/api/` never imports a vendor SDK.
- **Services never share tables or import each other.** All communication is authenticated HTTP. The only shared code is `packages/auth`, a pure leaf.

### Security

- **Credentials are `pydantic.SecretStr`, never `str`.** Every credential field in a service's `Settings`. Unwrap with `.get_secret_value()` only at the boundary where it's used. A plain `str` once printed a real Google private key into a transcript. See [`packages/auth/README.md`](packages/auth/README.md#credential-config-convention) — forgetting to unwrap fails *silently*, not loudly.
- **The actor is attested, never claimed.** `created_by`/`updated_by` come from the authenticated key's own name via the `get_actor` dependency. Never read an actor from a request body.
- **Never log a secret, a one-time code, or document content.** The audit log records actor, endpoint, status, duration, and small structured extras — nothing else.
- **Never hard-delete directory records** (team-tracking). Soft-retire people/teams with `active=false`, close memberships with `ended_at`, revoke keys. The one exception is `person_identifiers`, which are current state.
- **Anything checkable without a paid or destructive call must fail first.** Validation (422) and scope checks (403) happen before the provider/database is touched.

### HTTP conventions

- **DTOs forbid extra fields — where the convention is actually applied.** `team-tracking`, `documentation-system`, and `verification` set `extra="forbid"` on input models, so an unexpected field is a 422 rather than a silent no-op. `connectors` `/fetch` and the legacy `llm` chat/message wrappers retain Pydantic's `extra="ignore"` default. The connectors discovery request forbids extras. The new `llm` tool definitions and structured content blocks are strict and forbid extras; see `services/llm/docs/API.md` for their validation and replay contract. Follow the relevant model's convention; don't assume all models in a service behave alike.
- **Errors map by convention.** Storage raises `ValueError` for rule violations; routers translate: duplicate → `409`, bad FK / unknown provider → `400`, `None` return → `404`. Pydantic gives `422`; auth gives `401`/`403`.
- **Route order matters.** FastAPI matches in declaration order — a literal path (`/by-slug/{slug}`) must be declared **before** a `/{id}` catch-all in the same router, or the literal segment gets parsed as an id.
- **Pick the right scope** on `require_scope(...)`: reads use `<domain>:read`, writes `<domain>:write`. Privileged operations get their own scope (`people:elevate` — plain `people:write` cannot escalate access level).
- **Retrieval always has a person or channel context.** `POST /search` must not use the direct-read `SEE_ALL` fallback. Person assertions need literal `act-as-user`; channel assertions need literal `act-as-channel`, including for admins. Only person-scoped source reads may use a rejected-add roster verified by team-tracking. Resolve channel teams from the authenticated directory API, never model arguments; filter both ranking paths before their candidate limits. See the documentation-system [retrieval contract](services/documentation-system/docs/API.md#authorized-retrieval-post-search).

### Migrations

- **Hand-written, sequential ids.** `001`, `002`, … — not autogenerated hashes. Copy an existing file's header shape.
- **Change `src/storage/schema.py` first** — the SQLAlchemy Core tables are the schema source of truth.
- **`down_revision` points at the current head**, and `downgrade()` must actually reverse `upgrade()` except for the explicit retirement exceptions below. Verify the round trip: `upgrade head` → `downgrade -1` → `upgrade head`.
- **Retirement exceptions:** documentation-system [009](services/documentation-system/docs/DEPLOYMENT.md#registry-cleanup-migration-009) and team-tracking [011](services/team-tracking/docs/DEPLOYMENT.md#registry-cleanup-migration-011) intentionally preserve their data cleanup on downgrade; only the registry entries are restored. Follow the linked backup/recovery guidance and verify the round trip with existing rows, checking that unrelated data survives. These exceptions do not waive reversibility for other migrations.
- **New columns on existing tables are nullable or have a `server_default`**, mirrored in the Pydantic model and both adapters.
- Current heads: team-tracking **016**, documentation-system **022**, verification **001**, gateway **002**. `llm`, `meeting`, `connectors` have no schema. (Verify before relying on these — `ls services/<service>/migrations/versions/` is authoritative, this line is not.)

### Configuration

- **`.env` is never committed.** Every service ships a `.env.example` with working local defaults. Add new settings to both `Settings` and `.env.example`.
- **Decide deliberately about the boot check.** `verify_production_secrets()` runs outside `*_ENV=local` and refuses to start on dev defaults. If a missing value would be confusing at request time, add it there — a misconfigured deploy should die at boot, not on first request.

## Workflow

- **Branch off `staging`. Never commit to `main`.** A CI guard (`main-source-guard.yml`) rejects PRs to `main` that don't originate from `staging`.

  ```bash
  git switch staging && git pull
  git switch -c your-feature
  ```

- **Keep a PR inside one CODEOWNERS zone.** `pr-zone-check.yml` warns (non-blocking) when a PR spans multiple zones. [`docs/CODE-OWNERSHIP.md`](docs/CODE-OWNERSHIP.md) is the zone list and what each one covers — note that editing *this* file puts a PR in `root`. If a change genuinely spans zones — a protocol change touching both `meeting` and `discord-bot` — that's fine, but it should be deliberate, not incidental.
- **Open PRs into `staging`.** Green CI is required.
- **Use the production promotion workflow from `main`.** It opens/reuses the
  release PR and automatically merges a history-only sync PR back to staging
  after release. The dedicated App setup and failure recovery are in the
  [promotion runbook](docs/DEVELOPMENT.md#production-promotion). Never squash a
  sync PR or bypass a failed tree check; production PR approval stays manual.
- **Platform releases use root `VERSION`, not package/OpenAPI versions.**
  Ordinary feature PRs can keep it unchanged; a `staging → main` promotion
  needs a fresh version. Follow [the release guide](docs/RELEASING.md) and run
  `make test-release` when changing release tooling. Never move a release tag.
- **Keep required staging checks compatible with `merge_group`.** CI supports
  a staging merge queue; enforcement is a separate GitHub setting. Follow the
  [rollout guide](docs/DEVELOPMENT.md#merge-queue-on-staging) before enabling it.
- **Don't commit or push unless asked.** Especially don't push to `staging` or `main` directly.
- **Issues declare blockers through native dependencies or the form's "Blocked by" field** (`#40, #42`); legacy `Blocked by: #40, #42` lines still work. `project-board.yml` reconciles `blocked`/`ready` and issue/PR Status without resetting assigned work to Ready. Explicit deferrals use `on hold`. Use `Closes #N` only for the complete issue scope: GitHub closes linked issues on merge to the default branch, `staging`; partial implementation/acceptance references must not close an epic. See the [board automation runbook](.github/PROJECT-BOARD.md), including native settings and activation requirements.
- **Zones label PRs; areas label issues.** `zone: *` comes from the changed paths and is single-valued (a PR should stay in one). `area/*` comes from the issue form's Area dropdown and is multi-valued. An issue is never given a zone. See [`docs/CODE-OWNERSHIP.md`](docs/CODE-OWNERSHIP.md).
- **The zone list lives in five files and `label-consistency.yml` enforces that they agree.** Adding a service or package without giving it a zone fails CI, as does a `labeler.yml` glob that disagrees with `zone_for()`. `make labels` gives the same answer locally; [`docs/CODE-OWNERSHIP.md`](docs/CODE-OWNERSHIP.md) → "Adding or renaming a zone" lists what to change.

### Run before you push

`make check` from the repo root runs lint, format checks, and the fast suites across all eight Python directories plus the bot. **It is not CI-equivalent.** After storage, adapter or migration changes, follow the [database test setup](docs/DEVELOPMENT.md#database-test-setup): `make test-full` collects all suites but does not enable every database suite. Catalog/gateway Postgres tests require `RUN_PG_TESTS=1`; this already enables some destructive catalog migration tests. Additional catalog migration suites require `RUN_PG_MIGRATION_TESTS=1`, and gateway requires `GATEWAY_TEST_DATABASE_URL`. Use the documented disposable databases regardless of the second flag. `make help` lists the rest; `ci.yml` remains authoritative.

For a single DB-backed service (team-tracking, documentation-system, verification, gateway):

```bash
cd services/<service>
uv run pytest --ignore=tests/test_postgres_adapter.py   # fast, in-memory
uv run pytest                                           # DB suites still need their opt-ins/config
uv run ruff check . && uv run ruff format --check .
```

`llm`, `meeting`, and `connectors` have no Postgres adapter — just `uv run pytest`. The bot: `cd discord-bot && npm test && npm run lint && npm run format:check`. The shared library: `cd packages/auth && uv run pytest`.

Run what CI runs for that service — `.github/workflows/ci.yml` is authoritative, and [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md#continuous-integration) lists the jobs and their coverage — rather than the generic pair, and don't quote test counts in docs or commit messages — they go stale immediately.

> **Every Python service is gated on both `ruff check` and `ruff format --check`.** There are no deferrals left. (The one job that runs neither is `python-test`, which only runs team-tracking's pytest — team-tracking's linting lives in the separate `python-lint` job.) If a job ever needs an exemption, `ci.yml` carries a comment saying so, and that file is the authority, not this one.
>
> Run both before pushing. A formatting-only diff is fine on its own, but **never bundle a reformat with a behavior change** — the diff becomes unreviewable.
>
> Use the ruff version pinned in `uv.lock` (`uv run ruff …` does this for you). Formatter output drifts between ruff versions, so a system-wide `ruff` can produce a diff CI disagrees with.
>
> **The bot is gated the same way**, by ESLint and Prettier instead of ruff: `node-test` runs `npm run lint` and `npm run format:check` after `npm test`. Same rule about not bundling a reformat with a behavior change. Both are scoped to `*.js` — Markdown in this repo is hand-wrapped and Prettier must not reflow it. Use the pinned versions via `npm ci`, not a global `eslint`/`prettier`.

## Gotchas that will cost you an hour

- **Cross-worktree tests need source-path verification.** Pytest can prepend a historical tests checkout to `sys.path` and import its `contracts` instead of the edited code. Pin the target `src` and `contracts` packages before collection and verify imported modules' `__file__` paths; passing against the wrong checkout is not verification.
- **`uv --project` is mandatory for the key CLIs.** Both `services/team-tracking` and `services/documentation-system` declare a top-level `src` package with a console script at `src.cli:main`. In the shared workspace venv they collide, so a bare `team-tracking-keys …` can resolve documentation-system's CLI and mint a `doc_`-envelope key that team-tracking rejects. Always `uv --project services/<service> run <service>-keys …`, and verify the token's prefix. The same applies to every other team-tracking console script (`team-tracking-seed`, `team-tracking-groups`).
- **Gateway provisioning must pin the import path too.** After installing all workspace members, `uv --project` alone can still import another service's `src.cli`. From the repo root use `uv --directory services/gateway --project . run python -m src.cli ...` (and the team-tracking directory for its internal key). The isolated containers can use their installed key CLI directly.
- **Gateway is the public entry point.** It accepts only issued `gw_` keys, has no env-bootstrap `API_KEY`, and owns its key registry plus durable login challenges/abuse counters. Compute-platform data access must use explicit scoped HTTP operations; see `services/gateway/docs/ARCHITECTURE.md`. Run one replica/worker for its process-local rate limits. Size `LOGIN_STATUS_PER_MINUTE` and `EDGE_REQUESTS_PER_MINUTE` together. Only verification’s explicit pre-send cooldown permits a bounded delivery retry; never retry an ambiguous send.
- **Gateway email login stays on Misty.** Verification owns code generation/send/check; gateway owns eligibility, consumer-bound challenges, durable quotas, and atomic single-use redemption. Preserve Discord’s existing correct-code replay. The compute backend attests `client_ip` from trusted ingress and must bind challenges to browser sessions; it never gets a verification key. See `services/gateway/docs/API.md#email-login`.
- **Misty login issuers are environment-bound.** Successful auth responses carry `misty:<GATEWAY_ENV>`. Compute verifies and pins issuer plus gateway origin to its database; existing compute accounts need explicit UUID mappings. Do not restore email-only account claiming or a shared mailbox guess lockout; the gateway uses three guesses per independent challenge and five deliveries per mailbox window.
- **Gateway proxy trust is specific to `X-Real-IP`.** Railway's public edge overwrites it; `X-Forwarded-For` may include a shared proxy hop and is ignored. Health probes skip the IP quota, so preserve the per-app readiness cache and nonblocking probe lock; see `services/gateway/docs/API.md#health`.
- **documentation-system and verification both bind host port 5434.** They cannot run locally at the same time. Remap one to an unused port (gateway uses 5435 by default) and update its `DATABASE_URL`. If Alembic reports an unknown revision, you're almost certainly pointed at the other service's database.
- **Discovery imports; refresh repairs.** `doc-discover` enumerates new Google file identities over authenticated HTTP, with a persistent checkpoint volume and `discover` connector scope. It never grants access from listing metadata, reactivates retired docs, or refetches existing docs. See [discovery operations](services/documentation-system/docs/DISCOVERY.md); keep #292 refresh separate.
- **documentation-system's Swagger is at `/swagger`, not `/docs`** — `/docs` is a real docs-resource router on that service.
- **Source refresh guards do not expire.** Time-budget exhaustion releases the runner's exact guard even if API work is still finishing; completed documents keep their progress, and disconnected refresh requests stop between documents. Other crashes or uncertain failures can retain the guard. Confirm its process and API work have stopped before manual release; see the [recovery runbook](services/documentation-system/docs/DEPLOYMENT.md#recovery-credential-rotation-and-disablerollback). A new container must not bypass the guard or reuse the old ID.
- **Public repository Q&A uses its own installation credential.** Pin MCP file bytes to the tree's blob SHA and recheck enrollment generation, App access and public visibility before each model continuation and message part. Preserve separate document and private-channel policies. See the [public retrieval contract](services/documentation-system/docs/API.md#public-repository-qa).
- **Verified GitHub identity is separate from legacy `github` identifiers.** Require a fresh successful connector linking status plus the matching directory identity before synchronization. Directory unlink must include the link generation so delayed deletes cannot clear a new link. Commit refresh uncertainty before provider calls; never retry a refresh after an interrupted rotation. Persona-based web linking is fake-only. GitHub identity migrations 014–016 follow the Google Groups migration 013. OAuth tokens and state live only in the connector-owned encrypted vault; never expose them as tools or put them in directory records. See [GitHub linking](services/connectors/docs/GITHUB-LINKING.md).

- **Pending GitHub team creation must not be retried blindly.** Directory reservations survive timeouts; recovery is read-only and matches the deterministic team marker. Only explicit definitive no-write failures make an unbound reservation retryable; never infer retryability from a timeout or missing error metadata. Deactivation never deletes a GitHub team. See [managed GitHub teams](services/team-tracking/docs/GITHUB-TEAMS.md).
- **`npm run dev:web` occupies port 8001 and 5433**, and needs Docker. Stop documentation-system first.
- **Q&A workers must stay isolated (`meeting`).** Use the injected `qna_runner`, not `asyncio.to_thread`: audio ingestion and `/stop` share the default executor, so slow Q&A can otherwise starve them and lose the audio tail. Admission capacity stays occupied until the actual worker finishes, including after request cancellation.
- **Completed meeting persistence is text-only.** `meeting` hands off before cleanup; documentation-system owns `meeting_records` and immutable canonical Google IDs. Use the connector OAuth writer for meeting content/ACL fetches. Never retry an ambiguous create blindly or rewrite an existing Doc body. Removal fences every known Google identity and purges all catalog aliases under the ingestion locks; ordinary ingest can leave `record.doc_id` unset. See [the persistence runbook](services/documentation-system/docs/DEPLOYMENT.md#meeting-record-persistence).
- **`meeting` is stateful.** One process must own a session end-to-end. Its sessions live in memory and a restart drops every in-flight meeting.
- **Discord PR testing uses one persistent `dev` slot.** Automatic Railway
  PR copies must skip gateway login and command registration. The selected PR
  runs the real gateway/voice code with a separate dev application; see
  [`docs/pr-previews.md`](docs/pr-previews.md). Keep its bot volume attached:
  it prevents overlapping gateway connections during Railway rollouts.
- **No `ffmpeg` binary is needed anywhere**, including `meeting` — PyAV bundles its own libraries and nothing shells out.
- **Never write a test that makes a real AWS, Google, or LLM call.** Every suite runs offline against fakes injected via `app.dependency_overrides`. Keep it that way.

## Where to look

| Question | Read |
|---|---|
| How do the services relate? | [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) |
| How do I run this locally? | [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) |
| What credentials do I need, and from whom? | [`docs/ACCESS.md`](docs/ACCESS.md) |
| How do I change service X? | `services/X/docs/CONTRIBUTING.md` |
| What does endpoint Y do? | `services/X/docs/API.md` |
| Why is X built this way? | `services/X/docs/ARCHITECTURE.md` |
| How do I deploy / what env vars? | `services/X/docs/DEPLOYMENT.md`, [`docs/RAILWAY-DEPLOYMENT.md`](docs/RAILWAY-DEPLOYMENT.md) |
| How is the platform organized? | [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) |
| What zone is this in, and who owns it? | [`docs/CODE-OWNERSHIP.md`](docs/CODE-OWNERSHIP.md) |
| How does `/record` work? | [`docs/MEETING-RECORDING.md`](docs/MEETING-RECORDING.md) |
| How do we release and update user documentation? | [`docs/RELEASING.md`](docs/RELEASING.md) |

## Documentation is part of the change

Repository docs serve developers and operators. Member/admin walkthroughs and
their graphics live in the separate [GitHub wiki](https://github.com/UTMIST/Misty/wiki).
Link users there from the README. Update implementation docs with the code;
prepare user-guide changes for publication with the corresponding release using
[`docs/RELEASING.md`](docs/RELEASING.md). Do not duplicate the wiki in this repo.

This repo's docs are unusually detailed and are expected to stay true. If your change makes a statement in a doc wrong, fix the doc in the same PR:

- New endpoint → the service's `docs/API.md`.
- New config setting → the README's config table **and** `.env.example`.
- New convention or trade-off → the service's `docs/ARCHITECTURE.md`.
- New scope, new CLI step, new deploy variable → the service's `docs/DEPLOYMENT.md` and [`docs/RAILWAY-DEPLOYMENT.md`](docs/RAILWAY-DEPLOYMENT.md).
- Anything an agent would get wrong → this file.

Don't restate what another doc already says — link to it. Repeated prose is what drifts.

Keep these documents living: describe current behavior, constraints and reproducible
procedures. Put dated audit findings, deployment observations, test results and
changed-file rationale in the PR or issue. When retiring a document, move any
still-useful guidance to its canonical reference and repair incoming links.
Dates in API examples, fixtures and historical membership queries are data, not
release-status claims; keep them when they explain the contract.
