"""Fixed-sentence speech synthesis for the dev speech spike (measurement, #334).

Only the synthetic sentences below can be synthesized: callers choose an index,
never text. Nothing here knows a provider: a synthesizer is any callable that
takes the text and yields Ogg Opus bytes at 48 kHz, and each one arrives
injected under the name of a voice.
"""

import time
from dataclasses import dataclass

from src.tts.ogg import inspect_ogg_opus

SENTENCES = (
    "Hello, this is a fixed test sentence for the voice measurement.",
    "The quick brown fox jumps over the lazy dog near the quiet river bank.",
    "Testing one, two, three. This line checks how numbers and pauses sound.",
)

# The voices a caller may name, as (provider, provider options). Data only:
# wiring turns each into a synthesizer, and leaves out a provider that is not
# configured. An option the provider rejects comes back as its error code,
# which is itself a finding.
VOICES = {
    "polly-neural": ("polly", {"engine": "neural", "voice": "Joanna"}),
    "polly-standard": ("polly", {"engine": "standard", "voice": "Joanna"}),
    "polly-generative": ("polly", {"engine": "generative", "voice": "Ruth"}),
    "elevenlabs-flash": ("elevenlabs", {"model": "eleven_flash_v2_5"}),
    "elevenlabs-v4-turbo": ("elevenlabs", {"model": "eleven_v4_turbo"}),
}
DEFAULT_VOICE = "polly-neural"


class SpeechProviderError(Exception):
    """The provider refused or failed. ``code`` is its error code, never text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SpikeSpeech:
    audio: bytes
    first_byte_ms: int
    total_ms: int
    characters: int
    packets: int
    packet_us: list[int]
    channels: int
    audio_ms: int


def synthesize_fixed(sentence: int, synthesize, clock=time.monotonic) -> SpikeSpeech:
    """Synthesize one fixed sentence, timing the first audio byte and the last.

    ``synthesize(text)`` yields Ogg Opus bytes; which provider is behind it is
    the caller's business."""
    if not 0 <= sentence < len(SENTENCES):
        raise IndexError("unknown sentence")
    text = SENTENCES[sentence]
    started = clock()
    first = None
    chunks = []
    for chunk in synthesize(text):
        if chunk and first is None:
            first = clock()
        chunks.append(chunk)
    finished = clock()
    audio = b"".join(chunks)
    return SpikeSpeech(
        audio=audio,
        first_byte_ms=round(((first or finished) - started) * 1000),
        total_ms=round((finished - started) * 1000),
        characters=len(text),
        **inspect_ogg_opus(audio),
    )
