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
management. Existing members/maintainers are preserved untouched. There are no
membership-write or permission-write operations in this change. Nested teams
(parent or child) and observed IdP-group mappings are rejected; an IdP-managed
team must not be adopted. An unavailable Enterprise team-sync feature can return
404, so owner review is required even when the API cannot report IdP mappings.
Outside collaborators are not converted to organization members or automatically
added to teams. Adoption does not enroll repositories or change Discord access.
Any future membership writer must independently recheck these restrictions and
explicitly approve its reconciliation policy before it is enabled.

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
Provider requests have timeouts and a 64 KiB response cap; there are no automatic
write retries. Keep the admin token outside logs and content-fetch tools.

Apply the revised directory migration 012 before enabling the routes. Disposable
preview databases that ran the earlier 012 need a fresh migration before testing. Upgrade, downgrade one
revision, and upgrade again on a disposable database with existing directory rows.
The GitHub App installation token needs organization **Members: write** for
both provisioning and inspection. Inspection checks IdP group mappings, and
GitHub requires write permission even for [that GET endpoint](https://docs.github.com/en/enterprise-cloud@latest/rest/teams/team-sync#fine-grained-access-tokens-for-list-idp-groups-for-a-team).
The deployment credential owner must rotate the installation token.
Disable by revoking the dedicated consumer/admin keys; existing GitHub teams
and membership are preserved. No production changes are made by these tests.
