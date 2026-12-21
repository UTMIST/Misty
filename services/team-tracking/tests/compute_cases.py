from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from contracts.types import PersonCreate, PersonUpdate
from src.api.app import create_app
from src.api.deps import get_storage
from src.api.hashing import generate_key


def moving_clock(monkeypatch, storage_module):
    now = [datetime.now(timezone.utc)]
    monkeypatch.setattr(storage_module, "_now", lambda: now[0])

    def advance(**length):
        now[0] += timedelta(**length)
        return now[0]

    return advance


def check_compute_access(storage, advance):
    def key(scope):
        token, prefix, digest = generate_key()
        storage.create_api_key(
            name=scope, prefix=prefix, key_hash=digest, scopes=[scope], actor="test"
        )
        return {"X-API-Key": token}

    def person(name, level="member"):
        return storage.create_person(
            PersonCreate(
                display_name=name, primary_email=f"{name}@example.com", access_level=level
            ),
            actor="test",
        )

    root, mod, peer = person("root", "superuser"), person("mod", "admin"), person("peer", "admin")
    member, bystander = person("member"), person("bystander")
    read, delegated = key("compute:read"), key("compute:write:delegated")
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    client = TestClient(app)
    change = "/compute-access/bans"
    ban = {"person_id": str(member.id), "banned": True, "reason": "mining"}

    def actor(p):
        return {**delegated, "X-On-Behalf-Of": str(p.id)}

    def edit(p, **kwargs):
        return client.patch(change, headers=actor(p), json={**ban, **kwargs})

    def lift(p, target=member):
        body = {"person_id": str(target.id), "banned": False}
        return client.patch(change, headers=actor(p), json=body)

    def access(p):
        result = client.get(f"/compute-access/people/{p.id}", headers=read)
        assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        return result.json()

    allowed = {"active": True, "banned": False, "reason": None, "expires_at": None}
    changed, same = {"changed": True}, {"changed": False}
    with client:
        path = f"/compute-access/people/{member.id}"
        assert client.get(path).status_code == 401
        assert client.get(path, headers=key("recruitment:read")).status_code == 403
        assert client.patch(change, headers=delegated, json=ban).status_code == 400
        for headers in [read, key("admin"), key("recruitment:write:delegated")]:
            headers["X-On-Behalf-Of"] = str(root.id)
            assert client.patch(change, headers=headers, json=ban).status_code == 403
        for extra in [
            {"requester_id": str(root.id)},
            {"banned": 1},
            {"reason": None},
            {"reason": "  "},
            {"reason": "x" * 201},
            {"reason": "a\x00b"},
            {"days": 0},
            {"days": 366},
            {"days": "7"},
            {"banned": False},
            {"banned": False, "reason": None, "days": 7},
        ]:
            assert edit(root, **extra).status_code == 422
        assert access(member) == allowed
        assert access(SimpleNamespace(id=uuid4())) == {**allowed, "active": False}
        assert lift(mod).json() == same
        for p in (member, bystander):
            assert edit(p).status_code == 403
            assert edit(p, person_id=str(uuid4())).status_code == 403
        assert edit(mod, person_id=str(uuid4())).status_code == 404
        # An admin can act on members only; a superuser can act on anyone.
        for target in (peer, root, mod):
            assert edit(mod, person_id=str(target.id)).status_code == 403
        assert edit(root, person_id=str(peer.id)).json() == changed
        assert lift(mod, peer).status_code == 403
        assert access(peer)["banned"] is True
        assert lift(root, peer).json() == changed

        assert edit(mod).json() == changed
        assert access(member) == {**allowed, "banned": True, "reason": "mining"}
        assert access(bystander) == allowed
        # A new ban replaces the one in force.
        until = advance(seconds=0) + timedelta(days=7)
        assert edit(peer, reason=" shared account ", days=7).json() == changed
        current = access(member)
        assert datetime.fromisoformat(current.pop("expires_at")) == until
        assert current == {"active": True, "banned": True, "reason": "shared account"}
        advance(days=7)
        assert access(member) == allowed
        assert lift(mod).json() == same
        assert edit(mod, days=1).json() == changed
        assert lift(peer).json() == changed
        assert lift(peer).json() == same
        assert access(member) == allowed

        assert edit(root).json() == changed
        storage.update_person(member.id, PersonUpdate(active=False), actor="test")
        assert access(member) == {**allowed, "active": False, "banned": True, "reason": "mining"}
        storage.update_person(mod.id, PersonUpdate(active=False), actor="test")
        assert lift(mod).status_code == 403
        assert access(member)["banned"] is True
