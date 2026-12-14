"""Transactional CMS role provisioning for the directory operator CLI."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine

from src.storage.schema import cms_roles, teams


def provision_cms_roles(
    engine: Engine, roles: dict[str, str], *, apply: bool, actor: str
) -> set[str]:
    """Return role IDs created (or planned in a dry run).

    The manifest maps role IDs to owning team slugs. A conflict rolls back the
    whole batch, including when another operator registers a role concurrently.
    """
    slugs = set(roles.values())
    team_query = (
        select(teams.c.slug, teams.c.id)
        .where(teams.c.slug.in_(slugs), teams.c.active.is_(True))
        .order_by(teams.c.slug)
    )
    if apply:
        team_query = team_query.with_for_update(read=True)

    role_query = select(cms_roles.c.id, cms_roles.c.team_id).where(cms_roles.c.id.in_(roles))

    with engine.begin() as conn:
        team_ids = dict(conn.execute(team_query).tuples().all())
        unavailable = slugs - team_ids.keys()
        if unavailable:
            raise ValueError(f"Unknown or inactive teams: {', '.join(sorted(unavailable))}")

        owners = {role: team_ids[slug] for role, slug in roles.items()}
        existing = dict(conn.execute(role_query).tuples().all())
        conflicts = sorted(role for role in existing if existing[role] != owners[role])
        if conflicts:
            raise ValueError(f"CMS roles owned by a different team: {', '.join(conflicts)}")

        missing = owners.keys() - existing.keys()
        if not apply or not missing:
            return missing

        statement = (
            insert(cms_roles)
            .values(
                [
                    dict(id=role, team_id=owners[role], created_by=actor, updated_by=actor)
                    for role in sorted(missing)
                ]
            )
            .on_conflict_do_nothing(index_elements=[cms_roles.c.id])
            .returning(cms_roles.c.id)
        )
        created = set(conn.scalars(statement))
        concurrent = missing - created
        if concurrent:
            current = dict(conn.execute(role_query).tuples().all())
            conflicts = sorted(role for role in concurrent if current.get(role) != owners[role])
            if conflicts:
                raise ValueError(f"CMS roles owned by a different team: {', '.join(conflicts)}")
        return created
