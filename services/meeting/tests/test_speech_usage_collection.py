"""Drive the real WebSocket, per-speaker pumps, telemetry writer and offline collector."""

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from platform_auth import InMemoryKeyStore, telemetry
from src.api.app import create_app
from src.api.deps import get_key_store
from src.api.hashing import generate_key
from src.api.wiring import get_session_registry
from src.contracts import Minutes
from src.sessions import SessionRegistry
from src.stt.transcribe import create_transcription_stream

ROOT = Path(__file__).resolve().parents[3]
MEETING = "12345678-cafe-4910-8abc-123456789012"
GUILD = "private-guild-433"
SPEAKER = "private-speaker-433"
NAME = "Private Speaker 433"
WORD = "private-transcript-433"
ACTOR = "fixture-consumer-433"
# Exact PCM accepted by the fake vendor for each opaque WebSocket packet.
PCM = {
    b"private-opus-first": b"SYNTHPCM" * 80,
    b"private-opus-resumed": b"SYNTHPCM" * 160,
    b"private-opus-second": b"SYNTHPCM" * 240,
}


class FixtureDecoder:
    def make_decoder(self):
        return FixtureDecoder()

    def decode(self, packet):
        return PCM[packet]


class FakeTranscribe:
    """AWS closes its first stream after the first audio. Later streams close on end_stream."""

    def __init__(self):
        self.deliveries = []
        self.opens = 0
        self.first_closed = threading.Event()
        self.accepted = [threading.Event() for _ in PCM]

    async def start_stream_transcription(self, **settings):
        assert settings == {
            "language_code": "en-US",
            "media_sample_rate_hz": 16000,
            "media_encoding": "pcm",
        }
        self.opens += 1
        ordinal = self.opens
        audio_arrived = asyncio.Event()
        ended = asyncio.Event()

        async def send_audio_event(audio_chunk):
            self.deliveries.append((ordinal, audio_chunk))
            audio_arrived.set()
            self.accepted[len(self.deliveries) - 1].set()

        async def end_stream():
            ended.set()

        async def results():
            await audio_arrived.wait()
            word = SimpleNamespace(item_type="pronunciation", start_time=0.0, content=WORD)
            result = SimpleNamespace(is_partial=False, alternatives=[SimpleNamespace(items=[word])])
            yield SimpleNamespace(transcript=SimpleNamespace(results=[result]))
            if ordinal == 1:
                self.first_closed.set()
            else:
                await ended.wait()

        return SimpleNamespace(
            input_stream=SimpleNamespace(send_audio_event=send_audio_event, end_stream=end_stream),
            output_stream=results(),
        )


def _recording_parent():
    # The Discord producer accepts a random meeting UUID and returns the exact
    # header used on capture. stopTrace.js only imports Node built-ins.
    script = """
        import { createStopTracer } from './src/meeting/stopTrace.js';
        const root = createStopTracer()(process.argv[1]);
        root.mark('capture.started');
        console.error(root.traceparent);
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, MEETING],
        cwd=ROOT / "discord-bot",
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return result.stderr.strip(), result.stdout.splitlines()


def _import(tmp_path, service, lines):
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    source = tmp_path / (service + ".jsonl")
    source.write_text(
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
        str(source),
        "--until",
        stamp,
    ]
    first, replay = [
        json.loads(subprocess.check_output(command, text=True, timeout=10)) for _ in range(2)
    ]
    assert first.get("rejected", 0) == replay.get("rejected", 0) == 0
    assert first["added"] == replay["duplicate"]
    assert replay.get("added", 0) == 0


def _frame(speaker, time_ms, packet):
    identity = speaker.encode()
    return len(identity).to_bytes(2, "big") + identity + time_ms.to_bytes(8, "big") + packet


@pytest.mark.parametrize(
    "query_auth",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                shutil.which("node") is None, reason="bot recording trace requires Node"
            ),
        ),
    ],
    ids=["first-frame", "bot-header"],
)
def test_speaker_usage_from_authenticated_socket_to_collector(
    query_auth, tmp_path, capsys, monkeypatch
):
    for key, value in {
        "TELEMETRY_ENABLED": "true",
        "TELEMETRY_ENV": "local",
        "TELEMETRY_TRAFFIC": "member",
        "TELEMETRY_TRUSTED_TRAFFIC_KEYS": ACTOR,
        "MEETING_ENV": "local",
        "DISCONNECT_GRACE_S": "0",
    }.items():
        monkeypatch.setenv(key, value)
    if query_auth:
        header, bot_lines = _recording_parent()
        _import(tmp_path, "discord-bot", bot_lines)
    else:
        header = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    trace, recording_span = header.split("-")[1:3]
    headers = {"traceparent": header, "x-misty-traffic": "synthetic"}
    vendor = FakeTranscribe()
    store = InMemoryKeyStore()
    token, prefix, digest = generate_key()
    store.add(prefix=prefix, key_hash=digest, name=ACTOR, scopes=["meetings"])
    denied, prefix, digest = generate_key()
    store.add(prefix=prefix, key_hash=digest, name="scope-denied-433", scopes=["other"])
    app = create_app()
    registry = SessionRegistry(
        {
            "now": lambda: datetime.now(UTC),
            "audio": FixtureDecoder(),
            "make_transcription_stream": lambda: create_transcription_stream(
                "us-east-1", client=vendor
            ),
            "report_builder": lambda *_: (
                Minutes(summary="Done", decisions=[], action_items=[]),
                b"pdf",
            ),
        }
    )
    app.dependency_overrides.update(
        {get_key_store: lambda: store, get_session_registry: lambda: registry}
    )
    url = f"/meetings/{MEETING}/stream?guild_id={GUILD}"
    speakers = [SPEAKER, SPEAKER, SPEAKER + "-second"]
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            if query_auth:
                with client.websocket_connect(url + "&key=" + denied, headers=headers):
                    pytest.fail("denied handshake was accepted")
            else:
                with client.websocket_connect(url, headers=headers) as ws:
                    ws.send_json({"key": denied})
                    ws.receive_text()
        assert exc.value.code == 1008
        assert registry.get(MEETING) is None and vendor.opens == 0
        with client.websocket_connect(
            url + ("&key=" + token if query_auth else ""), headers=headers
        ) as ws:
            if not query_auth:
                ws.send_json({"key": token})
            ws.send_json({"speaker_id": SPEAKER, "display_name": NAME})
            ws.send_bytes(b"x")  # rejected before decode/paid work
            for index, (speaker, packet) in enumerate(zip(speakers, PCM, strict=True)):
                ws.send_bytes(_frame(speaker, index * 1000, packet))
                assert vendor.accepted[index].wait(3), f"vendor did not receive packet {index}"
                if index == 0:
                    assert vendor.first_closed.wait(3)
            key_header = {"X-API-Key": token}
            for _ in range(2):
                assert (
                    client.get(f"/meetings/{MEETING}/transcript", headers=key_header).status_code
                    == 200
                )
            ws.send_json({"end_of_audio": True})
            response = client.post(f"/meetings/{MEETING}/stop", headers=key_header)
            assert response.status_code == 200
            report = response.json()
            assert report["audio_drain"] == "confirmed"
            assert WORD in report["transcript"] and NAME in report["transcript"]

    assert vendor.opens == 3
    assert vendor.deliveries == list(enumerate(PCM.values(), start=1))
    assert telemetry.flush(timeout=2)
    output = capsys.readouterr().out.splitlines()
    _import(tmp_path, "meeting", output)
    with sqlite3.connect(tmp_path / "events.sqlite") as db:
        rows = [json.loads(row[0]) for row in db.execute("SELECT payload FROM events")]
        assert db.execute(
            "SELECT SUM(count) FROM summaries WHERE operation='provider.speech'"
        ).fetchone() == (3,)
        dump = "\n".join(db.iterdump())
    captures = [r for r in rows if r.get("operation") == "meeting.capture"]
    assert {r["event_name"] for r in captures} == {"start", "end"}
    assert len(captures) == 2
    capture = captures[0]
    assert all(
        r["trace_id"] == trace
        and r["span_id"] == capture["span_id"]
        and r["parent_span_id"] == recording_span
        for r in captures
    )
    if query_auth:
        assert any(
            r["event_name"] == "capture.started"
            and r["span_id"] == recording_span
            and r["trace_id"] == trace
            for r in rows
        )
    attempts = [r for r in rows if r.get("operation") == "provider.speech"]
    assert len(attempts) == 6
    starts = {r["span_id"] for r in attempts if r["event_name"] == "start"}
    ends = [r for r in attempts if r["event_name"] == "end"]
    assert starts == {r["span_id"] for r in ends} and len(starts) == 3
    assert all(
        (r["trace_id"], r["parent_span_id"], r["traffic"], r["provider"], r["model"])
        == (trace, capture["span_id"], "synthetic", "aws-transcribe", "standard-streaming")
        for r in attempts
    )
    # 16kHz mono, signed 16-bit: 32 PCM bytes/ms. AWS supplied no billable duration.
    assert [
        (r["result"], r["measures"])
        for r in sorted(ends, key=lambda r: r["measures"]["submitted_audio_ms"])
    ] == [
        ("disconnected", {"submitted_audio_ms": 20}),
        ("success", {"submitted_audio_ms": 40}),
        ("success", {"submitted_audio_ms": 60}),
    ]
    emitted = "\n".join(line for line in output if "misty.telemetry.v1" in line)
    for private in (
        MEETING,
        GUILD,
        SPEAKER,
        NAME,
        WORD,
        ACTOR,
        token,
        denied,
        "SYNTHPCM",
        "private-opus",
    ):
        assert private not in dump and private not in emitted
