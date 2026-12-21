"""Content-free result timing (measurement, #334). Fakes and a fake clock only."""

import asyncio
from datetime import datetime, timezone

import pytest
from amazon_transcribe.exceptions import BadRequestException
from pydantic import ValidationError

from src.contracts import StopResponse, TranscribeStreamTiming
from src.sessions import SessionRegistry
from src.stt.timing import EVENT_CAP, ResultTiming
from src.stt.transcribe import create_transcription_stream
from tests.test_sessions import FakeAudio, FakeTranscriptionStream, _fake_report_builder
from tests.test_transcribe import _final_event, _IdlingClient, _LiveClient, _partial_event, drain


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, ms):
        self.now += ms / 1000


def _kinds(timing):
    return [event["kind"] for event in timing["events"]]


def test_each_result_records_kind_and_time_since_audio_was_last_sent():
    async def scenario():
        clock = _Clock()
        client = _LiveClient()
        stream = create_transcription_stream(region="us-east-1", client=client, clock=clock)
        stream.start()

        clock.advance(50)
        stream.send(b"\x00" * 640)  # 20 ms of 16 kHz mono s16
        await drain(stream)

        clock.advance(120)
        client.streams[0].output_stream.push(_partial_event())
        await drain(stream)

        clock.advance(700)
        client.streams[0].output_stream.push(_final_event())
        await drain(stream)

        timing = stream.timing()
        assert (timing["sessions"], timing["partials"], timing["finals"]) == (1, 1, 1)
        assert timing["audio_ms"] == 20
        assert timing["events"] == [
            {
                "kind": "partial",
                "at_ms": 170,
                "since_audio_ms": 120,
                "words": 1,
                "audio_start_ms": 100,
                "audio_end_ms": 300,
                "audio_sent_ms": 20,
                "first_word_ms": 100,
                "last_word_ms": 100,
                "closing": False,
            },
            {
                "kind": "final",
                "at_ms": 870,
                "since_audio_ms": 820,
                "words": 2,
                "audio_start_ms": 100,
                "audio_end_ms": 900,
                "audio_sent_ms": 20,
                "first_word_ms": 100,
                "last_word_ms": 512,
                "closing": False,
            },
        ]
        await stream.aclose()

    asyncio.run(scenario())


def test_a_final_flushed_by_stop_is_marked_as_closing():
    async def scenario():
        clock = _Clock()
        client = _LiveClient()
        stream = create_transcription_stream(region="us-east-1", client=client, clock=clock)
        stream.start()
        stream.send(b"\x00" * 640)
        await drain(stream)

        clock.advance(4000)
        client.streams[0].output_stream.push(_final_event())
        await stream.aclose()

        final, ended = stream.timing()["events"]
        assert (final["kind"], final["closing"], final["since_audio_ms"]) == ("final", True, 4000)
        assert (ended["kind"], ended["reason"]) == ("session_ended", "closed")

    asyncio.run(scenario())


def test_idle_timeout_and_resumed_audio_are_recorded_around_the_pause():
    async def scenario():
        clock = _Clock()
        client = _IdlingClient()
        stream = create_transcription_stream(region="us-east-1", client=client, clock=clock)
        stream.start()
        stream.send(b"\x00" * 640)
        await drain(stream)

        clock.advance(15_000)
        client.streams[-1].output_stream.raise_next(
            BadRequestException(
                "Your request timed out because no new audio was received for 15 seconds."
            )
        )
        await drain(stream)

        clock.advance(5_000)
        stream.send(b"\x00" * 640)
        await drain(stream)
        clock.advance(30)
        client.streams[-1].output_stream.push(_final_event())
        await drain(stream)

        timing = stream.timing()
        assert timing["sessions"] == 2
        assert _kinds(timing) == ["session_ended", "audio_resumed", "final"]
        ended, resumed, final = timing["events"]
        assert (ended["reason"], ended["since_audio_ms"]) == ("idle", 15_000)
        assert resumed["gap_ms"] == 20_000
        # The second session's result sits after the first session's audio.
        assert (final["since_audio_ms"], final["audio_end_ms"]) == (30, 920)
        await stream.aclose()

    asyncio.run(scenario())


def test_event_detail_is_capped_while_counts_continue():
    timing = ResultTiming(lambda: 0.0)
    for _ in range(EVENT_CAP + 5):
        timing.result(partial=True, words=1, audio_end_ms=0, audio_sent_ms=0, closing=False)

    snapshot = timing.snapshot(audio_ms=0)
    assert len(snapshot["events"]) == EVENT_CAP
    assert (snapshot["partials"], snapshot["events_dropped"]) == (EVENT_CAP + 5, 5)


def test_timing_shape_cannot_carry_text():
    with pytest.raises(ValidationError):
        TranscribeStreamTiming(
            audio_ms=0,
            sessions=1,
            partials=0,
            finals=1,
            events_dropped=0,
            events=[{"kind": "final", "at_ms": 1, "text": "hello world"}],
        )
    with pytest.raises(ValidationError):
        TranscribeStreamTiming(
            audio_ms=0, sessions=1, partials=0, finals=0, events_dropped=0, speaker="alice"
        )


def test_real_stream_timing_fits_the_response_shape_and_holds_no_words():
    async def scenario():
        client = _LiveClient()
        stream = create_transcription_stream(region="us-east-1", client=client)
        stream.start()
        stream.send(b"\x00" * 640)
        await drain(stream)
        client.streams[0].output_stream.push(_partial_event())
        client.streams[0].output_stream.push(_final_event())
        await stream.aclose()
        return stream.timing()

    timing = asyncio.run(scenario())
    dumped = TranscribeStreamTiming(**timing).model_dump_json()
    assert "hello" not in dumped and "world" not in dumped and "hel" not in dumped


class _TimedStream(FakeTranscriptionStream):
    def timing(self):
        return {
            "audio_ms": 20,
            "sessions": 1,
            "partials": 0,
            "finals": 1,
            "events_dropped": 0,
            "events": [{"kind": "final", "at_ms": 900, "since_audio_ms": 880, "words": 1}],
        }


def _deps(streams):
    queue = list(streams)
    return {
        "make_transcription_stream": lambda: queue.pop(0),
        "audio": FakeAudio(),
        "report_builder": _fake_report_builder,
        "audio_drain_timeout_s": 0.05,
        "now": lambda: datetime(2026, 7, 25, 18, 0, tzinfo=timezone.utc),
    }


def test_stop_returns_timing_per_stream_without_identities():
    async def scenario():
        streams = [_TimedStream([{"text": "hi", "start_ms": 0}]), _TimedStream([])]
        session = SessionRegistry(_deps(streams)).create("s1", "g1")
        session.feed("111", "Alice Example", b"\x01", 0)
        session.feed("222", "Bob Example", b"\x01", 10)
        session.mark_audio_complete()
        return await session.stop()

    result = asyncio.run(scenario())
    assert [stream.finals for stream in result.transcribe_timing] == [1, 1]
    dumped = StopResponse.model_validate(result).model_dump_json(include={"transcribe_timing"})
    for private in ("Alice", "Bob", "111", "222", "hi"):
        assert private not in dumped


def test_stop_omits_timing_when_streams_do_not_report_it():
    async def scenario():
        session = SessionRegistry(_deps([FakeTranscriptionStream([])])).create("s1", "g1")
        session.feed("111", "alice", b"\x01", 0)
        session.mark_audio_complete()
        return await session.stop()

    assert asyncio.run(scenario()).transcribe_timing is None
