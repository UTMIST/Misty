"""Dev speech spike (measurement, #334). Fakes only: no AWS, no network."""

import sys
import types

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.wiring import get_speech_synthesizer
from src.config import Settings, get_settings, speech_spike_allowed
from src.tts.ogg import inspect_ogg_opus
from src.tts.polly import create_polly_synthesizer
from src.tts.spike import SENTENCES, SpeechProviderError, synthesize_fixed

KEY = {"X-API-Key": "test-bootstrap-key"}

CELT_20MS = bytes([31 << 3]) + b"\x00" * 10
SILK_60MS = bytes([3 << 3]) + b"\x00" * 10


def _page(*packets: bytes) -> bytes:
    table = b""
    body = b""
    for packet in packets:
        table += b"\xff" * (len(packet) // 255) + bytes([len(packet) % 255])
        body += packet
    return b"OggS" + b"\x00" * 22 + bytes([len(table)]) + table + body


def _ogg(*audio: bytes, channels: int = 1) -> bytes:
    head = b"OpusHead" + bytes([1, channels]) + b"\x00" * 9
    return _page(head) + _page(b"OpusTags" + b"\x00" * 8) + _page(*audio)


def test_inspect_reports_twenty_millisecond_packets():
    assert inspect_ogg_opus(_ogg(CELT_20MS, CELT_20MS, CELT_20MS)) == {
        "packets": 3,
        "packet_us": [20_000],
        "channels": 1,
        "audio_ms": 60,
    }


def test_inspect_exposes_packets_discord_could_not_play_as_is():
    two_frames = bytes([(31 << 3) | 1]) + b"\x00" * 10
    three_frames = bytes([(31 << 3) | 3, 3]) + b"\x00" * 10
    found = inspect_ogg_opus(_ogg(CELT_20MS, SILK_60MS, two_frames, three_frames, channels=2))
    assert found["packet_us"] == [20_000, 40_000, 60_000]
    assert (found["channels"], found["audio_ms"]) == (2, 180)


def test_inspect_joins_a_packet_laced_across_segments_and_pages():
    long_packet = bytes([31 << 3]) + b"\x01" * 600
    head = _page(b"OpusHead" + bytes([1, 1]) + b"\x00" * 9) + _page(b"OpusTags" + b"\x00" * 8)
    # First page ends on a 255-byte segment, so the packet continues on the next.
    first = b"OggS" + b"\x00" * 22 + bytes([1, 255]) + long_packet[:255]
    rest = _page(long_packet[255:])
    assert inspect_ogg_opus(head + first + rest)["packets"] == 1
    assert inspect_ogg_opus(_ogg(long_packet))["audio_ms"] == 20


@pytest.mark.parametrize("data", [b"", b"ID3 not ogg at all" * 4, _page(b"OpusTags"), b"OggS\x00"])
def test_inspect_rejects_anything_that_is_not_ogg_opus(data):
    with pytest.raises(ValueError):
        inspect_ogg_opus(data)


def test_synthesize_fixed_times_first_and_last_byte_of_a_fixed_sentence():
    now = [10.0]
    calls = []
    audio = _ogg(CELT_20MS, CELT_20MS)

    def synthesize(**kwargs):
        calls.append(kwargs)
        now[0] += 0.180
        yield audio[:40]
        now[0] += 0.070
        yield audio[40:]

    speech = synthesize_fixed(1, "neural", synthesize, clock=lambda: now[0])

    assert calls == [{"text": SENTENCES[1], "voice": "Joanna", "engine": "neural"}]
    assert (speech.first_byte_ms, speech.total_ms) == (180, 250)
    assert (speech.audio, speech.characters) == (audio, len(SENTENCES[1]))
    assert (speech.packets, speech.packet_us, speech.audio_ms) == (2, [20_000], 40)


def test_spike_is_allowed_only_locally_and_on_the_dev_instance():
    def allowed(**env):
        return speech_spike_allowed(Settings(**env))

    assert allowed(meeting_env="local")
    assert allowed(meeting_env="staging", railway_environment_name="dev")
    for name in ("", "staging", "production", "Dev", "pr-496"):
        assert not allowed(meeting_env="staging", railway_environment_name=name)
        assert not allowed(meeting_env="production", railway_environment_name=name)


@pytest.fixture
def synthesized():
    return []


@pytest.fixture
def client(monkeypatch, synthesized):
    monkeypatch.setenv("API_KEY", "test-bootstrap-key")
    get_settings.cache_clear()
    app = create_app()

    def synthesize(**kwargs):
        synthesized.append(kwargs)
        yield _ogg(CELT_20MS)

    app.dependency_overrides[get_speech_synthesizer] = lambda: synthesize
    with TestClient(app) as test_client:
        test_client.app_ref = app
        yield test_client
    app.dependency_overrides.clear()


def test_endpoint_returns_ogg_with_content_free_timing_headers(client, synthesized):
    response = client.post("/spike/speech", json={"sentence": 0}, headers=KEY)

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/ogg"
    assert response.content == _ogg(CELT_20MS)
    assert synthesized == [{"text": SENTENCES[0], "voice": "Joanna", "engine": "neural"}]
    headers = {k: v for k, v in response.headers.items() if k.startswith("x-speech-")}
    assert set(headers) == {
        "x-speech-first-byte-ms",
        "x-speech-total-ms",
        "x-speech-characters",
        "x-speech-audio-ms",
        "x-speech-packets",
        "x-speech-packet-us",
        "x-speech-channels",
    }
    assert all(value.replace(",", "").isdigit() for value in headers.values())
    assert headers["x-speech-packet-us"] == "20000"
    assert headers["x-speech-characters"] == str(len(SENTENCES[0]))


@pytest.mark.parametrize(
    "body",
    [
        {"sentence": len(SENTENCES)},
        {"sentence": -1},
        {"sentence": 0, "engine": "long-form"},
        {"sentence": 0, "text": "anything a caller typed"},
        {"text": "anything a caller typed"},
    ],
)
def test_endpoint_accepts_only_a_fixed_sentence_index(client, synthesized, body):
    assert client.post("/spike/speech", json=body, headers=KEY).status_code == 422
    assert synthesized == []


def test_endpoint_requires_a_key(client, synthesized):
    assert client.post("/spike/speech", json={"sentence": 0}).status_code == 401
    assert synthesized == []


@pytest.mark.parametrize("environment", ["staging", "production", ""])
def test_endpoint_does_not_exist_outside_local_and_dev(monkeypatch, synthesized, environment):
    monkeypatch.setenv("API_KEY", "test-bootstrap-key")
    monkeypatch.setenv("MEETING_ENV", "staging")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.invalid")
    monkeypatch.setenv("LLM_API_KEY", "test-llm-key")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)
    get_settings.cache_clear()
    app = create_app()

    def synthesize(**kwargs):
        synthesized.append(kwargs)
        yield _ogg(CELT_20MS)

    app.dependency_overrides[get_speech_synthesizer] = lambda: synthesize
    with TestClient(app) as test_client:
        response = test_client.post("/spike/speech", json={"sentence": 0}, headers=KEY)

    assert response.status_code == 404
    assert synthesized == []


def test_endpoint_reports_the_provider_error_code_only(client):
    def refused(**kwargs):
        raise SpeechProviderError("AccessDeniedException")
        yield b""

    client.app_ref.dependency_overrides[get_speech_synthesizer] = lambda: refused
    response = client.post("/spike/speech", json={"sentence": 0}, headers=KEY)

    assert response.status_code == 502
    assert response.json() == {"detail": "speech provider error: AccessDeniedException"}


def test_endpoint_rejects_audio_that_is_not_ogg_opus(client):
    client.app_ref.dependency_overrides[get_speech_synthesizer] = lambda: lambda **_: iter([b"ID3"])
    response = client.post("/spike/speech", json={"sentence": 0}, headers=KEY)

    assert response.status_code == 502
    assert response.json() == {"detail": "speech provider returned unreadable audio"}


class _FakeBody:
    def __init__(self, data):
        self._data = data

    def iter_chunks(self, size):
        for start in range(0, len(self._data), size):
            yield self._data[start : start + size]


def _fake_boto3(monkeypatch, client):
    clients = []

    def make_client(service, region_name):
        clients.append((service, region_name))
        return client

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=make_client))
    return clients


def test_polly_adapter_requests_ogg_opus_and_streams_the_body(monkeypatch):
    requests = []

    class Polly:
        def synthesize_speech(self, **kwargs):
            requests.append(kwargs)
            return {"AudioStream": _FakeBody(b"x" * 5000)}

    clients = _fake_boto3(monkeypatch, Polly())
    synthesize = create_polly_synthesizer("us-east-1")
    assert clients == [], "no client until the first synthesis"

    chunks = list(synthesize(text="fixed", voice="Joanna", engine="neural"))
    list(synthesize(text="fixed", voice="Joanna", engine="neural"))

    assert [len(chunk) for chunk in chunks] == [4096, 904]
    assert clients == [("polly", "us-east-1")]
    assert requests[0] == {
        "Engine": "neural",
        "OutputFormat": "ogg_opus",
        "SampleRate": "48000",
        "Text": "fixed",
        "TextType": "text",
        "VoiceId": "Joanna",
    }


def test_polly_adapter_reduces_a_refusal_to_its_error_code(monkeypatch):
    class Polly:
        def synthesize_speech(self, **kwargs):
            raise ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "arn and account detail"}},
                "SynthesizeSpeech",
            )

    _fake_boto3(monkeypatch, Polly())
    with pytest.raises(SpeechProviderError) as caught:
        list(create_polly_synthesizer("us-east-1")(text="fixed", voice="Joanna", engine="neural"))

    assert caught.value.code == "AccessDeniedException"
    assert "arn" not in str(caught.value)
