"""Dev-only speech spike (measurement, #334). Not part of the product API.

``POST /spike/speech`` synthesizes one of a fixed list of synthetic sentences
and returns the Ogg Opus bytes, with content-free timing in response headers.
It answers 404 everywhere except a local run and the Railway ``dev`` instance.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from src.api.auth import require_scope
from src.api.routers.meetings import MEETINGS_SCOPE
from src.api.wiring import get_speech_synthesizer
from src.config import get_settings, speech_spike_allowed
from src.tts.spike import SENTENCES, SpeechProviderError, synthesize_fixed

router = APIRouter()


class SpeechSpikeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sentence: int = Field(ge=0, lt=len(SENTENCES))
    engine: Literal["standard", "neural", "generative"] = "neural"


# A plain ``def`` on purpose: FastAPI runs it on its own worker threads, not on
# the asyncio default executor that audio ingestion and /stop share.
@router.post("/spike/speech")
def spike_speech(
    request: SpeechSpikeRequest,
    _key=Depends(require_scope(MEETINGS_SCOPE)),
    synthesize=Depends(get_speech_synthesizer),
) -> Response:
    if not speech_spike_allowed(get_settings()):
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        speech = synthesize_fixed(request.sentence, request.engine, synthesize)
    except SpeechProviderError as exc:
        raise HTTPException(502, f"speech provider error: {exc.code}") from None
    except ValueError:
        raise HTTPException(502, "speech provider returned unreadable audio") from None
    return Response(
        content=speech.audio,
        media_type="audio/ogg",
        headers={
            "X-Speech-First-Byte-Ms": str(speech.first_byte_ms),
            "X-Speech-Total-Ms": str(speech.total_ms),
            "X-Speech-Characters": str(speech.characters),
            "X-Speech-Audio-Ms": str(speech.audio_ms),
            "X-Speech-Packets": str(speech.packets),
            "X-Speech-Packet-Us": ",".join(str(us) for us in speech.packet_us),
            "X-Speech-Channels": str(speech.channels),
        },
    )
