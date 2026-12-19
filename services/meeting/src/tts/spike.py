"""Fixed-sentence speech synthesis for the dev speech spike (measurement, #334).

Only the synthetic sentences below can be synthesized: callers choose an index,
never text. No vendor SDK here; the provider arrives as an injected callable.
"""

import time
from dataclasses import dataclass

from src.tts.ogg import inspect_ogg_opus

SENTENCES = (
    "Hello, this is a fixed test sentence for the voice measurement.",
    "The quick brown fox jumps over the lazy dog near the quiet river bank.",
    "Testing one, two, three. This line checks how numbers and pauses sound.",
)

# One voice per engine. A pairing the provider rejects comes back as its error
# code, which is itself a finding.
VOICES = {"standard": "Joanna", "neural": "Joanna", "generative": "Ruth"}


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


def synthesize_fixed(sentence: int, engine: str, synthesize, clock=time.monotonic) -> SpikeSpeech:
    """Synthesize one fixed sentence, timing the first audio byte and the last."""
    if not 0 <= sentence < len(SENTENCES):
        raise IndexError("unknown sentence")
    text = SENTENCES[sentence]
    started = clock()
    first = None
    chunks = []
    for chunk in synthesize(text=text, voice=VOICES[engine], engine=engine):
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
