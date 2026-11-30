# meeting — architecture

Why this service is shaped the way it is. For *what it does* and how to run it, see the [README](../README.md); for *how to change it*, see [CONTRIBUTING.md](CONTRIBUTING.md). For how `/record` splits across the bot and this service, see [`docs/MEETING-RECORDING.md`](../../../docs/MEETING-RECORDING.md).

## The service that breaks the rules

Every other service on the platform is stateless or state-in-Postgres, and every bot command is a "neutral command" that runs identically on Discord and in the web playground. `meeting` breaks both, deliberately:

- **It holds state in process memory.** One `MeetingSession` per active meeting, for the meeting's duration.
- **It has no playground equivalent.** Voice capture needs the real Discord surface.

Both fall out of one fact: a live meeting *is* a long-lived stateful thing. There's no way to model "an open audio stream to AWS, per speaker, for 45 minutes" as a stateless request/response. The honest choice was to accept the statefulness and bound it — live state stays ephemeral, completed text is handed off separately, and the constraints are documented explicitly.

## Layering

```
src/contracts.py         Pydantic wire types (Minutes, Segment, TranscriptView, StopResponse)
       ▲
src/api/routers/         FastAPI — HTTP routes + the WebSocket handler
src/api/wiring.py        THE only place fakes become real
       │  injects deps into
       ▼
src/sessions.py          SessionRegistry / MeetingSession — all lifecycle logic,
       │                 zero AWS/network imports
       ├─► src/audio/decoder.py     Opus → PCM (PyAV, per-speaker, stateful)
       ├─► src/stt/transcribe.py    Amazon Transcribe streaming wrapper
       └─► src/pipeline/            transcript assembly → minutes (via llm) → PDF
```

The unusual part is `src/sessions.py`. It's the heart of the service and it imports **nothing from AWS or HTTP** — no `boto3`, no `httpx`, no FastAPI. Every collaborator that touches the outside world — the transcriber factory, the audio decoder, the report builder, even the clock — arrives through an injected `deps` dict:

```python
deps = {
    "make_transcription_stream": lambda: create_transcription_stream(region),
    "audio": AudioAdapter(),
    "report_builder": _build_report_builder(),
    "now": lambda: datetime.now(timezone.utc),
    "max_meeting_ms": settings.max_meeting_ms,
}
```

`src/api/wiring.py` is the only module that builds that dict with real implementations. Everything else — the entire test suite included — passes fakes. That's why the suite needs no AWS credentials, no network, and no audio files.

The one direct import that isn't injected is `from src.pipeline.transcript import assemble_transcript` (`sessions.py:31`), used when finalizing. It's pure text assembly with no I/O, so it doesn't compromise the offline property — but it does mean "sessions.py imports nothing from the pipeline" is not literally true. The property to preserve is **no I/O and no vendor SDK**, not zero pipeline imports.

## The cost bug that shaped the design

The docstring at the top of `sessions.py` describes a design that was **replaced**, and understanding it explains most of the current code.

The original design buffered each speaker's PCM and re-transcribed the whole accumulated buffer on every `/transcript` poll, and again at `/stop`. That meant:

- **AWS cost grew with the square of meeting length.** k polls re-sent roughly k/2 copies of the audio.
- **Each poll got progressively slower**, since each one transcribed more.
- **Every speaker's PCM had to be retained in memory** for the whole meeting.

The current design opens **one persistent Transcribe stream per speaker** on their first frame and feeds it as audio arrives. Consequences, all of them load-bearing:

- **Audio is sent exactly once and never replayed.** Each decoded PCM chunk goes straight to that speaker's stream and is dropped.
- **`/transcript` is a free read.** It returns what the streams have already finalized — no AWS call, no cost, no latency. Poll it as often as you like.
- **Nothing retains the audio**, because nothing needs to replay it.

If you're ever tempted to buffer audio "just in case," this is the reason not to.

## Speaker-timeline anchoring

The hardest correctness problem in the service.

Each speaker's Transcribe stream carries **only the frames that speaker spoke** — silence is never sent. So Transcribe's word timings are relative to *that speaker's own audio*, not to meeting time. Naively concatenating them would put every speaker's first word at 0 ms.

The fix: `_SpeakerBuffer` records an **anchor** at each detected silence gap, mapping "this many ms into your stream" → "this many ms into the meeting." `_to_meeting_ms` then maps stream-relative word times back onto the meeting timeline.

Two tuning constants govern how words become segments:

| Constant | Value | Role |
|---|---|---|
| `_SEGMENT_GAP_MS` | 1500 | A pause longer than this ends an utterance. Conversational pauses between sentences run a few hundred ms, so 1.5 s is past "drawing breath" without splitting mid-thought. |
| `_MAX_SEGMENT_MS` | 5000 | Hard cap on one segment with no pause at all. Segments sort as whole blocks, so this bounds how far an overlapping speaker can be displaced — an interjection can never appear more than ~5 s late. |

`_MAX_SEGMENT_MS` was measured, not guessed: at 10 s, an interjection inside the first 10 s of someone's turn still sorted after their whole block, which is precisely the bug it exists to fix.

> The 200 ms gap tolerance needs checking against realistic Discord audio pacing when audio handling changes. See [Live verification](#live-verification).

## Speech usage per stream

With telemetry enabled, each attempt to open an AWS Transcribe stream starts a
`provider.speech` span. Each speaker and each reopened stream has its own attempt
under the recording’s `meeting.capture` span. An idle speaker who sends no audio
starts no provider attempt. A disconnect can close the capture span before its
speech workers finish. Their terminal events retain the original parent.
Transcript polling reads the words already in memory. If Transcribe fails during
the final flush after consuming the end-of-audio signal, the speaker stream closes
with the words finalized so far. Closing the input and waiting for final output
share one flush deadline. Cleanup of a disconnected stream also bounds its input
close so queued audio can proceed on the next stream. Each audio submission has a
20-second deadline. On expiry its delivery is ambiguous: only acknowledged chunks
contribute to submitted duration, and the next session continues with subsequent
queued audio.

The end event reports `submitted_audio_ms`. The adapter counts PCM bytes only
after the SDK’s send call returns. It converts the total once per attempt using
the stream’s sample rate and two bytes per mono sample, rounding down to whole
milliseconds. A zero means no whole millisecond was successfully submitted on
that attempt. A start without an end leaves submitted duration unknown.
Concurrent speakers can submit more audio in total than the meeting’s elapsed time.

The streaming response supplies transcript results and errors. Billed duration
and charges remain unknown until billing data is reconciled separately. Neither
audio, speaker identifiers nor transcript text appears in the usage span.
[AWS streaming response](https://docs.aws.amazon.com/transcribe/latest/APIReference/API_streaming_StartStreamTranscription.html#API_streaming_StartStreamTranscription_ResponseSyntax)

## The end-of-audio barrier

`POST /stop` cannot simply finalize immediately. The bot may still have frames in flight, and cutting the streams early truncates the tail of the transcript — the last thing anyone said, which is usually the action items.

The protocol solves it with an explicit signal. After the bot stops recording and has forwarded every captured frame, it sends `{"end_of_audio": true}`. Because the socket delivers **in order**, receiving that frame proves every audio frame before it has already been fed. `stop()` waits for that barrier before finalizing.

The fallback matters as much as the signal: if neither end-of-audio nor a disconnect has been observed, `/stop` proceeds anyway after `AUDIO_DRAIN_TIMEOUT_S` (5 s) and logs a warning. The transcript tail may be short; a missing signal must never hang `/stop`. A disconnect releases this wait and preserves the first observed end reason in the [stop response](API.md#recording-stop-diagnostics).

## stop() vs discard()

Two teardown paths, and picking the wrong one is expensive:

| | `stop()` | `discard()` |
|---|---|---|
| Trigger | `POST /meetings/{id}/stop` | `DISCONNECT_GRACE_S` elapsing after a disconnect with no stop |
| Waits for end-of-audio | Yes (5 s cap) | No |
| Flushes Transcribe | Yes | Aborts the streams |
| Generates minutes | Yes — **blocking HTTP call to `llm`** | No |
| Renders PDF | Yes | No |
| Returns | `StopResponse` | Nothing |

`discard()` deliberately skips the finalize pipeline: paying for an LLM call plus a PDF render that nobody will read is pure waste.

**A disconnect no longer routes straight to `discard()`.** It used to, and that was a data-loss bug rather than a saving: the transcript is already assembled in memory when the socket dies, so destroying it immediately meant a client whose connection dropped had nothing left to claim — its follow-up `POST /stop` 404'd. Two fully-transcribed production meetings were lost that way in a single morning. A disconnect now **holds** the session for `DISCONNECT_GRACE_S` (default 60 s) and releases the audio barrier. At expiry, `discard()` runs if the session is still registered, even if `/stop` has begun. Starting stop does not cancel the timer, so recovery can still lose an unfinished transcription tail; see the [disconnect contract](API.md#disconnect). Nothing is finalized unless a client requests it.

The window is short on purpose. A held session keeps its Transcribe streams parked, so this trades a bounded amount of idle AWS state for the ability to recover a meeting; it is not a general-purpose resume mechanism. Reconnecting to a held session is deliberately *not* supported — a second WS connect for a live `session_id` still closes with 1008.

## Statefulness: the operational consequences

`SessionRegistry` holds one `MeetingSession` per active meeting in process memory. Two hard constraints follow:

**Not horizontally scalable as-is.** A session's WebSocket, its `/transcript` polls, and its `/stop` call must all land on the *same* process. Multiple replicas behind a load balancer without sticky routing on `session_id` will send `/transcript` and `/stop` to a process that never saw that session — which returns a clean 404, so the failure is visible rather than silently wrong, but it's still broken.

**Ephemeral by design.** A restart or crash mid-meeting loses everything in flight: the rolling transcript, the open streams, all of it. There is no database or durable queue, and **no audio or report artifacts are written to disk**. The session filesystem test uses fake collaborators; the real PDF renderer reads packaged assets during rendering. Call `/stop` with record context for a durable hand-off before cleanup. Failed hand-offs retain finalized text temporarily in memory; accepted records live in documentation-system and Google Docs. See [durable finalization](#durable-finalization-hand-off).

## Concurrency in the WebSocket handler

Three things in `stream_meeting` exist because of specific failures:

- **`session.feed` runs on a thread** (`asyncio.to_thread`). Opus decode is blocking CPU work; running it on the event loop would stall every *other* meeting's connection.
- **A raising `feed` drops one frame, not the meeting.** The broad `except` around it is deliberate — but it is pointedly *not* `except WebSocketDisconnect`, which must still propagate and break the loop.
- **A second connect for an active `session_id` closes cleanly** with 1008 rather than crashing the handler post-accept, and leaves the existing session untouched.

Malformed binary framing and feed failures drop the frame; unparseable JSON and text matching neither control shape are silently skipped. Only the binary path counts drops (`empty_ws_frame`, `malformed_ws_frame`, `feed_raised`); ignored text has no counter or log. Control values are not fully validated: an unhashable `speaker_id` raises out of the handler and enters disconnect recovery. Send string speaker/name values and preserve nonfatal handling when extending the protocol; see the [wire-contract limitation](API.md#messages-the-server-accepts).

The AWS client uses a yielding input buffer (`src/stt/client.py`). The SDK's
default buffer immediately raises `BlockingIOError` when empty, and CRT retries
in a tight loop. Its callbacks can compete for the GIL with audio ingestion,
building a WebSocket backlog that also delays heartbeat replies. Empty reads
sleep for 1 ms on the CRT thread before returning the same would-block result;
ready audio and EOF retain the SDK's behavior. The bounded wait also lets CRT
service other connections on that thread. Audio is still sent once, with no
additional buffer or replay.

The SDK does not expose a buffer factory, so the client replaces its private
serializer before signing or opening HTTP. The HTTP body and audio-event
writer must share that exact buffer. Keep the offline SDK integration test
passing when upgrading `amazon-transcribe` or `awscrt`; it exercises request
signing, ordered audio events, and stream completion without contacting AWS.

## Why Opus decode is per-speaker and in-process

Discord voice delivers **bare Opus packets** with no container or demuxer framing, and Opus decode carries state across packets. Two consequences:

- Decode cannot be a stateless `decode(frame)` shared across speakers. Each speaker gets its **own** `OpusStreamDecoder`, created once and fed that speaker's packets in order for the life of the session.
- Shelling out to ffmpeg does not work. ffmpeg has no demuxer for standalone Opus packets — this failed with exit 234 against real Discord audio. That was the live-integration bug that produced the current design.

Decode runs in-process via PyAV, which bundles its own ffmpeg libraries. **No `ffmpeg` binary is needed anywhere**, and nothing shells out per frame.

## `llm` as the summarization choke point

`meeting` never calls Bedrock. It POSTs bounded transcript text to the `llm` service's `/chat` and parses the completion into `Minutes`; see the [summarization limits](API.md#post-meetingssession_idstop). Model/provider configuration and provider credentials stay in `llm`. Meeting owns the minutes and Q&A prompt wording in `src/pipeline/`.

This is a genuine hard dependency: `verify_production_secrets()` requires `LLM_BASE_URL` and `LLM_API_KEY` outside `local`, so `meeting` refuses to boot without them. Deploy `llm` first.

## Live meeting Q&A

`POST /meetings/{id}/qna` snapshots finalized speech and elapsed time, then awaits
its injected asynchronous `qna_runner`. The runner owns a bounded dedicated
executor; it never submits Q&A to the default executor shared by WebSocket audio
feeding and report generation. Otherwise concurrent slow questions could starve
those workers and make `/stop` discard the queued audio tail. Pool capacity is
one quarter of the runtime's default shared executor size, rounded down (minimum one), so
Q&A concurrency stays below audio/report capacity. Admission fails immediately
when full,
and actual worker completion releases capacity even if its waiter is cancelled.
The application lifespan creates the singleton and shuts it down, clearing the
cached registry so future app lifespans cannot reuse a closed runner. Shutdown
does not block the event loop or claim to cancel already running HTTP calls.

Q&A does not flush or replay audio,
mutate the meeting lifecycle, or retain conversation history. New questions are
refused as soon as stop is requested, while the audio tail remains ingestible.
Already accepted questions own their snapshot and can finish after cleanup.

The pipeline sends the entire bounded recent window to the shared LLM service.
There is no embedding, retrieval index, or database. Transcript text is treated
as untrusted evidence, and model citations are validated against request-local
segment IDs before speaker/timestamp metadata is returned. The exact window,
size guard, and error contract live in [API.md](API.md#post-meetingssession_idqna).
As with minutes generation, collaborator wiring belongs only in `wiring.py`.

The question defines the task; only the transcript is treated as evidence rather
than instructions. The prompt explicitly supports summarizing the available
discussion and cautiously recognizing contextual speech-recognition near-matches.
Near-matches should quote the actual transcript spelling and state uncertainty.
Offline tests check the prompt contract, evidence transport, and citation parsing;
they do not establish the live model's semantic answer quality.

Parsing accepts plain JSON or a single complete JSON Markdown code block, then
applies the same strict schema and citation validation. It does not repair
truncation or extract answers from surrounding prose. Invalid responses are
rejected without logging.

## Live verification

The offline suite validates timing and stream recovery against fakes. Real
Discord pacing, AWS session restarts, and account quotas need the deployment
checks in the [live verification checklist](../README.md#live-verification).

## Durable finalization hand-off

`SessionRegistry` injects a `RecordHandoff` from `wiring.py`. Stop finalizes once
and hands text/metadata to documentation-system before cleanup. The HTTP adapter
owns a bounded in-memory retry task, protected from HTTP cancellation; it holds
no audio. It acknowledges durability only after a 200/202 catalog response.
After that, Postgres and the catalog's hourly runner own recovery. See the
[wire contract](API.md#durable-record-context) and
[accepted crash window](../../../docs/MEETING-RECORDING.md#hand-off-and-retry-closes-the-stop-gap).
