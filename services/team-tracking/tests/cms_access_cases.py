from datetime import timedelta
from uuid import uuid4

import pytest

from contracts.cms import (
    CmsAccessChange,
    CmsAccessForbidden,
    CmsAccessNotFound,
)
from contracts.types import PersonCreate, PersonUpdate, TeamCreate, TeamMembershipCreate, TeamUpdate


def check_cms_access(adapter, today):
    def create_person(name, access_level="member"):
        return adapter.create_person(
            PersonCreate(
                display_name=name, primary_email=f"{name}@example.com", access_level=access_level
            ),
            actor="fixture",
        )

    def join(person, team, **dates):
        return adapter.create_membership(
            TeamMembershipCreate(person_id=person.id, team_id=team.id, **dates), actor="fixture"
        )

    editor = create_person("editor")
    admin = create_person("admin", "admin")
    other_admin = create_person("other-admin", "admin")
    future_admin = create_person("future-admin", "admin")
    expired_admin = create_person("expired-admin", "admin")
    outsider = create_person("outsider", "admin")
    superuser = create_person("superuser", "superuser")
    engineering = adapter.create_team(
        TeamCreate(slug="engineering", label="Engineering"), actor="fixture"
    )
    events = adapter.create_team(TeamCreate(slug="events", label="Events"), actor="fixture")
    membership = join(admin, engineering, ended_at=today + timedelta(days=1))
    assert membership.started_at == today
    join(editor, engineering)
    join(editor, events)
    join(other_admin, events)
    join(future_admin, engineering, started_at=today + timedelta(days=1))
    join(expired_admin, engineering, started_at=today - timedelta(days=1), ended_at=today)
    assert adapter.assign_cms_role_owner(
        "engineering-page", "engineering", requester_id=superuser.id, actor="operator"
    )
    assert adapter.assign_cms_role_owner(
        "events", "events", requester_id=superuser.id, actor="operator"
    )

    assert adapter.get_cms_access(uuid4()).model_dump() == {"active": False, "roles": []}
    assert adapter.get_cms_access(editor.id).model_dump() == {"active": True, "roles": []}
    assert adapter.get_cms_access(superuser.id).roles == []
    for operation in (True, False):
        assert adapter.list_manageable_cms_roles(superuser.id, "", grant=operation) == [
            "engineering-page",
            "events",
        ]
    for requester in (editor, outsider, future_admin, expired_admin):
        assert adapter.list_manageable_cms_roles(requester.id, "", grant=True) == []
        assert adapter.list_manageable_cms_roles(requester.id, "", grant=False) == []
    assert adapter.list_manageable_cms_roles(admin.id, "page", grant=True) == ["engineering-page"]
    assert adapter.list_manageable_cms_roles(admin.id, "events", grant=True) == []
    assert adapter.list_manageable_cms_roles(other_admin.id, "", grant=True) == ["events"]

    def change(requester, *, grant=True, role_id="engineering-page"):
        payload = CmsAccessChange(requester_id=requester.id, person_id=editor.id, role_id=role_id)
        return adapter.change_cms_access(payload, grant=grant, actor="discord-bot")

    for role_id in ("engineering-page", "events"):
        assert change(superuser, role_id=role_id) is True
        assert change(superuser, role_id=role_id, grant=False) is True
    for requester in (editor, outsider, future_admin, expired_admin, other_admin):
        with pytest.raises(CmsAccessForbidden):
            change(requester)
    assert change(admin) is True
    assert change(admin) is False
    for requester in (future_admin, expired_admin):
        with pytest.raises(CmsAccessForbidden):
            change(requester, grant=False)
    assert change(other_admin, role_id="events") is True
    assert adapter.get_cms_access(editor.id).roles == ["engineering-page", "events"]
    with pytest.raises(CmsAccessForbidden):
        change(other_admin, grant=False)
    with pytest.raises(CmsAccessForbidden):
        change(admin, grant=False, role_id="events")

    with pytest.raises(CmsAccessForbidden):
        adapter.assign_cms_role_owner(
            "events", "engineering", requester_id=admin.id, actor="discord-bot"
        )
    with pytest.raises(CmsAccessNotFound):
        adapter.assign_cms_role_owner(
            "events", "missing", requester_id=superuser.id, actor="discord-bot"
        )

    def assign(role_id, team_slug):
        return adapter.assign_cms_role_owner(
            role_id, team_slug, requester_id=superuser.id, actor="discord-bot"
        )

    assert assign("events", "engineering") is True
    assert assign("events", "engineering") is False
    assert assign("website-pages", "engineering") is True
    assert adapter.get_cms_access(editor.id).roles == ["engineering-page", "events"]
    assert adapter.list_manageable_cms_roles(admin.id, "", grant=True) == [
        "engineering-page",
        "events",
        "website-pages",
    ]
    assert adapter.list_manageable_cms_roles(other_admin.id, "", grant=True) == []
    with pytest.raises(CmsAccessForbidden):
        change(other_admin, grant=False, role_id="events")
    assert change(admin, grant=False, role_id="events") is True
    assert change(admin, role_id="events") is True
    assert assign("events", "events") is True

    adapter.update_team(engineering.id, TeamUpdate(active=False), actor="fixture")
    assert adapter.list_manageable_cms_roles(superuser.id, "page", grant=True) == []
    assert adapter.list_manageable_cms_roles(superuser.id, "page", grant=False) == [
        "engineering-page",
        "website-pages",
    ]
    with pytest.raises(CmsAccessNotFound):
        change(superuser)
    assert adapter.get_cms_access(editor.id).roles == ["events"]
    assert adapter.list_manageable_cms_roles(admin.id, "", grant=True) == []
    assert adapter.list_manageable_cms_roles(admin.id, "", grant=False) == [
        "engineering-page",
        "website-pages",
    ]
    with pytest.raises(CmsAccessNotFound):
        change(admin)
    assert change(admin, grant=False) is True
    assert change(admin, grant=False) is False
    adapter.update_team(engineering.id, TeamUpdate(active=True), actor="fixture")
    assert change(admin) is True
    adapter.update_person(editor.id, PersonUpdate(active=False), actor="fixture")
    assert adapter.get_cms_access(editor.id).model_dump() == {"active": False, "roles": []}
    with pytest.raises(CmsAccessNotFound):
        change(admin)
    assert change(admin, grant=False) is True
    adapter.update_person(editor.id, PersonUpdate(active=True), actor="fixture")
    assert adapter.get_cms_access(editor.id).roles == ["events"]

    adapter.end_membership(membership.id, today, actor="fixture")
    assert adapter.list_manageable_cms_roles(admin.id, "", grant=False) == []
    with pytest.raises(CmsAccessForbidden):
        change(admin, grant=False)
    adapter.update_person(other_admin.id, PersonUpdate(active=False), actor="fixture")
    assert adapter.list_manageable_cms_roles(other_admin.id, "", grant=False) == []
    with pytest.raises(CmsAccessForbidden):
        change(other_admin, grant=False, role_id="events")
    adapter.update_person(superuser.id, PersonUpdate(active=False), actor="fixture")
    for operation in (True, False):
        assert adapter.list_manageable_cms_roles(superuser.id, "", grant=operation) == []
        with pytest.raises(CmsAccessForbidden):
            change(superuser, role_id="events", grant=operation)
