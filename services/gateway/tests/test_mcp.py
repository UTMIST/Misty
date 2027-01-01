import asyncio
import logging
from uuid import UUID

from fastapi import Depends
from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import SecretStr

from contracts.documents import DocumentsClient, DocumentsUnavailable
from fake_documents import FakeDocumentsClient
from src.api.app import create_app
from src.api.deps import get_directory, get_documents, get_storage
from src.storage.in_memory import InMemoryStorageAdapter
from mcp_sessions import issue_tokens
from src.config import DEFAULT_DEV_API_KEY, Settings, get_settings, verify_production_secrets
from src.documents.http_client import HttpDocumentsClient

PERSON = UUID("11111111-1111-1111-1111-111111111111")
OTHER = UUID("22222222-2222-2222-2222-222222222222")
DOC = UUID("00000000-0000-0000-0000-000000000001")

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


class AnyMember:
    """A directory that lists every person as an active member."""

    def get_person(self, person_id):
        return {"id": person_id, "active": True, "primary_email": "member@example.test"}


@pytest.fixture
def mcp_app(monkeypatch):
    store = InMemoryStorageAdapter()
    directory = AnyMember()

    def build(enabled: bool):
        monkeypatch.setitem(Settings.model_config, "env_file", None)
        monkeypatch.setenv("GATEWAY_ENV", "local")
        monkeypatch.setenv("MCP_ENABLED", "true" if enabled else "false")
        get_settings.cache_clear()
        app = create_app()
        app.dependency_overrides[get_storage] = lambda: store
        app.dependency_overrides[get_directory] = lambda: directory
        return app

    build.store = store
    yield build
    get_settings.cache_clear()


# --- /mcp mount --------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_mcp_is_absent_when_switched_off(mcp_app, method):
    with TestClient(mcp_app(False)) as client:
        assert client.request(method, "/mcp", headers=MCP_HEADERS).status_code == 404


def test_mcp_is_off_by_default():
    assert Settings(_env_file=None).mcp_enabled is False


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer anything"}, {"Authorization": "Basic Zm9vOmJhcg=="}],
    ids=["no-token", "bearer", "not-bearer"],
)
def test_mcp_rejects_requests_without_a_live_token(mcp_app, headers):
    with TestClient(mcp_app(True)) as client:
        for method in ("GET", "POST", "DELETE"):
            response = client.request(
                method, "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, **headers}
            )
            assert response.status_code == 401
            assert response.headers["www-authenticate"].startswith("Bearer ")


def test_mcp_transport_serves_once_a_token_verifies(mcp_app):
    # A real session token proves the mounted SDK transport answers the MCP
    # handshake and lists the member tools (schemas: test_mcp_tools.py).
    app = mcp_app(True)
    access, _, _ = issue_tokens(mcp_app.store)
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {access}"}
    with TestClient(app) as client:
        response = client.post("/mcp", json=INITIALIZE, headers=headers)
        assert response.status_code == 200
        assert response.json()["result"]["serverInfo"]["name"] == "misty"
        tools = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={**headers, "MCP-Protocol-Version": "2025-11-25"},
        )
        assert tools.status_code == 200
        names = {tool["name"] for tool in tools.json()["result"]["tools"]}
        assert names == {"search_documents", "get_document", "whoami"}
        bad = client.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "Authorization": "Bearer nope"}
        )
        assert bad.status_code == 401


def test_mcp_refuses_the_get_stream_even_with_a_token(mcp_app):
    # The SDK would hold an idle SSE stream open forever; stateless /mcp never
    # pushes anything, so GET is a 405 rather than a dangling connection.
    app = mcp_app(True)
    access, _, _ = issue_tokens(mcp_app.store)
    headers = {"Accept": "text/event-stream", "Authorization": f"Bearer {access}"}
    with TestClient(app) as client:
        response = client.get("/mcp", headers=headers)
        assert response.status_code == 405
        assert response.headers["allow"] == "POST"
        assert response.headers["content-type"].startswith("application/json")


def test_mcp_advertises_no_subscriptions_and_refuses_listen(mcp_app):
    # A stateless server sends no events; the SDK's default bus would otherwise
    # hold a subscriptions/listen SSE stream open, like the GET stream above.
    app = mcp_app(True)
    access, _, _ = issue_tokens(mcp_app.store)
    version = "2026-07-28"  # subscriptions/listen exists only from this version
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
    }

    def call(client, method, params):
        return client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}},
            headers={
                **MCP_HEADERS,
                "Authorization": f"Bearer {access}",
                "MCP-Protocol-Version": version,
                "Mcp-Method": method,
            },
        )

    with TestClient(app) as client:
        # Checked first so a regression fails here rather than hanging on the stream.
        capabilities = call(client, "server/discover", {}).json()["result"]["capabilities"]
        assert capabilities["tools"]["listChanged"] is False
        assert capabilities["resources"]["subscribe"] is False
        listen = call(client, "subscriptions/listen", {"notifications": {"toolsListChanged": True}})
        assert listen.status_code == 404
        assert listen.json()["error"]["code"] == -32601


def test_mounting_mcp_keeps_submitted_emails_out_of_the_logs(mcp_app):
    # Under Uvicorn the root logger has no handlers, so the SDK's basicConfig
    # would take effect, drop the root level to INFO, and let httpx log every
    # upstream URL, including the email-login lookup /people/by-email/<address>.
    from src.directory.http_client import HttpDirectoryClient

    root = logging.getLogger()
    saved_level, saved_handlers = root.level, root.handlers[:]
    root.handlers[:] = []  # pytest's own capture handlers would make basicConfig a no-op
    root.setLevel(logging.WARNING)
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    try:
        with TestClient(mcp_app(True)):
            assert root.level == logging.WARNING
            assert root.handlers == []
            root.addHandler(Capture())
            http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
            directory = HttpDirectoryClient("http://directory.test", "dir_synthetic", client=http)
            assert directory.get_person_by_email("synthetic.person@example.com") is None
    finally:
        root.setLevel(saved_level)
        root.handlers[:] = saved_handlers
    assert not any("synthetic.person" in message for message in records)


def test_mcp_survives_repeated_lifespans(mcp_app):
    # The SDK's session manager runs once per instance; each lifespan builds a new one.
    app = mcp_app(True)
    for _ in range(2):
        with TestClient(app) as client:
            assert client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS).status_code == 401


def test_mcp_leaves_v1_routes_and_openapi_alone(mcp_app):
    off, on = mcp_app(False), mcp_app(True)
    assert on.openapi()["paths"] == off.openapi()["paths"]
    with TestClient(on) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/v1/resolve/discord/missing").status_code == 401


# --- startup check -----------------------------------------------------------


def _prod(**overrides) -> Settings:
    base = {"gateway_env": "production", "directory_api_key": SecretStr("a-real-issued-key")}
    return Settings(_env_file=None, **{**base, **overrides})


@pytest.mark.parametrize("value", ["", "   ", DEFAULT_DEV_API_KEY])
def test_mcp_on_refuses_blank_or_dev_doc_key(value):
    with pytest.raises(RuntimeError, match="DOC_API_KEY"):
        verify_production_secrets(_prod(mcp_enabled=True, doc_api_key=SecretStr(value)))


def test_mcp_on_refuses_blank_doc_base_url():
    with pytest.raises(RuntimeError, match="DOC_BASE_URL"):
        verify_production_secrets(
            _prod(mcp_enabled=True, doc_api_key=SecretStr("doc_real"), doc_base_url=" ")
        )


def test_mcp_off_ignores_doc_key():
    verify_production_secrets(_prod(mcp_enabled=False))


def test_mcp_on_accepts_a_real_doc_key():
    verify_production_secrets(
        _prod(
            mcp_enabled=True,
            doc_api_key=SecretStr("doc_real"),
            gateway_public_url="https://gateway.example.org",
        )
    )


def test_mcp_on_refuses_a_non_https_public_url():
    # The OAuth issuer and /mcp resource are built from it; agents need https.
    with pytest.raises(RuntimeError, match="GATEWAY_PUBLIC_URL"):
        verify_production_secrets(
            _prod(
                mcp_enabled=True,
                doc_api_key=SecretStr("doc_real"),
                gateway_public_url="http://gateway.example.org",
            )
        )


@pytest.mark.parametrize(
    "configured, origin",
    [
        ("https://Gateway.Example.org:443/", "https://gateway.example.org"),
        ("http://localhost:80", "http://localhost"),
        ("https://gateway.example.org:8443", "https://gateway.example.org:8443"),
        ("http://[::1]:8006", "http://[::1]:8006"),
    ],
)
def test_public_url_is_spelled_like_a_browser_origin(configured, origin):
    # The login page compares it with the Origin header byte for byte.
    assert _prod(gateway_public_url=configured).gateway_public_url == origin


def test_local_tolerates_dev_doc_key():
    verify_production_secrets(_prod(gateway_env="local", mcp_enabled=True))


def test_doc_api_key_is_never_printed():
    settings = _prod(doc_api_key=SecretStr("doc_secret_value"))
    assert "doc_secret_value" not in repr(settings)


# --- documentation-system HTTP client ---------------------------------------


def _client(handler):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(record))
    return HttpDocumentsClient("http://docs.test/", "doc_synthetic", client=http), seen


def test_search_asserts_the_person_and_sends_only_query_and_k():
    docs, seen = _client(
        lambda r: httpx.Response(200, json={"results": [{"doc_id": str(DOC), "text": "x"}]})
    )
    assert asyncio.run(docs.search(PERSON, "CPSIF", k=2)) == [{"doc_id": str(DOC), "text": "x"}]
    (request,) = seen
    assert (request.method, str(request.url)) == ("POST", "http://docs.test/search")
    assert request.headers["X-API-Key"] == "doc_synthetic"
    assert request.headers["X-On-Behalf-Of"] == str(PERSON)
    assert request.read() == b'{"query":"CPSIF","k":2}'


def test_get_doc_asserts_the_person():
    docs, seen = _client(lambda r: httpx.Response(200, json={"id": str(DOC), "title": "t"}))
    assert asyncio.run(docs.get_doc(PERSON, DOC)) == {"id": str(DOC), "title": "t"}
    (request,) = seen
    assert (request.method, str(request.url)) == ("GET", f"http://docs.test/docs/{DOC}")
    assert request.headers["X-On-Behalf-Of"] == str(PERSON)


def test_get_doc_not_found_or_not_visible_is_none():
    docs, _ = _client(lambda r: httpx.Response(404, json={"detail": "doc not found"}))
    assert asyncio.run(docs.get_doc(PERSON, DOC)) is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404, text="Application not found"),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(404),
    ],
    ids=["proxy-page", "unknown-route", "empty"],
)
def test_a_404_from_anything_else_is_unavailable_not_invisible(response):
    # A wrong DOC_BASE_URL must fail loudly, not quietly hide every doc.
    docs, _ = _client(lambda r: response)
    with pytest.raises(DocumentsUnavailable):
        asyncio.run(docs.get_doc(PERSON, DOC))


@pytest.mark.parametrize(
    "query, k",
    [
        ("", 10),
        ("   ", 10),
        ("a" * 2001, 10),
        ("a\x00b", 10),
        ("q", 0),
        ("q", 51),
        ("q", True),
        ("q", 2.0),
    ],
    ids=["empty", "blank", "too-long", "nul", "k-zero", "k-too-big", "k-bool", "k-float"],
)
def test_search_input_documentation_system_would_reject_never_leaves(query, k):
    # A 422 upstream would surface as "unavailable"; bad input is the caller's error.
    docs, seen = _client(lambda r: httpx.Response(200, json={"results": []}))
    with pytest.raises(ValueError):
        asyncio.run(docs.search(PERSON, query, k=k))
    assert seen == []
    with pytest.raises(ValueError):
        asyncio.run(FakeDocumentsClient().search(PERSON, query, k=k))


def test_search_accepts_the_limits():
    docs, seen = _client(lambda r: httpx.Response(200, json={"results": []}))
    assert asyncio.run(docs.search(PERSON, "a" * 2000, k=50)) == []
    assert asyncio.run(docs.search(PERSON, "q", k=1)) == []
    assert len(seen) == 2


def test_client_timeout_is_about_fifteen_seconds():
    docs = HttpDocumentsClient("http://docs.test", "doc_synthetic")
    try:
        assert docs._client.timeout == httpx.Timeout(15.0)
    finally:
        asyncio.run(docs.aclose())


def test_malformed_person_never_reaches_the_header():
    docs, seen = _client(lambda r: httpx.Response(200, json={"results": []}))
    with pytest.raises(ValueError):
        asyncio.run(docs.search("not-a-uuid\r\nX-Other: 1", "q"))
    assert seen == []


@pytest.mark.parametrize("status", [400, 401, 403, 422, 500, 502, 503, 504])
def test_upstream_errors_are_unavailable(status):
    docs, _ = _client(lambda r: httpx.Response(status, json={"detail": "upstream detail"}))
    with pytest.raises(DocumentsUnavailable) as search_error:
        asyncio.run(docs.search(PERSON, "q"))
    assert "upstream detail" not in str(search_error.value)
    with pytest.raises(DocumentsUnavailable):
        asyncio.run(docs.get_doc(PERSON, DOC))


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"null",
        b"[]",
        b'{"results": {}}',
        b'{"results": [{"text": "no id"}]}',
        b'{"results": [{"doc_id": "not-a-uuid"}]}',
        b'{"results": [{"doc_id": 1}]}',
    ],
)
def test_malformed_search_response_is_unavailable(body):
    docs, _ = _client(lambda r: httpx.Response(200, content=body))
    with pytest.raises(DocumentsUnavailable):
        asyncio.run(docs.search(PERSON, "q"))


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"null",
        b"[]",
        b'{"title": "no id"}',
        b'{"id": ""}',
        b'{"id": "not-a-uuid"}',
        b'{"id": "' + str(OTHER).encode() + b'"}',
    ],
)
def test_malformed_doc_response_is_unavailable(body):
    docs, _ = _client(lambda r: httpx.Response(200, content=body))
    with pytest.raises(DocumentsUnavailable):
        asyncio.run(docs.get_doc(PERSON, DOC))


def test_transport_failure_hides_the_url():
    def fail(request):
        raise httpx.ConnectError("connect to http://docs.test/search failed")

    docs, _ = _client(fail)
    with pytest.raises(DocumentsUnavailable) as error:
        asyncio.run(docs.search(PERSON, "q"))
    assert "docs.test" not in str(error.value)
    assert error.value.__cause__ is None


# --- lifespan and fake --------------------------------------------------------


def test_documents_pool_is_lazy_shared_and_closed_per_lifespan(monkeypatch, mcp_app):
    built = []

    def factory(base_url, api_key):
        fake = FakeDocumentsClient()
        built.append(fake)
        return fake

    monkeypatch.setattr("src.documents.http_client.HttpDocumentsClient", factory)
    app = mcp_app(False)

    @app.get("/documents-probe")
    async def probe(documents: DocumentsClient = Depends(get_documents)):
        return {"results": await documents.search(PERSON, "q")}

    for run in range(2):
        with TestClient(app) as client:
            assert len(built) == run  # Startup must not construct an unused client.
            for _ in range(2):
                assert client.get("/documents-probe").json() == {"results": []}
            assert len(built) == run + 1
            assert not built[-1].closed
        assert built[-1].closed


def test_fake_only_returns_what_the_person_may_see():
    fake = FakeDocumentsClient(
        [{"id": str(DOC), "title": "Notes", "text": "CPSIF notes", "visible_to": [str(PERSON)]}]
    )
    assert [r["doc_id"] for r in asyncio.run(fake.search(PERSON, "cpsif"))] == [str(DOC)]
    assert asyncio.run(fake.search(OTHER, "cpsif")) == []
    assert asyncio.run(fake.get_doc(PERSON, DOC))["title"] == "Notes"
    assert "visible_to" not in asyncio.run(fake.get_doc(PERSON, DOC))
    assert asyncio.run(fake.get_doc(OTHER, DOC)) is None
    with pytest.raises(DocumentsUnavailable):
        asyncio.run(FakeDocumentsClient(down=True).search(PERSON, "q"))
