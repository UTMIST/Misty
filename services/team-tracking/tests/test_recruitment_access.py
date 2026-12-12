from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from contracts.recruitment import RecruitmentAccessChange, RecruitmentAccessForbidden
from contracts.types import PersonCreate, PersonUpdate
from src.api.deps import get_storage
from src.api.app import create_app
from src.api.hashing import generate_key
from src.storage.in_memory import InMemoryStorageAdapter


def make_person(store, name, level="member"):
    return store.create_person(
        PersonCreate(display_name=name, primary_email=f"{name}@example.test", access_level=level),
        actor="fixture",
    )


def check_recruitment_access(store):
    operator = make_person(store, "operator", "superuser")
    admin = make_person(store, "admin", "admin")
    reviewer = make_person(store, "reviewer")
    change = RecruitmentAccessChange(
        requester_id=operator.id, person_id=reviewer.id, department_id="research", grant=True
    )
    assert store.get_recruitment_access(admin.id).department_ids == []
    assert not store.get_recruitment_access(uuid4()).active
    with pytest.raises(RecruitmentAccessForbidden):
        store.change_recruitment_access(
            change.model_copy(update={"requester_id": admin.id}), actor="bot"
        )
    assert store.change_recruitment_access(change, actor="bot")
    assert not store.change_recruitment_access(change, actor="bot")
    assert store.change_recruitment_access(
        change.model_copy(update={"department_id": "engineering"}), actor="bot"
    )
    assert store.get_recruitment_access(reviewer.id).department_ids == ["engineering", "research"]

    store.update_person(reviewer.id, PersonUpdate(active=False), actor="fixture")
    assert store.get_recruitment_access(reviewer.id).model_dump() == {
        "active": False,
        "department_ids": [],
    }
    revoke = change.model_copy(update={"grant": False})
    assert store.change_recruitment_access(revoke, actor="bot")
    assert not store.change_recruitment_access(revoke, actor="bot")
    store.update_person(reviewer.id, PersonUpdate(active=True), actor="fixture")
    assert store.get_recruitment_access(reviewer.id).department_ids == ["engineering"]
    assert store.change_recruitment_access(change, actor="bot")


def test_recruitment_access_contract():
    check_recruitment_access(InMemoryStorageAdapter())


def test_http_scopes_and_requester_authorization():
    store = InMemoryStorageAdapter()
    operator = make_person(store, "operator", "superuser")
    member = make_person(store, "member")

    def key(scope):
        token, prefix, digest = generate_key()
        store.create_api_key(
            name=scope, prefix=prefix, key_hash=digest, scopes=[scope], actor="test"
        )
        return {"X-API-Key": token}

    reader, writer = key("recruitment:read"), key("recruitment:write")
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: store
    read = f"/recruitment-access/people/{member.id}"
    write = "/recruitment-access/assignments"
    payload = {
        "requester_id": str(operator.id),
        "person_id": str(member.id),
        "department_id": "research",
        "grant": True,
    }
    with TestClient(app) as client:
        assert client.get(read, headers=writer).status_code == 403
        assert client.patch(write, json=payload, headers=reader).status_code == 403
        assert (
            client.patch(
                write, json={**payload, "requester_id": str(member.id)}, headers=writer
            ).status_code
            == 403
        )
        assert (
            client.patch(
                write, json={**payload, "department_id": "Research!"}, headers=writer
            ).status_code
            == 422
        )
        assert client.patch(write, json=payload, headers=writer).json() == {"changed": True}
        response = client.get(read, headers=reader)
        assert response.json() == {"active": True, "department_ids": ["research"]}
        assert response.headers["Cache-Control"] == "no-store"
