"""Exercise the bot trace boundary, authenticated API, vendor adapters, and durable collector."""

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI

from platform_auth import InMemoryKeyStore, telemetry

from src.api.app import create_app
from src.api.deps import get_embedder, get_key_store, get_llm
from src.api.hashing import generate_key
from src.providers.openai_chat import OpenAIChatProvider
from src.providers.openai_embed import OpenAIEmbeddingProvider

ROOT = Path(__file__).resolve().parents[3]
MODEL = "gpt-6.1-sol"
EMBED_MODEL = "openai-embed-3-small"
VENDOR_KEY = "synthetic-vendor-secret-433"
ACTOR = "private-test-actor-433"
PROMPT = "private-test-question-433"
SYSTEM = "private-test-instructions-433"
ANSWER = "private-test-answer-433"
EMBED_TEXT = "private-test-document-433"
UPSTREAM_ERROR = "private-test-upstream-error-433"


@contextmanager
def _command_trace():
    # The real router keeps this command open while its mock handler waits for
    # the Python HTTP caller. Telemetry goes to stdout, the trace header to stderr.
    script = """
        import { once } from 'node:events';
        import { dispatch } from './src/router.js';
        import { traceHeaders } from './src/telemetry.js';
        const handler = async () => {
          console.error(JSON.stringify(traceHeaders()));
          await once(process.stdin, 'end');
        };
        const commands = new Map([['fixture', {name: 'fixture', auth: 'public', handler}]]);
        process.stdin.resume();
        await dispatch({commandName: 'fixture'}, {commands, appContext: {}});
    """
    with subprocess.Popen(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT / "discord-bot",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        lines = []
        try:
            yield json.loads(proc.stderr.readline()), lines
        finally:
            stdout, stderr = proc.communicate(timeout=10)
            assert proc.returncode == 0, stderr
            lines.extend(stdout.splitlines())


def _chat_response():
    return {
        "id": "resp_private_433",
        "object": "response",
        "created_at": 123,
        "model": MODEL,
        "status": "completed",
        "output": [
            {
                "id": "msg_private_433",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": ANSWER, "annotations": []}],
            }
        ],
        "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
    }


def _import_twice(tmp_path, service, lines):
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    path = tmp_path / f"{service}.jsonl"
    path.write_text(
        "".join(json.dumps({"timestamp": stamp, "message": line}) + "\n" for line in lines)
    )
    command = [
        sys.executable,
        str(ROOT / "scripts/telemetry/collect.py"),
        "import",
        "--db",
        str(tmp_path / "events.sqlite"),
        "--environment",
        "local",
        "--service",
        service,
        "--traffic",
        "synthetic",
        "--input",
        str(path),
        "--until",
        stamp,
    ]
    first, replay = [
        json.loads(subprocess.check_output(command, text=True, timeout=10)) for _ in range(2)
    ]
    assert first.get("rejected", 0) == replay.get("rejected", 0) == 0
    assert first["added"] == replay["duplicate"]
    assert replay.get("added", 0) == 0


@pytest.mark.skipif(shutil.which("node") is None, reason="Discord trace integration needs Node")
def test_provider_attempts_from_command_to_durable_collection(tmp_path, monkeypatch, capsys):
    for key, value in {
        "TELEMETRY_ENABLED": "true",
        "TELEMETRY_ENV": "local",
        "TELEMETRY_TRAFFIC": "synthetic",
        "LLM_ENV": "local",
        "LLM_PROVIDER": "openai",
        "LLM_MODEL": MODEL,
    }.items():
        monkeypatch.setenv(key, value)
    store = InMemoryKeyStore()
    token, prefix, digest = generate_key()
    store.add(prefix=prefix, key_hash=digest, name=ACTOR, scopes=["chat", "embed"])
    limited, prefix, digest = generate_key()
    store.add(prefix=prefix, key_hash=digest, name="embed-only", scopes=["embed"])
    request_paths = []

    def vendor(request):
        assert request.url.host == "provider.invalid"
        assert all(
            key not in request.headers for key in ("traceparent", "x-api-key", "x-misty-traffic")
        )
        assert request.headers["authorization"] == f"Bearer {VENDOR_KEY}"
        request_paths.append(request.url.path)
        if request.url.path == "/v1/responses":
            if request_paths.count("/v1/responses") == 1:
                return httpx.Response(429, json={"error": {"message": UPSTREAM_ERROR}})
            return httpx.Response(200, json=_chat_response())
        assert request.url.path == "/v1/embeddings"
        body = {
            "object": "list",
            "model": "text-embedding-3-small",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.25] * 1536}],
        }
        if request_paths.count("/v1/embeddings") == 1:
            body["usage"] = {"prompt_tokens": 0, "total_tokens": 0}
        return httpx.Response(200, json=body)

    with (
        _command_trace() as (headers, bot_lines),
        OpenAI(
            api_key=VENDOR_KEY,
            base_url="https://provider.invalid/v1",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(vendor), trust_env=False),
        ) as sdk,
    ):
        trace_id, command_id = headers["traceparent"].split("-")[1:3]
        chat = OpenAIChatProvider(api_key=VENDOR_KEY, default_model=MODEL, timeout_s=1, client=sdk)
        embed = OpenAIEmbeddingProvider(
            api_key=VENDOR_KEY, default_model=EMBED_MODEL, timeout_s=1, client=sdk
        )
        app = create_app()
        app.dependency_overrides.update(
            {get_key_store: lambda: store, get_llm: lambda: chat, get_embedder: lambda: embed}
        )
        with TestClient(app, headers=headers) as client:
            body = {"messages": [{"role": "user", "content": PROMPT}], "system": SYSTEM}
            assert client.post("/chat", json=body).status_code == 401
            client.headers["X-API-Key"] = limited
            assert client.post("/chat", json=body).status_code == 403
            client.headers["X-API-Key"] = token
            assert client.post("/embed", json={"inputs": []}).status_code == 422
            assert not request_paths
            assert client.post("/chat", json=body).status_code == 429
            reply = client.post("/chat", json=body)
            assert reply.status_code == 200
            assert reply.json()["content"] == ANSWER
            for _ in range(2):
                reply = client.post("/embed", json={"inputs": [EMBED_TEXT]})
                assert reply.status_code == 200
                assert reply.json()["usage"] == {"input_tokens": 0}
    assert request_paths == ["/v1/responses"] * 2 + ["/v1/embeddings"] * 2
    assert telemetry.flush(timeout=2)
    lines = capsys.readouterr().out.splitlines()
    _import_twice(tmp_path, "discord-bot", bot_lines)
    _import_twice(tmp_path, "llm", lines)

    with sqlite3.connect(tmp_path / "events.sqlite") as db:
        events = [json.loads(row[0]) for row in db.execute("SELECT payload FROM events")]
        totals = dict(
            db.execute(
                "SELECT operation, SUM(count) FROM summaries "
                "WHERE operation IN ('provider.chat','provider.embed') GROUP BY operation"
            )
        )
        database = "\n".join(db.iterdump())
    assert totals == {"provider.chat": 2, "provider.embed": 2}
    ends = {row["span_id"]: row for row in events if row["event_name"] == "end"}
    command = ends[command_id]
    assert (command["service"], command["operation"], command["trace_id"]) == (
        "discord-bot",
        "command",
        trace_id,
    )
    attempts = [row for row in ends.values() if row["operation"] in totals]
    assert len(attempts) == 4
    assert len({row["parent_span_id"] for row in attempts}) == 4
    for row in attempts:
        parent = ends[row["parent_span_id"]]
        assert parent["parent_span_id"] == command_id
        assert parent["operation"] == "http.request"
        assert parent["trace_id"] == row["trace_id"] == trace_id
        assert row["provider"] == "openai"
        assert row["model"] == (MODEL if row["operation"] == "provider.chat" else EMBED_MODEL)
        assert (
            sum(e["span_id"] == row["span_id"] and e["event_name"] == "start" for e in events) == 1
        )
    chats = {
        row["result"]: row.get("measures", {})
        for row in attempts
        if row["operation"] == "provider.chat"
    }
    assert chats == {"rate_limited": {}, "success": {"input_tokens": 11, "output_tokens": 7}}
    embeddings = [
        row.get("measures", {}) for row in attempts if row["operation"] == "provider.embed"
    ]
    assert {} in embeddings and {"input_tokens": 0} in embeddings
    emitted = "\n".join(line for line in lines if "misty.telemetry.v1" in line)
    for secret in (
        token,
        limited,
        ACTOR,
        VENDOR_KEY,
        PROMPT,
        SYSTEM,
        ANSWER,
        EMBED_TEXT,
        UPSTREAM_ERROR,
        "msg_private_433",
        "resp_private_433",
    ):
        assert secret not in database
        assert secret not in emitted


def test_cancelled_caller_collects_worker_failure_and_late_units(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setenv("TELEMETRY_TRAFFIC", "synthetic")
    monkeypatch.setenv("API_KEY", "fixture-bootstrap-key-433")
    monkeypatch.setenv("LLM_ENV", "local")
    entered = threading.Event()
    release = threading.Event()

    def vendor(request):
        assert request.url.path == "/v1/embeddings"
        entered.set()
        assert release.wait(4)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": "text-embedding-3-small",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.25]}],
                "usage": {"prompt_tokens": 19, "total_tokens": 19},
            },
        )

    async def cancel_request(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://llm.test"
        ) as client:
            task = asyncio.create_task(
                client.post(
                    "/embed",
                    json={"inputs": [EMBED_TEXT]},
                    headers={"X-API-Key": "fixture-bootstrap-key-433"},
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, 2), "no vendor request"
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)

    with OpenAI(
        api_key=VENDOR_KEY,
        base_url="https://provider.invalid/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(vendor), trust_env=False),
    ) as sdk:
        adapter = OpenAIEmbeddingProvider(
            api_key=VENDOR_KEY, default_model=EMBED_MODEL, timeout_s=1, client=sdk
        )
        worker_done = threading.Event()

        class ObserveWorkerCompletion:
            def embed(self, request):
                try:
                    return adapter.embed(request)
                finally:
                    worker_done.set()

        app = create_app()
        app.dependency_overrides[get_embedder] = ObserveWorkerCompletion
        app.dependency_overrides[get_key_store] = InMemoryKeyStore
        asyncio.run(cancel_request(app))
        assert worker_done.wait(3)
    assert telemetry.flush(timeout=2)
    _import_twice(tmp_path, "llm", capsys.readouterr().out.splitlines())
    with sqlite3.connect(tmp_path / "events.sqlite") as db:
        attempts = [
            json.loads(row[0])
            for row in db.execute("SELECT payload FROM events WHERE operation='provider.embed'")
        ]
    assert len(attempts) == 2
    start, end = sorted(attempts, key=lambda row: row["sequence"])
    assert (start["event_name"], end["event_name"], end["result"]) == ("start", "end", "failed")
    assert start["span_id"] == end["span_id"]
    assert end["measures"] == {"input_tokens": 19}
