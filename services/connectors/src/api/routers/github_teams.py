from fastapi import APIRouter, Depends, HTTPException, Path, Query

from contracts.github_teams import (
    GitHubTeam,
    GitHubTeamError,
    GitHubTeams,
    ProvisionTeam,
    GitHubTeamMemberships,
    TeamMembershipSnapshot,
    TeamMembershipAccount,
    TeamMembershipChange,
)
from platform_auth import AuthedKey
from src.api.auth import require_scope
from src.api.deps import get_github_memberships, get_github_teams

router = APIRouter(prefix="/github/teams", tags=["github-teams"])


def _call(fn):
    try:
        return fn()
    except GitHubTeamError as e:
        code = 503 if e.code == "not_configured" else 502
        if e.code == "rate_limited":
            code = 429
        if e.code == "not_found":
            code = 404
        if e.code in (
            "organization_mismatch",
            "nested_team_unsupported",
            "idp_managed_team_unsupported",
            "name_conflict",
            "stale_roster",
            "organization_membership_required",
            "organization_owner",
        ):
            code = 409
        raise HTTPException(
            code, detail={"code": e.code, "uncertain": e.uncertain, "retryable": e.retryable}
        ) from None


@router.get("/{team_id}", response_model=GitHubTeam)
def inspect(
    team_id: int = Path(gt=0),
    organization_id: int = Query(gt=0),
    provider: GitHubTeams = Depends(get_github_teams),
    _: AuthedKey = Depends(require_scope("github-teams:read")),
):
    return _call(lambda: provider.inspect(team_id, organization_id=organization_id))


@router.post("", response_model=GitHubTeam)
def provision(
    body: ProvisionTeam,
    provider: GitHubTeams = Depends(get_github_teams),
    _: AuthedKey = Depends(require_scope("github-teams:manage")),
):
    return _call(
        lambda: provider.provision(
            body.misty_team_id,
            organization_id=body.organization_id,
            attempt_id=body.attempt_id,
            reconcile_only=body.reconcile_only,
            recovery_team_id=body.recovery_team_id,
        )
    )


@router.get("/{team_id}/memberships", response_model=TeamMembershipSnapshot)
def membership_snapshot(
    team_id: int = Path(gt=0),
    organization_id: int = Query(gt=0),
    provider: GitHubTeamMemberships = Depends(get_github_memberships),
    _: AuthedKey = Depends(require_scope("github-memberships:read")),
):
    return _call(lambda: provider.snapshot(team_id, organization_id=organization_id))


@router.post("/membership-eligibility")
def membership_eligibility(
    body: TeamMembershipAccount,
    provider: GitHubTeamMemberships = Depends(get_github_memberships),
    _: AuthedKey = Depends(require_scope("github-memberships:read")),
):
    return {
        "eligible": _call(
            lambda: provider.eligible(body.organization_id, body.github_id, body.login)
        )
    }


@router.post("/{team_id}/memberships")
def membership_change(
    body: TeamMembershipChange,
    team_id: int = Path(gt=0),
    provider: GitHubTeamMemberships = Depends(get_github_memberships),
    _: AuthedKey = Depends(require_scope("github-memberships:write")),
):
    return {"state": _call(lambda: provider.change(team_id, body))}
