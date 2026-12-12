from datetime import date, timedelta
from uuid import uuid4

import pytest

from contracts.cms import (
    CmsAccessChange,
    CmsAccessForbidden,
    CmsAccessNotFound,
    CmsRoleCreate,
    CmsRoleExists,
)
from contracts.types import PersonCreate, PersonUpdate, TeamCreate, TeamMembershipCreate, TeamUpdate


def check_cms_access(adapter):
    def create_person(name, access_level="member"):
        return adapter.create_person(
            PersonCreate(
                display_name=name, primary_email=f"{name}@example.com", access_level=access_level
            ),
            actor="fixture",
        )

    vp = create_person("vp")
    editor = create_person("editor")
    other_vp = create_person("other-vp")
    admin = create_person("admin", "admin")
    superuser = create_person("superuser", "superuser")
    engineering = adapter.create_team(
        TeamCreate(slug="engineering", label="Engineering"), actor="fixture"
    )
    events = adapter.create_team(TeamCreate(slug="events", label="Events"), actor="fixture")
    executive_seat = adapter.create_membership(
        TeamMembershipCreate(person_id=vp.id, team_id=engineering.id, role_kind_id="executive"),
        actor="fixture",
    )
    adapter.create_membership(
        TeamMembershipCreate(person_id=other_vp.id, team_id=events.id, role_kind_id="executive"),
        actor="fixture",
    )
    adapter.create_membership(
        TeamMembershipCreate(person_id=admin.id, team_id=engineering.id, is_team_admin=True),
        actor="fixture",
    )
    role = CmsRoleCreate(id="engineering-page", team_id=engineering.id)
    assert adapter.create_cms_role(role, actor="operator").created_by == "operator"
    adapter.create_cms_role(CmsRoleCreate(id="events", team_id=events.id), actor="operator")
    with pytest.raises(CmsRoleExists):
        adapter.create_cms_role(role, actor="operator")
    with pytest.raises(ValueError, match="active team"):
        adapter.create_cms_role(CmsRoleCreate(id="missing-team", team_id=uuid4()), actor="operator")

    assert adapter.get_cms_access(uuid4()).model_dump() == {"active": False, "roles": []}
    assert adapter.get_cms_access(vp.id).model_dump() == {"active": True, "roles": []}

    assert adapter.list_manageable_cms_roles(vp.id, "page", grant=True) == ["engineering-page"]
    assert adapter.list_manageable_cms_roles(other_vp.id, "", grant=True) == ["events"]
    assert adapter.list_manageable_cms_roles(admin.id, "", grant=True) == []
    assert adapter.list_manageable_cms_roles(superuser.id, "", grant=True) == [
        "engineering-page",
        "events",
    ]

    def change(requester, *, grant=True, role_id="engineering-page"):
        payload = CmsAccessChange(requester_id=requester.id, person_id=editor.id, role_id=role_id)
        return adapter.change_cms_access(payload, grant=grant, actor="discord-bot")

    for requester in (other_vp, admin, editor):
        with pytest.raises(CmsAccessForbidden):
            change(requester)
    assert change(vp) is True
    assert change(vp) is False
    assert change(superuser, role_id="events") is True
    assert adapter.get_cms_access(editor.id).roles == ["engineering-page", "events"]
    with pytest.raises(CmsAccessForbidden):
        change(other_vp, grant=False)

    adapter.end_membership(executive_seat.id, date.today(), actor="fixture")
    adapter.create_membership(
        TeamMembershipCreate(
            person_id=vp.id,
            team_id=engineering.id,
            role_kind_id="executive",
            started_at=date.today() + timedelta(days=1),
        ),
        actor="fixture",
    )
    with pytest.raises(CmsAccessForbidden):
        change(vp, grant=False)
    assert adapter.list_manageable_cms_roles(vp.id, "", grant=False) == []

    adapter.update_team(engineering.id, TeamUpdate(active=False), actor="fixture")
    assert adapter.get_cms_access(editor.id).roles == ["events"]
    assert adapter.list_manageable_cms_roles(superuser.id, "", grant=True) == ["events"]
    assert adapter.list_manageable_cms_roles(superuser.id, "", grant=False) == [
        "engineering-page",
        "events",
    ]
    assert change(superuser, grant=False) is True
    assert change(superuser, grant=False) is False
    adapter.update_team(engineering.id, TeamUpdate(active=True), actor="fixture")
    assert change(superuser) is True
    adapter.update_person(editor.id, PersonUpdate(active=False), actor="fixture")
    assert adapter.get_cms_access(editor.id).model_dump() == {"active": False, "roles": []}
    with pytest.raises(CmsAccessNotFound):
        change(superuser)
    assert change(superuser, grant=False) is True
    adapter.update_person(editor.id, PersonUpdate(active=True), actor="fixture")
    assert adapter.get_cms_access(editor.id).roles == ["events"]

    for index in range(26):
        adapter.create_cms_role(
            CmsRoleCreate(id=f"role-{index:02}", team_id=events.id), actor="operator"
        )
    assert adapter.list_manageable_cms_roles(superuser.id, "role-", grant=True) == [
        f"role-{index:02}" for index in range(25)
    ]
    adapter.update_person(superuser.id, PersonUpdate(active=False), actor="fixture")
    assert adapter.list_manageable_cms_roles(superuser.id, "", grant=False) == []
