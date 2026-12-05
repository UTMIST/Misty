import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from contracts.public_repository import ProviderBudget, Repository, RepositoryError, Selection
from src.api.app import create_app
from src.api.deps import get_public_repositories
from src.sources.public_repository import GitHubPublicRepositories, eligible, navigate

REPO = Repository(organization_id=17, repository_id=42, name="demo")
SHA = "abcde" * 8
AUTH = {"X-API-Key": "dev-api-key-change-me"}


def blob(path, body):
    raw = body.encode()
    return {
        "path": path,
        "type": "blob",
        "mode": "100644",
        "size": len(raw),
        "sha": hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest(),
    }


class FakeMcp:
    def __init__(self, files):
        self.files = files
        self.calls = []
        self.truncated = False
        self.more_hits = False

    async def __call__(self, tool, **args):
        self.calls.append((tool, args))
        if tool == "get_repository_tree":
            assert args == {"owner": "UTMIST", "repo": "demo", "recursive": True, "tree_sha": SHA}
            payload = {
                "tree_sha": SHA,
                "owner": "UTMIST",
                "repo": "demo",
                "truncated": self.truncated,
                "tree": [blob(p, t) for p, t in self.files.items()],
            }
        elif tool == "search_code":
            term = args["query"].removeprefix('repo:UTMIST/demo "').removesuffix('"')
            hits = [
                {"repository": "UTMIST/demo", "path": p}
                for p, t in self.files.items()
                if term in t.lower()
            ]
            payload = {
                "incomplete_results": self.more_hits,
                "total_count": len(hits),
                "items": hits,
            }
        else:
            assert tool == "get_file_contents" and args["sha"] == SHA
            path = args["path"]
            return [
                {
                    "type": "resource",
                    "resource": {
                        "uri": f"repo://UTMIST/demo/sha/{SHA}/contents/{quote(path)}",
                        "text": self.files[path],
                    },
                }
            ]
        return [{"type": "text", "text": json.dumps(payload)}]


class FakeSigner:
    key_id = None

    def sign(self, value):
        return b"offline"


def provider(mcp, *, private_at=None, moved=False, installed=True, missing=False):
    observed = []

    async def handle(request):
        observed.append(request.url.path)
        if request.url.path.endswith("access_tokens"):
            assert json.loads(request.content) == {
                "repository_ids": [42],
                "permissions": {"contents": "read", "metadata": "read"},
            }
            return httpx.Response(201 if installed else 422, json={"token": "ghs_test"})
        assert request.headers["authorization"] == "Bearer ghs_test"
        if request.url.path == "/installation/repositories":
            private = private_at is not None and len(observed) >= private_at
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "repositories": [
                        {
                            "id": 42,
                            "owner": {"id": 99 if moved else 17},
                            "full_name": "UTMIST/demo",
                            "private": private,
                            "visibility": "private" if private else "public",
                            "default_branch": "main",
                        }
                    ],
                },
            )
        assert request.url.path == "/repos/UTMIST/demo/git/ref/heads/topic/slash"
        return httpx.Response(
            404 if missing else 200,
            json={"ref": "refs/heads/topic/slash", "object": {"sha": SHA, "type": "commit"}},
        )

    @asynccontextmanager
    async def session(token, *, client, repo, budget):
        assert token == "ghs_test"

        async def call(tool, **args):
            budget.charge(reserve=1)
            return await mcp(tool, **args)

        yield call

    return GitHubPublicRepositories(
        17, 123, 321, FakeSigner(), transport=httpx.MockTransport(handle), open_mcp=session
    ), observed


def selection():
    return Selection(repository=REPO, branch="topic/slash", terms=["guard"])


@pytest.mark.parametrize("settings", [{"private_at": 2}, {"moved": True}, {"installed": False}])
def test_denial_before_mcp(settings):
    mcp = FakeMcp({})
    adapter, _ = provider(mcp, **settings)
    with pytest.raises(RepositoryError, match="access_denied"):
        asyncio.run(adapter.read(selection(), ProviderBudget(16)))
    assert not mcp.calls


@pytest.mark.parametrize("matching_source", [True, False])
def test_named_branch_prioritizes_source_and_omits_unrelated_files(matching_source):
    files = {f"docs/a{i}.md": "Unrelated setup notes\n" for i in range(4)}
    files["src/permissions.py"] = (
        "def authorize_identity(member): return member.active\n"
        if matching_source
        else "def parse_file(path): return path\n"
    )
    mcp = FakeMcp(files)
    request = Selection(repository=REPO, terms=["authorize_identity"], branch="topic/slash")

    evidence = asyncio.run(navigate(mcp, request, "topic/slash", SHA, False))

    assert [name for name, _ in mcp.calls] == ["get_repository_tree"] + ["get_file_contents"] * 4
    assert mcp.calls[1][1]["path"] == "src/permissions.py"
    assert [item.path for item in evidence.excerpts] == (
        ["src/permissions.py"] if matching_source else []
    )
    if not matching_source:
        assert any("No matching lines or paths" in warning for warning in evidence.warnings)


def test_branch_only_files_and_revocation_before_file():
    mcp = FakeMcp({"topic/guard #1.py": "verify()\n"})
    adapter, requests = provider(mcp)
    answer = asyncio.run(adapter.read(selection(), ProviderBudget(16)))
    assert answer.excerpts[0].url.endswith(f"/{SHA}/topic/guard%20%231.py#L1-L1")
    assert sum("/git/ref/" in p for p in requests) == 1
    assert [name for name, _ in mcp.calls] == ["get_repository_tree", "get_file_contents"]
    mcp.calls.clear()
    adapter, _ = provider(mcp, private_at=5)
    with pytest.raises(RepositoryError, match="access_denied"):
        asyncio.run(adapter.read(selection(), ProviderBudget(16)))
    assert [name for name, _ in mcp.calls] == ["get_repository_tree"]


def test_missing_branch_never_resolves_another_revision():
    mcp = FakeMcp({})
    adapter, _ = provider(mcp, missing=True)
    with pytest.raises(RepositoryError, match="branch_missing"):
        asyncio.run(adapter.read(selection(), ProviderBudget(16)))
    assert not mcp.calls


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        "keys/private-key.json",
        "service-account.json",
        "vendor/data.py",
        "package-lock.json",
        "a.min.js",
        "generated/schema.py",
        "report.ipynb",
        "secret.toml",
        "nested/../key.py",
        "submodule",
        "a.mp3",
    ],
)
def test_excluded_files(path):
    assert not eligible(blob(path, "deny"))


def test_truncation_search_pagination_unverified_content_and_symlink():
    async def fake(name, **args):
        if name == "search_code":
            return [
                {"text": json.dumps({"items": [], "incomplete_results": False, "total_count": 40})}
            ]
        if name == "get_file_contents":
            # A fallback has the requested bytes but a different URI.
            return [{"type": "resource", "resource": {"uri": "repo://another", "text": "source"}}]
        entries = [blob("doc.md", "source"), dict(blob("link.py", "source"), mode="120000")]
        return [
            {
                "text": json.dumps(
                    {
                        "tree_sha": SHA,
                        "repo": "demo",
                        "owner": "UTMIST",
                        "truncated": True,
                        "tree": entries,
                    }
                )
            }
        ]

    result = asyncio.run(navigate(fake, selection(), "main", SHA, True))
    assert not result.excerpts
    assert len(result.warnings) == 5
    assert any("No matching lines or paths" in warning for warning in result.warnings)


def test_scope_and_bad_body_fail_before_provider(monkeypatch):
    from platform_auth import generate_key

    token, prefix, key_hash = generate_key("connectors_")
    monkeypatch.setenv(
        "CONSUMER_KEYS",
        json.dumps(
            [{"name": "fetch-only", "prefix": prefix, "key_hash": key_hash, "scopes": ["fetch"]}]
        ),
    )
    app = create_app()
    app.dependency_overrides[get_public_repositories] = lambda: object()
    with TestClient(app) as client:
        assert (
            client.post(
                "/github/public/read", headers={"X-API-Key": token}, json=selection().model_dump()
            ).status_code
            == 403
        )
        assert client.post("/github/public/read", json=selection().model_dump()).status_code == 401
        assert (
            client.post(
                "/github/public/read",
                headers=AUTH,
                json={**selection().model_dump(), "url": "https://invalid"},
            ).status_code
            == 422
        )


@pytest.mark.parametrize("limit", [16, 5])
def test_reviewed_binary_against_fake_github(monkeypatch, limit):
    """Opt in with the release binary path. All upstream requests go to loopback."""
    import base64
    import os
    from src.sources.github_mcp import session

    binary = os.getenv("GITHUB_MCP_TEST_BINARY")
    if not binary:
        pytest.skip("set GITHUB_MCP_TEST_BINARY to the pinned local binary")
    calls = []
    path = "src/a #b.mjs"
    missing = "src/missing.py"
    text = "guard = True\n"
    entry = blob(path, text)

    def github(request):
        route = request.url.path
        calls.append((route, request.headers["Authorization"]))
        if route.endswith("/search/code"):
            data = {
                "total_count": 2,
                "incomplete_results": False,
                "items": [
                    {
                        "name": "a #b.py",
                        "path": path,
                        "sha": entry["sha"],
                        "repository": {"full_name": "UTMIST/demo"},
                    },
                    {"path": missing, "repository": {"full_name": "UTMIST/demo"}},
                ],
            }
        elif "/git/trees/" in route:
            data = {"tree": [blob(missing, text), entry], "sha": SHA, "truncated": False}
        elif route.endswith("/contents/" + missing):
            return httpx.Response(404)
        elif "/contents/" in route:
            data = {
                "name": "a #b.py",
                "path": path,
                "type": "file",
                "sha": entry["sha"],
                "size": entry["size"],
                "encoding": "base64",
                "content": base64.b64encode(text.encode()).decode(),
            }
        else:
            return httpx.Response(404)
        return httpx.Response(200, json=data)

    spawn = asyncio.create_subprocess_exec

    async def local_spawn(_exe, *args, **kwargs):
        return await spawn(binary, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", local_spawn)
    budget = ProviderBudget(limit)
    selected = Selection(repository=REPO, terms=["missing", "guard"])

    async def run():
        async with (
            asyncio.timeout(15),
            httpx.AsyncClient(
                base_url="https://api.github.com", transport=httpx.MockTransport(github)
            ) as client,
            session("ghs_fixture", client=client, repo="demo", budget=budget) as call,
        ):
            return await navigate(call, selected, "main", SHA, True)

    if limit == 16:
        result = asyncio.run(run())
        assert len(result.excerpts) == 1 and result.excerpts[0].text == text.rstrip()
        assert result.excerpts[0].url.endswith(f"/{SHA}/src/a%20%23b.mjs#L1-L1")
    else:
        with pytest.raises(RepositoryError, match="budget_exhausted"):
            asyncio.run(run())
        assert len(calls) == 4  # The final-check slot cannot fund the next file read.
    assert all(token == "Bearer ghs_fixture" for _, token in calls)
    assert calls[0][0] == "/search/code"
    assert calls[2][0].endswith("/contents/" + missing)
    assert calls[1] == calls[3]  # The Contents 404 triggered another Trees request.
    assert budget.attempts == len(calls)


def test_cancelled_client_stops_active_operation_through_middleware():
    async def run():
        started = asyncio.Event()
        stopped = asyncio.Event()

        class Provider:
            async def read(self, selection, budget):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()

        app = create_app()
        app.dependency_overrides[get_public_repositories] = Provider
        incoming = iter([{"type": "http.request", "body": selection().model_dump_json().encode()}])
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
                    "path": "/github/public/read",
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


@pytest.mark.parametrize("extension", ["mjs", "cjs", "mts", "cts"])
def test_module_excerpt_keeps_hit_after_oversized_context(extension):
    path = f"src/scheduler.{extension}"
    hit = "export function scheduler() { return true; }"
    mcp = FakeMcp({path: "const data = '" + "x" * 1500 + "';\n" + hit + "\n"})
    request = Selection(repository=REPO, terms=["scheduler"])
    result = asyncio.run(navigate(mcp, request, "main", SHA, True))
    assert len(result.excerpts) == 1
    assert result.excerpts[0].text == hit
    assert result.excerpts[0].url.endswith(f"/{SHA}/{path}#L2-L2")


def test_subtree_fallback_finds_branch_only_file_and_keeps_tree_pin():
    path = "src/new_guard.py"
    files = FakeMcp({path: "guard()"})
    subtree = "2" * 40
    tree_calls = []

    async def call(tool, **args):
        if tool != "get_repository_tree":
            return await files(tool, **args)
        sha = args["tree_sha"]
        tree_calls.append(sha)
        entries = (
            [{"path": "src", "mode": "040000", "type": "tree", "sha": subtree}]
            if sha == SHA
            else [blob("new_guard.py", "guard()")]
        )
        return [
            {
                "text": json.dumps(
                    {
                        "tree_sha": sha,
                        "sha": sha,
                        "repo": "demo",
                        "owner": "UTMIST",
                        "truncated": sha == SHA,
                        "tree": entries,
                    }
                )
            }
        ]

    out = asyncio.run(navigate(call, selection(), "topic/slash", SHA, False))
    assert [e.path for e in out.excerpts] == [path]
    assert tree_calls == [SHA, subtree] and out.warnings


def test_malformed_or_moved_file_never_creates_a_citation():
    mcp = FakeMcp({"guard.py": "old"})

    async def moving(tool, **args):
        if tool == "get_file_contents":
            # The branch moves, a path is renamed, or a provider returns new bytes.
            mcp.files["guard.py"] = "new"
        return await mcp(tool, **args)

    result = asyncio.run(navigate(moving, selection(), "main", SHA, True))
    assert not result.excerpts and result.warnings


def test_config_rejects_incomplete_or_invalid_read_key():
    from src.config import Settings, verify_production_secrets

    with pytest.raises(RuntimeError, match="all GITHUB_READ"):
        verify_production_secrets(Settings(github_read_org_id=1))
    with pytest.raises(RuntimeError, match="Invalid GitHub read App private key"):
        verify_production_secrets(
            Settings(
                github_read_org_id=1,
                github_read_app_id=2,
                github_read_installation_id=3,
                github_read_private_key="invalid",
            )
        )


def test_spent_attempts_block_io_before_the_next_file():
    mcp = FakeMcp({"guard.py": "deny"})
    adapter, requests = provider(mcp)
    budget = ProviderBudget(6)
    with pytest.raises(RepositoryError, match="budget_exhausted"):
        asyncio.run(adapter.read(selection(), budget))
    assert budget.attempts == 5
    assert len(requests) + len(mcp.calls) == budget.attempts
    assert [name for name, _ in mcp.calls] == ["get_repository_tree"]
