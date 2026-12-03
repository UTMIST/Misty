import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from src.contracts import RecordContext, RecordResult
from src.pipeline.record_handoff import HttpRecordHandoff
from src.sessions import SessionRegistry
from tests.test_sessions import FakeTranscriptionStream, _make_deps, _pcm


def test_handoff_before_cleanup_and_concurrent_stop_only_finalizes_once():
    async def scenario():
        stream = FakeTranscriptionStream([{"text": "hello", "start_ms": 1000}])
        deps = _make_deps([stream])
        entered, release = asyncio.Event(), asyncio.Event()
        captured = []

        class Handoff:
            async def submit(self, meeting_id, payload):
                captured.append(payload)
                entered.set()
                await release.wait()
                assert registry.get(meeting_id) is session
                return RecordResult(status="pending")

        deps["record_handoff"] = Handoff()
        registry = SessionRegistry(deps)
        meeting_id = str(uuid4())
        session = registry.create(meeting_id, "1")
        session.feed("4", "Angela", _pcm(20), ts_ms=0)
        session.mark_audio_complete()
        context = RecordContext(
            guild_id="1",
            text_channel_id="2",
            voice_channel_id="3",
            requester_discord_id="4",
            started_at=datetime(2026, 7, 25, tzinfo=timezone.utc),
            participants=[{"discord_id": "4", "display_name": "Angela"}],
        )
        first = asyncio.create_task(session.stop("Title", context))
        await entered.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(session.stop("Title", context))
        release.set()
        result = await second
        assert result.record.status == "pending"
        assert result.transcript in captured[0]["transcript"]
        assert captured[0]["title"] == "Title"
        assert captured[0]["decisions"] == result.minutes.decisions
        assert len(captured) == 1 and registry.get(meeting_id) is None
        assert "audio" not in str(captured[0].keys())

    asyncio.run(scenario())


def test_network_failure_returns_pdf_status_and_retries_exact_payload(monkeypatch):
    from types import SimpleNamespace
    from platform_auth import telemetry

    events = []
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setattr(telemetry, "_emitter", SimpleNamespace(offer=events.append))

    async def scenario():
        meeting_id = str(uuid4())
        calls = []
        headers = []
        clock = [0]

        async def sleep(delay):
            clock[0] += delay
            await asyncio.sleep(0)

        def handle(request):
            calls.append(request.content)
            headers.append(request.headers["traceparent"])
            if len(calls) == 1:
                return httpx.Response(503)
            return httpx.Response(
                202,
                json={
                    "meeting_id": meeting_id,
                    "persistence_status": "pending",
                    "audience_team_ids": [],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            handoff = HttpRecordHandoff(
                "http://catalog", "key", 30, client=client, sleep=sleep, monotonic=lambda: clock[0]
            )
            with telemetry.span("meeting.finalize", service="meeting") as root:
                result = await handoff.submit(meeting_id, {"transcript": "private"})
            assert result.status == "handoff_pending"
            await asyncio.gather(*handoff.tasks)
            assert len(calls) == 2 and calls[0] == calls[1]
            assert not handoff.pending
            ends = [
                row
                for row in events
                if row["operation"] == "meeting.handoff" and row["event_name"] == "end"
            ]
            assert [row["result"] for row in ends] == ["pending", "confirmed"]
            assert len(set(headers)) == 2
            assert [header.split("-")[2] for header in headers] == [row["span_id"] for row in ends]
            assert all(row["trace_id"] == root.ids["trace_id"] for row in ends)
            assert "private" not in str(events)

    asyncio.run(scenario())


def test_hold_expiry_is_explicit_and_content_never_logged(caplog):
    async def scenario():
        clock = [0]

        async def sleep(delay):
            clock[0] += delay

        handoff = HttpRecordHandoff("", "", 20, sleep=sleep, monotonic=lambda: clock[0])
        result = await handoff.submit("safe-id", {"transcript": "SECRET WORDS"})
        assert result.status == "handoff_pending"
        await asyncio.gather(*handoff.tasks)
        assert "meeting.record_handoff_failed" in caplog.text and "SECRET WORDS" not in caplog.text
        assert not handoff.pending

    asyncio.run(scenario())


def test_invalid_start_time_fails_before_paid_work():
    async def scenario():
        from datetime import timedelta

        deps = _make_deps([])
        deps["report_builder"] = lambda *args: pytest.fail("report must not run")
        registry = SessionRegistry(deps)
        session = registry.create(str(uuid4()), "1")
        context = RecordContext(
            guild_id="1",
            text_channel_id="2",
            voice_channel_id="3",
            requester_discord_id="4",
            started_at=deps["now"]() + timedelta(hours=1),
        )
        with pytest.raises(ValueError):
            await session.stop(record=context)
        assert not session._stop_requested

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "receipt",
    [
        {},
        {"meeting_id": None},
        {"meeting_id": str(uuid4())},
        {"persistence_status": "handoff_pending"},
    ],
)
def test_handoff_requires_receipt_for_submitted_meeting(receipt):
    async def scenario():
        meeting_id = str(uuid4())
        calls = []
        release = asyncio.Event()

        async def handle(request):
            calls.append((request.url, request.content))
            body = {"persistence_status": "saved", "doc_url": "wrong-document", **receipt}
            if "persistence_status" in receipt:
                body["meeting_id"] = meeting_id
            if len(calls) > 1:
                body = {"meeting_id": meeting_id, "persistence_status": "pending"}
            return httpx.Response(200, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            handoff = HttpRecordHandoff(
                "http://catalog", "key", 30, client=client, sleep=lambda _: release.wait()
            )
            requested = meeting_id.upper()
            result = await handoff.submit(requested, {"transcript": "private"})
            assert result.status == "handoff_pending" and result.doc_url is None
            assert requested in handoff.pending
            release.set()
            await asyncio.wait_for(asyncio.gather(*handoff.tasks), 1)
            assert len(calls) == 2 and calls[0] == calls[1]
            assert not handoff.pending

    asyncio.run(scenario())


def test_close_releases_payload_during_initial_delivery():
    async def scenario():
        entered = asyncio.Event()

        async def handle(request):
            entered.set()
            await asyncio.Future()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            handoff = HttpRecordHandoff("http://catalog", "key", 30, client=client)
            caller = asyncio.create_task(handoff.submit(str(uuid4()), {"transcript": "private"}))
            await entered.wait()
            await handoff.close()
            with pytest.raises(asyncio.CancelledError):
                await caller
            assert not handoff.tasks
            assert not handoff.pending

    asyncio.run(scenario())


def test_hold_expiry_cancels_stalled_retry(caplog):
    async def scenario():
        attempts = 0

        async def handle(request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(503)
            await asyncio.Future()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            handoff = HttpRecordHandoff(
                "http://catalog", "key", 0.05, client=client, sleep=lambda _: asyncio.sleep(0)
            )
            result = await handoff.submit(str(uuid4()), {"transcript": "private"})
            assert result.status == "handoff_pending"
            _, running = await asyncio.wait(handoff.tasks, timeout=1)
            assert not running and attempts == 2
            assert not handoff.pending
            assert "meeting.record_handoff_failed" in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize("save", [True, False])
def test_pdf_render_failure_preserves_requested_text_handoff(monkeypatch, save):
    from src.api import wiring
    from src.contracts import Minutes

    def broken_pdf(*args):
        raise RuntimeError("fixture rendering failure")

    monkeypatch.setattr(wiring, "summarize_minutes", lambda *args: Minutes(summary="Decided"))
    monkeypatch.setattr(wiring, "render_meeting_pdf", broken_pdf)

    async def scenario():
        captured = []

        class Handoff:
            async def submit(self, meeting_id, payload):
                captured.append(payload)
                return RecordResult(status="pending")

        stream = FakeTranscriptionStream([{"text": "hello", "start_ms": 0}])
        deps = _make_deps([stream])
        deps.update(report_builder=wiring._build_report_builder(), record_handoff=Handoff())
        registry = SessionRegistry(deps)
        session = registry.create(str(uuid4()), "1")
        session.feed("4", "Angela", _pcm(20), ts_ms=0)
        session.mark_audio_complete()
        if save:
            result = await session.stop(
                record=RecordContext(
                    guild_id="1",
                    text_channel_id="2",
                    voice_channel_id="3",
                    requester_discord_id="4",
                    started_at=deps["now"](),
                )
            )
            assert result.record.status == "pending" and result.pdf_b64 == ""
            assert captured[0]["summary"] == "Decided" and "hello" in captured[0]["transcript"]
        else:
            with pytest.raises(RuntimeError):
                await session.stop()
            assert not captured
        assert registry.get(session.session_id) is None

    asyncio.run(scenario())


def test_slow_first_receipt_releases_stop_and_retries_same_payload(monkeypatch):
    from src.pipeline import record_handoff

    monkeypatch.setattr(record_handoff, "REQUEST_TIMEOUT_S", 0.05)

    async def scenario():
        meeting_id = str(uuid4())
        calls = []
        retry = asyncio.Event()

        class SlowBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    await asyncio.sleep(0.01)
                    yield b" "

        async def handle(request):
            calls.append(request.content)
            if len(calls) == 1:
                return httpx.Response(200, stream=SlowBody())
            return httpx.Response(
                200, json={"meeting_id": meeting_id, "persistence_status": "saved"}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            handoff = HttpRecordHandoff(
                "http://catalog", "key", 30, client=client, sleep=lambda _: retry.wait()
            )
            try:
                result = await asyncio.wait_for(handoff.submit(meeting_id, {"summary": "text"}), 1)
                assert result.status == "handoff_pending" and meeting_id in handoff.pending
                retry.set()
                await asyncio.wait_for(asyncio.gather(*handoff.tasks), 1)
                assert len(calls) == 2 and calls[0] == calls[1]
                assert not handoff.pending
            finally:
                await handoff.close()

    asyncio.run(scenario())
