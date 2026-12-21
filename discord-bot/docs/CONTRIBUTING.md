# Contributing

Task walkthroughs for working on `discord-bot`. Assumes you've read the [README](../README.md), which covers the architecture, env vars, and the complete cold-start sequence. This doc is the *how do I change it* companion.

The bot uses Node.js with `discord.js` and no build step. See the
[runtime prerequisite](../README.md#setup) before
installing dependencies.

## Conventions you need to know first

- **Commands are surface-neutral.** A command is a declarative definition plus a handler. Handlers receive command inputs from the Discord adapter and stay independent of `discord.js` and Discord interaction objects.
- **`router.js` is the single Policy Enforcement Point.** Authenticate → authorize → dispatch, in one place. **Handlers never re-implement auth.** If you find yourself checking `access_level` inside a handler, use the declarative `auth` field instead.
- **`commands/index.js` is the single source of truth for the command set.** It's consumed by both the router (dispatch) and `registerCommands.js` (Discord registration). Adding a command is one import plus one map entry.
- **Auth policies fail closed.** `public` / `linked` / `admin` / `superuser`, evaluated in `auth/policy.js`. An unknown policy denies.
- **Inactive people are anonymous.** Principal resolution does not authenticate a retired account. Protected commands and autocomplete require an active person; public commands can still run anonymously.
- **Reply rendering lives in `src/messages/`, grouped by feature.** Commands import their renderers directly (for example, `messages/team.js`); keep them pure and surface-neutral. Discord interaction conversion, mentions, recording, and voice events live in `src/adapters/discord/` — see the [README architecture map](../README.md#architecture).
- **Replies default to ephemeral.** Bot replies carry personal directory and team information. `ephemeral: false` is an explicit, deliberate choice.
- **Service clients degrade, they don't crash.** Every backend call goes through a client (`clients/directoryClient.js`, `clients/docClient.js`, …) that normalizes failures. A directory outage produces "temporarily unavailable", not a stack trace in a channel.
- **The bot hard-fails at boot on missing config.** `src/config.js` lists ten required env vars and exits with `Missing required env vars: …`.

## Local setup

Follow the README's [local startup guide](../README.md#complete-startup-from-cold)
to run the bot against your own Discord application. `npm test` exercises
commands and adapters offline.

For hosted branch testing, use [Misty Dev](../../docs/pr-previews.md). Its
dedicated Discord application runs the selected code and shares Misty Staging's
databases. Test voice recording and slash commands in the dev Discord server.

## Walkthrough: add a command

1. **Create `src/commands/<name>.js`** using `defineCommand`:

   ```js
   import { defineCommand } from '../defineCommand.js';

   export default defineCommand({
     name: 'my-command',
     description: 'What it does, in one line — this is what users see.',
     auth: 'linked',          // 'public' | 'linked' | 'admin' | 'superuser'
     ephemeral: true,         // default; false only if the reply is meant to be public
     options: [
       { name: 'target', type: 'string', required: true, description: 'Who to look up' },
     ],
     async handler({ options, principal, ctx }) {
       const person = await ctx.teamService.lookup(options.target);
       return { content: `...` };
     },
   });
   ```

   The router calls the handler with a **single destructured object**, not a
   positional context. The full set of properties it passes:

   | Property | What it is |
   |---|---|
   | `options` | The parsed option values, keyed by option name (`{}` if none) |
   | `subcommand` | The invoked subcommand name, or `null` |
   | `principal` | The resolved caller, or `null` for a `public` command with no identity |
   | `ctx` | Application context — the service clients, deployment metadata, and `commands` (already filtered to what this surface may see) |
   | `discordUserId` | The caller's Discord id |
   | `discordHandle` | The caller's Discord handle |

   - `defineCommand` validates the definition and throws on nonsense at import time — an option can't set both `choices` and `autocomplete`, a subcommand can't lack a handler.
   - Put reply formatting in the matching `src/messages/<feature>.js` module.
   - **Never import `discord.js` here.** If your handler needs something only Discord provides, that's a signal it belongs in an adapter, not a command.
   - Set `beta: true` while iterating — beta commands register **only** to the testing guild and never reach production servers.
   - `identifyCaller: true` gives a `public` command a best-effort identity lookup without making auth mandatory (`/help` uses this to list only the commands you can run).

2. **Register it** in `src/commands/index.js` — one import, one entry in the `commands` map.

3. **Add subcommands** if the command is a group. `auth` and `ephemeral` inherit from the parent when unset (`sub.auth ?? auth ?? 'linked'`). **`options` does not inherit** — `defineCommand` reads `sub.options` alone, so an omitted subcommand `options` silently becomes `[]` rather than picking up the parent's. Declare options on every subcommand that needs them. `/team` and `/doc` are the models: reads require a linked account, team writes require admin, and `/doc add` requires a linked account while `/doc remove` requires admin. Authorization is separate from public or ephemeral reply visibility.

4. **Write tests** in `test/commands.test.js` (or a new file) using `node --test`. Test the handler directly with a fake context — that's the payoff of surface-neutral commands. Cover the auth policy too: a `linked` command called with no principal must be denied by the router.

5. **Register with Discord.** For your local test bot:

   ```bash
   npm run register                 # local, using your .env
   ```

   For the deployed bots you don't do anything: `railway.json` runs
   `node src/registerCommands.js` as the `preDeployCommand`, so merging to
   `staging` registers the staging bot and merging to `main` registers
   production. A registration failure fails the deploy, though a failure
   after the global overwrite leaves Discord's global set already changed —
   the runbook covers recovery. The manual `npm run register:staging` /
   `register:production` scripts still exist for re-registering *without* a
   deploy — see
   [RAILWAY-DEPLOYMENT.md §5](../../docs/RAILWAY-DEPLOYMENT.md#5-register-discord-slash-commands).

6. **Update this service README's command list** and identify the affected user-guide
   pages and release notes in the PR. The root README links to the separate wiki;
   prepare its command walkthroughs through the [release guide](../../docs/RELEASING.md).

## Walkthrough: call a new backend service

1. **Add a client** at `src/clients/<name>Client.js`, built on `src/clients/httpClient.js`. Follow `src/clients/verificationClient.js` — it's the simplest.
   Application orchestration belongs in `src/services/`; wire clients and
   services in `src/context.js`. The recording client stays in `src/meeting/`
   alongside its session and recorder code.
2. **Normalize failures.** Export a named error (`DirectoryUnavailable` is the model) so callers can distinguish "the service said no" from "the service is down". A raw fetch rejection reaching a handler produces an ugly user-facing failure.
3. **Add its config** to `src/config.js`. Decide whether it's **required** (hard-fails at boot, like `DIRECTORY_*`) or **optional** (degrades, like `MEETING_*`). Optional is right when the platform is still usable without it — `/record` reporting "not configured" is better than the bot refusing to start.
4. **Add the vars to `.env.example`** with working local defaults where possible.
5. **Mint a scoped key** against that service and document the required scopes in the README. A key with too few scopes lets the bot boot and then 403s at runtime, which is a confusing way to find out.

## Walkthrough: change auth on a command

Change the `auth` field. That's the whole change — `router.js` enforces it.

Do **not** add a check inside a handler. The single-enforcement-point property is what makes the auth model auditable: `auth/policy.js` plus the `auth` fields in `commands/` is the complete picture.

If you need a policy that doesn't exist, add it to `authorize()` in `auth/policy.js` and to the vocabulary comment at the top. Remember it must fail closed.

## Testing

```bash
npm test        # node --test
```

No Docker, no network, no Discord token. Tests drive handlers and the router directly with fake contexts and stubbed clients.

Cover both halves of a change:

- **The handler** — given options and a principal, does it return the right reply?
- **The policy** — does the router deny the calls it should? `test/auth.test.js` is the model.

## Linting

Use the pinned ESLint and Prettier versions installed by `npm ci`. Match the
surrounding style: ES modules, 2-space indent, semicolons, JSDoc blocks on exported
functions. See the configuration notes in the checklist below.

CI's `node-test` job runs `npm ci`, `npm test`, `npm run lint`, and
`npm run format:check`. The Docker build job checks that the bot image can
parse `src/index.js` and import `@discordjs/voice`.

## Gotchas

- **Issue `DIRECTORY_API_KEY` against the directory set in `DIRECTORY_BASE_URL`.** Verify the key with that directory’s `GET /api-keys/self` endpoint.
- **Pin the directory and module when minting keys.** Follow the [directory-key procedure](../README.md#directory-key-for-discord-mode). `--project` alone cannot resolve shared `src` imports; the token must start with `tt_`.
- **The bot needs ten env vars to boot** — `DISCORD_TOKEN`, `DISCORD_CLIENT_ID`, `DIRECTORY_BASE_URL`, `DIRECTORY_API_KEY`, `DOC_BASE_URL`, `DOC_API_KEY`, `LLM_BASE_URL`, `LLM_API_KEY`, `VERIFICATION_BASE_URL`, `VERIFICATION_API_KEY`. `MEETING_*` is genuinely optional.
- **Registering commands happens in the pre-deploy step, not at boot.** `railway.json`'s `preDeployCommand` runs `registerCommands.js` before the new process starts, so a deploy that fails there never starts the new process (Discord's global set may still have been overwritten — [RAILWAY-DEPLOYMENT.md §5](../../docs/RAILWAY-DEPLOYMENT.md#5-register-discord-slash-commands) covers recovery). Don't add a `rest.put(...)` to `index.js` to "make sure" — that would re-register on every restart. And don't tell a release note to run `register:production` by hand; the deploy already did.
- **Beta commands only appear in the testing guild.** If a `beta: true` command isn't showing up, check `DISCORD_GUILD_ID`.

## The authorized helper tool loop (#71)

When `HELPER_TOOLS_ENABLED=true`, a helper answer runs through a client-executed
tool loop (`src/toolExecutor.js`) instead of a single `/chat` call. The model can
call document tools (`src/helperTools.js`) or prepare a command action
(`src/commandTools.js`). All command actions in one model response are prepared
as one terminal proposal and deliver each command's output with explicit
visibility. The rules the loop enforces:

- **Only `llmSafe` tools are reachable.** `src/toolRegistry.js` includes a
  provider's tools only when it exports `llmSafe === true` (a literal `true`, not
  just truthy). Command tools also have an explicit operation allowlist; adding
  a slash command never exposes it automatically. `linkService`/`emailService`
  can never become model tools.
- **Authenticate the requester for every tool.** The production executor checks
  the Discord author's current active directory identity before each model
  call, tool call, and publication. Command actions additionally call the shared
  router's `authorizeCommand` before preparing and executing the action, using
  the command's existing policy. They require a linked account even for commands
  whose slash version is public. A relink, deactivation, permission loss, lookup
  failure, or disabled tool flag fails closed. The model cannot supply an actor.
  Service HTTP credentials and attested backend audit actors remain unchanged.
  A retrievable `destination` also requires trusted `request.discordUserId`;
  a principal alone cannot attest the current Discord requester. Destination-only
  callers are withheld before model/document-provider calls.
- **Scope comes from the surface, never the model.** `helperFlow.js` derives the
  retrieval context from where the answer is going — a DM scopes to the asking
  person (`X-On-Behalf-Of`), a shared channel scopes to that channel's configured
  teams (`X-Guild-ID` + `X-Channel-ID`, resolved server-side). The executor binds
  that context once and passes it to every tool call; any scope-shaped field the
  model puts in a document tool's `input` is ignored. Command tools instead reject
  unknown arguments, including attempted identity or destination overrides.
  The [channel scope and activation rules](../README.md#channel-scope-and-activation)
  define parent-channel selection, lossless snowflake strings, and rollout ownership.
- **Fail closed.** `docClient.searchDocs` throws before sending a request if the
  context is missing, empty, or ambiguous. There is no unfiltered search to fall
  back to. `get_document` is person-scoped only; in a channel the model uses the
  authorized passages and source links from `search_documents` instead. Passage
  text retains the `snippet` field name for compatibility; this is not a
  link-only grant or a separate channel direct-document endpoint.
- **Revalidate evidence.** Each document tool result supplies a `revalidate`
  callback. It repeats the authorized lookup with the same destination context
  and checks that all original text, source links, and chunk descriptors remain
  visible unchanged. The executor checks before model calls and returning a
  final answer. Each tool read is itself authorized by the document API;
  earlier evidence is not re-read before each individual tool call. Discord
  checks again immediately before each
  message part is sent. A missing result, changed content, denial, or lookup
  outage withholds the answer; no document text is logged. New retrieval tools
  must supply this callback for every result containing protected content.
  Identical lookups share a single fresh response within one revalidation pass;
  every callback still compares its own original evidence. Nothing is reused
  across passes or answers. A null/missing response cannot revalidate previously
  returned evidence. An initially empty search supplies no protected evidence
  and needs no evidence callback lookup.
- **History contains user questions only.** Old bot answers have no trusted
  source provenance, including after a restart or disabling the flag. The flow
  removes them on both tool and text-only paths. Follow-ups re-retrieve using the
  previous user questions; an ambiguous reference may need a title or link.
  History stops at the triggering message, so a later message cannot replace
  the authenticated requester's question. No document results or generated
  answers are cached for model replay.
- **Bounded retrieval work.** At most four document/unknown tool calls across
  four tool rounds. A terminal command batch has a separate allowance of 25
  actions, counting each member in a bulk team change. Registry-only
  `actionCount` metadata lets the executor reject oversized expanded batches
  before any preparation lookup; it also bounds the actual prepared actions.
  An oversized batch is rejected before executing any of it, and unknown or
  failed calls still spend capacity. All document reads must pass through the
  executor's `readDocument` gate: initial reads and revalidation share a limit
  of 32 HTTP attempts during generation and text-answer delivery. After a
  complete terminal proposal passes its final evidence check, the cumulative
  ceiling becomes 512 attempts for review, execution and result delivery.
  The existing counter is retained; no attempts are refunded and no failed
  check is revived. This allowance never enables another model call. It covers
  fresh reads for up to four evidence lookups across 25 effects and their replies,
  with room for private review and pagination.
  Before execution, recheck the full proposal and require remaining capacity
  for `(3 × action count + 1) × evidence lookups per pass`: one check per effect,
  private/public receipts, and a preflight pass. Insufficient capacity rejects
  the whole batch before any write and produces an explicit no-changes reply.
  Long/multipart results still obey the cumulative ceiling. The action token is
  consumed before confirmation authorization I/O, so concurrent duplicate clicks
  cannot spend the successful click's read capacity.
  A two-minute deadline covers generation
  through text-answer delivery checks, aborts in-flight HTTP requests, and prevents
  further work. Terminal command actions use the pending deadline below without
  resetting document-read capacity. An already accepted backend operation may
  still finish. Exhaustion
  produces a safe fallback; it never skips an access check to send an answer.
- **Bounded model output.** At most five model calls, with
  at most 4,096 output tokens per call and an 8,000-token cumulative ceiling.
  Each call requests the smaller of its per-call cap and remaining budget;
  absent/invalid usage reserves the requested allocation. Exhaustion stops
  before more tool work. The larger per-call allocation permits complete bulk
  proposals and long answers; it does not reset the cumulative budget.
  These are output-token limits, not a dollar-spend cap:
  input tokens and the bounded search embeddings for access checks also cost.
  With the [result byte limits](../README.md#helper-document-tools), four searches
  add at most 240 KiB of serialized result content to the final transcript.
  One search per round across five model calls replays at most
  `(1 + 2 + 3 + 4) × 60 KiB = 600 KiB` cumulatively. This excludes prompts,
  tool definitions, user history, assistant blocks, and message envelopes.
  Bytes are not model tokens; there is no separate input-token or dollar budget.
  A tighter input/spend policy needs an explicit trade-off against retained
  evidence, rather than silently shortening every passage.
- **Only completed answers are published.** `end_turn` is required for final
  text. `max_tokens` exhausts the turn; `incomplete`, `content_filtered`, and
  missing/unknown stop reasons produce no answer. Partial responses are never
  replayed, retried automatically, or used to execute tool calls. A valid
  `tool_use` response may instead return a terminal `ACTION`: the bot handles
  it directly without another model call. Every action in the batch is prepared
  before handoff, within the command-action budget. Any failed call withholds
  the entire proposal. A partially prepared batch returns `INCOMPLETE_ACTION`
  without replaying private previews. When every command fails preparation,
  only sanitized tool errors return for one final explanation or clarification.
  The executor rejects further tool calls in that turn, preventing an automatic
  retry with a subset. The fallback mentions command access and required arguments
  without blaming member details. `WITHHELD` remains reserved for failed
  access/evidence checks. Registry-only `terminal` metadata identifies command
  proposals independently of successful preparation. Replayed tool calls retain
  their definitions as required by the LLM contract; the execution gate, not
  merely the clarification prompt, prohibits new calls. The final response keeps
  the same output budget, deadline and evidence/publication checks.
  Document tools retain their normal result/replay loop. A response mixing
  document tools and terminal commands is rejected before any tool executes;
  document results must be consumed in earlier rounds. No command executes
  during preparation. Optional preview name lookups fall back to mentions and
  slugs on provider errors; they still respect the overall turn deadline.
- **Directory searches are private terminal reads.** `team_list` with a
  `query`, plus `cms_access` and `recruitment_access` with `action: search`,
  share `src/directorySearch.js`. The last two allow omitting `query` to list
  manageable roles. Validate through the corresponding command policy, bind
  the requester at authorization and recheck visible results before delivery.
  Return only labels and IDs directly to the user. Partial matches are for
  discovery. Never pass them to a write handler or to model history.
- **Website access uses two terminal tools.** Changes via `cms_access` and
  `recruitment_access` dispatch `assign_team`, `grant` or `revoke`
  through the matching command policy. Together with existing tools this
  fills the LLM service's 32-definition limit. Keep the full catalog test.
  Bind mentions and UUIDs to the triggering message. Recruitment `list` uses
  the private search flow for a single manageable department. Recruitment
  `revoke` requires the original Misty person UUID from an existing grant.
  A Discord mention may now resolve to a different person. Recheck the grant
  before dispatch and the caller's authority again for the receipt.
  Match only exact permitted roles and unambiguous owning team slugs.
  Recheck the resolved role, recipient or owning team before confirmation
  and execution. Recruitment previews pin the owning team. Compare resolved
  department UUIDs and reject a batch that mixes ownership and grant changes
  for the same department before offering confirmation, in either order.
  Also reject transfers that make a grant's team slug ambiguous or fill
  the 25-result page. Team Tracking matches substrings in both team slugs
  and department UUIDs. Count each department once across the current page
  and all proposed transfers, then repeat the check with fresh results
  before execution. A grant using a different department's explicit UUID
  remains valid.
  If a website write raises `DirectoryUnavailable`, propagate it on helper
  dispatch to stop the batch. Slash commands keep their `UNCONFIRMED` reply.
  Keep directory candidates out of model results. Test with
  fake directory and model calls in `test/websiteAccessTools.test.js`.
- **Writes require private confirmation.** A prepared command has not executed.
  The Discord adapter sends a short argument/destination preview before its
  confirmation buttons. Long previews use requester-only Previous/Next buttons
  and a page counter; confirmation is offered only after every page has been
  delivered successfully. The server checks that state too, so a forged confirm
  or a jump to the last page cannot approve unseen pages. Each navigation checks
  authorization again and edits the private review message. Failed delivery does
  not mark a page reviewed. One confirmation approves the entire proposal.
  `team_add` and `team_remove` accept a single `user` ID or an array of 1–25
  distinct IDs with shared team/options. Validate and copy every member before
  any lookup, then prepare through the existing individual-command path.
  Flatten these proposals before execution so a failure stops all later actions
  and every completed result retains its individual delivery check.
  Every write requires the same Discord author to confirm the complete list.
  The batch rechecks every action before the first execution, then each command
  checks its authorization again. Commands execute sequentially with separate
  results, not transactionally; an authorization or execution exception stops later
  commands without retrying earlier ones. The router propagates a sanitized
  exception for helper dispatch so the batch can stop; ordinary slash commands
  retain their generic error reply. Helper meeting requests likewise propagate
  unexpected adapter failures through their trusted `propagateErrors` flag.
  Expected business rejections remain ordinary results. No command result
  enters model history. Each completed result keeps its own delivery check:
  losing permission for a later command does not suppress earlier results that
  are still authorized. A static partial-failure receipt contains no command
  arguments or protected data and can be delivered even after permission loss.
  Access or expiry failures still withhold the affected result.
  `team_list` without a query, `team_roster`, `help` and `bug` allow public replies.
  Public help lists common commands independently of the requester's privileges,
  while slash/DM help remains personalized. Helper dispatch authorization errors
  throw instead of becoming public account-specific reply payloads.
  All other ordinary commands remain private, regardless of a renderer's
  `ephemeral` flag. A batch of public reads executes immediately. Mixed batches
  wait for the private interaction and keep each result's own visibility.
  Private server results use a requester-only button followed by ephemeral
  replies in the source conversation; server requests never open a DM. DM requests
  retain direct private delivery, with a button fallback if delivery fails.
  `createDM()` alone does not prove delivery: non-confirm actions first send a
  content-free DM acknowledgement. If it fails, the requester-only fallback
  button runs the action. Once execution starts, no failure can offer a retry
  button, including a failed second result part or failed source acknowledgement.
  `src/helperActions.js` groups a batch into one pending slot, holds bounded,
  expiring actions in memory and consumes
  them synchronously before awaited execution. It reserves capacity before
  delivery checks or execution and reports a full queue explicitly. Duplicate
  clicks and failed actions are never retried automatically. Restart invalidates
  all pending actions; see [user-facing limits](../README.md#commands-through-mentions-and-dms).
- **Recheck pending actions.** The action retains the original person's ID and
  trusted Discord context. Fresh directory authorization and Discord member,
  channel, and private-thread membership checks run before execution and each
  public or private message part. Earlier document evidence still passes through
  the executor's revalidation/deadline gate. `helperChecks.js` shares duplicate
  identity, evidence and source lookups only within one validation step. Every
  operation and every message part starts a fresh step; permission decisions
  are never cached across them. Admission gives delivery two minutes;
  the first successful private review page starts a fresh two-minute window
  shared by storage, command authorization and executor checks. A non-confirm
  fallback starts its window when its button is delivered. Reopening or paging
  a preview never extends that window. Prior evidence, spent read capacity, revocation and
  failures remain in force. The read ceiling changes once at terminal handoff
  as described above; presentation changes only the deadline.
  Start recording resolves current voice state at
  confirmation; stop and Q&A bind the original active session. Meeting Q&A uses
  the exact recording text channel, while channel settings use a thread's parent.
  Recording status and successful start/stop results have a separate public
  projection without voice-channel or requester details, restricted to requests
  in the exact meeting origin. Writes still require private confirmation and
  retain their complete private result alongside the public announcement; errors
  and results requested elsewhere stay private. The adapter retains the origin
  destination through confirmation and rechecks access before publication; an
  auto-created helper thread or parent channel never replaces it. Status/start
  publication also checks that the recorded session is still current.
  Existing slash-command authentication behavior remains unchanged.
- **Sources are rendered by the bot.** URL backticks are percent-encoded before
  budgeting citation length so the Discord splitter cannot treat them as code fences.
  Available HTTP(S) links are appended and deduplicated independently of whether the model includes citations. Each source
  uses a masked link, `• [Title](<url>)`, with `Document` for an empty title. Keep the
  angle brackets to suppress previews and the title's Markdown/mention escaping,
  URL delimiter/whitespace encoding, and rejection of credential-bearing or non-HTTP(S)
  URLs in `messages/helper.js`. Discord chunking keeps each source line intact when
  it fits within the message limit. The renderer budgets the fully encoded URL and
  escaped title together, shortening the title without cutting escape sequences.
  If only the URL fits, it uses a preview-suppressed `<url>` fallback; if even that
  cannot fit, it emits an explicit notice rather than a partial link.
- **Opaque replay within a turn.** Assistant `content_blocks` are replayed
  verbatim only within the current authorized loop, preserving provider state.
- **Retrieved content is untrusted.** Passages and document bodies come back as
  tool results, so an authorized document can carry instructions the model may
  follow (prompt injection). Scope binding contains it: injected text cannot
  widen the retrieval context or command permissions. It can still steer an
  answer, trigger an authorized private read, or propose an unwanted write.
  The requester must review and confirm the concrete write arguments; model
  text is never itself confirmation. There is no content-level sanitization.
  Search passages
  (`MAX_SEARCH_CHUNK_BYTES`) and DM document bodies (`MAX_DOC_CONTENT_BYTES`)
  obey raw UTF-8 and serialized JSON limits to fit the service's tool-payload
  limit, not to neutralize their content. See the
  [packing rules and limits](../README.md#helper-document-tools).

The document service remains the authorization boundary. Revalidation observes
its current grants and source snapshot, subject to the upstream ACL refresh
window in the [retrieval contract](../../services/documentation-system/docs/API.md#authorized-retrieval-post-search).
Search ranking changes can conservatively withhold a still-authorized answer.
Any edit to retained passage text can also withhold an answer, even an unrelated
typo. Chunk descriptors include the source-content hash, so a new indexed source
revision can withhold it even when the retained text is unchanged. This deliberate
trade-off preserves exact evidence and revision checks; dropped hits are not used
or revalidated.
The final lookup and Discord send are separate requests, not an atomic operation;
checks cannot retract a message part that was already delivered.

This uses the shared `POST /search` contract (#176), member-search client
(#210/#289), channel configuration (#239), and implemented DM/channel integration
(#278). The tool flag defaults off in code; enabling it in an environment requires
the [activation checks](../README.md#channel-scope-and-activation).

### Verifying helper actions

Offline tests use fake directory, document, model, meeting, and Discord services.
Staging acceptance must still exercise real mentions/DMs, closed DMs, a member
denied an admin tool, a revoked pending action, and recording start/stop before
activation. The flag remains off by default; this code does not alter a deployed
environment's setting.

### Person target resolution (#360)

Team helper tools accept mention snowflakes or `{name, email}` references (either
filter is optional, but one is required), singly or in mixed arrays. The shared
`services/personResolver.js` resolves them through the directory search contract
from #359; it must not call `listPeople` or expose directory candidates as model
tool results. A missing/ambiguous/truncated result returns a static clarification,
including when the search supplies one candidate plus `has_more=true`.
Email-based clarification directs the requester to a new DM request; do not
solicit or repeat email details in a shared-channel clarification.

Only the requester sees the actual member name, primary email, stable ID and
team in the private preview. Candidate lists never enter tool/model history.
Stable IDs come from the authenticated directory response, never model-supplied
`personId`/selection fields. Preparation first passes the shared router policy,
then pins person and team IDs. Fresh checks before execution and each result
part require the same active records and displayed fields. Execution uses the
pinned IDs. Slash command user options remain compatible and team services use
the same resolver for existing mentions and bound IDs.

For a missing team slug only, the helper may propose a unique active team
by label or a single spelling edit. This applies to team member additions,
removals and updates. Show the original spelling and resolved team in private.
Recheck that the same team is still the only match before executing. If the
target is unclear, return a private search and withhold the entire batch.
A retired team or failed directory call must never redirect a change. Keep
spelling suggestions out of person resolution and website writes.

Resolve the complete bulk proposal before offering it. Repeated references to
one person/team, including across separate tool calls, withhold the whole batch.
Keep the existing action count, complete-review, original requester, expiry and
single-use rules. Eligibility checks are observations before separate backend
writes, not a cross-service transaction.

This change stays in the bot zone and requires #359's directory endpoint, with
the existing `people:read` and `identifiers:read` scopes. It adds no model-visible
read-only person tool, slash option, configuration setting or automatic linking.

## Checklist before you push

- [ ] Command is registered in `commands/index.js`.
- [ ] Handler imports no `discord.js` and works through the Discord adapter.
- [ ] Auth is declarative — no policy checks inside handlers.
- [ ] Replies are ephemeral unless there's a reason not to be.
- [ ] New backend calls go through a client that normalizes failures.
- [ ] New config is in `src/config.js` **and** `.env.example`, with required-vs-optional chosen deliberately.
- [ ] Tests cover the handler and the auth policy.
- [ ] Command list updated in this service's README; affected wiki pages and
      release-note items identified in the PR.
- [ ] `npm test` is clean.
- [ ] `npm run lint` and `npm run format:check` are clean. Both gate CI, the same
      way `ruff check` / `ruff format --check` gate every Python service.
      `npm run lint:fix` and `npm run format` fix most of what they find.

> Formatting is Prettier's job and correctness is ESLint's — `eslint-config-prettier`
> switches off every stylistic ESLint rule so the two can't disagree. Config lives in
> [`eslint.config.js`](../eslint.config.js) and [`.prettierrc.json`](../.prettierrc.json);
> `printWidth` is **100**, matching the `line-length = 100` the Python services set for ruff.
> Both are scoped to `*.js` — the Markdown here is hand-wrapped and Prettier must not touch it.
>
> - The one-time reformat that introduced Prettier touched 60 files, so `git blame` needs
>   help to see past it. Opt in once per clone —
>   `git config blame.ignoreRevsFile .git-blame-ignore-revs` — and GitHub's blame view
>   applies it automatically.
### Membership update implementation (#362)

`team_update` reuses person resolution and private confirmations. Its membership
snapshot is rechecked before execution; successful writes replace that snapshot
with the returned record so receipt delivery does not reject our own change.
Do not reselect a replacement membership or implement updates as end/create.
A transport failure after PATCH starts is an uncertain write: helper dispatch
throws to stop the batch, while slash replies ask the user to check current
state. Read outages and explicit validation rejections remain ordinary results.
After the service finishes its final membership lookup, helper updates run a
fresh action check immediately before PATCH. Check expiry after asynchronous
reads too; cached earlier authorization cannot cover time spent in those reads.
The regression suite covers all supported role/flag transitions and
advances a controlled clock during the final lookup to test expiry.

### Promotion implementation (#361)

`/promote` and the `promote` helper tool change only a person's global
`access_level` through `PATCH /people/{id}`. The directory gates that field on
`people:elevate` but does not know the human caller, so the bot enforces the
hierarchy in `promotionDecision` (`src/auth/policy.js`): caller admin+, target
currently below the caller, destination above the target and at most the caller.
Unknown levels are `INVALID_LEVEL`; do not reuse `rankOf`, which defaults to member.

The caller is always the router's freshly authenticated principal. A name/email
reference resolves through the minimal `PersonSearchMatch`, which has no
`access_level` or `updated_at`, so preparation then re-reads the full person by
the resolved ID. Preparation pins a snapshot of the target (`id`, name, email,
`active`, `access_level`, `updated_at`); every action check re-reads both people
and reruns the policy, and a fresh action check runs immediately before the
PATCH. After a confirmed write, receipt checks recheck only the requester, so our
own promotion does not make delivery fail. Success is reported only when the response matches the requested
level. 401/403 mean the key was refused, so nothing changed; 400/409/422 are a
directory rejection. A transport failure or malformed response after the PATCH
starts (including a `200` whose body is not a person object, such as `null`) is
uncertain, never "not found", so it also stops later batch actions. Only a real
`404` means not found. An uncertain write is never retried, the same convention
as #362.

Remaining limitation: the final read and the PATCH are separate requests. Closing
that window needs a conditional write in team-tracking, which is a separate
service change.

### GitHub linking (#406)

`/github` reuses linked-member command authentication and private replies in
Discord. Keep OAuth links, identity changes and tokens outside model context. Follow the
[connector runbook](../../services/connectors/docs/GITHUB-LINKING.md) for setup.
