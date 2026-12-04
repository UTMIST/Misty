from uuid import uuid4

from fastapi.testclient import TestClient

from conftest import build_seed_providers
from contracts.types import PersonCreate, PersonIdentifierCreate
from src.api.app import create_app
from src.api.deps import get_storage
from src.config import get_settings
from src.storage.in_memory import InMemoryStorageAdapter


def test_generation_is_required_and_stale_delete_is_noop(monkeypatch):
    monkeypatch.setenv("API_KEY", "test-key")
    get_settings.cache_clear()
    store = InMemoryStorageAdapter(seed_providers=build_seed_providers())
    person = store.create_person(
        PersonCreate(display_name="Member", primary_email="member@utmist.ca"), actor="test"
    )
    store.create_person_identifier(
        person.id, PersonIdentifierCreate(provider="discord", external_id="123"), actor="test"
    )
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: store
    headers = {"X-API-Key": "test-key"}
    path = f"/people/{person.id}/github"
    old, new = str(uuid4()), str(uuid4())
    with TestClient(app) as client:
        body = dict(discord_id="123", github_id=77, login="member")
        assert client.put(path, json=body, headers=headers).status_code == 422
        assert (
            client.put(path, json={**body, "generation": old}, headers=headers).status_code == 200
        )
        assert (
            client.put(path, json={**body, "generation": new}, headers=headers).status_code == 200
        )
        assert client.delete(path, headers=headers).status_code == 422
        assert (
            client.delete(path, params={"generation": "invalid"}, headers=headers).status_code
            == 422
        )
        assert client.delete(path, params={"generation": new}).status_code == 401
        assert client.delete(path, params={"generation": old}, headers=headers).status_code == 204
        assert client.get(path, headers=headers).json()["generation"] == new
        assert client.delete(path, params={"generation": new}, headers=headers).status_code == 204
        assert client.get(path, headers=headers).status_code == 404
