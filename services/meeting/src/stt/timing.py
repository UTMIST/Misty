"""Content-free timing of one speaker's Transcribe results (measurement, #334).

Records WHEN each result arrived relative to the audio sent on the same stream,
and whether it was partial or final. Counts and milliseconds only: nothing here
ever holds a word, a transcript, a speaker identity, or audio.

Pure bookkeeping with an injected clock; no SDK, no I/O.
"""

# Sends further apart than this start a new run of audio. Discord delivers a
# frame every ~20 ms while someone talks, so half a second is a real pause.
AUDIO_GAP_MS = 500

# Bound what one stream can add to the stop response. Counters keep counting
# past the cap; only the per-event detail stops.
EVENT_CAP = 2000


class ResultTiming:
    def __init__(self, clock):
        self._clock = clock
        self._origin = clock()
        self._last_audio: float | None = None
        self._events: list[dict] = []
        self._counts = {
            "sessions": 0,
            "partials": 0,
            "finals": 0,
            "events_dropped": 0,
            "silence_ms": 0,
        }

    def _ms(self, moment: float) -> int:
        return round((moment - self._origin) * 1000)

    def _since_audio(self, moment: float) -> int | None:
        if self._last_audio is None:
            return None
        return round((moment - self._last_audio) * 1000)

    def _add(self, event: dict) -> None:
        if len(self._events) >= EVENT_CAP:
            self._counts["events_dropped"] += 1
            return
        self._events.append(event)

    def session_opened(self) -> None:
        self._counts["sessions"] += 1

    def audio_sent(self) -> None:
        now = self._clock()
        gap = self._since_audio(now)
        if gap is not None and gap >= AUDIO_GAP_MS:
            self._add({"kind": "audio_resumed", "at_ms": self._ms(now), "gap_ms": gap})
        self._last_audio = now

    def silence_sent(self, ms: int, *, first: bool) -> None:
        """Zero-filled audio sent during a pause. It is not "audio" for
        ``since_audio``: that keeps measuring from the last speech frame, which
        is what shows how soon after speech a final arrives."""
        self._counts["silence_ms"] += ms
        if first:
            now = self._clock()
            self._add(
                {
                    "kind": "silence_started",
                    "at_ms": self._ms(now),
                    "since_audio_ms": self._since_audio(now),
                }
            )

    def result(
        self,
        *,
        partial: bool,
        words: int,
        audio_end_ms: int,
        audio_sent_ms: int,
        closing: bool,
        audio_start_ms: int | None = None,
        first_word_ms: int | None = None,
        last_word_ms: int | None = None,
    ) -> None:
        now = self._clock()
        self._counts["partials" if partial else "finals"] += 1
        self._add(
            {
                "kind": "partial" if partial else "final",
                "at_ms": self._ms(now),
                "since_audio_ms": self._since_audio(now),
                "words": words,
                "audio_start_ms": audio_start_ms,
                "audio_end_ms": audio_end_ms,
                "audio_sent_ms": audio_sent_ms,
                "first_word_ms": first_word_ms,
                "last_word_ms": last_word_ms,
                "closing": closing,
            }
        )

    def session_ended(self, reason: str) -> None:
        now = self._clock()
        self._add(
            {
                "kind": "session_ended",
                "at_ms": self._ms(now),
                "since_audio_ms": self._since_audio(now),
                "reason": reason,
            }
        )

    def snapshot(self, audio_ms: int) -> dict:
        return {"audio_ms": audio_ms, **self._counts, "events": list(self._events)}
