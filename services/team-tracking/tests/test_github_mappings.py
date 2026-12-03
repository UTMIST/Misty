import pytest
from fastapi.testclient import TestClient

from contracts.github import GitHubProviderError
from contracts.types import TeamCreate, TeamUpdate
from src.api.app import create_app
from src.api.deps import get_github_teams, get_storage
from src.config import get_settings
from src.storage.in_memory import InMemoryStorageAdapter


class Provider:
    organization_id = 123
    calls = 0
    unavailable = False
    name = "renamed"

    def inspect(self, team_id, *, organization_id):
        assert organization_id == 123
        self.calls += 1
        if self.unavailable:
            raise GitHubProviderError("not_found")
        return dict(organization_id=123, team_id=team_id, slug=self.name, name=self.name)

    def provision(
        self, team_id, *, organization_id, attempt_id, reconcile_only, recovery_team_id=None
    ):
        assert organization_id == 123 and attempt_id is not None
        self.calls += 1
        if not reconcile_only:
            raise GitHubProviderError("provider_unavailable")
        return dict(organization_id=123, team_id=77, slug="created", name="created")


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("API_KEY", "test-key")
    get_settings.cache_clear()
    store = InMemoryStorageAdapter()
    provider = Provider()
    team = store.create_team(TeamCreate(slug="ops", label="Ops"), actor="seed")
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: store
    app.dependency_overrides[get_github_teams] = lambda: provider
    with TestClient(app) as client:
        yield client, store, provider, team


def test_explicit_adoption_rename_retirement_and_no_reactivation(setup):
    client, store, provider, team = setup
    path = f"/teams/{team.id}/github-team"
    assert client.post(path, json={"mode": "adopt", "github_team_id": 77}).status_code == 401
    headers = {"X-API-Key": "test-key"}
    assert (
        client.post(path, headers=headers, json={"mode": "adopt", "github_team_id": 77}).status_code
        == 422
    )
    assert provider.calls == 0
    result = client.post(
        path,
        headers=headers,
        json={"mode": "adopt", "github_team_id": 77, "adoption_reviewed": True},
    )
    assert result.status_code == 200
    assert result.json()["status"] == "active"
    provider.name = "new-name"
    assert client.post(path + "/reconcile", headers=headers).json()["slug"] == "new-name"
    other = store.create_team(TeamCreate(slug="other", label="Other"), actor="seed")
    assert (
        client.post(
            f"/teams/{other.id}/github-team",
            headers=headers,
            json={"mode": "adopt", "github_team_id": 77, "adoption_reviewed": True},
        ).status_code
        == 409
    )
    store.update_team(team.id, TeamUpdate(active=False), actor="admin")
    assert client.get(path, headers=headers).json()["status"] == "inactive"
    store.update_team(team.id, TeamUpdate(active=True), actor="admin")
    assert client.get(path, headers=headers).json()["status"] == "inactive"


@pytest.mark.parametrize("rejection", ["provider_rejection", "wrong_organization", "wrong_team"])
def test_rejected_adoption_leaves_no_reservation_and_accepts_correction(setup, rejection):
    client, store, provider, team = setup
    path = f"/teams/{team.id}/github-team"
    headers = {"X-API-Key": "test-key"}
    inspect = provider.inspect

    def wrong_candidate(team_id, *, organization_id):
        if team_id == 77:
            return inspect(team_id, organization_id=organization_id)
        assert team_id == 88 and organization_id == 123
        if rejection == "provider_rejection":
            raise GitHubProviderError("organization_mismatch")
        return {
            "organization_id": 456 if rejection == "wrong_organization" else 123,
            "team_id": 99 if rejection == "wrong_team" else team_id,
            "slug": "wrong",
            "name": "Wrong",
        }

    provider.inspect = wrong_candidate
    body = {"mode": "adopt", "github_team_id": 88, "adoption_reviewed": True}
    assert client.post(path, headers=headers, json=body).status_code == 409
    assert store.get_github_mapping(team.id) is None
    response = client.post(path, headers=headers, json={**body, "github_team_id": 77})
    assert response.status_code == 200
    assert response.json()["github_team_id"] == 77 and response.json()["status"] == "active"


def test_uncertain_create_cannot_be_retried_but_can_reconcile(setup):
    client, store, provider, team = setup
    path = f"/teams/{team.id}/github-team"
    headers = {"X-API-Key": "test-key"}
    assert client.post(path, headers=headers, json={"mode": "provision"}).status_code == 502
    assert client.get(path, headers=headers).json()["status"] == "pending"
    assert client.post(path, headers=headers, json={"mode": "provision"}).status_code == 409
    assert provider.calls == 1
    assert client.post(path + "/reconcile", headers=headers).json()["github_team_id"] == 77
    provider.unavailable = True
    assert client.post(path + "/reconcile", headers=headers).status_code == 502
    saved = store.get_github_mapping(team.id)
    assert client.get(path, headers=headers).status_code == 502
    assert store.get_github_mapping(team.id) == saved
    provider.unavailable = False
    assert client.get(path, headers=headers).json()["github_team_id"] == 77


def test_mapping_contract():
    from github_mapping_contract import check_github_mapping_contract

    check_github_mapping_contract(InMemoryStorageAdapter())


def test_plain_team_write_scope_cannot_manage_github(setup):
    from src.api.hashing import generate_key

    client, store, provider, team = setup
    token, prefix, hashed = generate_key()
    store.create_api_key(
        name="ordinary", prefix=prefix, key_hash=hashed, scopes=["teams:write"], actor="admin"
    )
    response = client.post(
        f"/teams/{team.id}/github-team", headers={"X-API-Key": token}, json={"mode": "provision"}
    )
    assert response.status_code == 403
    assert store.get_github_mapping(team.id) is None and provider.calls == 0


def test_definitive_prewrite_failure_can_retry(setup):
    client, store, provider, team = setup
    path = f"/teams/{team.id}/github-team"
    headers = {"X-API-Key": "test-key"}

    def rejected(*args, **kwargs):
        raise GitHubProviderError("provider_unavailable", retryable=True)

    provider.provision = rejected
    assert client.post(path, headers=headers, json={"mode": "provision"}).status_code == 502
    assert store.get_github_mapping(team.id).status == "retryable"
    provider.provision = lambda *args, **kwargs: dict(
        organization_id=123, team_id=77, slug="created", name="Created"
    )
    response = client.post(path, headers=headers, json={"mode": "provision"})
    assert response.status_code == 200 and response.json()["status"] == "active"


@pytest.mark.parametrize("operation", ["read", "reconcile"])
def test_auxiliary_lookup_failure_keeps_mapping_active(setup, operation):
    client, store, provider, team = setup
    store.reserve_github_mapping(team.id, 123, actor="admin", github_team_id=77)
    store.finish_github_mapping(team.id, 123, 77, "old", "Old", actor="admin")

    def unavailable(*args, **kwargs):
        raise GitHubProviderError("inspection_unavailable")

    provider.inspect = unavailable
    path = f"/teams/{team.id}/github-team"
    headers = {"X-API-Key": "test-key"}
    response = (
        client.get(path, headers=headers)
        if operation == "read"
        else client.post(path + "/reconcile", headers=headers)
    )
    assert response.status_code == 502
    assert store.get_github_mapping(team.id).status == "active"


def test_connector_rejection_leaves_existing_mapping_unchanged(setup):
    import httpx
    from src.providers.github_teams import HttpGitHubTeamsClient

    client, store, _, team = setup
    store.reserve_github_mapping(team.id, 123, actor="admin", github_team_id=77)
    store.finish_github_mapping(team.id, 123, 77, "existing", "Existing", actor="admin")
    before = store.get_github_mapping(team.id)

    def handle(request):
        assert request.url.params["organization_id"] == "123"
        return httpx.Response(409, json={"detail": {"code": "organization_mismatch"}})

    provider = HttpGitHubTeamsClient(
        url="https://connector.example",
        key="fake",
        organization_id=456,
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    client.app.dependency_overrides[get_github_teams] = lambda: provider
    assert (
        client.get(f"/teams/{team.id}/github-team", headers={"X-API-Key": "test-key"}).status_code
        == 502
    )
    assert store.get_github_mapping(team.id) == before


@pytest.mark.parametrize(
    "status,detail",
    [
        (401, "Invalid or missing X-API-Key"),
        (403, "missing scope: github-teams:manage"),
        (409, {"code": "name_conflict", "uncertain": False, "retryable": True}),
        (409, {"code": "organization_mismatch", "uncertain": False, "retryable": True}),
    ],
)
def test_correcting_prewrite_rejection_allows_one_create(setup, status, detail):
    import json
    import httpx
    from src.providers.github_teams import HttpGitHubTeamsClient

    client, store, _, team = setup
    wrong_org = isinstance(detail, dict) and detail["code"] == "organization_mismatch"
    allowed = False
    attempts = []
    creates = []

    def handle(request):
        body = json.loads(request.content)
        assert body["organization_id"] == (456 if wrong_org and not allowed else 123)
        attempts.append(body["attempt_id"])
        if not allowed:
            return httpx.Response(status, json={"detail": detail})
        creates.append(body)
        return httpx.Response(
            200, json={"organization_id": 123, "team_id": 77, "slug": "created", "name": "Created"}
        )

    provider = HttpGitHubTeamsClient(
        url="https://connector.example",
        key="fake",
        organization_id=456 if wrong_org else 123,
        client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    client.app.dependency_overrides[get_github_teams] = lambda: provider
    path = f"/teams/{team.id}/github-team"
    headers = {"X-API-Key": "test-key"}
    assert client.post(path, headers=headers, json={"mode": "provision"}).status_code in (409, 502)
    assert store.get_github_mapping(team.id).status == "retryable"
    allowed = True
    provider.organization_id = 123
    assert client.post(path, headers=headers, json={"mode": "provision"}).status_code == 200
    assert client.post(path, headers=headers, json={"mode": "provision"}).status_code == 409
    assert store.get_github_mapping(team.id).organization_id == 123
    assert len(creates) == 1 and len(set(attempts)) == 2


def test_retirement_during_inspection_cannot_return_active_with_matching_metadata(setup):
    client, store, provider, team = setup
    path = f"/teams/{team.id}/github-team"
    headers = {"X-API-Key": "test-key"}
    store.reserve_github_mapping(team.id, 123, actor="admin", github_team_id=77)
    store.finish_github_mapping(team.id, 123, 77, provider.name, provider.name, actor="admin")
    inspect = provider.inspect

    def inspect_after_retirement(team_id, *, organization_id):
        store.deactivate_github_mapping(team.id, actor="admin")
        return inspect(team_id, organization_id=organization_id)

    provider.inspect = inspect_after_retirement
    result = client.get(path, headers=headers)
    assert result.status_code == 200
    assert result.json()["status"] == "inactive"


def test_reconcile_passes_numeric_hint_only_for_an_unbound_attempt(setup):
    client, store, provider, team = setup
    path = f"/teams/{team.id}/github-team/reconcile"
    headers = {"X-API-Key": "test-key"}
    reservation = store.reserve_github_mapping(team.id, 123, actor="admin")

    returned_id = 99

    def recover(team_id, *, organization_id, attempt_id, reconcile_only, recovery_team_id):
        assert (team_id, organization_id, attempt_id) == (team.id, 123, reservation.attempt_id)
        assert reconcile_only and recovery_team_id == 77
        return {
            "organization_id": 123,
            "team_id": returned_id,
            "slug": "renamed",
            "name": "Renamed",
        }

    provider.provision = recover
    assert client.post(path, headers=headers, params={"github_team_id": 77}).status_code == 409
    assert store.get_github_mapping(team.id) == reservation
    returned_id = 77
    response = client.post(path, headers=headers, params={"github_team_id": 77})
    assert response.status_code == 200
    assert response.json()["github_team_id"] == 77
    assert client.post(path, headers=headers, params={"github_team_id": 88}).status_code == 409
