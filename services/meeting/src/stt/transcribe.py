"""AWS Transcribe streaming wrapper over the async ``amazon-transcribe`` client.

One ``_StreamingTranscription`` per speaker, held open for the whole meeting:
audio is pushed in as it arrives and never replayed, so each second of speech is
billed exactly once and reading the rolling transcript is free.

The real client (``amazon_transcribe.client.TranscribeStreamingClient``) is only
imported lazily, and only when a client isn't injected — this keeps tests free
of any AWS SDK/network/credential dependency.
"""

import asyncio
import contextlib
import logging
import time

from amazon_transcribe.exceptions import BadRequestException

from src.stt.timing import ResultTiming

LANGUAGE_CODE = "en-US"
MEDIA_ENCODING = "pcm"
PRONUNCIATION_ITEM_TYPE = "pronunciation"

# Deadline for draining queued audio and collecting final results during close.
FINAL_FLUSH_TIMEOUT_S = 15

# Opening a Transcribe session has no timeout of its own. Without this a hung
# connect blocks the pump, aclose()'s `await self._task` never returns, and
# MeetingSession.stop() -- which has no timeout either -- hangs with it, leaving
# the session registered and the meeting unfinalized.
SESSION_CONNECT_TIMEOUT_S = 20

# Consecutive AWS sessions that may end without accepting any audio before we
# stop reopening for this speaker (prevents a hot reopen loop).
_MAX_BARREN_SESSIONS = 3

# Consecutive session failures tolerated before this speaker is given up on.
_MAX_SESSION_FAILURES = 3

# Trailing silence (measurement, #334; off unless a stream is created with a
# budget). Speech reaches Transcribe with nothing after its last frame, and a
# sentence is only finalized once audio follows it. With a budget, the pump
# sends zero-filled audio during a pause, never more than the wall-clock time
# since the last speech frame, and stops at the budget or when speech resumes.
#
# The pause must outlast ordinary delivery jitter before silence starts, so a
# late frame is not split from the word it belongs to.
_SILENCE_START_MS = 200
_SILENCE_TICK_S = 0.1
_SILENCE_MAX_CHUNK_MS = 200

_logger = logging.getLogger("meeting.audit")


def _speech_ms(session_ms: int, silences: list[list[int]]) -> int:
    """Map a time on ONE AWS session's audio (speech plus any silence this
    module inserted) back onto speech-only time, the timeline every caller of
    ``words()`` expects. ``silences`` is ``[start_ms, length_ms]`` runs in
    session time, in order. A time inside a run maps to the run's start."""
    removed = 0
    for start, length in silences:
        if session_ms <= start:
            break
        removed += min(length, session_ms - start)
    return session_ms - removed


def _words_from_result(result, offset_ms: int = 0, silences=()) -> list[dict]:
    """Pronunciation items of a FINAL result, as {text, start_ms} shifted by
    ``offset_ms`` (the audio already sent through earlier AWS sessions), with
    any inserted ``silences`` taken back out."""
    if not result.alternatives:
        return []
    return [
        {
            "text": item.content,
            "start_ms": _speech_ms(round((item.start_time or 0.0) * 1000), silences) + offset_ms,
        }
        for item in (result.alternatives[0].items or [])
        if item.item_type == PRONUNCIATION_ITEM_TYPE
    ]


class _StreamingTranscription:
    """One speaker's PERSISTENT Transcribe session.

    Audio is pushed in with ``send()`` as it arrives and is never replayed, so
    each second of speech is billed exactly once and reading the rolling
    transcript costs nothing. (This replaced a one-shot transcriber that re-ran
    over a speaker's whole accumulated buffer on every poll, making AWS cost
    grow with the SQUARE of meeting length and each poll progressively slower.)

    Threading: ``send()`` is called from the WS ingest worker thread, while the
    pump runs on the event loop. Handoff goes through ``call_soon_threadsafe``,
    so ``send()`` never blocks the ingest path and never touches asyncio state
    from the wrong thread.

    Public contract: ``start`` / ``send`` / ``words`` / ``aclose`` / ``abort``.

    Restarts: AWS ends a streaming session on its own (idle timeout, or the 4h
    per-stream cap). Each session reports word times relative to ITS OWN start,
    so a per-session byte offset shifts each new session's words back onto
    the speaker's single continuous buffer timeline -- which is the timebase
    ``sessions.py``'s anchors expect.
    """

    def __init__(
        self,
        region: str,
        client=None,
        sample_rate: int = 16000,
        clock=time.monotonic,
        trailing_silence_ms: int = 0,
    ):
        self._region = region
        self._client = client
        self._sample_rate = sample_rate
        self._clock = clock
        # Measurement only (#334). Zero leaves the audio path exactly as it was.
        self._trailing_silence_ms = max(0, trailing_silence_ms)
        self._last_speech: float | None = None
        self._pause_silence_ms = 0
        # This AWS session's audio so far, and the silence runs within it.
        # Silence is never counted in the byte totals below: they describe the
        # speaker's speech-only timeline and the flush outcome.
        self._session_ms = 0.0
        self._session_silences: list[list[int]] = []
        # Measurement only (#334): when each result arrived relative to the
        # audio sent on this stream. Counts and milliseconds, never content.
        self._timing = ResultTiming(clock)
        # s16 mono: 2 bytes per sample. Derived from the configured rate so a
        # non-16kHz stream cannot silently produce wrong restart offsets.
        self._bytes_per_ms = sample_rate * 2 // 1000
        self._queue: asyncio.Queue | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._words: list[dict] = []
        self.flush_outcome = "success"
        self._close_deadline = None
        self._closing = False
        # Distinct from ``_closing``: abort() is a hard teardown, and it can
        # land BEFORE the scheduled _spawn() has run. ``_spawn`` checks this so
        # it doesn't create a pump that would park forever on a queue nothing
        # will feed. aclose() must NOT set it -- that path still needs the pump
        # to run in order to flush and collect final results.
        self._aborted = False
        # Bytes handed to AWS across ALL sessions so far (``_sent_bytes`` counts
        # what send() accepted; ``_delivered_bytes`` what actually reached AWS).
        self._sent_bytes = 0
        self._delivered_bytes = 0
        self._attempted_bytes = 0

    def _resolve_client(self):
        if self._client is None:
            from src.stt.client import create_transcribe_client

            self._client = create_transcribe_client(self._region)
        return self._client

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Arm the stream. SYNCHRONOUS and callable from any thread, because
        speakers are first seen inside ``feed()``, which runs on the WS ingest
        worker thread -- there is no running loop there to await on. ``loop``
        must therefore be passed in from the event-loop side (the session
        captures it at construction); it defaults to the running loop when
        called from the loop itself, as tests do.
        """
        self._loop = loop or asyncio.get_running_loop()
        self._queue = asyncio.Queue()

        def _spawn() -> None:
            if self._aborted:
                return  # torn down before we got scheduled; never start
            self._task = asyncio.ensure_future(self._pump())

        self._loop.call_soon_threadsafe(_spawn)

    def send(self, pcm: bytes) -> None:
        """Queue audio for AWS. Safe to call from a worker thread; never blocks.

        Dropped silently once closing/closed -- a late frame has nowhere to go,
        and raising here would propagate into the WS ingest loop.
        """
        if self._closing or self._loop is None or self._queue is None:
            # Silent until now: a frame landing in the closing window just
            # vanished, which is exactly the "transcript cut off" symptom.
            _logger.debug("dropping %s bytes of audio: stream is closing", len(pcm))
            return
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, pcm)
        except RuntimeError:
            pass  # loop already closed; nothing to do
        else:
            # Only count audio that was actually queued, so _sent_bytes and
            # _delivered_bytes stay comparable if an enqueue ever fails.
            self._sent_bytes += len(pcm)

    def words(self) -> list[dict]:
        """Finalized words so far, on the speaker's buffer timeline. A read --
        no AWS call, no audio replayed."""
        return list(self._words)

    def timing(self) -> dict:
        """Content-free result timing for this stream. A read, like words()."""
        return {
            **self._timing.snapshot(self._delivered_bytes // self._bytes_per_ms),
            "trailing_silence_ms": self._trailing_silence_ms,
        }

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _await_task(self) -> None:
        """Wait for the pump, tolerating the window before _spawn() has run."""
        for _ in range(100):
            if self._task is not None or self._aborted:
                break
            await asyncio.sleep(0)

    async def _signal_end_of_audio(self) -> bool:
        """Enqueue the close sentinel through the SAME call_soon_threadsafe path
        send() uses, so it cannot overtake audio whose send() has RETURNED.

        A direct put_nowait() here would run immediately while send()'s enqueue
        is still a pending callback -- the pump would end the stream and that
        audio would land in a queue nobody reads. In production that is the end
        of every meeting: the ingest worker thread delivers the last frames and
        POST /stop arrives right behind them, so the transcript cuts off before
        the last thing anyone said.

        The guarantee is precisely "audio whose send() has returned". A call
        that has passed the _closing check but not yet reached
        call_soon_threadsafe can still lose its frame; that residue is at most
        one in-flight feed(), because MeetingSession._stopping stops accepting
        frames the moment /stop begins.

        Returns True once the sentinel is queued, False if enqueuing failed.
        """
        enqueued = self._loop.create_future()

        def _enqueue_sentinel() -> None:
            ok = True
            try:
                self._queue.put_nowait(None)
            except Exception:  # noqa: BLE001 -- reported via the future below
                ok = False
            finally:
                # Always resolve. Otherwise aclose() waits forever and takes the
                # whole meeting finalize with it -- MeetingSession.stop() has no
                # timeout of its own.
                if not enqueued.done():
                    enqueued.set_result(ok)

        self._loop.call_soon_threadsafe(_enqueue_sentinel)
        return await enqueued

    async def aclose(self) -> list[dict]:
        """Flush, end the AWS stream, wait for its final results, return all
        words. Closing is what turns AWS's trailing partial results into finals,
        so this can yield more than the last ``words()`` did."""
        self._closing = True
        self._close_deadline = asyncio.get_running_loop().time() + FINAL_FLUSH_TIMEOUT_S
        await self._await_task()
        if self._queue is not None and self._loop is not None:
            if not await self._signal_end_of_audio():
                # The pump can never be told to stop, so waiting on it below
                # would hang. Tear it down instead and keep what was finalized.
                _logger.warning("could not signal end-of-audio; aborting the stream")
                self.abort()

        if self._task is not None:
            try:
                async with asyncio.timeout_at(self._close_deadline):
                    await self._task
            except TimeoutError:
                self.flush_outcome = "timed_out"
            except asyncio.CancelledError:
                # Only swallow when it is the PUMP that was cancelled (abort()
                # raced this close). If aclose() itself is being cancelled --
                # e.g. a caller wrapped it in wait_for -- re-raise: swallowing
                # makes a timed-out close look like a successful one.
                if not (self._aborted and self._task.cancelled()):
                    raise
            except Exception as exc:  # noqa: BLE001 -- finalize must not raise
                self.flush_outcome = "failed"
                _logger.warning("transcription stream ended with an error: %s", exc)
        # A failed provider attempt can discard queued PCM before the close
        # sentinel arrives, even if a subsequent session flushes successfully.
        if self.flush_outcome == "success" and self._delivered_bytes < self._sent_bytes:
            self.flush_outcome = "failed"
        return list(self._words)

    def abort(self) -> None:
        """Synchronous teardown for an abrupt disconnect (``discard()``). Cancels
        the pump so the AWS stream is released instead of lingering until its
        idle timeout. Fire-and-forget: no results are collected."""
        self.flush_outcome = "failed"
        self._aborted = True
        self._closing = True
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def _pump(self) -> None:
        """Own the AWS session(s) for this speaker's whole lifetime."""
        pending: list[bytes] = []
        barren_sessions = 0
        failures = 0
        while True:
            # Wait for audio ONLY when there is none in hand. When AWS ends a
            # session it can hand back a chunk it never got to send (see
            # ``_run_session``); reopening immediately for it is what keeps that
            # audio from being dropped if the close sentinel is what arrives
            # next. Blocking on the queue here instead would lose it.
            if not pending:
                chunk = await self._queue.get()
                if chunk is None:
                    break
                pending.append(chunk)

            delivered_before = self._delivered_bytes
            try:
                if await self._run_session(pending):
                    break  # sentinel consumed inside the session: we're done
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- a dead stream must not kill the meeting
                # Keep capturing after rollover. An input acknowledgment proves
                # AWS received these bytes, even if its result stream later failed.
                if self._delivered_bytes > delivered_before:
                    self.flush_outcome = "failed"
                    _logger.debug("Transcribe session ended after delivering audio: %s", exc)
                    failures = 0
                    continue

                # Raised WITHOUT taking any audio -- genuinely broken (connect
                # refused, throttled, credentials). Those do count.
                failures += 1
                if failures >= _MAX_SESSION_FAILURES:
                    _logger.warning(
                        "transcription failed %s times in a row (%s); giving up on this "
                        "speaker -- words already finalized are kept",
                        failures,
                        exc,
                    )
                    pending.clear()
                    # Keep draining so send() never backs up.
                    self.flush_outcome = "failed"
                    await self._drain_remaining()
                    return
                _logger.warning("transcription session failed, retrying: %s", exc)
                continue

            # Guard against a hot reopen loop: if AWS keeps ending sessions
            # before we manage to deliver anything, stop rather than spinning up
            # sessions as fast as the network allows.
            if self._delivered_bytes == delivered_before:
                barren_sessions += 1
                if barren_sessions >= _MAX_BARREN_SESSIONS:
                    _logger.warning(
                        "%s consecutive Transcribe sessions ended without accepting audio; "
                        "giving up on this speaker",
                        barren_sessions,
                    )
                    pending.clear()
                    self.flush_outcome = "failed"
                    await self._drain_remaining()
                    return
            else:
                barren_sessions = 0
                failures = 0

    async def _drain_remaining(self) -> None:
        while True:
            chunk = await self._queue.get()
            if chunk is None:
                return

    async def _flush(self, stream, consume_task):
        # The close sentinel is spent. Finish within one deadline, keeping
        # already finalized words even if the provider stalls or fails.
        try:
            async with asyncio.timeout(FINAL_FLUSH_TIMEOUT_S):
                await stream.input_stream.end_stream()
                await consume_task
        except TimeoutError:
            self.flush_outcome = "timed_out"
            _logger.warning("timed out waiting for final Transcribe results")
        except Exception:
            self.flush_outcome = "failed"
            _logger.warning("failed to flush final Transcribe results")

    async def _send_chunk(self, stream, chunk):
        self._attempted_bytes += len(chunk)
        await stream.input_stream.send_audio_event(audio_chunk=chunk)
        self._delivered_bytes += len(chunk)
        self._session_ms += len(chunk) / self._bytes_per_ms
        self._last_speech = self._clock()
        self._pause_silence_ms = 0
        self._timing.audio_sent()

    def _silence_pending(self) -> bool:
        """Whether the current pause still has silence budget to spend."""
        return (
            self._trailing_silence_ms > 0
            and self._last_speech is not None
            and not self._closing
            and self._pause_silence_ms < self._trailing_silence_ms
        )

    async def _send_silence(self, stream) -> None:
        """Send the silence this pause has earned so far, if any. Never more
        than the time since the last speech frame, so the stream stays in real
        time and nothing queues ahead of speech that resumes."""
        if not self._silence_pending():
            return  # stop began, or the budget was spent, while this tick waited
        elapsed_ms = round((self._clock() - self._last_speech) * 1000)
        if elapsed_ms < _SILENCE_START_MS:
            return
        owed_ms = min(elapsed_ms, self._trailing_silence_ms) - self._pause_silence_ms
        owed_ms = min(owed_ms, _SILENCE_MAX_CHUNK_MS)
        if owed_ms <= 0:
            return
        start_ms = round(self._session_ms)
        try:
            await stream.input_stream.send_audio_event(
                audio_chunk=bytes(owed_ms * self._bytes_per_ms)
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- best effort; speech sends report real failures
            # Spend the budget so a broken session is not retried every tick.
            self._pause_silence_ms = self._trailing_silence_ms
            return
        self._timing.silence_sent(owed_ms, first=self._pause_silence_ms == 0)
        self._pause_silence_ms += owed_ms
        self._session_ms += owed_ms
        last = self._session_silences[-1] if self._session_silences else None
        if last is not None and last[0] + last[1] == start_ms:
            last[1] += owed_ms
        else:
            self._session_silences.append([start_ms, owed_ms])

    async def _run_session(self, pending: list[bytes]) -> bool:
        """Run ONE AWS streaming session until it ends, feeding it queued audio.

        Returns True if the close sentinel was consumed (nothing more is
        coming), False if AWS ended the session on its own -- in which case the
        caller reopens when the speaker next talks.
        """
        client = self._resolve_client()
        # A failed send consumes its slot in the source audio timeline. Queued
        # or carried chunks still belong to this or a later provider session.
        offset_ms = self._attempted_bytes // self._bytes_per_ms
        stream = await asyncio.wait_for(
            client.start_stream_transcription(
                language_code=LANGUAGE_CODE,
                media_sample_rate_hz=self._sample_rate,
                media_encoding=MEDIA_ENCODING,
            ),
            SESSION_CONNECT_TIMEOUT_S,
        )
        self._timing.session_opened()
        self._session_ms = 0.0
        self._session_silences = silences = []

        async def consume() -> None:
            try:
                async for event in stream.output_stream:
                    transcript = getattr(event, "transcript", None)
                    if transcript is None:
                        continue
                    for result in transcript.results or []:
                        words = _words_from_result(result, offset_ms, silences)
                        self._timing.result(
                            partial=bool(result.is_partial),
                            words=len(words),
                            audio_start_ms=_speech_ms(
                                round((result.start_time or 0.0) * 1000), silences
                            )
                            + offset_ms,
                            first_word_ms=words[0]["start_ms"] if words else None,
                            last_word_ms=words[-1]["start_ms"] if words else None,
                            audio_end_ms=_speech_ms(
                                round((result.end_time or 0.0) * 1000), silences
                            )
                            + offset_ms,
                            audio_sent_ms=self._delivered_bytes // self._bytes_per_ms,
                            closing=self._closing,
                        )
                        # Partials get revised; only finals may reach the transcript.
                        if result.is_partial:
                            continue
                        self._words.extend(words)
            except BadRequestException as exc:
                # AWS ends an idle speech-only stream with this specific error.
                # Treat it as EOF whether /stop or the next packet arrives first.
                if "no new audio was received" not in str(exc.message).lower():
                    self._timing.session_ended("error")
                    raise
                self._timing.session_ended("idle")
            except Exception:
                self._timing.session_ended("error")
                raise
            else:
                self._timing.session_ended("closed")

        consume_task = asyncio.ensure_future(consume())
        ended = False
        try:
            if pending:
                # The single unsent chunk survives connection and rollover errors.
                # Once a send starts, a lost reply makes replay ambiguous.
                chunk = pending.pop()
                await self._send_chunk(stream, chunk)

            get_next = None
            while True:
                if get_next is None:
                    get_next = asyncio.ensure_future(self._queue.get())
                try:
                    # The timeout exists only while a pause has silence left to
                    # send; otherwise this waits exactly as it always has.
                    await asyncio.wait(
                        {get_next, consume_task},
                        timeout=_SILENCE_TICK_S if self._silence_pending() else None,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    get_next.cancel()
                    raise

                if not consume_task.done() and not get_next.done():
                    # A tick with nothing new: the speaker is pausing. The read
                    # stays pending across the send, so no chunk is ever taken
                    # off the queue and then dropped.
                    try:
                        await self._send_silence(stream)
                    except asyncio.CancelledError:
                        get_next.cancel()
                        raise
                    continue

                # Check the AWS side FIRST. asyncio.wait can return with BOTH
                # ready, and if the queue wins that tie we would send audio into
                # a session AWS has already closed -- which raises, and used to
                # take the speaker down for the rest of the meeting. Anything
                # pulled off the queue here is carried into the NEXT session
                # instead.
                if consume_task.done():
                    if get_next.done() and not get_next.cancelled():
                        chunk = get_next.result()
                        if chunk is None:
                            ended = True
                            await self._flush(stream, consume_task)
                            return True  # sentinel: nothing more is coming
                        pending.append(chunk)
                    else:
                        get_next.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await get_next
                    await consume_task
                    return False

                chunk = get_next.result()
                get_next = None
                if chunk is None:  # sentinel from aclose()
                    ended = True
                    await self._flush(stream, consume_task)
                    return True
                await self._send_chunk(stream, chunk)
                continue
        finally:
            if not consume_task.done():
                consume_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await consume_task
            if not ended:
                # An idle provider can finish its output before /stop. While
                # this input close is pending, the pump cannot read its sentinel.
                try:
                    deadline = self._close_deadline
                    if deadline is None:
                        deadline = asyncio.get_running_loop().time() + FINAL_FLUSH_TIMEOUT_S
                    async with asyncio.timeout_at(deadline):
                        await stream.input_stream.end_stream()
                except TimeoutError:
                    if self._closing:
                        self.flush_outcome = "timed_out"
                except Exception:
                    if self._closing:
                        self.flush_outcome = "failed"


def create_transcription_stream(
    region: str,
    client=None,
    sample_rate: int = 16000,
    clock=time.monotonic,
    trailing_silence_ms: int = 0,
):
    """Build one speaker's persistent transcription stream. ``client`` is
    injectable (tests use a fake, no network)."""
    return _StreamingTranscription(
        region,
        client=client,
        sample_rate=sample_rate,
        clock=clock,
        trailing_silence_ms=trailing_silence_ms,
    )
