"""Run a bounded pass over enabled GitHub membership mappings."""

import argparse
import json
from time import monotonic
from uuid import UUID

from src.api.deps import get_github_memberships, get_storage
from src.config import get_settings
from src.github_memberships import GitHubMembershipSync, MembershipConflict

RUN_BUDGET_SECONDS = 240
MAX_TEAMS = 20
ACTOR = "cli:github-membership-sync"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team", type=UUID, help="reconcile one explicitly enabled Misty team")
    args = parser.parse_args(argv)
    if not get_settings().github_membership_connectors_key:
        print(json.dumps({"event": "github_membership_finish", "outcome": "not_configured"}))
        return 2
    storage = get_storage()
    sync = GitHubMembershipSync(storage, get_github_memberships())
    deadline = monotonic() + RUN_BUDGET_SECONDS
    teams = [args.team] if args.team else storage.list_due_github_membership_sync(limit=MAX_TEAMS)
    incomplete = False
    for team_id in teams:
        if monotonic() >= deadline:
            incomplete = True
            break
        try:
            state = sync.reconcile(team_id, actor=ACTOR, deadline=deadline)
        except MembershipConflict as error:
            print(
                json.dumps(
                    {"event": "github_membership_skip", "team_id": str(team_id), "code": str(error)}
                )
            )
            incomplete |= args.team is not None or str(error) == "sync_lock_lost"
            continue
        run = state.run
        print(
            json.dumps(
                {
                    "event": "github_membership_team",
                    "team_id": str(team_id),
                    "status": run.status,
                    "error": run.error,
                    "drift": run.drift,
                    "pending": run.pending,
                    "unresolved": run.unresolved,
                    "failures": len(run.failures),
                }
            )
        )
        incomplete |= run.status != "success"
        if run.error == "rate_limited":
            break
    print(
        json.dumps(
            {
                "event": "github_membership_finish",
                "outcome": "incomplete" if incomplete else "success",
            }
        )
    )
    return int(incomplete)


if __name__ == "__main__":
    raise SystemExit(main())
