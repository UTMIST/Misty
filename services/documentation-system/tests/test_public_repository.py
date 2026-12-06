import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, delete

from contracts.public_repository import Enrollment, Evidence, RepositoryError
from src.api.app import create_app
from src.api.deps import get_public_repositories, get_storage
from src.config import get_settings
from src.storage.in_memory import InMemoryStorageAdapter
from src.storage.postgres import PostgresStorageAdapter
from src.storage.schema import repository_daily_spend
from platform_auth import generate_key

DAY = date(2000, 1, 1)
AUTH = {"X-API-Key": "dev-api-key-change-me"}
REPO = {"repository_id": 177, "organization_id": 42, "name": "Demo"}


@pytest.fixture(params=["memory", "postgres"])
def adapter(request):
    if request.param == "memory":
        yield InMemoryStorageAdapter()
        return
    if os.getenv("RUN_PG_TESTS") != "1":
        pytest.skip("requires disposable catalog database")
    engine = create_engine(get_settings().database_url)
    try:
        with engine.begin() as conn:
            conn.execute(delete(repository_daily_spend).where(repository_daily_spend.c.day == DAY))
        yield PostgresStorageAdapter(engine)
    finally:
        engine.dispose()


def test_concurrent_daily_reservations_and_enrollment_generation(adapter):
    with ThreadPoolExecutor(max_workers=5) as workers:
        assert (
            sum(workers.map(lambda _: adapter.reserve_repository_spend(DAY, 50, 100), range(5)))
            == 2
        )
    row = Enrollment(**{**REPO, "name": "demo"}, generation=uuid4(), created_by="maintainer")
    assert adapter.enroll_repository(row) == row
    try:
        assert adapter.get_repository("DeMo") == row
        with pytest.raises(ValueError):
            adapter.enroll_repository(row)
        assert not adapter.remove_repository("demo", uuid4())
    finally:
        assert adapter.remove_repository("demo", row.generation)
    assert adapter.get_repository("demo") is None


def test_public_policy_enrollment_replacement_and_spending(monkeypatch):
    monkeypatch.setenv("GITHUB_QA_DAILY_CENTS", "100")
    storage = InMemoryStorageAdapter()
    token, prefix, key_hash = generate_key("doc_")
    storage.create_api_key(
        name="bot", prefix=prefix, key_hash=key_hash, scopes=["github-public:read"], actor="setup"
    )
    bot = {"X-API-Key": token}

    class Provider:
        checks = 0
        deny = False

        async def check(self, repo):
            self.checks += 1
            if self.deny:
                raise RepositoryError("access_denied")

        async def read(self, selection):
            assert selection.repository.name == "demo"
            # Removal while MCP is returning must discard its whole response.
            storage.remove_repository("demo", storage.get_repository("demo").generation)
            return Evidence(
                repository=selection.repository,
                branch="main",
                commit="a" * 40,
                excerpts=[],
                warnings=[],
            )

    provider = Provider()
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_public_repositories] = lambda: provider
    with TestClient(app) as client:
        assert client.post("/github/public/enroll", json=REPO, headers=bot).status_code == 403
        assert client.post("/github/public/demo/admit", headers=bot).status_code == 403
        assert provider.checks == 0
        created = client.post("/github/public/enroll", json=REPO, headers=AUTH)
        assert created.status_code == 201
        generation = created.json()["generation"]
        assert client.post("/github/public/demo/admit", headers=bot).json() == {
            "generation": generation
        }
        before_cap = provider.checks
        assert client.post("/github/public/demo/admit", headers=bot).status_code == 429
        assert provider.checks == before_cap
        provider.deny = True
        check = "/github/public/demo/check?generation=" + generation
        assert client.post(check, headers=bot).status_code == 403
        provider.deny = False
        assert (
            client.post(
                "/github/public/demo/read",
                headers=bot,
                json={"generation": generation, "terms": ["auth"]},
            ).status_code
            == 403
        )
        new = client.post("/github/public/enroll", json=REPO, headers=AUTH).json()
        assert new["generation"] != generation
        assert client.post(check, headers=bot).status_code == 403
        assert (
            client.delete("/github/public/demo?generation=" + generation, headers=AUTH).status_code
            == 404
        )


def test_connector_wire_request_and_untrusted_response(monkeypatch):
    import httpx
    from contracts.public_repository import Repository, Selection
    from src.fetch.public_repository import HttpPublicRepositories

    repo = Repository(**REPO)
    selection = Selection(repository=repo, terms=["guard"])
    commit = "a" * 40
    url = f"https://github.com/UTMIST/demo/blob/{commit}/guard.py#L1-L1"
    excerpt = {
        "path": "guard.py",
        "text": "guard()",
        "first_line": 1,
        "last_line": 1,
        "url": url,
        "blob": "b" * 40,
    }
    reply = {
        "branch": "main",
        "commit": commit,
        "repository": repo.model_dump(),
        "excerpts": [excerpt],
        "warnings": [],
    }

    def respond(request):
        import json

        assert request.headers["X-API-Key"] == "scoped-key"
        assert (
            request.url.path == "/github/public/read"
            and json.loads(request.content) == selection.model_dump()
        )
        return httpx.Response(200, json=reply)

    constructor = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: constructor(**kw, transport=httpx.MockTransport(respond))
    )
    client = HttpPublicRepositories("https://connectors.invalid", "scoped-key")
    assert asyncio.run(client.read(selection)).excerpts[0].url == url
    excerpt["url"] = "https://elsewhere.invalid/forged"
    with pytest.raises(RepositoryError, match="provider_unavailable"):
        asyncio.run(client.read(selection))


def test_cancelled_client_stops_active_operation_through_middleware(monkeypatch):
    monkeypatch.setenv("GITHUB_QA_DAILY_CENTS", "100")
    storage = InMemoryStorageAdapter()
    enrollment = Enrollment(**REPO, generation=uuid4(), created_by="maintainer")
    storage.enroll_repository(enrollment)

    async def run():
        started = asyncio.Event()
        stopped = asyncio.Event()

        class Provider:
            async def read(self, selection):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()

        app = create_app()
        app.dependency_overrides[get_storage] = lambda: storage
        app.dependency_overrides[get_public_repositories] = Provider
        body = json.dumps({"generation": str(enrollment.generation), "terms": ["guard"]}).encode()
        incoming = iter([{"type": "http.request", "body": body}])
        messages = []

        async def receive():
            message = next(incoming, None)
            if message is not None:
                return message
            await started.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        async with asyncio.timeout(2):
            await app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.4"},
                    "method": "POST",
                    "path": "/github/public/demo/read",
                    "headers": [
                        (b"x-api-key", AUTH["X-API-Key"].encode()),
                        (b"content-type", b"application/json"),
                    ],
                    "query_string": b"",
                },
                receive,
                send,
            )
        assert started.is_set() and stopped.is_set()
        assert messages[0]["status"] == 499

    asyncio.run(run())
