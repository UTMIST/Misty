"""ElevenLabs adapter for the dev speech spike (measurement, #334).

Plain HTTPS through httpx; no vendor SDK. It is only ever given the fixed
synthetic sentences in ``spike.py``.
"""

import re

import httpx

from src.tts.spike import SpeechProviderError

_BASE_URL = "https://api.elevenlabs.io"
# 48 kHz Opus, the rate Discord voice uses. Whether the bytes are an Ogg stream
# with 20 ms packets is what the spike reads back from them.
_OUTPUT_FORMAT = "opus_48000_64"
_CHUNK_BYTES = 4096
_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
_VOICE_ID = re.compile(r"[A-Za-z0-9]{1,64}")
_ERROR_STATUS = re.compile(r"[a-z0-9_]{1,40}")


def _error_code(response: httpx.Response) -> str:
    """The HTTP status, plus the provider's short status word when it has one.
    Never its message, which can repeat the request."""
    code = f"HTTP {response.status_code}"
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return code
    status = detail.get("status") if isinstance(detail, dict) else None
    if isinstance(status, str) and _ERROR_STATUS.fullmatch(status):
        return f"{code} {status}"
    return code


def create_elevenlabs_synthesizer(api_key: str, *, voice_id: str, model: str, transport=None):
    """Returns ``synthesize(text)``, yielding the provider's 48 kHz Opus bytes."""

    def synthesize(text: str):
        if not _VOICE_ID.fullmatch(voice_id):
            raise SpeechProviderError("invalid_voice_id")
        try:
            with (
                httpx.Client(base_url=_BASE_URL, timeout=_TIMEOUT, transport=transport) as client,
                client.stream(
                    "POST",
                    f"/v1/text-to-speech/{voice_id}/stream",
                    params={"output_format": _OUTPUT_FORMAT},
                    headers={"xi-api-key": api_key},
                    json={"text": text, "model_id": model},
                ) as response,
            ):
                if response.status_code != 200:
                    response.read()
                    raise SpeechProviderError(_error_code(response))
                yield from response.iter_bytes(_CHUNK_BYTES)
        except httpx.HTTPError as exc:
            raise SpeechProviderError(type(exc).__name__) from None

    return synthesize
