"""The MCP tools (#442): search_documents, get_document and whoami.

Every call goes through the real /mcp stack (token check, membership check,
SDK transport) against the fake documentation-system client and a fake
directory. All data is synthetic.
"""

import json
import logging
from uuid import UUID, uuid4

import anyio
from fastapi.testclient import TestClient
import pytest

from fake_documents import FakeDocumentsClient
from mcp_sessions import issue_tokens
from src.api.app import create_app
from src.api.deps import get_directory, get_documents, get_storage
from src.config import Settings, get_settings
from src.directory.http_client import DirectoryUnavailable
from src import login_policy as policy
from src.mcp_server import limits as limits_module
from src.mcp_server import tools as tools_module
from src.mcp_server.oauth import token_hash
from src.storage.in_memory import InMemoryStorageAdapter

ALICE = UUID("11111111-1111-1111-1111-111111111111")
BOB = UUID("22222222-2222-2222-2222-222222222222")
DOC = "00000000-0000-0000-0000-000000000001"
BOB_DOC = "00000000-0000-0000-0000-000000000002"
ORIGIN = "https://testserver"
VERSION = "2025-11-25"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION}

DOCS = [
    {
        "id": DOC,
        "title": "CPSIF notes",
        "url": "https://example.test/cpsif",
        "text": "CPSIF budget was approved in March.",
        "visible_to": [str(ALICE)],
    },
    {
        "id": BOB_DOC,
        "title": "Bob's CPSIF draft",
        "url": "https://example.test/bob",
        "text": "CPSIF private draft for Bob only.",
        "visible_to": [str(BOB)],
    },
]


class Directory:
    """People by id; set `down` to simulate an outage."""

    def __init__(self):
        self.people = {
            str(ALICE): {"id": str(ALICE), "active": True, "primary_email": "alice@example.test"},
            str(BOB): {"id": str(BOB), "active": True, "primary_email": "bob@example.test"},
        }
        self.down = False
        self.lookups = 0

    def get_person(self, person_id):
        self.lookups += 1
        if self.down:
            raise DirectoryUnavailable("fake directory down")
        return self.people.get(person_id)


class Env:
    def __init__(self, monkeypatch, docs=DOCS):
        monkeypatch.setitem(Settings.model_config, "env_file", None)
        monkeypatch.setenv("GATEWAY_ENV", "local")
        monkeypatch.setenv("MCP_ENABLED", "true")
        monkeypatch.setenv("EMAIL_LOGIN_ENABLED", "true")
        monkeypatch.setenv("GATEWAY_PUBLIC_URL", ORIGIN)
        get_settings.cache_clear()
        self.store = InMemoryStorageAdapter()
        self.directory = Directory()
        self.documents = FakeDocumentsClient([dict(d) for d in docs])
        self.app = create_app()
        self.app.dependency_overrides[get_storage] = lambda: self.store
        self.app.dependency_overrides[get_directory] = lambda: self.directory
        self.app.dependency_overrides[get_documents] = lambda: self.documents
        self.client: TestClient | None = None
        self.tokens: dict[UUID, str] = {}

    def token(self, person=ALICE):
        if person not in self.tokens:
            access, _, session = issue_tokens(
                self.store, person, resource=f"{ORIGIN}/mcp", environment="misty:local"
            )
            self.tokens[person] = access
            self.sessions = getattr(self, "sessions", {})
            self.sessions[person] = session
        return self.tokens[person]

    def post(self, body, person=ALICE, token=None):
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {token or self.token(person)}"}
        return self.client.post("/mcp", json=body, headers=headers)

    def call(self, name, arguments=None, person=ALICE, token=None):
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        response = self.post(body, person=person, token=token)
        assert response.status_code == 200, response.text
        return response.json()["result"]

    def tools(self):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        return {t["name"]: t for t in self.post(body).json()["result"]["tools"]}


@pytest.fixture
def env(monkeypatch):
    e = Env(monkeypatch)
    with TestClient(e.app, base_url=ORIGIN) as client:
        e.client = client
        yield e
    get_settings.cache_clear()


def _wire(result) -> str:
    return json.dumps(result, ensure_ascii=False)


# --- schemas and example outputs -----------------------------------------------


def test_tools_list_schemas(env):
    tools = env.tools()
    assert set(tools) == {"search_documents", "get_document", "whoami"}
    search = tools["search_documents"]["inputSchema"]
    assert set(search["properties"]) == {"query", "limit"}
    assert search["required"] == ["query"]
    assert search["properties"]["query"]["minLength"] == 1
    assert search["properties"]["query"]["maxLength"] == 2000
    limit = search["properties"]["limit"]
    assert (limit["minimum"], limit["maximum"], limit["default"]) == (1, 10, 10)
    document = tools["get_document"]["inputSchema"]
    assert set(document["properties"]) == {"doc_id", "start_offset"}
    assert document["required"] == ["doc_id"]
    assert document["properties"]["start_offset"]["minimum"] == 0
    assert tools["whoami"]["inputSchema"].get("properties", {}) == {}
    for tool in tools.values():
        # No tool can be told whom to act as.
        props = set(tool["inputSchema"].get("properties", {}))
        assert not props & {"person", "person_id", "email", "user", "member"}
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["outputSchema"]["additionalProperties"] is False
    assert set(tools["search_documents"]["outputSchema"]["properties"]) == {"results", "truncated"}
    assert set(tools["get_document"]["outputSchema"]["properties"]) == {
        "doc_id",
        "title",
        "url",
        "fetched_at",
        "content_snapshot",
        "next_offset",
    }
    assert set(tools["whoami"]["outputSchema"]["properties"]) == {
        "email",
        "environment",
        "session_expires_at",
    }
    for name in ("search_documents", "get_document"):
        assert "evidence" in tools[name]["description"]
    assert "preview" in tools["get_document"]["description"]


def test_search_example_output(env):
    result = env.call("search_documents", {"query": "CPSIF budget"})
    assert result["isError"] is False
    assert result["structuredContent"] == {
        "results": [
            {
                "doc_id": DOC,
                "title": "CPSIF notes",
                "url": "https://example.test/cpsif",
                "passage": "CPSIF budget was approved in March.",
                "citation": {
                    "start_offset": 0,
                    "end_offset": 35,
                    "source_content_hash": result["structuredContent"]["results"][0]["citation"][
                        "source_content_hash"
                    ],
                },
            }
        ],
        "truncated": False,
    }
    # The text copy is the same payload, for clients that read only content.
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_get_document_example_output(env):
    result = env.call("get_document", {"doc_id": DOC})
    assert result["isError"] is False
    assert result["structuredContent"] == {
        "doc_id": DOC,
        "title": "CPSIF notes",
        "url": "https://example.test/cpsif",
        "fetched_at": "2026-11-30T12:00:00Z",
        "content_snapshot": "CPSIF budget was approved in March.",
    }


def test_whoami_example_output(env):
    result = env.call("whoami")
    session = env.sessions[ALICE]
    assert result["structuredContent"] == {
        "email": "alice@example.test",
        "environment": "misty:local",
        "session_expires_at": session.expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    assert env.documents.calls == []  # whoami never touches the catalog


# --- acting as the member -------------------------------------------------------


def test_each_member_sees_only_their_own_documents(env):
    alice = env.call("search_documents", {"query": "CPSIF"})["structuredContent"]["results"]
    bob = env.call("search_documents", {"query": "CPSIF"}, person=BOB)["structuredContent"]
    assert [r["doc_id"] for r in alice] == [DOC]
    assert [r["doc_id"] for r in bob["results"]] == [BOB_DOC]
    assert [c[1] for c in env.documents.calls] == [str(ALICE), str(BOB)]


def test_an_argument_cannot_change_who_the_call_acts_as(env):
    result = env.call("search_documents", {"query": "CPSIF", "person_id": str(BOB)})
    assert [r["doc_id"] for r in result["structuredContent"]["results"]] == [DOC]
    assert env.documents.calls[-1][1] == str(ALICE)


def test_another_members_document_is_not_found(env):
    denied = env.call("get_document", {"doc_id": BOB_DOC})
    missing = env.call("get_document", {"doc_id": str(uuid4())})
    assert denied["isError"] is True
    assert denied["structuredContent"] == {"error": "not_found"}
    assert denied == missing


@pytest.mark.parametrize(
    "change", [{"active": False}, {"purged": True}], ids=["inactive", "purged"]
)
def test_inactive_and_purged_documents_look_missing(monkeypatch, change):
    # documentation-system's GET /docs/{id} still returns them; the gateway hides them.
    e = Env(monkeypatch, docs=[{**DOCS[0], **change}])
    with TestClient(e.app, base_url=ORIGIN) as client:
        e.client = client
        hidden = e.call("get_document", {"doc_id": DOC})
        missing = e.call("get_document", {"doc_id": str(uuid4())})
    assert hidden == missing
    assert hidden["structuredContent"] == {"error": "not_found"}


# --- tokens and membership ------------------------------------------------------


def test_revoked_or_unknown_tokens_get_401_before_the_catalog(env):
    access = env.token()
    env.store.revoke_mcp_session(env.sessions[ALICE].id)
    for token in (access, "mcp_at_not-a-real-token"):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami"}}
        response = env.post(body, token=token)
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        assert challenge.startswith("Bearer ")
        assert "resource_metadata=" in challenge
    assert env.documents.calls == []


def _session_alive(env, person=ALICE) -> bool:
    session = env.store.get_mcp_session_by_access(
        token_hash(env.token(person)), "misty:local", policy.now()
    )
    return session is not None


def test_a_removed_member_gets_401_and_loses_the_session(env):
    env.token()
    env.directory.people[str(ALICE)]["active"] = False
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami"}}
    response = env.post(body)
    assert response.status_code == 401
    assert "resource_metadata=" in response.headers["www-authenticate"]
    assert not _session_alive(env)
    assert env.documents.calls == []


def test_a_directory_outage_is_503_not_401(env):
    env.directory.down = True
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami"}}
    response = env.post(body)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert response.json()["error"]["message"].startswith("unavailable")
    # The session survives: an outage is not a reason to sign in again.
    assert _session_alive(env)
    assert env.documents.calls == []


def test_membership_is_cached_briefly(env):
    env.call("whoami")
    env.call("whoami")
    assert env.directory.lookups == 1
    env.app.state.mcp_verifier.cache.clear()  # what MEMBER_TTL_S passing does
    env.directory.people[str(ALICE)]["active"] = False
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami"}}
    assert env.post(body).status_code == 401
    assert env.directory.lookups == 2


def test_member_cache_expires():
    from src.mcp_server.members import MemberCache

    cache = MemberCache(ttl_s=60)
    cache.put(ALICE, "alice@example.test", now=100.0)
    assert cache.get(ALICE, now=159.0) == "alice@example.test"
    assert cache.get(ALICE, now=160.0) is None


# --- search ---------------------------------------------------------------------


def test_no_matches_is_an_empty_success(env):
    result = env.call("search_documents", {"query": "nothing matches this"})
    assert result["isError"] is False
    assert result["structuredContent"] == {"results": [], "truncated": False}


def test_limit_is_passed_as_k_and_defaults_to_ten(env):
    env.call("search_documents", {"query": "CPSIF"})
    env.call("search_documents", {"query": "CPSIF", "limit": 3})
    assert [c[3] for c in env.documents.calls] == [10, 3]


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "q", "limit": 0},
        {"query": "q", "limit": 11},
        {"query": ""},
        {"query": "   "},
        {"query": "a\x00b"},
        {"query": "a" * 2001},
        {},
    ],
    ids=["limit-0", "limit-11", "empty", "blank", "nul", "too-long", "missing"],
)
def test_bad_search_arguments_fail_before_any_work(env, arguments):
    result = env.call("search_documents", arguments)
    assert result["isError"] is True
    assert env.documents.calls == []
    # Rejected input spends neither budget.
    assert len(env.app.state.mcp_limits.searches) == 0
    assert len(env.app.state.mcp_limits.calls) == 0


# --- nothing beyond the allowlist -----------------------------------------------

FORBIDDEN = [
    "grants",
    "grantee",
    "owning",
    "Synthetic Owner",
    "Synthetic Team",
    "synthetic private description",
    "source_id",
    "score",
    "ordinal",
    "tags",
    "url_normalized",
    "visible_to",
]


def test_grants_and_other_catalog_fields_never_reach_the_agent(env):
    searched = env.call("search_documents", {"query": "CPSIF"})
    read = env.call("get_document", {"doc_id": DOC})
    for result in (searched, read):
        assert result["isError"] is False
        wire = _wire(result)
        for word in FORBIDDEN:
            assert word not in wire, word
    hit = searched["structuredContent"]["results"][0]
    assert set(hit) == {"doc_id", "title", "url", "passage", "citation"}
    assert set(hit["citation"]) == {"start_offset", "end_offset", "source_content_hash"}
    assert set(read["structuredContent"]) == {
        "doc_id",
        "title",
        "url",
        "fetched_at",
        "content_snapshot",
    }


# --- size cap, truncation and paging --------------------------------------------


def _wire_size(result) -> int:
    return len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())


def test_oversized_search_results_are_dropped_from_the_end(monkeypatch):
    big = "CPSIF " + "x" * 6000
    docs = [
        {"id": str(uuid4()), "title": f"Doc {i}", "text": big, "visible_to": [str(ALICE)]}
        for i in range(10)
    ]
    e = Env(monkeypatch, docs=docs)
    with TestClient(e.app, base_url=ORIGIN) as client:
        e.client = client
        result = e.call("search_documents", {"query": "CPSIF"})
    payload = result["structuredContent"]
    assert payload["truncated"] is True
    assert 0 < len(payload["results"]) < 10
    assert all(r["passage"] == big for r in payload["results"])  # whole results only
    assert _wire_size(result) <= 32 * 1024


def test_a_single_oversized_passage_is_shortened(monkeypatch):
    big = "CPSIF " + "é" * 30000
    e = Env(
        monkeypatch, docs=[{"id": DOC, "title": "Big", "text": big, "visible_to": [str(ALICE)]}]
    )
    with TestClient(e.app, base_url=ORIGIN) as client:
        e.client = client
        result = e.call("search_documents", {"query": "CPSIF"})
    (hit,) = result["structuredContent"]["results"]
    assert result["structuredContent"]["truncated"] is True
    assert big.startswith(hit["passage"]) and len(hit["passage"]) < len(big)
    assert hit["citation"]["end_offset"] == len(big)  # still names the whole cited range
    assert _wire_size(result) <= 32 * 1024


def test_a_huge_title_is_shortened_so_the_cap_holds(monkeypatch):
    # documentation-system doesn't bound titles; one this long alone breaks 32 KiB.
    title = "T" * 40000
    e = Env(
        monkeypatch, docs=[{"id": DOC, "title": title, "text": "CPSIF", "visible_to": [str(ALICE)]}]
    )
    with TestClient(e.app, base_url=ORIGIN) as client:
        e.client = client
        search = e.call("search_documents", {"query": "CPSIF"})
        doc = e.call("get_document", {"doc_id": DOC})
    limit = tools_module.MAX_TITLE_CHARS
    assert search["structuredContent"]["results"][0]["title"] == title[:limit]
    assert search["structuredContent"]["truncated"] is True
    assert doc["structuredContent"]["title"] == title[:limit]
    assert _wire_size(search) <= 32 * 1024 and _wire_size(doc) <= 32 * 1024


def test_get_document_pages_by_code_point(monkeypatch):
    # Astral characters and quotes: one code point, several UTF-8 bytes, JSON escaping.
    snapshot = ('📄 "quoted" ünïcödé ' * 2000)[:30000]
    doc = {**DOCS[0], "snapshot": snapshot}
    e = Env(monkeypatch, docs=[doc])
    with TestClient(e.app, base_url=ORIGIN) as client:
        e.client = client
        pages, offset = [], 0
        while True:
            result = e.call("get_document", {"doc_id": DOC, "start_offset": offset})
            assert _wire_size(result) <= 32 * 1024
            page = result["structuredContent"]
            pages.append(page["content_snapshot"])
            if "next_offset" not in page:
                break
            assert page["next_offset"] == offset + len(page["content_snapshot"])
            offset = page["next_offset"]
    assert len(pages) > 1
    assert "".join(pages) == snapshot


def test_start_offset_can_begin_mid_snapshot(env):
    result = env.call("get_document", {"doc_id": DOC, "start_offset": 6})
    assert result["structuredContent"]["content_snapshot"] == "budget was approved in March."
    assert "next_offset" not in result["structuredContent"]


@pytest.mark.parametrize("offset", [35, 36, 5000, 2**31 - 1])
def test_start_offset_at_or_past_the_end_is_an_empty_page(env, offset):
    # A citation past the preview lands here: empty, not an error.
    result = env.call("get_document", {"doc_id": DOC, "start_offset": offset})
    assert result["isError"] is False
    assert result["structuredContent"]["content_snapshot"] == ""
    assert "next_offset" not in result["structuredContent"]


def test_a_document_with_no_snapshot_is_an_empty_page(monkeypatch):
    e = Env(monkeypatch, docs=[{**DOCS[0], "snapshot": None}])
    with TestClient(e.app, base_url=ORIGIN) as client:
        e.client = client
        result = e.call("get_document", {"doc_id": DOC})
    assert result["structuredContent"]["content_snapshot"] == ""


@pytest.mark.parametrize(
    "arguments", [{"doc_id": "not-a-uuid"}, {"doc_id": DOC, "start_offset": -1}]
)
def test_bad_get_document_arguments_fail_before_any_work(env, arguments):
    assert env.call("get_document", arguments)["isError"] is True
    assert env.documents.calls == []


# --- failures -------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, arguments",
    [("search_documents", {"query": "CPSIF"}), ("get_document", {"doc_id": DOC})],
)
def test_an_outage_is_unavailable_and_retryable(env, name, arguments):
    env.documents.down = True
    result = env.call(name, arguments)
    assert result["isError"] is True
    assert result["structuredContent"] == {"error": "unavailable", "retryable": True}
    assert "fake documentation-system" not in _wire(result)


@pytest.mark.parametrize(
    "name, arguments, method, bad",
    [
        ("search_documents", {"query": "CPSIF"}, "search", [{"doc_id": DOC, "text": "no chunk"}]),
        ("search_documents", {"query": "CPSIF"}, "search", [{"doc_id": DOC, "title": 1}]),
        ("get_document", {"doc_id": DOC}, "get_doc", {"id": DOC, "active": "yes"}),
        ("get_document", {"doc_id": DOC}, "get_doc", {"id": DOC}),
    ],
    ids=["hit-no-chunk", "hit-bad-title", "doc-bad-active", "doc-missing-fields"],
)
def test_malformed_upstream_data_is_unavailable(env, monkeypatch, name, arguments, method, bad):
    async def malformed(*args, **kwargs):
        return bad

    monkeypatch.setattr(env.documents, method, malformed)
    result = env.call(name, arguments)
    assert result["structuredContent"] == {"error": "unavailable", "retryable": True}


def test_a_slow_call_times_out_as_unavailable_and_stops_waiting(env, monkeypatch):
    monkeypatch.setattr(tools_module, "TOOL_DEADLINE_S", 0.2)
    env.documents.gate = env.client.portal.call(anyio.Event)  # never set
    result = env.call("search_documents", {"query": "CPSIF"})
    assert result["structuredContent"] == {"error": "unavailable", "retryable": True}
    assert env.documents.cancelled == 1
    assert env.app.state.mcp_limits.active(ALICE) == 0


def _raw_call(env, name, arguments):
    """Drive /mcp at the ASGI level so the test controls when the client disconnects."""
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    ).encode()
    headers = [
        (b"host", b"testserver"),
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
        (b"mcp-protocol-version", VERSION.encode()),
        (b"authorization", f"Bearer {env.token()}".encode()),
        (b"content-length", str(len(body)).encode()),
    ]
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": headers,
        "client": ("192.0.2.10", 50000),
        "server": ("testserver", 443),
        "state": {},
    }, body


def test_closing_the_connection_cancels_the_call(env, caplog):
    scope, body = _raw_call(env, "search_documents", {"query": "CPSIF"})
    sent = []

    async def run():
        env.documents.gate = anyio.Event()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            # Disconnect once the call is waiting on documentation-system.
            while env.documents.started == 0:
                await anyio.sleep(0.01)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        with anyio.fail_after(5):
            await env.app(scope, receive, send)

    caplog.set_level(logging.INFO, logger="gateway.audit")
    env.client.portal.call(run)
    assert env.documents.cancelled == 1
    assert env.app.state.mcp_limits.active(ALICE) == 0
    assert sent[0]["status"] == 499
    audit = [json.loads(r.getMessage()) for r in caplog.records if r.name == "gateway.audit"]
    assert audit[-1]["status"] == 499
    assert audit[-1]["outcome"] == "cancelled"


def test_closing_the_connection_before_the_body_is_logged_as_499(env, caplog):
    scope, _ = _raw_call(env, "whoami", {})
    sent = []

    async def run():
        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        with anyio.fail_after(5):
            await env.app(scope, receive, send)

    caplog.set_level(logging.INFO, logger="gateway.audit")
    env.client.portal.call(run)
    assert sent[0]["status"] == 499
    audit = [json.loads(r.getMessage()) for r in caplog.records if r.name == "gateway.audit"]
    assert (audit[-1]["status"], audit[-1]["mcp_event"]) == (499, "client_closed")


# --- per-member limits ----------------------------------------------------------


def test_calls_over_the_minute_budget_are_rate_limited(env, monkeypatch):
    for _ in range(limits_module.CALLS_PER_MINUTE):
        assert env.call("whoami")["isError"] is False
    result = env.call("whoami")
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "rate_limited"
    assert 1 <= result["structuredContent"]["retry_after_seconds"] <= 60
    # Another member has their own budget.
    assert env.call("whoami", person=BOB)["isError"] is False


def test_searches_have_a_tighter_budget(env):
    for _ in range(limits_module.SEARCHES_PER_MINUTE):
        assert env.call("search_documents", {"query": "CPSIF"})["isError"] is False
    result = env.call("search_documents", {"query": "CPSIF"})
    assert result["structuredContent"]["error"] == "rate_limited"
    assert len(env.documents.calls) == limits_module.SEARCHES_PER_MINUTE
    # Reading is still allowed.
    assert env.call("get_document", {"doc_id": DOC})["isError"] is False


def test_a_refused_search_spends_no_call_budget(env):
    for _ in range(limits_module.SEARCHES_PER_MINUTE + 5):
        env.call("search_documents", {"query": "CPSIF"})
    left = limits_module.CALLS_PER_MINUTE - limits_module.SEARCHES_PER_MINUTE
    for _ in range(left):
        assert env.call("whoami")["isError"] is False
    assert env.call("whoami")["structuredContent"]["error"] == "rate_limited"


def test_a_call_refused_for_concurrency_spends_no_budget(env):
    limits = env.app.state.mcp_limits
    limits._active[ALICE] = limits_module.CONCURRENT_CALLS  # every slot held
    for _ in range(5):
        result = env.call("search_documents", {"query": "CPSIF"})
        assert result["structuredContent"]["error"] == "rate_limited"
    limits._active.clear()
    for _ in range(limits_module.SEARCHES_PER_MINUTE):
        assert env.call("search_documents", {"query": "CPSIF"})["isError"] is False


def test_concurrent_calls_are_capped_per_member(env):
    limit = limits_module.CONCURRENT_CALLS
    gate = env.client.portal.call(anyio.Event)
    env.documents.gate = gate
    results = []

    async def held():
        # Through the app at the ASGI level, concurrently, inside the app's loop.
        import httpx

        transport = httpx.ASGITransport(app=env.app)
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {env.token()}"}

        async def one(i):
            async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as http:
                body = {
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "tools/call",
                    "params": {"name": "get_document", "arguments": {"doc_id": DOC}},
                }
                response = await http.post("/mcp", json=body, headers=headers)
                results.append(response.json()["result"])

        async with anyio.create_task_group() as group:
            for i in range(limit):
                group.start_soon(one, i)
            while env.documents.started < limit:
                await anyio.sleep(0.01)
            await one(limit)  # one more while all slots are held
            assert results[-1]["structuredContent"] == {
                "error": "rate_limited",
                "retry_after_seconds": limits_module.CONCURRENCY_RETRY_S,
            }
            gate.set()

    env.client.portal.call(held)
    assert sum(1 for r in results if not r["isError"]) == limit
    assert env.app.state.mcp_limits.active(ALICE) == 0


# --- audit ----------------------------------------------------------------------


def test_tool_calls_are_audited_without_queries_passages_or_tokens(env, caplog):
    caplog.set_level(logging.INFO, logger="gateway.audit")
    query = "CPSIF budget"
    env.call("search_documents", {"query": query})
    env.call("get_document", {"doc_id": BOB_DOC})
    lines = [r.getMessage() for r in caplog.records if r.name == "gateway.audit"]
    search, read = (json.loads(line) for line in lines[-2:])
    assert search["mcp_event"] == "tool_call"
    assert (search["tool"], search["outcome"], search["result_count"]) == (
        "search_documents",
        "ok",
        1,
    )
    assert search["session_id"] == str(env.sessions[ALICE].id)
    assert "client_id" in search and "tool_ms" in search
    assert (read["tool"], read["outcome"]) == ("get_document", "not_found")
    everything = "\n".join(lines)
    for secret in (query, "approved in March", env.token(), "alice@example.test"):
        assert secret not in everything
