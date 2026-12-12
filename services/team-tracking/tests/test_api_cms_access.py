from uuid import uuid4

from fastapi.testclient import TestClient

from cms_access_cases import check_cms_access
from conftest import build_seed_role_kinds
from contracts.types import PersonCreate, TeamCreate
from src.api.app import create_app
from src.api.deps import get_storage
from src.api.hashing import generate_key
from src.storage.in_memory import InMemoryStorageAdapter


def test_cms_access_contract():
    check_cms_access(InMemoryStorageAdapter(seed_role_kinds=build_seed_role_kinds()))


def test_cms_access_scopes_and_writes():
    storage = InMemoryStorageAdapter()
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage

    def key(scope):
        token, prefix, key_hash = generate_key()
        storage.create_api_key(
            name=scope, prefix=prefix, key_hash=key_hash, scopes=[scope], actor="test"
        )
        return {"X-API-Key": token}

    configure, writer, reader = (key(f"cms:{scope}") for scope in ("configure", "write", "read"))
    team = storage.create_team(TeamCreate(slug="engineering", label="Engineering"), actor="test")
    requester = storage.create_person(
        PersonCreate(
            display_name="Operator", primary_email="operator@example.com", access_level="superuser"
        ),
        actor="test",
    )
    target = storage.create_person(
        PersonCreate(display_name="Member", primary_email="member@example.com"), actor="test"
    )
    role = {"id": "engineering-page", "team_id": str(team.id)}
    grant = {
        "requester_id": str(requester.id),
        "person_id": str(target.id),
        "role_id": role["id"],
        "grant": True,
    }
    access_path = f"/cms-access/people/{target.id}"
    with TestClient(app) as client:
        assert client.get(access_path).status_code == 401
        assert client.get(access_path, headers=writer).status_code == 403
        assert client.post("/cms-access/roles", json=role, headers=writer).status_code == 403
        created = client.post("/cms-access/roles", json=role, headers=configure)
        assert created.status_code == 201
        assert created.json()["created_by"] == "cms:configure"
        assert client.post("/cms-access/roles", json=role, headers=configure).status_code == 409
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
