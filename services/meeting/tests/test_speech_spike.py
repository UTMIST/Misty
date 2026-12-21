"""Dev speech spike (measurement, #334). Fakes only: no AWS, no network."""

import sys
import types

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.api.wiring import get_speech_synthesizers
from src.config import Settings, get_settings, speech_spike_allowed
from src.tts.ogg import inspect_ogg_opus
from src.tts.elevenlabs import create_elevenlabs_synthesizer
from src.tts.polly import create_polly_synthesizer
from src.tts.spike import DEFAULT_VOICE, SENTENCES, VOICES, SpeechProviderError, synthesize_fixed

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

    def synthesize(text):
        calls.append(text)
        now[0] += 0.180
        yield audio[:40]
        now[0] += 0.070
        yield audio[40:]

    speech = synthesize_fixed(1, synthesize, clock=lambda: now[0])

    assert calls == [SENTENCES[1]]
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


def _fake_voices(synthesized, names=tuple(VOICES)):
    def voice(name):
        def synthesize(text):
            synthesized.append((name, text))
            yield _ogg(CELT_20MS)

        return synthesize

    return {name: voice(name) for name in names}


@pytest.fixture
def client(monkeypatch, synthesized):
    monkeypatch.setenv("API_KEY", "test-bootstrap-key")
    get_settings.cache_clear()
    app = create_app()

    app.dependency_overrides[get_speech_synthesizers] = lambda: _fake_voices(synthesized)
    with TestClient(app) as test_client:
        test_client.app_ref = app
        yield test_client
    app.dependency_overrides.clear()


def test_endpoint_returns_ogg_with_content_free_timing_headers(client, synthesized):
    response = client.post("/spike/speech", json={"sentence": 0}, headers=KEY)

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/ogg"
    assert response.content == _ogg(CELT_20MS)
    assert synthesized == [(DEFAULT_VOICE, SENTENCES[0])]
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
        {"sentence": 0, "voice": "some-other-voice"},
        {"sentence": 0, "engine": "neural"},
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

    app.dependency_overrides[get_speech_synthesizers] = lambda: _fake_voices(synthesized)
    with TestClient(app) as test_client:
        response = test_client.post("/spike/speech", json={"sentence": 0}, headers=KEY)

    assert response.status_code == 404
    assert synthesized == []


def test_endpoint_routes_each_voice_to_its_own_synthesizer(client, synthesized):
    for name in VOICES:
        body = {"sentence": 2, "voice": name}
        assert client.post("/spike/speech", json=body, headers=KEY).status_code == 200

    assert synthesized == [(name, SENTENCES[2]) for name in VOICES]


def test_endpoint_says_when_a_voice_s_provider_is_not_configured(client, synthesized):
    polly_only = [name for name, (provider, _) in VOICES.items() if provider == "polly"]
    client.app_ref.dependency_overrides[get_speech_synthesizers] = lambda: _fake_voices(
        synthesized, polly_only
    )
    body = {"sentence": 0, "voice": "elevenlabs-flash"}
    response = client.post("/spike/speech", json=body, headers=KEY)

    assert response.status_code == 503
    assert response.json() == {"detail": "speech provider not configured: elevenlabs"}
    assert synthesized == []


def test_endpoint_reports_the_provider_error_code_only(client):
    def refused(text):
        raise SpeechProviderError("AccessDeniedException")
        yield b""

    client.app_ref.dependency_overrides[get_speech_synthesizers] = lambda: {DEFAULT_VOICE: refused}
    response = client.post("/spike/speech", json={"sentence": 0}, headers=KEY)

    assert response.status_code == 502
    assert response.json() == {"detail": "speech provider error: AccessDeniedException"}


def test_endpoint_rejects_audio_that_is_not_ogg_opus(client):
    client.app_ref.dependency_overrides[get_speech_synthesizers] = lambda: {
        DEFAULT_VOICE: lambda text: iter([b"ID3"])
    }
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
    synthesize = create_polly_synthesizer("us-east-1", engine="neural", voice="Joanna")
    assert clients == [], "no client until the first synthesis"

    chunks = list(synthesize("fixed"))
    list(synthesize("fixed"))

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
        list(create_polly_synthesizer("us-east-1", engine="neural", voice="Joanna")("fixed"))

    assert caught.value.code == "AccessDeniedException"
    assert "arn" not in str(caught.value)


def _elevenlabs(handler, voice_id="VoiceId123"):
    return create_elevenlabs_synthesizer(
        "test-eleven-key",
        voice_id=voice_id,
        model="eleven_flash_v2_5",
        transport=httpx.MockTransport(handler),
    )


def test_elevenlabs_adapter_requests_48k_opus_and_streams_the_body():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"x" * 5000)

    audio = b"".join(_elevenlabs(handler)("fixed"))

    assert audio == b"x" * 5000
    (request,) = requests
    assert request.method == "POST"
    assert request.url.host == "api.elevenlabs.io"
    assert request.url.path == "/v1/text-to-speech/VoiceId123/stream"
    assert dict(request.url.params) == {"output_format": "opus_48000_64"}
    assert request.headers["xi-api-key"] == "test-eleven-key"
    assert httpx.Response(200, content=request.content).json() == {
        "text": "fixed",
        "model_id": "eleven_flash_v2_5",
    }


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (
            401,
            {"detail": {"status": "invalid_api_key", "message": "key sk_123 is wrong"}},
            "HTTP 401 invalid_api_key",
        ),
        (
            422,
            {"detail": [{"loc": ["body", "text"], "msg": "the text fixed", "type": "x"}]},
            "HTTP 422",
        ),
        (429, {"detail": {"status": "Too Many Requests!", "message": "slow down"}}, "HTTP 429"),
        (500, "not json", "HTTP 500"),
    ],
)
def test_elevenlabs_adapter_reduces_a_refusal_to_status_and_short_code(status, body, code):
    def handler(request):
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    with pytest.raises(SpeechProviderError) as caught:
        list(_elevenlabs(handler)("fixed"))

    assert caught.value.code == code
    assert "sk_123" not in str(caught.value) and "fixed" not in str(caught.value)


def test_elevenlabs_adapter_reduces_a_network_failure_to_its_error_name():
    def handler(request):
        raise httpx.ConnectTimeout("could not reach host with key test-eleven-key")

    with pytest.raises(SpeechProviderError) as caught:
        list(_elevenlabs(handler)("fixed"))

    assert caught.value.code == "ConnectTimeout"


def test_elevenlabs_adapter_refuses_a_voice_id_that_is_not_a_plain_identifier():
    called = []

    def handler(request):
        called.append(request)
        return httpx.Response(200, content=b"")

    with pytest.raises(SpeechProviderError) as caught:
        list(_elevenlabs(handler, voice_id="../v1/user")("fixed"))

    assert caught.value.code == "invalid_voice_id"
    assert called == []


def test_wiring_offers_elevenlabs_voices_only_when_a_key_is_configured(monkeypatch):
    def names(key):
        monkeypatch.setenv("ELEVENLABS_API_KEY", key)
        get_settings.cache_clear()
        get_speech_synthesizers.cache_clear()
        try:
            return set(get_speech_synthesizers())
        finally:
            get_speech_synthesizers.cache_clear()
            get_settings.cache_clear()

    polly = {name for name, (provider, _) in VOICES.items() if provider == "polly"}
    assert names("") == polly
    assert names("test-eleven-key") == set(VOICES)
    assert repr(Settings(elevenlabs_api_key="test-eleven-key")).count("test-eleven-key") == 0
