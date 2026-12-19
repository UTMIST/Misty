# Managed GitHub teams

Team-tracking owns durable, audited mappings. Connectors owns GitHub reads and
creation with a separate administrative credential. Human administrators invoke
these operations through appropriately restricted service keys; they are not
registered as model tools. Ordinary `teams:write` cannot manage these mappings.

## HTTP contract

All bodies forbid unknown fields. Every operation requires `X-API-Key`.

| Service / method | Path | Scope | Result |
|---|---|---|---|
| Directory GET | `/teams/{uuid}/github-team` | `github-teams:read` | Mapping status (revalidates active IDs), 404 if absent |
| Directory POST | same | `github-teams:manage` | Inspect then reserve for adoption, or reserve then provision. 409 for conflicts. |
| Directory POST | same + `/reconcile` | `github-teams:manage` | Read provider state; refresh display names or recover pending creation |
| Directory DELETE | same | `github-teams:manage` | Soft-disable, increment version; never delete the GitHub team |
| Connectors GET | `/github/teams/{github_id}?organization_id=<id>` | `github-teams:read` | Stable organization/team ID and current name/slug |
| Connectors POST | `/github/teams` | `github-teams:manage` | Provision/reconcile the exact Misty UUID |

Adopt: `{"mode":"adopt","github_team_id":123,"adoption_reviewed":true}`.
Provision: `{"mode":"provision"}`. The directory sends `misty_team_id`,
`organization_id`, `attempt_id` and `reconcile_only` to the connector. Inspection
also sends the mapping's stored organization ID. An optional connector
`recovery_team_id` is valid only with `reconcile_only:true`. The connector checks this ID
against its configuration before making any GitHub request.

Stable IDs determine uniqueness, including for retained inactive mappings.
Active reads check the team, child teams, and IdP mappings by stable IDs and
refresh display metadata. They recheck directory retirement after inspection.
A GitHub
404 can mean lost visibility, so it blocks the read or reconciliation without
changing the mapping. A later successful check can verify the same ID again.
Downstream authorization must freshly check the mapping and repository grants
before disclosure.

Retiring the directory team or explicitly disabling its mapping is permanent.
If the original creation attempt returns after retirement, its GitHub ID is
recorded on the inactive mapping and stays reserved. Read-only recovery can
record that ID if the original response was lost.

## Explicit adoption policy

Before setting `adoption_reviewed:true`, an organization owner must review the
actual GitHub team's members, maintainers, nesting, repository grants and IdP
management. Adoption leaves existing membership untouched and creates a
read-only mapping. Nested teams
(parent or child) and observed IdP-group mappings are rejected; an IdP-managed
team must not be adopted. An unavailable Enterprise team-sync feature can return
404, so owner review is required even when the API cannot report IdP mappings.
Outside collaborators are not converted to organization members or automatically
added to teams. Adoption does not enroll repositories or change Discord access.
Membership synchronization requires its own reviewed preview and explicit
enablement. The writer rechecks team eligibility during every run.

## Uncertain operations and recovery

For provisioning, the directory reserves a `pending` row before calling GitHub. A
second POST cannot create again while an operation remains pending. Provision
uses the stable `misty-<uuid hex>` name and writes a new reservation-specific
UUID into the GitHub team's description. Initial provision rejects every
existing team at that name. Use reviewed adoption for pre-existing teams.
After a lost response, read-only reconciliation verifies the exact marker on
the numeric team before binding it. If the generated slug no longer finds the
team, an operator can submit its numeric GitHub ID as the `github_team_id`
query parameter to `POST /teams/{uuid}/github-team/reconcile`. This works only
before a GitHub ID is recorded. The connector still requires an exact match
for the original reservation marker. Recovery never sends a second create.
If no matching team can be found, keep the reservation pending and inspect
GitHub activity. Reservations from older previews without an attempt ID cannot
be reconciled automatically. Adoption inspects the candidate’s organization,
numeric ID, and eligibility before reserving it. A rejected inspection leaves
the mapping untouched so an administrator can submit a corrected ID.

A definitive no-write failure releases the unbound reservation to `retryable`.
This includes a name collision, a configured organization mismatch before
creation, and the connector's explicit missing-key or missing-scope response.
A later provision claims the row with a fresh attempt UUID and preserves creation
audit fields. The directory can correct the organization ID only while reclaiming
an unbound, retryable row. An administrator can also claim a retryable row
through explicit adoption. A late response cannot release or bind a newer
attempt. Transport failures, malformed responses, and ambiguous writes keep
the reservation pending.

Provider errors are static codes without vendor bodies.
Provider requests have timeouts and a 64 KiB response cap, except for
[membership roster pages](../../connectors/docs/API.md#managed-github-team-membership).
Writes have no automatic retries. Keep the admin token outside logs and content-fetch tools.

Apply the revised directory migration 012 before enabling the routes. Disposable
preview databases that ran the earlier 012 need a fresh migration before testing. Upgrade, downgrade one
revision, and upgrade again on a disposable database with existing directory rows.
The GitHub App installation token needs organization **Members: write** for
both provisioning and inspection. Inspection checks IdP group mappings, and
GitHub requires write permission even for [that GET endpoint](https://docs.github.com/en/enterprise-cloud@latest/rest/teams/team-sync#fine-grained-access-tokens-for-list-idp-groups-for-a-team).
The deployment credential owner must rotate the installation token.
Disable by revoking the dedicated consumer/admin keys; existing GitHub teams
and membership are preserved. No production changes are made by these tests.

## Membership preview and managed writes

Use these routes under `/teams/{uuid}/github-team/memberships`. Use the Misty
team UUID and authenticate every request with `X-API-Key`.

| Method and suffix | Scope | Result |
|---|---|---|
| GET | `github-memberships:read` | Effective enablement, last attempt, last success, and most recent reconciliation report |
| GET `/preview` | `github-memberships:read` | Adds, removals, unchanged and protected members with roles, pending invitations, unresolved directory people, and an approval plan when complete |
| POST `/enable` | `github-memberships:manage` | Enable scheduled reconciliation using `{"plan":"<preview.plan>","protected_github_ids":[]}`. Uses current state and performs zero GitHub membership writes. |
| POST `/pause` | `github-memberships:manage` | Disable writes and invalidate older approval plans. An active reconciliation returns `409 sync_busy`; retry after the run ends. |
| GET `/authorization/{person_id}` | `github-memberships:authorize` | Current local eligibility for a Misty-derived GitHub team grant |

The preview and authorization responses use `Cache-Control: no-store`. An
incomplete preview returns `complete:false`, a static `error` code and no plan or
action lists. The approval plan binds the mapping version, control version,
current directory roster and verified generations, GitHub roster and roles,
pending invitations, the proposed protected IDs, and applicable organization
membership. The approval plan expires five minutes after it is issued.
Changed evidence returns `409 stale_plan` during enablement. If the evidence
changes before the first confirmed write, reconciliation pauses the team with
`reviewed_plan_changed`. This includes losing a current GitHub link or active
organization membership during an addition's preflight checks. Read a fresh
preview and enable it again. After the first confirmed write, these member
failures are recorded and reconciliation continues with the remaining changes.
Before confirming the first write, the runner checks the remaining additions,
links, organization eligibility and provider roster again. Only the expected
change may differ from the approved preview. Runs with no changes leave the
approval in place.

Enablement stores the approved addition IDs until the first confirmed write
or a pause. From the initial observation through confirmation and recovery,
a definitive loss of link or organization eligibility for an approved addition
pauses the team immediately. If the runner stops during its first write,
it retains the expected result alongside the approval. A timeout or rate limit
alone keeps the approval for the next pass. On restart the runner can retry
an unchanged plan or continue after confirming that only the expected change
occurred. Other changes, including a GitHub team rename, pause the team for
a new review. The runner checks the directory and GitHub rosters before
link and eligibility calls, so a later rate limit cannot hide unrelated drift.
Approvals awaiting their first confirmed write that lack a separate roster
fingerprint pause for fresh review. A definitive
`stale_roster` or `directory_changed` conflict during preflight or confirmation
also triggers this pause. Reversing an observed change does not lift it.

Add one `protected_github_ids` query parameter per numeric account ID to preview
preserving manually managed ordinary members. Send the same IDs with the plan
to `/enable`. Enabled teams default to their approved protected IDs in previews.
When re-enabling a paused team, include the IDs again to keep those protections.

### Reconciliation policy

- Desired membership comes from current directory memberships on active teams
  with active people. A GitHub account must have a verified directory identity
  and a fresh connector status for the same numeric account and link
  generation. The runner checks that link again before each addition.
  A rejected Discord binding marks that person as `link_not_current`.
  Connector outages still block the whole preview. When an active
  member still has a directory identity during relinking, its matching
  provider account is protected until the link resolves or is removed.
- Adds use the ordinary GitHub `member` role and require current membership in
  the GitHub organization. Outside collaborators and pending organization
  members are ineligible. Organization owners appear as unresolved with
  `organization_owner` and require manual review because they would join as
  maintainers. Misty team administrators receive no automatic
  GitHub role elevation.
- The reviewed policy preserves all maintainers, operator-protected accounts,
  and pending invitations. The preview reports the reason for each protected
  member. Other ordinary GitHub team members outside the desired roster are
  candidates for removal, including manual additions and members who unlink.
  An invitation with no GitHub login is reported by invitation ID and role.
  Invitations are excluded from active membership.
- All changes target the mapped team by stable organization and team IDs.
  Organization membership, repository permissions, and membership in other
  teams are untouched. A mapping deactivation or team retirement stops
  reconciliation and invalidates local eligibility. It preserves the remote
  team and its memberships for the GitHub owner to review.
- An incomplete, inconsistent, nested, or IdP-managed provider roster cannot
  authorize writes. Connectors compares the current complete provider
  revision before each mutation, checks the target account and role, and
  performs a single GitHub write. Team-tracking rechecks live directory state
  before each call and confirms the expected result before processing more
  changes. GitHub's API has no conditional membership mutation. Changes
  concurrent with a request already in flight are checked on its return and
  are reconciled from a fresh observation on the next run.
- Scheduled runs resume after the last attempted change so repeated member
  rejections cannot prevent later changes from getting a turn.

The authorization route checks current local state and verifies the link
before returning the numeric IDs, mapping version and link generation. Ended
membership, inactive person, retired team or mapping, and unlink deny the
local path immediately. A GitHub removal outage cannot carry local eligibility
forward. Consumers must call this endpoint for each authorization decision
alongside fresh GitHub membership and repository-grant checks. The response
does not establish private-repository access. Private grants and Discord
channel access are tracked by [#409](https://github.com/UTMIST/Misty/issues/409).

See [deployment and recovery](DEPLOYMENT.md#github-team-membership-sync) for the
scheduled runner, status interpretation, and staging exercise.
