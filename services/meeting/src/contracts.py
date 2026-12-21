from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import Literal, Protocol


class Minutes(BaseModel):
    title: str = ""  # LLM-generated meeting title (empty -> PDF uses a fallback)
    summary: str
    decisions: list[str] = []
    action_items: list[str] = []


class Segment(BaseModel):
    speaker: str
    start_ms: int
    text: str


class TranscriptView(BaseModel):
    segments: list[Segment] = []


AudioDrain = Literal["confirmed", "timed_out", "disconnected", "unknown"]


class TranscribeTimingEvent(BaseModel):
    """One observation on a speaker's Transcribe stream (measurement, #334).

    Integers, booleans and fixed labels only, and extras are forbidden, so no
    transcript text, speaker identity or audio can travel in this shape.
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["partial", "final", "audio_resumed", "session_ended", "silence_started"]
    # Milliseconds since this speaker's stream was created (monotonic).
    at_ms: int
    # Milliseconds since audio was last sent on this stream.
    since_audio_ms: int | None = None
    # partial / final: pronunciation items in the result, where the result ends
    # on the speaker's audio timeline, how much audio had been sent by then, and
    # whether it arrived after stop began closing the stream.
    words: int | None = None
    # Where the result and its first and last word start, on the same timeline.
    audio_start_ms: int | None = None
    first_word_ms: int | None = None
    last_word_ms: int | None = None
    audio_end_ms: int | None = None
    audio_sent_ms: int | None = None
    closing: bool = False
    # audio_resumed: the pause that just ended.
    gap_ms: int | None = None
    # session_ended: "idle" is AWS's no-new-audio timeout.
    reason: Literal["idle", "closed", "error"] | None = None


class TranscribeStreamTiming(BaseModel):
    model_config = ConfigDict(extra="forbid")
    audio_ms: int
    sessions: int
    partials: int
    finals: int
    events_dropped: int
    # Zero-filled audio added after pauses, and the most allowed per pause.
    silence_ms: int = 0
    trailing_silence_ms: int = 0
    events: list[TranscribeTimingEvent] = []


class StopResponse(BaseModel):
    transcript: str
    minutes: Minutes
    pdf_b64: str
    audio_drain: AudioDrain = "unknown"
    record: "RecordResult | None" = None
    # Measurement only (#334). One entry per speaker stream, in first-heard
    # order and without identities. Absent when no stream reported timing.
    transcribe_timing: list[TranscribeStreamTiming] | None = None


class RecordParticipant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    discord_id: str = Field(pattern=r"^[0-9]{1,20}$")
    display_name: str = Field(min_length=1, max_length=200)


class RecordContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    guild_id: str = Field(pattern=r"^[0-9]{1,20}$")
    text_channel_id: str = Field(pattern=r"^[0-9]{1,20}$")
    voice_channel_id: str = Field(pattern=r"^[0-9]{1,20}$")
    requester_discord_id: str = Field(pattern=r"^[0-9]{1,20}$")
    started_at: AwareDatetime
    participants: list[RecordParticipant] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def unique_participants(self):
        if len({p.discord_id for p in self.participants}) != len(self.participants):
            raise ValueError("duplicate participant")
        return self


class RecordResult(BaseModel):
    status: str
    doc_url: str | None = None
    admin_only: bool = False


class RecordHandoff(Protocol):
    async def submit(self, meeting_id: str, payload: dict) -> RecordResult: ...
    async def close(self) -> None: ...


class StopRequest(BaseModel):
    title: str | None = Field(default=None, max_length=100)
    record: RecordContext | None = None


class QnaRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)

    @field_validator("question")
    @classmethod
    def question_contains_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("question must contain text")
        return value.strip()


class QnaReference(BaseModel):
    speaker: str
    start_ms: int


class QnaResponse(BaseModel):
    answer: str
    references: list[QnaReference] = []
    window_start_ms: int
    window_end_ms: int
    shortened: bool = False
