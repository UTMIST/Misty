from datetime import timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from contracts.types import (
    PersonCreate,
    PersonUpdate,
    TeamCreate,
    TeamMembershipCreate,
    TeamMembershipUpdate,
    TeamUpdate,
)
from src.api.app import create_app
from src.api.deps import get_storage
from src.api.hashing import generate_key


def check_recruitment_access(storage, today):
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

    def join(member, team, **kwargs):
        return storage.create_membership(
            TeamMembershipCreate(person_id=member.id, team_id=team.id, **kwargs), actor="test"
        )

    root, vp, other = person("root", "superuser"), person("vp", "admin"), person("other", "admin")
    director, local = person("director"), person("local")
    eng = storage.create_team(TeamCreate(slug="eng", label="Engineering"), actor="test")
    ops = storage.create_team(TeamCreate(slug="ops", label="Operations"), actor="test")
    membership = join(vp, eng, started_at=today, ended_at=today + timedelta(days=1))
    join(local, eng, is_team_admin=True)
    join(other, ops, started_at=today)
    join(other, eng, started_at=today + timedelta(days=1))
    read, delegated = key("recruitment:read"), key("recruitment:write:delegated")
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    client = TestClient(app)
    base = "/recruitment-access"
    first, second = sorted([str(uuid4()), str(uuid4())])
    owner = f"{base}/roles/{first}/owner"
    change = f"{base}/assignments"
    grant = {"person_id": str(director.id), "department_id": first, "grant": True}

    def actor(p):
        return {**delegated, "X-On-Behalf-Of": str(p.id)}

    def assign(department, team, requester=root):
        return client.put(
            f"{base}/roles/{department}/owner", headers=actor(requester), json={"team_slug": team}
        )

    def roles(p, **params):
        result = client.get(f"{base}/roles", headers=actor(p), params=params)
        assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        return result.json()

    holders = f"{base}/roles/{first}/grants"
    holder = {"person_id": str(director.id), "display_name": director.display_name}

    def grants(p, department=first, **params):
        result = client.get(f"{base}/roles/{department}/grants", headers=actor(p), params=params)
        assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        return result.json()

    def access(p):
        result = client.get(f"{base}/people/{p.id}", headers=read)
        assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
        return result.json()

    def edit(p, **kwargs):
        return client.patch(change, headers=actor(p), json={**grant, **kwargs})

    empty = {"active": True, "department_ids": []}
    changed, same = {"changed": True}, {"changed": False}
    with client:
        path = f"{base}/people/{director.id}"
        assert client.get(path).status_code == 401
        assert client.get(path, headers=key("cms:read")).status_code == 403
        assert client.patch(change, headers=delegated, json=grant).status_code == 400
        assert client.get(holders, headers=delegated).status_code == 400
        for headers in [read, key("admin"), key("cms:configure:delegated")]:
            headers["X-On-Behalf-Of"] = str(root.id)
            assert client.put(owner, headers=headers, json={"team_slug": "eng"}).status_code == 403
            assert client.patch(change, headers=headers, json=grant).status_code == 403
            assert client.get(holders, headers=headers).status_code == 403
        for extra in [
            {"requester_id": str(root.id)},
            {"permission": "review"},
            {"grant": 1},
            {"department_id": "eng"},
        ]:
            assert edit(root, **extra).status_code == 422
        assert edit(root).status_code == 404
        assert assign(first, "missing").status_code == 404
        assert assign(first, "eng", vp).status_code == 403
        assert assign(first, "eng").json() == changed
        assert assign(first, "eng").json() == same
        assert assign(second, "ops").json() == changed
        for p in (root, vp, local, director):
            assert access(p) == empty
        eng_role = {"department_id": first, "team_slug": "eng"}
        ops_role = {"department_id": second, "team_slug": "ops"}
        assert roles(vp) == [eng_role]
        assert roles(other) == [ops_role]
        assert roles(local) == []
        assert roles(root, q="ENG") == [eng_role]
        assert len(roles(root)) == 2
        for p in (other, local, director):
            assert edit(p).status_code == 403
        # An active recipient needs neither team membership nor directory admin.
        assert edit(vp).json() == changed
        assert edit(vp).json() == same
        assert grants(root, q="DIR") == [holder]
        assert grants(vp, q=str(director.id).upper()) == [holder]
        assert grants(vp, q="absent") == []
        for p in (other, local, director):
            assert grants(p) == []
        assert edit(root, department_id=second).json() == changed
        assert access(director) == {**empty, "department_ids": [first, second]}
        assert storage.get_cms_access(director.id).roles == []
        assert edit(director, grant=False).status_code == 403
        storage.update_membership(membership.id, TeamMembershipUpdate(ended_at=today), actor="test")
        assert roles(vp) == []
        assert grants(vp) == []
        assert edit(vp, grant=False).status_code == 403
        assert assign(first, "ops").json() == changed
        assert access(director) == {**empty, "department_ids": [first, second]}
        assert edit(other, grant=False).json() == changed
        assert edit(other, grant=False).json() == same
        assert grants(other) == []
        assert grants(other, second) == [holder]
        assert access(director) == {**empty, "department_ids": [second]}
        assert edit(other).json() == changed
        # The picker can go stale between choosing a role and confirming it.
        assert assign(first, "eng").json() == changed
        assert edit(other, grant=False).status_code == 403
        assert roles(other) == [ops_role]
        assert assign(first, "ops").json() == changed
        storage.update_team(ops.id, TeamUpdate(active=False), actor="test")
        assert access(director) == empty
        assert roles(other) == []
        assert grants(other) == [holder]
        assert len(roles(other, grant=False)) == 2
        assert assign(first, "ops").status_code == 404
        assert edit(root).status_code == 404
        assert edit(other, grant=False).json() == changed
        assert assign(second, "eng").json() == changed
        storage.update_person(director.id, PersonUpdate(active=False), actor="test")
        assert access(director) == {**empty, "active": False}
        assert grants(root, second) == [holder]
        assert edit(root, department_id=second).status_code == 404
        assert edit(root, department_id=second, grant=False).json() == changed
        storage.update_person(root.id, PersonUpdate(active=False), actor="test")
        assert roles(root) == []
        assert assign(first, "eng").status_code == 403
        assert edit(root).status_code == 403
