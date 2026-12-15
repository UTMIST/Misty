from uuid import uuid4

from fastapi.testclient import TestClient

from contracts.types import PersonCreate, PersonUpdate
from src.api.app import create_app
from src.api.deps import get_storage
from src.api.hashing import generate_key


def check_recruitment_access(storage):
    def key(scope):
        token, prefix, digest = generate_key()
        storage.create_api_key(
            name=scope, prefix=prefix, key_hash=digest, scopes=[scope], actor="test"
        )
        return {"X-API-Key": token}

    def person(level):
        return storage.create_person(
            PersonCreate(
                display_name=level, primary_email=f"{level}@example.com", access_level=level
            ),
            actor="test",
        )

    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    manager, target = person("superuser"), person("admin")
    read = key("recruitment:read")
    delegate = key("recruitment:write:delegated")
    write = {**delegate, "X-On-Behalf-Of": str(manager.id)}
    path = f"/recruitment-access/people/{target.id}"
    change = "/recruitment-access/assignments"
    first, second = str(uuid4()), str(uuid4())
    grant = {
        "person_id": str(target.id),
        "department_id": first,
        "permission": "review",
        "grant": True,
    }
    empty = {"active": True, "review": [], "manage_postings": []}
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        assert client.get(path, headers=key("cms:read")).status_code == 403
        assert client.get(path, headers=read).json() == empty
        assert client.patch(change, headers=read, json=grant).status_code == 403
        assert client.patch(change, headers=delegate, json=grant).status_code == 400
        assert (
            client.patch(
                change, headers={**delegate, "X-On-Behalf-Of": str(target.id)}, json=grant
            ).status_code
            == 403
        )
        assert (
            client.patch(
                change, headers=write, json={**grant, "requester_id": str(manager.id)}
            ).status_code
            == 422
        )
        assert client.patch(change, headers=write, json=grant).json() == {"changed": True}
        assert client.patch(change, headers=write, json=grant).json() == {"changed": False}
        manage = {**grant, "permission": "manage_postings"}
        for dept in [first, second]:
            assert client.patch(
                change, headers=write, json={**manage, "department_id": dept}
            ).json() == {"changed": True}
        assert client.get(path, headers=read).json() == {
            "active": True,
            "review": [first],
            "manage_postings": sorted([first, second]),
        }
        assert client.patch(change, headers=write, json={**manage, "grant": False}).json() == {
            "changed": True
        }
        assert client.get(path, headers=read).json() == {
            "active": True,
            "review": [first],
            "manage_postings": [second],
        }
        storage.update_person(target.id, PersonUpdate(active=False), actor="test")
        assert client.get(path, headers=read).json() == {**empty, "active": False}
        assert client.patch(change, headers=write, json=grant).status_code == 404
        assert client.patch(change, headers=write, json={**grant, "grant": False}).json() == {
            "changed": True
        }
        storage.update_person(manager.id, PersonUpdate(active=False), actor="test")
        assert client.patch(change, headers=write, json=manage).status_code == 403
