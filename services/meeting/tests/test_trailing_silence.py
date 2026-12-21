"""Bounded trailing silence on a Transcribe stream (measurement, #334).

Fakes and a fake clock only. The pump's tick is shortened so a test waits a few
milliseconds of real time; how much silence is owed comes from the fake clock.
"""

import asyncio

import pytest
from amazon_transcribe.model import Alternative, Item, Result, Transcript, TranscriptEvent
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.wiring import get_session_registry, get_trailing_silence
from src.config import get_settings
from src.contracts import TranscribeStreamTiming
from src.stt import transcribe
from src.stt.transcribe import _speech_ms, create_transcription_stream
from tests.test_transcribe import _LiveClient, drain

KEY = {"X-API-Key": "test-bootstrap-key"}
MS = 32  # bytes of 16 kHz mono s16 per millisecond
SPEECH = b"\x01" * (500 * MS)


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, ms):
        self.now += ms / 1000


@pytest.fixture(autouse=True)
def fast_tick(monkeypatch):
    monkeypatch.setattr(transcribe, "_SILENCE_TICK_S", 0.001)


async def _ticks(count=25):
    """Give the pump time to act. Only for checks that nothing MORE happens."""
    await asyncio.sleep(0.001 * count)


async def _until(condition):
    """Wait for the pump to get somewhere, however slow the machine is."""
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.001)


def _sent(client, session=0):
    return client.streams[session].input_stream.sent_chunks


def _silence_ms(client, session=0):
    return sum(len(chunk) for chunk in _sent(client, session) if not any(chunk)) // MS


def _final_at(*starts):
    items = [
        Item(start_time=start, end_time=start + 0.1, item_type="pronunciation", content=f"w{i}")
        for i, start in enumerate(starts)
    ]
    result = Result(
        result_id="r1",
        start_time=starts[0],
        end_time=starts[-1] + 0.1,
        is_partial=False,
        alternatives=[Alternative(transcript="synthetic", items=items, entities=None)],
    )
    return TranscriptEvent(transcript=Transcript(results=[result]))


def _start(clock, client, **options):
    stream = create_transcription_stream(region="us-east-1", client=client, clock=clock, **options)
    stream.start()
    return stream


@pytest.mark.parametrize(
    ("session_ms", "expected"),
    [(0, 0), (500, 500), (501, 500), (1500, 500), (1600, 600), (2600, 1600), (2700, 1600)],
)
def test_inserted_silence_is_taken_back_out_of_a_session_time(session_ms, expected):
    # Speech 0-500, silence 500-1500, speech 1500-2600, silence 2600-2900.
    assert _speech_ms(session_ms, [[500, 1000], [2600, 300]]) == expected


def test_no_silence_is_sent_unless_a_stream_is_given_a_budget():
    async def scenario():
        clock, client = _Clock(), _LiveClient()
        stream = _start(clock, client)
        stream.send(SPEECH)
        await drain(stream)

        clock.advance(10_000)
        await _ticks()

        assert _sent(client) == [SPEECH]
        timing = stream.timing()
        assert (timing["silence_ms"], timing["trailing_silence_ms"]) == (0, 0)
        await stream.aclose()

    asyncio.run(scenario())


def test_silence_follows_the_clock_and_stops_at_the_budget():
    async def scenario():
        clock, client = _Clock(), _LiveClient()
        stream = _start(clock, client, trailing_silence_ms=1000)
        stream.send(SPEECH)
        await drain(stream)

        # A pause shorter than ordinary delivery jitter sends nothing.
        clock.advance(150)
        await _ticks()
        assert _sent(client) == [SPEECH]

        # Never more than the time that has passed since the last speech.
        clock.advance(100)
        await _until(lambda: _silence_ms(client) >= 200)
        await _ticks()
        assert _silence_ms(client) <= 250

        clock.advance(60_000)
        await _until(lambda: _silence_ms(client) >= 1000)
        await _ticks()
        assert _silence_ms(client) == 1000
        assert all(len(chunk) <= 200 * MS for chunk in _sent(client)[1:])

        await stream.aclose()
        assert _silence_ms(client) == 1000
        assert stream.flush_outcome == "success"

    asyncio.run(scenario())


def test_each_pause_gets_its_own_budget_and_words_keep_speech_only_times():
    async def scenario():
        clock, client = _Clock(), _LiveClient()
        stream = _start(clock, client, trailing_silence_ms=1000)
        stream.send(SPEECH)
        await drain(stream)
        clock.advance(5000)
        await _until(lambda: _silence_ms(client) >= 1000)

        stream.send(SPEECH)
        await drain(stream)
        clock.advance(5000)
        await _until(lambda: _silence_ms(client) >= 2000)
        await _ticks()
        assert _silence_ms(client) == 2000

        # AWS times cover everything it was sent: speech 0-500, silence
        # 500-1500, speech 1500-2000. Callers get the speech-only timeline.
        client.streams[0].output_stream.push(_final_at(0.1, 1.6))
        await drain(stream)
        assert [word["start_ms"] for word in stream.words()] == [100, 600]

        timing = stream.timing()
        assert timing["audio_ms"] == 1000  # speech only
        assert (timing["silence_ms"], timing["trailing_silence_ms"]) == (2000, 1000)
        await stream.aclose()

    asyncio.run(scenario())


def test_timing_marks_where_silence_began_and_still_measures_from_speech():
    async def scenario():
        clock, client = _Clock(), _LiveClient()
        stream = _start(clock, client, trailing_silence_ms=600)
        stream.send(SPEECH)
        await drain(stream)
        clock.advance(300)
        await _until(lambda: _silence_ms(client) >= 300)
        clock.advance(400)
        await _until(lambda: _silence_ms(client) >= 600)
        client.streams[0].output_stream.push(_final_at(0.1))
        await drain(stream)

        timing = stream.timing()
        started, final = timing["events"]
        assert (started["kind"], started["since_audio_ms"]) == ("silence_started", 300)
        # 700 ms after the last speech frame, however much silence followed it.
        assert (final["kind"], final["since_audio_ms"]) == ("final", 700)
        assert timing["silence_ms"] == 600
        assert TranscribeStreamTiming(**timing).silence_ms == 600
        await stream.aclose()

    asyncio.run(scenario())


def test_a_failed_silence_send_is_dropped_and_speech_carries_on():
    async def scenario():
        clock, client = _Clock(), _LiveClient()
        stream = _start(clock, client, trailing_silence_ms=1000)
        stream.send(SPEECH)
        await drain(stream)

        input_stream = client.streams[0].input_stream
        accept = input_stream.send_audio_event

        async def refuse_silence(audio_chunk):
            if not any(audio_chunk):
                raise RuntimeError("refused")
            await accept(audio_chunk=audio_chunk)

        input_stream.send_audio_event = refuse_silence
        clock.advance(5000)
        await _until(lambda: not stream._silence_pending())

        stream.send(SPEECH)
        await drain(stream)
        assert _sent(client) == [SPEECH, SPEECH]
        assert stream.timing()["silence_ms"] == 0
        await stream.aclose()
        assert stream.flush_outcome == "success"

    asyncio.run(scenario())


def test_no_silence_is_sent_once_stop_has_begun():
    async def scenario():
        clock, client = _Clock(), _LiveClient()
        stream = _start(clock, client, trailing_silence_ms=1000)
        stream.send(SPEECH)
        await drain(stream)
        clock.advance(5000)
        await stream.aclose()
        await _ticks()
        assert _sent(client) == [SPEECH]

    asyncio.run(scenario())


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("API_KEY", "test-bootstrap-key")
    get_settings.cache_clear()
    get_trailing_silence.cache_clear()
    get_session_registry.cache_clear()
    with TestClient(create_app()) as test_client:
        yield test_client
    get_trailing_silence.cache_clear()
    get_session_registry.cache_clear()


def test_endpoint_sets_the_budget_for_streams_created_afterwards(client):
    make_stream = get_session_registry()._deps["make_transcription_stream"]
    assert make_stream()._trailing_silence_ms == 0

    response = client.post("/spike/trailing-silence", json={"ms": 800}, headers=KEY)

    assert (response.status_code, response.json()) == (200, {"ms": 800})
    assert make_stream()._trailing_silence_ms == 800


@pytest.mark.parametrize("body", [{"ms": -1}, {"ms": 3001}, {"ms": "long"}, {}, {"ms": 1, "x": 1}])
def test_endpoint_accepts_only_a_bounded_number(client, body):
    assert client.post("/spike/trailing-silence", json=body, headers=KEY).status_code == 422
    assert get_trailing_silence().ms == 0


def test_endpoint_requires_a_key(client):
    assert client.post("/spike/trailing-silence", json={"ms": 800}).status_code == 401
    assert get_trailing_silence().ms == 0


@pytest.mark.parametrize("environment", ["staging", "production", ""])
def test_endpoint_does_not_exist_outside_local_and_dev(monkeypatch, environment):
    monkeypatch.setenv("API_KEY", "test-bootstrap-key")
    monkeypatch.setenv("MEETING_ENV", "staging")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.invalid")
    monkeypatch.setenv("LLM_API_KEY", "test-llm-key")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)
    get_settings.cache_clear()
    get_trailing_silence.cache_clear()

    with TestClient(create_app()) as test_client:
        response = test_client.post("/spike/trailing-silence", json={"ms": 800}, headers=KEY)

    assert response.status_code == 404
    assert get_trailing_silence().ms == 0
