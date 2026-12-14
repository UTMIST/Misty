import time
from datetime import date
from uuid import uuid4

from fastapi.testclient import TestClient

from cms_access_cases import check_cms_access, freeze_cms_clock
from conftest import build_seed_role_kinds
from contracts.types import PersonCreate, PersonUpdate, TeamCreate, TeamMembershipCreate
from src.api.app import create_app
from src.api.deps import get_storage
from src.api.hashing import generate_key
from src.storage import in_memory
from src.storage.in_memory import InMemoryStorageAdapter


def test_cms_access_contract(monkeypatch):
    today, other_timezone = freeze_cms_clock(monkeypatch, in_memory)
    try:
        with monkeypatch.context() as process:
            process.setenv("TZ", other_timezone)
            time.tzset()
            assert date.today() != today
            check_cms_access(InMemoryStorageAdapter(seed_role_kinds=build_seed_role_kinds()), today)
    finally:
        time.tzset()


def test_cms_access_scopes_and_writes():
    storage = InMemoryStorageAdapter(seed_role_kinds=build_seed_role_kinds())
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage

    def key(scope, name=None):
        token, prefix, key_hash = generate_key()
        storage.create_api_key(
            name=name or scope, prefix=prefix, key_hash=key_hash, scopes=[scope], actor="test"
        )
        return {"X-API-Key": token}

    writer, reader = (key(f"cms:{scope}") for scope in ("write", "read"))
    team = storage.create_team(TeamCreate(slug="engineering", label="Engineering"), actor="test")
    requester = storage.create_person(
        PersonCreate(
            display_name="Operator", primary_email="operator@example.com", access_level="admin"
        ),
        actor="test",
    )
    target = storage.create_person(
        PersonCreate(display_name="Member", primary_email="member@example.com"), actor="test"
    )
    provisioner = storage.create_person(
        PersonCreate(
            display_name="Provisioner",
            primary_email="provisioner@example.com",
            access_level="superuser",
        ),
        actor="test",
    )
    delegated = key("cms:configure:delegated", "discord-bot")
    for person in (requester, target):
        storage.create_membership(
            TeamMembershipCreate(person_id=person.id, team_id=team.id), actor="test"
        )
    grant = {
        "requester_id": str(requester.id),
        "person_id": str(target.id),
        "role_id": "engineering-page",
        "grant": True,
    }
    access_path = f"/cms-access/people/{target.id}"
    with TestClient(app) as client:
        assert client.get(access_path).status_code == 401
        assert client.get(access_path, headers=writer).status_code == 403
        owner_path = "/cms-access/roles/engineering-page/owner"
        options_path = "/cms-access/role-options"
        owner = {"team_slug": "engineering"}
        delegated_admin = {**delegated, "X-On-Behalf-Of": str(requester.id)}
        delegated_superuser = {**delegated, "X-On-Behalf-Of": str(provisioner.id)}
        assert client.get(options_path, headers=delegated_admin).status_code == 403
        assert client.get(options_path, headers=delegated).status_code == 400
        options = client.get(options_path, headers=delegated_superuser)
        assert options.status_code == 200
        assert options.json() == [
            "careers",
            "content-sections",
            "engineering-page",
            "events",
            "media",
            "partners",
            "people",
            "posts",
            "site-settings",
            "startups",
            "website-pages",
        ]
        assert client.put(owner_path, json=owner, headers=delegated_admin).status_code == 403
        assert (
            client.put(
                owner_path,
                json=owner,
                headers={**writer, "X-On-Behalf-Of": str(provisioner.id)},
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/cms-access/roles/proofs/owner", json=owner, headers=delegated_superuser
            ).status_code
            == 422
        )
        assert client.put(owner_path, json=owner, headers=delegated_superuser).json() == {
            "changed": True
        }
        assert client.put(owner_path, json=owner, headers=delegated_superuser).json() == {
            "changed": False
        }
        storage.update_person(provisioner.id, PersonUpdate(active=False), actor="test")
        assert client.put(owner_path, json=owner, headers=delegated_superuser).status_code == 403
        query = {"requester_id": str(requester.id), "q": "ENGINEERING"}
        assert client.get("/cms-access/roles", params=query, headers=writer).status_code == 403
        roles = client.get("/cms-access/roles", params=query, headers=reader)
        assert roles.headers["cache-control"] == "no-store"
        assert roles.json() == ["engineering-page"]
        denied = client.patch("/cms-access/assignments", json=grant, headers=reader)
        assert denied.status_code == 403
        assert denied.json() == {"detail": "missing scope: cms:write"}
        assert (
            client.patch(
                "/cms-access/assignments", json={**grant, "role_id": "proofs"}, headers=writer
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/cms-access/assignments", json={**grant, "actor": "operator"}, headers=writer
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/cms-access/assignments",
                json={**grant, "requester_id": str(target.id)},
                headers=writer,
            ).status_code
            == 403
        )
        assert (
            client.patch(
                "/cms-access/assignments", json={**grant, "person_id": str(uuid4())}, headers=writer
            ).status_code
            == 404
        )
        assert client.patch("/cms-access/assignments", json=grant, headers=writer).json() == {
            "changed": True
        }
        access = client.get(access_path, headers=reader)
        assert access.headers["cache-control"] == "no-store"
        assert access.json() == {"active": True, "roles": ["engineering-page"]}
        assert client.patch(
            "/cms-access/assignments", json={**grant, "grant": False}, headers=writer
        ).json() == {"changed": True}
        assert client.get(access_path, headers=reader).json() == {"active": True, "roles": []}
