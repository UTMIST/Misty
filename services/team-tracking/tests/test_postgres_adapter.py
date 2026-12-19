import contextlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine

from person_search_contract import check_person_search_contract
from cms_access_cases import check_cms_access
from conftest import freeze_membership_clock
from contracts.cms import CmsAccessChange
from contracts.recruitment import RecruitmentChange, RecruitmentForbidden
from contracts.types import (
    PendingGroupChange,
    PersonCreate,
    PersonIdentifierCreate,
    PersonIdentifierUpdate,
    PersonUpdate,
    TeamCreate,
    TeamMembershipCreate,
    TeamMembershipUpdate,
    TeamUpdate,
)
from src.storage import postgres
from src.storage.errors import UnknownParentTeamError
from src.storage.postgres import PostgresStorageAdapter


@pytest.fixture
def adapter(clean_db: Engine) -> PostgresStorageAdapter:
    return PostgresStorageAdapter(clean_db)


def test_readiness_query(adapter):
    assert adapter.is_ready() is True


def test_person_search_contract(adapter):
    check_person_search_contract(adapter)


def test_cms_access_contract(clean_db, monkeypatch):
    today, other_timezone = freeze_membership_clock(monkeypatch, postgres, local_date_ahead=True)
    engine = create_engine(clean_db.url, connect_args={"options": f"-c timezone={other_timezone}"})
    try:
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT CURRENT_DATE")) == today + timedelta(days=1)
        check_cms_access(PostgresStorageAdapter(engine), today)
    finally:
        engine.dispose()


@pytest.fixture
def cms_provisioner(adapter):
    return adapter.create_person(
        PersonCreate(
            display_name="Provisioner",
            primary_email="cms-provisioner@example.com",
            access_level="superuser",
        ),
        actor="test",
    )


def test_cms_owner_transfer_preserves_creation_audit(adapter, clean_db, cms_provisioner):
    engineering = adapter.create_team(
        TeamCreate(slug="engineering", label="Engineering"), actor="test"
    )
    platform = adapter.create_team(TeamCreate(slug="platform", label="Platform"), actor="test")
    assert adapter.assign_cms_role_owner(
        "website-pages", engineering.slug, requester_id=cms_provisioner.id, actor="initial-bot"
    )
    assert adapter.assign_cms_role_owner(
        "website-pages", platform.slug, requester_id=cms_provisioner.id, actor="current-bot"
    )
    assert not adapter.assign_cms_role_owner(
        "website-pages", platform.slug, requester_id=cms_provisioner.id, actor="retry-bot"
    )
    with clean_db.connect() as conn:
        assert conn.execute(
            text("SELECT team_id, created_by, updated_by FROM cms_roles")
        ).one() == (
            platform.id,
            "initial-bot",
            "current-bot",
        )


def test_concurrent_cms_owner_assignments_to_same_team_are_idempotent(
    adapter, clean_db, cms_provisioner
):
    team = adapter.create_team(TeamCreate(slug="engineering", label="Engineering"), actor="test")
    initial_insert = threading.Barrier(2)

    def synchronize_inserts(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO cms_roles"):
            initial_insert.wait(timeout=5)

    def assign():
        return adapter.assign_cms_role_owner(
            "engineering-page", team.slug, requester_id=cms_provisioner.id, actor="discord-bot"
        )

    event.listen(clean_db, "before_cursor_execute", synchronize_inserts)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(assign) for _ in range(2)]
            assert sorted(attempt.result(timeout=10) for attempt in attempts) == [False, True]
    finally:
        event.remove(clean_db, "before_cursor_execute", synchronize_inserts)


def test_concurrent_cms_grants_preserve_history(adapter, clean_db, cms_provisioner):
    team = adapter.create_team(TeamCreate(slug="engineering", label="Engineering"), actor="test")
    adapter.assign_cms_role_owner(
        "engineering-page", team.slug, requester_id=cms_provisioner.id, actor="test"
    )
    operator = adapter.create_person(
        PersonCreate(display_name="Operator", primary_email="op@example.com", access_level="admin"),
        actor="test",
    )
    target = adapter.create_person(
        PersonCreate(display_name="Editor", primary_email="editor@example.com"), actor="test"
    )
    for person_id in (operator.id, target.id):
        adapter.create_membership(
            TeamMembershipCreate(person_id=person_id, team_id=team.id), actor="test"
        )
    change = CmsAccessChange(
        requester_id=operator.id, person_id=target.id, role_id="engineering-page"
    )
    synchronized = threading.Barrier(2)

    def grant():
        synchronized.wait(timeout=5)
        return adapter.change_cms_access(change, grant=True, actor="discord-bot")

    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = [executor.submit(grant) for _ in range(2)]
        assert sorted(attempt.result(timeout=5) for attempt in attempts) == [False, True]

    assert adapter.change_cms_access(change, grant=False, actor="revoke-key")
    assert adapter.change_cms_access(change, grant=True, actor="regrant-key")
    with clean_db.connect() as conn:
        rows = conn.execute(text("SELECT * FROM cms_grants ORDER BY revoked_at NULLS LAST")).all()
    assert len(rows) == 2
    assert rows[0].revoked_at is not None
    assert rows[0].revoked_by_person_id == operator.id
    assert rows[0].created_by == "discord-bot" and rows[0].updated_by == "revoke-key"
    assert rows[1].revoked_at is None
    assert rows[1].created_by == "regrant-key"


def test_create_and_get_person(adapter):
    p = adapter.create_person(
        PersonCreate(display_name="Alex", primary_email="alex@utmist.ca"),
        actor="test",
    )
    fetched = adapter.get_person(p.id)
    assert fetched is not None
    assert fetched.display_name == "Alex"
    assert fetched.primary_email == "alex@utmist.ca"


def test_email_lookup_http_privacy_on_postgres(adapter, clean_db, monkeypatch, caplog, capsys):
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.api.deps import _default_engine
    from src.config import get_settings

    canary = f"lookup-{uuid4().hex}@example.invalid"
    missing = f"absent-{uuid4().hex}@example.invalid"
    adapter.create_person(PersonCreate(display_name="Fixture", primary_email=canary), actor="seed")
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setenv("PGOPTIONS", "-c lock_timeout=250ms")
    get_settings.cache_clear()
    _default_engine.cache_clear()
    caplog.clear()
    capsys.readouterr()
    try:
        with (
            caplog.at_level(logging.DEBUG, logger="sqlalchemy.engine"),
            TestClient(create_app(), headers={"X-API-Key": "test-key"}) as client,
        ):

            def lookup(**body):
                return client.post("/people/by-email", json=body)

            found = lookup(email=canary)
            assert found.status_code == 200 and found.json()["primary_email"] == canary
            absent = lookup(email=missing)
            invalid = lookup(email=canary, **{missing: canary})
            # Another connection holds the table while the real lookup binds the address.
            with clean_db.begin() as blocker:
                blocker.execute(text("LOCK TABLE people IN ACCESS EXCLUSIVE MODE"))
                failed = lookup(email=canary)
            assert (absent.status_code, invalid.status_code, failed.status_code) == (404, 422, 503)
            assert failed.json() == {"detail": "lookup unavailable"}
            assert lookup(email=canary).status_code == 200
        output = capsys.readouterr()
        assert "SELECT people." in caplog.text
        assert "team_tracking.audit" in caplog.text or '"/people/by-email"' in output.out
        for address in (canary, missing):
            assert address not in caplog.text + output.out + output.err
            assert address not in absent.text + invalid.text + failed.text
    finally:
        _default_engine().dispose()
        _default_engine.cache_clear()


def test_email_uniqueness_case_insensitive(adapter):
    adapter.create_person(
        PersonCreate(display_name="A", primary_email="alex@utmist.ca"),
        actor="t",
    )
    with pytest.raises(ValueError):
        adapter.create_person(
            PersonCreate(display_name="B", primary_email="ALEX@UTMIST.CA"),
            actor="t",
        )


def test_update_person(adapter):
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    updated = adapter.update_person(p.id, PersonUpdate(display_name="Alexandra"), actor="editor")
    assert updated is not None
    assert updated.display_name == "Alexandra"
    assert updated.updated_by == "editor"


def test_team_hierarchy(adapter):
    parent = adapter.create_team(TeamCreate(slug="events", label="Events"), actor="t")
    child = adapter.create_team(
        TeamCreate(slug="events.agi", label="AGI", parent_id=parent.id),
        actor="t",
    )
    assert child.parent_id == parent.id


def test_create_team_nonexistent_parent_raises_unknown_parent(adapter):
    """FK violation on parent_id must surface as UnknownParentTeamError, not a slug conflict."""
    from uuid import uuid4

    bogus = uuid4()
    with pytest.raises(UnknownParentTeamError) as exc:
        adapter.create_team(
            TeamCreate(slug="orphan", label="Orphan", parent_id=bogus),
            actor="t",
        )
    assert exc.value.parent_id == bogus


def test_create_team_duplicate_slug_still_raises_value_error(adapter):
    """Unique-violation on slug stays a plain ValueError (router -> 409)."""
    adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    with pytest.raises(ValueError) as exc:
        adapter.create_team(TeamCreate(slug="ops", label="Other"), actor="t")
    assert not isinstance(exc.value, UnknownParentTeamError)
    assert "slug already exists" in str(exc.value)


def test_role_kinds_seeded(adapter):
    kinds = adapter.list_role_kinds()
    assert {k.id for k in kinds} == {"executive", "director", "lead", "member"}


def test_membership_full_cycle(adapter):
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    # Explicit past started_at keeps this independent of the DB vs local-clock
    # timezone boundary (server CURRENT_DATE can differ from Python date.today()).
    m = adapter.create_membership(
        TeamMembershipCreate(person_id=p.id, team_id=team.id, started_at=date(2024, 9, 1)),
        actor="t",
    )
    assert m.role_kind_id == "member"
    assert m.is_team_admin is False

    made_admin = adapter.update_membership(
        m.id, TeamMembershipUpdate(is_team_admin=True), actor="t"
    )
    assert made_admin is not None
    assert made_admin.is_team_admin is True

    # End in the past: ended_at < CURRENT_DATE is NOT "currently active", so it
    # drops out of active_only.
    end = date(2025, 4, 30)
    ended = adapter.end_membership(m.id, end, actor="t")
    assert ended is not None
    assert ended.ended_at == end

    active = adapter.list_memberships(team_id=team.id, active_only=True)
    assert len(active) == 0


def test_as_of_query(adapter):
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    adapter.create_membership(
        TeamMembershipCreate(
            person_id=p.id,
            team_id=team.id,
            started_at=date(2024, 9, 1),
            ended_at=date(2025, 4, 30),
        ),
        actor="t",
    )
    assert len(adapter.list_memberships(as_of=date(2024, 12, 1))) == 1
    assert len(adapter.list_memberships(as_of=date(2025, 6, 1))) == 0


def test_is_team_admin_filter(adapter):
    p1 = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    p2 = adapter.create_person(
        PersonCreate(display_name="B", primary_email="b@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    adapter.create_membership(
        TeamMembershipCreate(person_id=p1.id, team_id=team.id, is_team_admin=True),
        actor="t",
    )
    adapter.create_membership(
        TeamMembershipCreate(person_id=p2.id, team_id=team.id),
        actor="t",
    )
    admins = adapter.list_memberships(team_id=team.id, is_team_admin=True)
    non_admins = adapter.list_memberships(team_id=team.id, is_team_admin=False)
    assert len(admins) == 1
    assert len(non_admins) == 1


def test_pg_membership_bad_fk_raises_valueerror(adapter):
    """A bad person/team/role_kind FK raises ValueError (router -> 400), not a
    bare IntegrityError (which would surface as 500)."""
    from uuid import uuid4

    with pytest.raises(ValueError):
        adapter.create_membership(
            TeamMembershipCreate(person_id=uuid4(), team_id=uuid4()), actor="t"
        )


def test_pg_membership_update_bad_role_kind_raises_valueerror(adapter):
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    m = adapter.create_membership(TeamMembershipCreate(person_id=p.id, team_id=team.id), actor="t")
    with pytest.raises(ValueError):
        adapter.update_membership(m.id, TeamMembershipUpdate(role_kind_id="nope"), actor="t")


def test_pg_membership_update_into_overlap_raises_valueerror(adapter):
    """Extending ended_at via update into another active membership's range for
    the same (person, team) hits the EXCLUDE constraint -> ValueError (400),
    not a 500. Mirrors the in-memory update-side overlap check."""
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    a = adapter.create_membership(
        TeamMembershipCreate(
            person_id=p.id, team_id=team.id, started_at=date(2026, 1, 1), ended_at=date(2026, 3, 1)
        ),
        actor="t",
    )
    # B starts exactly when A ends -> allowed.
    adapter.create_membership(
        TeamMembershipCreate(person_id=p.id, team_id=team.id, started_at=date(2026, 3, 1)),
        actor="t",
    )
    with pytest.raises(ValueError, match="overlap"):
        adapter.update_membership(a.id, TeamMembershipUpdate(ended_at=date(2026, 4, 1)), actor="t")


def test_pg_membership_overlap_exclusion_raises_valueerror(adapter):
    """The temporal-overlap EXCLUDE constraint surfaces as a ValueError -> 400."""
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    adapter.create_membership(TeamMembershipCreate(person_id=p.id, team_id=team.id), actor="t")
    with pytest.raises(ValueError, match="overlap"):
        adapter.create_membership(TeamMembershipCreate(person_id=p.id, team_id=team.id), actor="t")


def test_pg_membership_same_day_readd_allowed(adapter):
    """daterange upper bound is exclusive: end then re-add same day is allowed."""
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    m = adapter.create_membership(
        TeamMembershipCreate(person_id=p.id, team_id=team.id, started_at=date(2026, 1, 1)),
        actor="t",
    )
    adapter.end_membership(m.id, date(2026, 3, 1), actor="t")
    again = adapter.create_membership(
        TeamMembershipCreate(person_id=p.id, team_id=team.id, started_at=date(2026, 3, 1)),
        actor="t",
    )
    assert again.id != m.id


def test_pg_membership_disjoint_history_allowed(adapter):
    """Non-overlapping historical memberships for the same person+team are fine."""
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    adapter.create_membership(
        TeamMembershipCreate(
            person_id=p.id, team_id=team.id, started_at=date(2020, 9, 1), ended_at=date(2021, 5, 1)
        ),
        actor="t",
    )
    adapter.create_membership(
        TeamMembershipCreate(
            person_id=p.id, team_id=team.id, started_at=date(2023, 9, 1), ended_at=date(2024, 5, 1)
        ),
        actor="t",
    )
    assert len(adapter.list_memberships(person_id=p.id)) == 2


def test_pg_active_only_includes_future_dated(adapter):
    """active_only includes a future-dated membership (regression for #7)."""
    p = adapter.create_person(
        PersonCreate(display_name="A", primary_email="a@utmist.ca"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="ops", label="Ops"), actor="t")
    from datetime import timedelta

    adapter.create_membership(
        TeamMembershipCreate(
            person_id=p.id, team_id=team.id, ended_at=date.today() + timedelta(days=30)
        ),
        actor="t",
    )
    assert len(adapter.list_memberships(active_only=True)) == 1


_DEDUP_SQL = """
DO $$
DECLARE
    affected integer;
BEGIN
    LOOP
        WITH conflicts AS (
            SELECT DISTINCT a.id AS loser_id
            FROM team_memberships a
            JOIN team_memberships b
              ON a.person_id = b.person_id
             AND a.team_id = b.team_id
             AND a.id <> b.id
             AND daterange(a.started_at, COALESCE(a.ended_at, 'infinity'::date))
                 && daterange(b.started_at, COALESCE(b.ended_at, 'infinity'::date))
            WHERE (b.started_at, b.created_at, b.id) < (a.started_at, a.created_at, a.id)
        )
        UPDATE team_memberships t
        SET ended_at = t.started_at,
            updated_at = now(),
            updated_by = 'migration_007_dedup'
        FROM conflicts c
        WHERE t.id = c.loser_id
          AND (t.ended_at IS NULL OR t.ended_at <> t.started_at);
        GET DIAGNOSTICS affected = ROW_COUNT;
        EXIT WHEN affected = 0;
    END LOOP;
END $$;
"""

_OVERLAP_COUNT_SQL = """
SELECT count(*) FROM team_memberships a
JOIN team_memberships b
  ON a.person_id = b.person_id AND a.team_id = b.team_id AND a.id <> b.id
 AND daterange(a.started_at, COALESCE(a.ended_at, 'infinity'::date))
     && daterange(b.started_at, COALESCE(b.ended_at, 'infinity'::date))
"""


def test_pg_migration_backfill_dedups_overlaps(clean_db: Engine):
    """Reproduces migration 007's backfill: with the constraint dropped, insert
    two overlapping PAST-started active rows, run the dedup, and confirm no
    overlaps remain and the constraint can then be (re)created."""
    engine = clean_db
    adapter = PostgresStorageAdapter(engine)
    p = adapter.create_person(
        PersonCreate(display_name="Dup", primary_email="dup@x.com"), actor="t"
    )
    team = adapter.create_team(TeamCreate(slug="dupteam", label="Dup"), actor="t")

    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE team_memberships DROP CONSTRAINT team_memberships_no_overlap")
        )
        # Two overlapping, past-started, open-ended memberships — the exact shape
        # the plain-CURRENT_DATE approach fails to resolve.
        for start in ("2024-09-01", "2025-01-15"):
            conn.execute(
                text(
                    "INSERT INTO team_memberships "
                    "(person_id, team_id, role_kind_id, started_at, ended_at, created_by, updated_by)"
                    " VALUES (:pid, :tid, 'member', :start, NULL, 's', 's')"
                ),
                {"pid": p.id, "tid": team.id, "start": start},
            )
        pre = conn.execute(text(_OVERLAP_COUNT_SQL)).scalar_one()
        assert pre > 0  # they really do overlap before backfill

    with engine.begin() as conn:
        conn.execute(text(_DEDUP_SQL))
        post = conn.execute(text(_OVERLAP_COUNT_SQL)).scalar_one()
        assert post == 0  # dedup leaves no overlaps
        # Constraint can now be recreated (restore normal migrated state).
        conn.execute(
            text(
                "ALTER TABLE team_memberships ADD CONSTRAINT team_memberships_no_overlap "
                "EXCLUDE USING gist (person_id WITH =, team_id WITH =, "
                "daterange(started_at, COALESCE(ended_at, 'infinity'::date)) WITH &&)"
            )
        )

    # Exactly one survivor remains active for the (person, team).
    active = adapter.list_memberships(person_id=p.id, team_id=team.id, active_only=True)
    assert len(active) == 1
    assert active[0].started_at == date(2024, 9, 1)


def test_api_key_create_and_lookup_pg(adapter):
    key = adapter.create_api_key(
        name="discord-bot",
        prefix="tt_pg_1",
        key_hash="$argon2id$v=19$fake",
        scopes=["people:read"],
        actor="admin",
    )
    fetched = adapter.get_api_key_by_prefix("tt_pg_1")
    assert fetched is not None
    assert fetched.id == key.id
    assert adapter.get_api_key_hash("tt_pg_1") == "$argon2id$v=19$fake"


def test_api_key_name_conflict_pg(adapter):
    adapter.create_api_key(name="dup", prefix="tt_pg_x", key_hash="h", scopes=[], actor="admin")
    with pytest.raises(ValueError):
        adapter.create_api_key(name="dup", prefix="tt_pg_y", key_hash="h", scopes=[], actor="admin")


def test_revoke_and_touch_pg(adapter):
    key = adapter.create_api_key(
        name="bot-pg", prefix="tt_pg_r", key_hash="h", scopes=[], actor="admin"
    )
    adapter.touch_api_key_last_used(key.id)
    assert adapter.get_api_key_by_prefix("tt_pg_r").last_used_at is not None
    adapter.revoke_api_key(key.id, actor="admin")
    assert adapter.get_api_key_hash("tt_pg_r") is None


def test_pg_provider_seed_present(adapter):
    assert {p.id for p in adapter.list_providers()} == {"discord", "github", "uoft_email", "email"}
    assert adapter.get_provider("discord").label == "Discord"


def test_pg_identifier_crud_and_reverse_lookup(adapter):
    person = adapter.create_person(
        PersonCreate(display_name="Alex", primary_email="alex@utmist.ca"), actor="t"
    )
    pi = adapter.create_person_identifier(
        person.id,
        PersonIdentifierCreate(provider="discord", external_id="123", handle="alex"),
        actor="bot",
    )
    assert pi.external_id == "123"
    assert [i.id for i in adapter.list_person_identifiers(person.id)] == [pi.id]

    found = adapter.get_person_by_identifier("discord", "123")
    assert found is not None and found.id == person.id

    updated = adapter.update_person_identifier(
        person.id, "discord", PersonIdentifierUpdate(handle="new"), actor="t"
    )
    assert updated.handle == "new"

    assert adapter.delete_person_identifier(person.id, "discord") is True
    assert adapter.delete_person_identifier(person.id, "discord") is False
    assert adapter.get_person_by_identifier("discord", "123") is None


def test_pg_duplicate_provider_raises(adapter):
    person = adapter.create_person(
        PersonCreate(display_name="Alex", primary_email="alex@utmist.ca"), actor="t"
    )
    adapter.create_person_identifier(
        person.id, PersonIdentifierCreate(provider="discord", external_id="1"), actor="t"
    )
    with pytest.raises(ValueError, match="already has an identifier for provider"):
        adapter.create_person_identifier(
            person.id, PersonIdentifierCreate(provider="discord", external_id="2"), actor="t"
        )


def test_pg_external_id_owned_by_another_person_raises(adapter):
    person_a = adapter.create_person(
        PersonCreate(display_name="Alex", primary_email="alex@utmist.ca"), actor="t"
    )
    person_b = adapter.create_person(
        PersonCreate(display_name="Blair", primary_email="blair@utmist.ca"), actor="t"
    )
    adapter.create_person_identifier(
        person_a.id, PersonIdentifierCreate(provider="discord", external_id="1"), actor="t"
    )
    with pytest.raises(ValueError, match="linked to another person"):
        adapter.create_person_identifier(
            person_b.id, PersonIdentifierCreate(provider="discord", external_id="1"), actor="t"
        )


def _seed_person(adapter, email="a@x.com", name="A"):
    return adapter.create_person(PersonCreate(display_name=name, primary_email=email), actor="t")


def test_pg_add_multiple_emails_to_one_person(adapter):
    p = _seed_person(adapter, "p@x.com")
    adapter.add_person_email(p.id, "one@x.com", actor="t")
    adapter.add_person_email(p.id, "two@x.com", actor="t")
    emails = [i.external_id for i in adapter.list_person_identifiers(p.id) if i.provider == "email"]
    assert sorted(emails) == ["one@x.com", "two@x.com"]


def test_pg_add_email_normalizes(adapter):
    p = _seed_person(adapter, "p@x.com")
    adapter.add_person_email(p.id, "  MixEd@Case.COM ", actor="t")
    assert adapter.get_person_by_identifier("email", "mixed@case.com").id == p.id


def test_pg_add_email_idempotent(adapter):
    p = _seed_person(adapter, "p@x.com")
    first = adapter.add_person_email(p.id, "e@x.com", actor="t")
    again = adapter.add_person_email(p.id, "E@X.com", actor="t")
    assert again.id == first.id
    assert sum(i.provider == "email" for i in adapter.list_person_identifiers(p.id)) == 1


def test_pg_add_email_rejects_another_persons_identifier(adapter):
    a = _seed_person(adapter, "a@x.com", "A")
    b = _seed_person(adapter, "b@x.com", "B")
    adapter.add_person_email(a.id, "shared@x.com", actor="t")
    with pytest.raises(ValueError, match="email_registered_to_another"):
        adapter.add_person_email(b.id, "shared@x.com", actor="t")


def test_pg_add_email_rejects_another_persons_primary(adapter):
    _seed_person(adapter, "a@x.com", "A")
    b = _seed_person(adapter, "b@x.com", "B")
    with pytest.raises(ValueError, match="email_registered_to_another"):
        adapter.add_person_email(b.id, "A@X.com", actor="t")  # a's primary


def test_pg_add_email_own_primary_creates_identifier(adapter):
    p = _seed_person(adapter, "me@x.com")
    ident = adapter.add_person_email(p.id, "Me@X.com", actor="t")
    assert ident.provider == "email"
    assert ident.external_id == "me@x.com"
    email_idents = [i for i in adapter.list_person_identifiers(p.id) if i.provider == "email"]
    assert len(email_idents) == 1

    again = adapter.add_person_email(p.id, "Me@X.com", actor="t")
    assert again.id == ident.id
    email_idents = [i for i in adapter.list_person_identifiers(p.id) if i.provider == "email"]
    assert len(email_idents) == 1


def test_pg_add_person_email_uses_on_conflict_do_nothing_path(adapter):
    """Exercises the new on_conflict_do_nothing + re-read code path directly
    (item 1). A true concurrent same-person race isn't deterministically
    reproducible in a unit test, but repeat calls through the same insert
    statement must still return the same row idempotently."""
    p = _seed_person(adapter, "race@x.com")
    first = adapter.add_person_email(p.id, "shared-addr@x.com", actor="t")
    again = adapter.add_person_email(p.id, "shared-addr@x.com", actor="t")
    assert again.id == first.id
    email_idents = [i for i in adapter.list_person_identifiers(p.id) if i.provider == "email"]
    assert len(email_idents) == 1


def test_pg_add_person_email_rejects_blank(adapter):
    p = _seed_person(adapter, "p2@x.com")
    with pytest.raises(ValueError, match="email_must_not_be_empty"):
        adapter.add_person_email(p.id, "   ", actor="t")


def test_pg_generic_identifier_ops_reject_email_provider(adapter):
    p = _seed_person(adapter, "p@x.com")
    with pytest.raises(ValueError, match="email_not_addressable_by_provider"):
        adapter.create_person_identifier(
            p.id, PersonIdentifierCreate(provider="email", external_id="e@x.com"), actor="t"
        )
    with pytest.raises(ValueError, match="email_not_addressable_by_provider"):
        adapter.update_person_identifier(
            p.id, "email", PersonIdentifierUpdate(external_id="e@x.com"), actor="t"
        )
    with pytest.raises(ValueError, match="email_not_addressable_by_provider"):
        adapter.delete_person_identifier(p.id, "email")


def test_pg_channel_teams_replace_retire_clear(adapter):
    a = adapter.create_team(TeamCreate(slug="a", label="A"), actor="t")
    b = adapter.create_team(TeamCreate(slug="b", label="B"), actor="t")
    assert adapter.get_channel_teams("1", "2").team_ids == []

    set_ = adapter.replace_channel_teams("1", "2", [a.id, b.id], actor="bot")
    assert set_.team_ids == sorted([a.id, b.id])
    assert set_.updated_by == "bot"

    adapter.update_team(a.id, TeamUpdate(active=False), actor="t")
    after = adapter.get_channel_teams("1", "2")
    assert after.team_ids == [b.id]
    assert after.version != set_.version

    adapter.clear_channel_teams("1", "2")
    assert adapter.get_channel_teams("1", "2").team_ids == []
    adapter.clear_channel_teams("1", "2")


def _race(n, fn):
    """Run fn(i) on n threads released together; re-raise the first error."""
    barrier = threading.Barrier(n)
    errors = []

    def run(i):
        barrier.wait()
        try:
            fn(i)
        except Exception as e:  # noqa: BLE001 — surfaced below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]


@pytest.mark.parametrize("attempt", range(5))
def test_pg_concurrent_disjoint_replaces_never_union(adapter, attempt):
    ts = [adapter.create_team(TeamCreate(slug=f"t{i}", label="T"), actor="t") for i in range(8)]
    _race(8, lambda i: adapter.replace_channel_teams("1", "2", [ts[i].id], actor="bot"))
    assert len(adapter.get_channel_teams("1", "2").team_ids) == 1


@pytest.mark.parametrize("attempt", range(5))
def test_pg_concurrent_overlapping_replaces_and_clears(adapter, attempt):
    a, b, c = (adapter.create_team(TeamCreate(slug=s, label="T"), actor="t") for s in "abc")
    sets = [[a.id, b.id], [b.id, c.id]]

    def op(i):
        if i % 3 == 2:
            adapter.clear_channel_teams("1", "2")
        else:
            adapter.replace_channel_teams("1", "2", sets[i % 2], actor="bot")

    _race(9, op)
    final = adapter.get_channel_teams("1", "2").team_ids
    assert final in ([], sorted(sets[0]), sorted(sets[1]))


@pytest.mark.parametrize("attempt", range(5))
def test_pg_concurrent_appends_accumulate(adapter, attempt):
    """Serialized appends under the channel lock must keep every addition."""
    a, b, c = (adapter.create_team(TeamCreate(slug=s, label="T"), actor="t") for s in "abc")
    adapter.replace_channel_teams("1", "2", [a.id], actor="bot")
    _race(
        8,
        lambda i: adapter.append_channel_teams("1", "2", [[b.id], [c.id]][i % 2], actor="bot"),
    )
    assert adapter.get_channel_teams("1", "2").team_ids == sorted([a.id, b.id, c.id])


@pytest.mark.parametrize("attempt", range(5))
def test_pg_concurrent_append_and_clear_never_restores_stale(adapter, attempt):
    """Append must not resurrect teams that a concurrent clear removed."""
    a, b = (adapter.create_team(TeamCreate(slug=s, label="T"), actor="t") for s in "ab")
    adapter.replace_channel_teams("1", "2", [a.id], actor="bot")

    def op(i):
        if i % 2 == 0:
            adapter.append_channel_teams("1", "2", [b.id], actor="bot")
        else:
            adapter.clear_channel_teams("1", "2")

    _race(8, op)
    final = adapter.get_channel_teams("1", "2").team_ids
    # clear-last → []; append-after-clear → [b]; append-then-more-appends → [a,b]
    assert final in ([], [b.id], sorted([a.id, b.id]))


def test_pg_channel_teams_rejects_inactive_and_keeps_config(adapter):
    a = adapter.create_team(TeamCreate(slug="a", label="A"), actor="t")
    b = adapter.create_team(TeamCreate(slug="b", label="B"), actor="t")
    adapter.replace_channel_teams("1", "2", [a.id], actor="bot")
    adapter.update_team(b.id, TeamUpdate(active=False), actor="t")
    for bad in (b.id, uuid4()):
        with pytest.raises(ValueError, match="unknown_or_inactive_team"):
            adapter.replace_channel_teams("1", "2", [a.id, bad], actor="bot")
    assert adapter.get_channel_teams("1", "2").team_ids == [a.id]


def test_pg_team_google_group_upsert(adapter):
    team = adapter.create_team(TeamCreate(slug="a", label="A"), actor="t")
    assert adapter.get_team_google_group(team.id) is None
    first = adapter.put_team_google_group(
        team.id,
        group_email="a@x.ca",
        group_name=None,
        status="failed",
        last_error="boom",
        last_synced_at=None,
        actor="first",
        pending_changes=[
            PendingGroupChange(action="add", email="ada@x.ca", operation_name="operations/add")
        ],
    )
    assert adapter.get_team_google_group(team.id).pending_changes == first.pending_changes
    assert adapter.list_team_google_groups()[0].pending_changes == first.pending_changes
    second = adapter.put_team_google_group(
        team.id,
        group_email="a@x.ca",
        group_name="groups/1",
        status="synced",
        last_error=None,
        last_synced_at=first.updated_at,
        actor="second",
    )
    assert (second.created_by, second.updated_by) == ("first", "second")
    assert second.group_name == "groups/1" and second.last_error is None
    assert second.pending_changes == []
    assert adapter.list_team_google_groups() == [second]
    with pytest.raises(ValueError, match="team_id not found"):
        adapter.put_team_google_group(
            uuid4(),
            group_email="b@x.ca",
            group_name=None,
            status="failed",
            last_error=None,
            last_synced_at=None,
            actor="t",
        )


def test_pg_pending_add_survives_a_new_adapter_and_provider(clean_db):
    from test_google_groups import FakeResponse, _provider

    from src.google_groups import sync_team, synced_groups_containing, synced_team_for_group

    storage = PostgresStorageAdapter(clean_db)
    team = storage.create_team(TeamCreate(slug="ml", label="ML"), actor="t")
    person = storage.create_person(
        PersonCreate(display_name="Ada", primary_email="ada@x"), actor="t"
    )
    membership = storage.create_membership(
        TeamMembershipCreate(person_id=person.id, team_id=team.id), actor="t"
    )
    provider, _ = _provider(
        FakeResponse(200, {"done": True, "response": {"name": "groups/abc"}}),
        FakeResponse(200, {}),
        FakeResponse(200, {"name": "operations/add-ada", "done": False}),
    )
    pending = sync_team(storage, provider, team.id, actor="cli")

    # No Python object from the old sync carries the pending write forward.
    engine = create_engine(clean_db.url, future=True)
    try:
        fresh = PostgresStorageAdapter(engine)
        fresh.end_membership(membership.id, membership.started_at, actor="api")
        provider, _ = _provider(FakeResponse(200, {}))
        waiting = sync_team(fresh, provider, team.id, actor="api")
        assert waiting.status == "failed" and waiting.pending_changes == pending.pending_changes
        assert synced_team_for_group(fresh, waiting.group_email) is None
        assert synced_groups_containing(fresh, provider, person) == []

        member = {
            "name": "groups/abc/memberships/ada",
            "preferredMemberKey": {"id": "ada@x"},
            "roles": [{"name": "MEMBER"}],
        }
        provider, session = _provider(
            FakeResponse(200, {"memberships": [member]}),
            FakeResponse(200, {"done": True}),
        )
        result = sync_team(fresh, provider, team.id, actor="api")
        assert result.status == "synced" and result.pending_changes == []
        assert session.calls[-1][0] == "DELETE"
        assert storage.get_team_google_group(team.id) == result
    finally:
        engine.dispose()


def test_pg_stale_sync_in_another_process_cannot_readd_a_revoked_member(clean_db, monkeypatch):
    """A CLI run pauses before adding Ada; meanwhile the API ends her membership
    and syncs. Two engines and no in-process lock stand in for two processes,
    so only the Postgres advisory lock can keep the API sync waiting."""
    from test_google_groups import FakeGroups

    from src import google_groups

    monkeypatch.setattr(google_groups, "_lock", contextlib.nullcontext())

    class PausingGroups(FakeGroups):
        def __init__(self):
            super().__init__()
            self.paused, self.resume = threading.Event(), threading.Event()

        def add_member(self, group_name, email):
            if not self.resume.is_set():
                self.paused.set()
                assert self.resume.wait(10)
            super().add_member(group_name, email)

    cli = PostgresStorageAdapter(clean_db)
    api = PostgresStorageAdapter(create_engine(clean_db.url, future=True))
    groups = PausingGroups()
    team = api.create_team(TeamCreate(slug="ml", label="ML"), actor="t")
    google_groups.sync_team(api, groups, team.id, actor="api")  # create the group
    ada = api.create_person(PersonCreate(display_name="Ada", primary_email="ada@x.ca"), actor="t")
    m = api.create_membership(TeamMembershipCreate(person_id=ada.id, team_id=team.id), actor="t")

    stale = threading.Thread(
        target=google_groups.sync_team, args=(cli, groups, team.id), kwargs={"actor": "cli"}
    )
    stale.start()
    assert groups.paused.wait(10)
    api.end_membership(m.id, m.started_at, actor="t")
    fresh = threading.Thread(
        target=google_groups.sync_team, args=(api, groups, team.id), kwargs={"actor": "api"}
    )
    fresh.start()
    fresh.join(0.5)
    assert fresh.is_alive(), "API sync must wait for the in-flight CLI sync"

    groups.resume.set()
    stale.join(10)
    fresh.join(10)
    state = api.get_team_google_group(team.id)
    assert groups.members[state.group_name] == {}
    assert (state.status, state.updated_by) == ("synced", "api")


def test_pg_rejected_additions_are_bound_to_the_writing_sync(clean_db):
    from test_google_groups import FakeGroups, _member, _team
    from contracts.groups import MembershipIdentityRejected
    from src.google_groups import sync_team, synced_groups_containing

    storage = PostgresStorageAdapter(clean_db)
    team = _team(storage)
    confirmed = _member(storage, team, "confirmed@example.test")
    groups = FakeGroups()
    sync_team(storage, groups, team.id, actor="initial")
    missing = _member(storage, team, "missing@outlook.com")

    def reject(name, email):
        assert email == missing.primary_email
        raise MembershipIdentityRejected("definite rejection")

    groups.add_member = reject
    state = sync_team(storage, groups, team.id, actor="test")
    fresh = PostgresStorageAdapter(clean_db)
    assert fresh.get_team_google_group(team.id) == state
    assert [
        g.team_id
        for g in synced_groups_containing(fresh, groups, confirmed, include_individual=True)
    ] == [team.id]

    # An older API or cron writer only knows the pre-012 columns.
    with clean_db.begin() as conn:
        conn.execute(
            text(
                "UPDATE team_google_groups SET updated_at = updated_at + interval '1 second', last_error = 'list failed' WHERE team_id = :id"
            ),
            {"id": team.id},
        )
    assert not fresh.get_team_google_group(team.id).permits_individual_lookup
    assert synced_groups_containing(fresh, groups, confirmed, include_individual=True) == []


def test_github_mapping_contract(adapter):
    from github_mapping_contract import check_github_mapping_contract

    check_github_mapping_contract(adapter)


def test_verified_github_identity_contract(adapter):
    from github_identity_contract import check_github_identity_contract

    check_github_identity_contract(adapter)


def test_github_membership_reconciliation_contract(adapter):
    from test_github_memberships import check_membership_reconciliation

    check_membership_reconciliation(adapter)


@pytest.mark.parametrize(
    ("dispatched", "drift"), [(False, "roster"), (True, None), (True, "rename")]
)
def test_github_membership_first_write_restart(adapter, dispatched, drift):
    from test_github_memberships import check_first_write_restart

    check_first_write_restart(adapter, dispatched=dispatched, drift=drift)


def test_github_membership_retry_cursor(adapter):
    from test_github_memberships import check_retry_cursor

    check_retry_cursor(adapter)


def test_recruitment_access(adapter, monkeypatch):
    from recruitment_cases import check_recruitment_access

    today, _ = freeze_membership_clock(monkeypatch, postgres, local_date_ahead=True)
    check_recruitment_access(adapter, today)


def test_recruitment_owner_denies_admin_before_waiting_for_locks(adapter, clean_db):
    admin = adapter.create_person(
        PersonCreate(display_name="Admin", primary_email="admin@example.com", access_level="admin"),
        actor="seed",
    )
    engine = create_engine(clean_db.url, connect_args={"options": "-c lock_timeout=250ms"})
    try:
        with clean_db.begin() as blocker:
            blocker.execute(text("LOCK TABLE recruitment_roles, teams IN ACCESS EXCLUSIVE MODE"))
            with pytest.raises(RecruitmentForbidden):
                PostgresStorageAdapter(engine).assign_recruitment_owner(
                    uuid4(), "eng", requester_id=admin.id, actor="bot"
                )
    finally:
        engine.dispose()


def test_recruitment_owner_rechecks_superuser_after_team_lock(adapter, clean_db, cms_provisioner):
    team = adapter.create_team(TeamCreate(slug="eng", label="Engineering"), actor="seed")

    def demote_after_team_lock(conn, cursor, statement, parameters, context, executemany):
        if "FROM teams" in statement and "FOR SHARE" in statement:
            with clean_db.begin() as other:
                other.execute(text("SET LOCAL lock_timeout = '1s'"))
                other.execute(
                    text("UPDATE people SET access_level = 'admin' WHERE id = :id"),
                    {"id": cms_provisioner.id},
                )

    event.listen(clean_db, "after_cursor_execute", demote_after_team_lock)
    try:
        with pytest.raises(RecruitmentForbidden):
            adapter.assign_recruitment_owner(
                uuid4(), team.slug, requester_id=cms_provisioner.id, actor="bot"
            )
    finally:
        event.remove(clean_db, "after_cursor_execute", demote_after_team_lock)
    with clean_db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM recruitment_roles")) == 0


def test_recruitment_grant_history_survives_transfer_and_regrant(adapter, clean_db):
    root = adapter.create_person(
        PersonCreate(
            display_name="Owner", primary_email="owner@example.com", access_level="superuser"
        ),
        actor="seed",
    )
    director = adapter.create_person(
        PersonCreate(display_name="Director", primary_email="director@example.com"), actor="seed"
    )
    department = uuid4()
    for slug in ("first", "second"):
        adapter.create_team(TeamCreate(slug=slug, label=slug), actor="seed")
        assert adapter.assign_recruitment_owner(department, slug, requester_id=root.id, actor=slug)
        change = RecruitmentChange(person_id=director.id, department_id=department, grant=True)
        if slug == "second":
            assert adapter.change_recruitment_access(
                change.model_copy(update={"grant": False}), requester_id=root.id, actor="revoker"
            )
        assert adapter.change_recruitment_access(change, requester_id=root.id, actor=slug)
    with clean_db.connect() as conn:
        assert conn.execute(text("SELECT created_by, updated_by FROM recruitment_roles")).one() == (
            "first",
            "second",
        )
        assert conn.execute(
            text(
                "SELECT created_by, updated_by, granted_by_person_id, revoked_by_person_id "
                "FROM recruitment_grants ORDER BY created_by"
            )
        ).all() == [("first", "revoker", root.id, root.id), ("second", "second", root.id, None)]


@pytest.mark.parametrize("conflict", ["rename", "stale_roster", "directory_changed"])
def test_github_membership_first_write_conflict_and_restore(adapter, conflict):
    from test_github_memberships import check_first_write_conflict_and_restore

    check_first_write_conflict_and_restore(adapter, conflict)


@pytest.mark.parametrize("stage", ["observation", "after_save", "after_dispatch"])
def test_github_membership_disconnect_preserves_pause(adapter, clean_db, stage):
    from test_github_memberships import Provider, add_directory_member, setup_team
    from src.github_memberships import GitHubMembershipSync, MembershipConflict

    team = setup_team(adapter)
    add_directory_member(adapter, team, 13)
    provider = Provider()
    sync = GitHubMembershipSync(adapter, provider)
    enabled = sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
    target, method = (sync, "_roster") if stage == "after_save" else (provider, "snapshot")
    read = getattr(target, method)

    def interrupt(arg):
        result = read(arg)
        if stage == "after_save":
            ready = adapter.get_github_membership_sync(team.id).first_write is not None
        else:
            ready = bool(provider.calls) == (stage == "after_dispatch")
        if ready:
            setattr(target, method, read)
            # Target only the advisory lock for this test's randomly generated team.
            with clean_db.connect() as conn:
                assert conn.scalar(
                    text("""
                        SELECT pg_terminate_backend(pid, 5000)
                        FROM pg_locks, (SELECT hashtextextended(:name, 0) AS k) AS target
                        WHERE locktype = 'advisory' AND granted AND objsubid = 1
                          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                          AND classid = ((k >> 32) & 4294967295)::oid
                          AND objid = (k & 4294967295)::oid
                    """),
                    {"name": f"github-memberships:{team.id}"},
                )
            assert not sync.pause(team.id, actor="operator").enabled
        return result

    setattr(target, method, interrupt)
    with pytest.raises(MembershipConflict, match="sync_lock_lost"):
        sync.reconcile(team.id, actor="runner")
    state = adapter.get_github_membership_sync(team.id)
    assert not state.enabled and state.version == enabled.version + 1
    assert state.updated_by == "operator"
    assert provider.calls == ([("remove", 11)] if stage == "after_dispatch" else [])


@pytest.mark.parametrize("change", ["membership_ended", "pending_relink"])
@pytest.mark.parametrize("first_write", [True, False])
def test_github_membership_changes_during_intent_save(adapter, clean_db, change, first_write):
    from time import monotonic, sleep

    import httpx

    from test_github_memberships import Provider, add_directory_member, setup_team
    from src.github_memberships import GitHubMembershipSync
    from src.providers.github_teams import HttpGitHubMembershipsClient

    team = setup_team(adapter)
    provider = Provider()
    sync = GitHubMembershipSync(adapter, provider)
    if not first_write:
        sync.enable(team.id, sync.preview(team.id).plan, actor="admin")
        assert sync.reconcile(team.id, actor="runner").run.status == "success"
        provider.calls.clear()
    person, membership = add_directory_member(adapter, team, 13)
    if first_write:
        provider.members.pop(11)
        sync.enable(team.id, sync.preview(team.id).plan, actor="admin")

    identity = adapter.get_verified_github(person.id)
    status = {
        "status": "linked",
        "github_id": identity.github_id,
        "login": identity.login,
        "generation": str(identity.generation),
    }

    def handle(request):
        assert request.url.path == "/github/oauth/status"
        return httpx.Response(200, json=status)

    provider.linked = HttpGitHubMembershipsClient(
        url="https://connector.example",
        key="fake",
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    ).linked
    preflight = threading.Event()
    locked = threading.Event()

    def eligible(org, member):
        preflight.set()
        assert locked.wait(10)
        return True

    provider.eligible = eligible
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(sync.reconcile, team.id, actor="runner")
        assert preflight.wait(10)
        with clean_db.begin() as blocker:
            blocker.execute(
                text("SELECT 1 FROM team_github_membership_sync WHERE team_id=:id FOR UPDATE"),
                {"id": team.id},
            )
            locked.set()
            deadline = monotonic() + 10
            while not blocker.scalar(
                text(
                    "SELECT EXISTS (SELECT FROM pg_stat_activity "
                    "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
            ):
                assert monotonic() < deadline, "intent save never blocked"
                sleep(0.01)
            if change == "membership_ended":
                adapter.end_membership(membership.id, membership.started_at, actor="admin")
            else:
                status = {"status": "awaiting_confirmation"}
        report = run.result(timeout=10)

    assert provider.calls == []
    assert report.run.status == "partial"
    expected = "directory_changed" if change == "membership_ended" else "link_not_current"
    assert [f.code for f in report.run.failures] == [expected]
    if first_write:
        assert report.run.error == "reviewed_plan_changed"
    assert adapter.get_github_membership_sync(team.id).enabled == (not first_write)


@pytest.mark.parametrize("failure", ["rate_limited", "time_budget_exhausted"])
@pytest.mark.parametrize("phase", ["initial", "confirmation", "recovery"])
@pytest.mark.parametrize("loss", [True, False])
def test_partial_first_write_confirmation(adapter, monkeypatch, failure, phase, loss):
    from test_github_memberships import check_partial_first_write_confirmation

    check_partial_first_write_confirmation(adapter, monkeypatch, failure, phase, loss)


@pytest.mark.parametrize("recovery", [False, True])
def test_roster_drift_before_rate_limit(adapter, recovery):
    from test_github_memberships import check_roster_drift_before_rate_limit

    check_roster_drift_before_rate_limit(adapter, recovery)
