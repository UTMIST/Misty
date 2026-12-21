"""Adapters bridging ``SessionRegistry``'s injected ``deps`` protocol to the
real Opus/AWS/LLM modules, plus the process-wide ``SessionRegistry`` FastAPI
dependency.

``src/sessions.py`` is deliberately decoupled from AWS/network so it
unit-tests with fakes. This module is the only place that wires it to the real
world: real per-speaker Opus decoders, a real AWS Transcribe client factory,
and a real LLM-backed report builder (minutes + PDF).
"""

from datetime import datetime, timezone
from functools import lru_cache

from platform_auth.telemetry import span

from src.audio.decoder import OpusStreamDecoder
from src.config import get_settings
from src.pipeline.llm_client import LlmClient
from src.pipeline.minutes import summarize_minutes
from src.pipeline.pdf import render_meeting_pdf
from src.pipeline.qna import answer_question
from src.pipeline.qna_runner import QnaRunner
from src.pipeline.transcript import assemble_transcript
from src.sessions import SessionRegistry
from src.stt.transcribe import create_transcription_stream
from src.pipeline.record_handoff import HttpRecordHandoff
from src.contracts import RecordHandoff


@lru_cache(maxsize=1)
def get_record_handoff() -> RecordHandoff:
    s = get_settings()
    return HttpRecordHandoff(
        s.docs_base_url, s.docs_api_key.get_secret_value(), s.record_handoff_hold_s
    )


class AudioAdapter:
    """Factory for per-speaker, stateful Opus decoders.

    Discord voice delivers bare Opus packets (no container/demuxer framing),
    and Opus decode carries state across packets -- so decoding can't be a
    single stateless ``decode(frame)`` call shared across speakers (that was
    the live-integration bug: ffmpeg has no demuxer for standalone Opus
    packets, and failed with exit 234 against real Discord audio). Instead,
    each speaker gets its OWN ``OpusStreamDecoder`` instance (see
    ``make_decoder``), created once in ``_SpeakerBuffer.__init__`` and fed
    that speaker's packets in order for the life of the session.
    """

    def make_decoder(self) -> OpusStreamDecoder:
        return OpusStreamDecoder()


def _build_report_builder():
    settings = get_settings()
    # LlmClient puts the key straight into an X-API-Key header, so unwrap here:
    # the SecretStr boundary stops at this edge, not inside the client.
    llm_client = LlmClient(
        settings.llm_base_url,
        settings.llm_api_key.get_secret_value(),
        settings.request_timeout_s,
    )

    def report_builder(segments, meta):
        transcript = assemble_transcript(segments)
        minutes = summarize_minutes(transcript, llm_client)
        try:
            with span("meeting.pdf", service="meeting"):
                pdf_bytes = render_meeting_pdf(minutes, transcript, meta)
        except Exception:
            # The catalog can still save the completed minutes and transcript.
            pdf_bytes = b""
        return minutes, pdf_bytes

    return report_builder


def _build_qna_builder():
    settings = get_settings()
    client = LlmClient(
        settings.llm_base_url,
        settings.llm_api_key.get_secret_value(),
        settings.request_timeout_s,
    )
    return lambda segments, elapsed_ms, question: answer_question(
        segments, elapsed_ms, question, client
    )


@lru_cache(maxsize=1)
def get_qna_runner() -> QnaRunner:
    return QnaRunner(_build_qna_builder())


@lru_cache(maxsize=1)
def get_speech_synthesizers() -> dict:
    """FastAPI dependency for the dev speech spike (#334): voice name ->
    ``synthesize(text)``. A provider with no credentials configured contributes
    no voices. Tests override it."""
    from src.tts.elevenlabs import create_elevenlabs_synthesizer
    from src.tts.polly import create_polly_synthesizer
    from src.tts.spike import VOICES

    settings = get_settings()
    elevenlabs_key = settings.elevenlabs_api_key.get_secret_value()
    synthesizers = {}
    for name, (provider, options) in VOICES.items():
        if provider == "polly":
            synthesizers[name] = create_polly_synthesizer(settings.aws_region, **options)
        elif provider == "elevenlabs" and elevenlabs_key:
            synthesizers[name] = create_elevenlabs_synthesizer(
                elevenlabs_key, voice_id=settings.elevenlabs_voice_id, **options
            )
    return synthesizers


class TrailingSilence:
    """Dev measurement switch (#334): how much zero-filled audio a Transcribe
    stream may add after each pause. Read when a speaker's stream is created,
    so a change applies to speakers first heard after it. Held in this process
    only: it starts at zero, the unchanged audio path, and a restart returns it
    there. Only the dev-only spike endpoint can change it."""

    def __init__(self) -> None:
        self.ms = 0


@lru_cache(maxsize=1)
def get_trailing_silence() -> TrailingSilence:
    return TrailingSilence()


@lru_cache(maxsize=1)
def get_session_registry() -> SessionRegistry:
    """FastAPI dependency: process-wide ``SessionRegistry`` wired to real
    Opus/AWS/LLM adapters. Tests override via
    ``app.dependency_overrides[get_session_registry] = lambda: fake_registry``."""
    deps = {
        "make_transcription_stream": lambda: create_transcription_stream(
            get_settings().aws_region, trailing_silence_ms=get_trailing_silence().ms
        ),
        "audio": AudioAdapter(),
        "report_builder": _build_report_builder(),
        "qna_runner": get_qna_runner().run,
        "now": lambda: datetime.now(timezone.utc),
        "max_meeting_ms": get_settings().max_meeting_ms,
        "record_handoff": get_record_handoff(),
    }
    return SessionRegistry(deps)


def shutdown_qna_runner() -> None:
    if get_qna_runner.cache_info().currsize:
        get_qna_runner().close()
    get_session_registry.cache_clear()
    get_qna_runner.cache_clear()
