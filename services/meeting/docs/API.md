# meeting — API reference

Base URL (local): `http://localhost:8004` · Swagger UI: `/docs` · Schema: `/openapi.json`

> **The WebSocket route is not in OpenAPI.** `/openapi.json` covers the HTTP routes only — WebSockets aren't representable in the spec. The wire format below is the contract; the Discord bot's voice surface mirrors it.

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/health` | none | Liveness probe |
| WS | `/meetings/{id}/stream` | `?key=` or first frame | Audio ingest + optional finalized subtitle events |
| GET | `/meetings/{id}/transcript` | `X-API-Key` | Poll the rolling transcript |
| POST | `/meetings/{id}/qna` | `X-API-Key` | Answer from a snapshot of the last 15 minutes |
| POST | `/meetings/{id}/stop` | `X-API-Key` | Finalize: transcript + minutes + PDF; accepts an optional title |

## Authentication

```
X-API-Key: meeting_<prefix>_<secret>
```

A key is either the bootstrap env key (`API_KEY`, carries `admin`) or a per-consumer key from `CONSUMER_KEYS`. A **single scope, `meetings`**, covers every protected endpoint — HTTP and WS alike. This service has one internal consumer class (the Discord bot), so separate read/write/stream scopes were a deliberate simplification. `admin` satisfies it. `/health` is the unauthenticated exception.

## `session_id`

Must match `^[A-Za-z0-9_-]{1,64}$`. The service writes nothing to disk, so this is input hygiene rather than path safety.

A `session_id` unknown to the in-memory registry returns **404** on `/transcript`, `/qna`, and `/stop`. "Unknown" covers three cases that are indistinguishable from outside: never started, already stopped, or **the process restarted**. Sessions live only in memory.

---

## `WS /meetings/{session_id}/stream`

```
ws://.../meetings/{session_id}/stream?key=<consumer-key>&guild_id=<guild-id>
```

### Handshake

**Connection URL query parameters:**

| Param | Required | Notes |
|---|---|---|
| `key` | optional; required in first frame if omitted here | Supported query parameter. Validated **before** the socket is accepted; a bad key is rejected at the handshake. The bot uses first-frame auth to keep keys out of URL logs. |
| `guild_id` | optional | Passed to session creation. Omitted → `session_id` is used as the guild_id |

If `key` is omitted from the query string, the server accepts the socket and requires the **first** message to be a text frame `{"key": "..."}`. Missing, malformed, or invalid → closed with **1008** (policy violation) before any audio is processed.

Close code **1008** is also used for: an invalid `session_id` (before any session is created), and a second connect for an already-active `session_id` (the existing session is left untouched).

**First JSON message: authentication and subtitle opt-in together (client → service):**

To subscribe to subtitles, connect without a `key` query parameter and send
this JSON text frame **first**, before speaker controls or audio:

```text
ws://localhost:8004/meetings/meeting-123/stream?guild_id=<discord-server-id>
```

```json
{"key": "<consumer-key>", "subtitle_events": true}
```

This is the same first message that carries the API key, with the optional
subtitle flag added. There is no second authentication handshake or separate
subscription message. The WebSocket's HTTP upgrade opens the transport; the
service then validates this message's key and scope before sending
`session.ready` or any subtitle events.

| JSON field | Type | Required | Meaning |
|---|---|---|---|
| `key` | string | yes, when authenticating through the first frame | Existing consumer API key, requiring `meetings` or `admin`. |
| `request_ready` | boolean | no, default `false` | Request the plain-text registration receipt `session_ready` before any subtitle events. |
| `subtitle_events` | boolean | no; default `false` | Set to `true` to request finalized subtitle events on this connection. Only the JSON boolean `true` enables it. |

`subtitle_events` belongs to this first authentication message. It is
not a URL query parameter or HTTP upgrade header, and sending it later as a
control message does not enable subtitles. The service acknowledges an
authenticated subscription with `session.ready`, shown below. `/record start`
defaults subtitles to on, so the bot sends this flag unless the member chooses
`subtitles:false`; the protocol itself defaults the flag to off.

Omitting the flag, setting it to false, or using query-parameter auth produces
no subtitle events. The separate registration receipt is sent when requested.

Both key transports remain supported. Subtitle opt-in is independent of
authentication: the service creates no session or outgoing sender and sends
no ready/subtitle events until authentication and the `meetings`/`admin` scope
check succeed. First-frame auth accepts the WebSocket transport so it can read
the key, but that acceptance alone does not authenticate the client.

### Messages the server accepts

**1. Control — WebSocket text frames, UTF-8 JSON.**

```json
{"speaker_id": "<id>", "display_name": "<name>"}
```

Registers or updates the display name for a speaker. Send string values for both fields whenever a speaker's identity becomes known. Until one arrives, the `speaker_id` itself is used as the display name.

```json
{"end_of_audio": true}
```

Send **once**, after the recording stops and every captured frame has been forwarded. Because the socket delivers in order, this proves all audio has arrived, and `POST /stop` waits for it before finalizing.

If neither this signal nor a disconnect has been observed, `/stop` proceeds after a 5 s drain timeout and logs a warning. The transcript tail may then be short, which is exactly the failure this signal prevents. **Send it.** A disconnect releases the wait and the response preserves the [drain outcome](#recording-stop-diagnostics).

The server skips invalid JSON, unknown control shapes and speaker controls with a non-string ID or display name.

The first-frame auth object may include `"request_ready": true`. After authentication and session registration the server then sends the text frame `session_ready`. A short recording can wait for this receipt before calling HTTP `/stop`; the end-of-audio marker still establishes the audio drain.

**2. Audio — WebSocket binary frames**, one raw Opus packet each:

```text
[2 bytes,  big-endian uint16]  speaker_id_len
[speaker_id_len bytes, UTF-8]  speaker_id
[8 bytes,  big-endian uint64]  ts_ms
[remaining bytes]              raw Opus packet payload
```

A length-prefixed speaker id, an 8-byte millisecond timestamp, then the raw Opus payload with no further framing. Truncated or undersized frames are dropped and counted, not fatal.

`ts_ms` is nonnegative elapsed milliseconds since recording start, including
silence, on one shared monotonic clock for all speakers. Do not send Unix epoch
milliseconds, a separate clock origin per speaker, or accumulated speaking time;
the service uses this value directly to anchor speech on the meeting timeline.

### Optional messages the server sends

Every event is a UTF-8 JSON text frame on the **same authenticated connection**.
The bot authenticates with its existing `meetings` key; no reverse webhook,
listener, or additional credential is needed. Each meeting has its own socket,
even when the bot records in multiple Discord servers (API term: guilds).

```json
{"type": "session.ready", "session_id": "meeting-123", "subtitle_events": true}
```

Sent only after successful authentication and session creation. Confirms that
this service supports the subscription. An older service sends no ready event;
the bot disables subtitles after five seconds while recording continues.

**Live subtitle message (`subtitles.chunk`, service → client):**

The live transcription result arrives as one JSON text message per finalized
chunk. It is pushed over the socket, rather than returned as an HTTP response
or a cumulative transcript array:

```json
{
  "type": "subtitles.chunk",
  "session_id": "meeting-123",
  "sequence": 1,
  "speaker_id": "discord-user-id",
  "display_name": "Alice",
  "start_ms": 12000,
  "text": "We should launch on Friday"
}
```

Every field below is present in each chunk message:

| Field | JSON type | Meaning |
|---|---|---|
| `type` | string | Always `"subtitles.chunk"`; distinguishes subtitle text from ready, completion, and error events. |
| `session_id` | string | Meeting session bound to this authenticated socket. |
| `sequence` | integer | Positive, 1-based chunk number within the session, allocated in delivery order. |
| `speaker_id` | string | Speaker identifier supplied with the audio; the bot uses the Discord user ID. |
| `display_name` | string | Speaker name at chunk creation, falling back to `speaker_id` when no name is known. |
| `start_ms` | integer | Chunk start in milliseconds since the meeting began, mapped to the meeting timeline. |
| `text` | string | Finalized text for this chunk only. Subsequent chunks do not replace or extend this message. |

Only **finalized** AWS results produce chunks. Provisional results never leave
the service. Each result is split using the existing word-gap (1.5 s) and
segment-span (5 s) rules, and its boundary closes the chunks: published text is
immutable. These thresholds format already-finalized words; they do **not**
bound AWS finalization latency. Names and meeting-relative timestamps are
captured when the chunk is produced. A later name update affects future chunks.

`sequence` starts at 1 for each meeting and describes **delivery order**, not
speech order. All speakers share one bounded FIFO and one sender for their
meeting. Sequence assignment and insertion run together on the event loop
without an await; the sender awaits each send before taking the next event.
WebSocket preserves that send order on the live connection. Independent
speakers can finalize in a different order from when they spoke: use `start_ms`
to sort speech, and `sequence` to detect delivery gaps/duplicates. Neither the
socket nor this queue is durable; there are no acknowledgements, reconnects,
or replay. The bot routes by its own session/thread binding, never by a
Discord destination supplied in an event.

The bot formats the example chunk as `[00:12] **Alice:** We should launch on
Friday` (the speaker label renders in bold). The first chunk sends without a
batching delay once the subtitle thread is ready. Later chunks received within
the same two-second batch can share a Discord message. IDs and sequence numbers
are used internally and are not displayed. See the
[Discord message example](../../../docs/MEETING-RECORDING.md#subtitle-message-example)
for a complete batch and its end marker.

```json
{"type": "subtitles.complete", "session_id": "meeting-123", "last_sequence": 1, "status": "complete"}
```

Enqueued **after** all speakers finish flushing, behind their tail chunks,
before minutes/PDF generation. `last_sequence` is the last allocated chunk
number (0 for no speech). `status` is `complete` or `incomplete`; an unconfirmed audio drain or an unsuccessful speaker flush is incomplete. This describes the finalized subtitle
stream, not successful PDF delivery or a guarantee that AWS recognized every
word. Discarding a still-connected session also attempts incomplete completion.

```json
{"type": "subtitles.error", "session_id": "meeting-123", "code": "queue_overflow"}
```

Fixed codes are `queue_overflow` and `send_failed`. The sender holds at most
256 queued events or 256 KiB of serialized JSON and bounds each send at 5 s.
Overflow/failure disables subtitles and attempts one content-free error event;
it never blocks audio ingestion or report generation. A failed socket may be
unable to deliver the error. The bot marks received history incomplete and
uses the existing HTTP stop/salvage path for the PDF.

See [architecture](ARCHITECTURE.md#finalized-subtitle-delivery) for the queue
trade-offs and [the recording guide](../../../docs/MEETING-RECORDING.md#live-subtitles)
for Discord batching, permissions, and retained history.

### Disconnect

Disconnecting (or erroring) **without** a preceding `POST /stop` **holds** the session for `DISCONNECT_GRACE_S` (default 60 s). Call `/stop` promptly to attempt recovery into minutes and a PDF. Disconnect releases the audio barrier immediately. Without an earlier explicit end marker the stop response reports `disconnected`.

Once the service accepts a stop, its finalizer owns cleanup. A socket disconnect or an expiring disconnect grace period lets the active speech flush and minutes handoff finish.

`discard()` itself skips the finalize pipeline and produces no minutes or PDF. Without a `/stop` request, no artifacts are generated. Set `DISCONNECT_GRACE_S=0` to discard immediately instead.

The WebSocket close code is logged on every abrupt disconnect (`session <id>: WS closed without POST /stop (code=…)`).

To get minutes, call `POST /stop` before closing the socket.

---

## `GET /meetings/{session_id}/transcript`

Poll the rolling transcript of an active session.

**Response** (`TranscriptView`) — `200`:

```json
{"segments": [
  {"speaker": "Alex Chen", "start_ms": 12400, "text": "Let's start with sponsorship."},
  {"speaker": "Sam Patel", "start_ms": 19100, "text": "I've got the deck ready."}
]}
```

**Polling makes no additional AWS or LLM call.** It reads finalized words, but
each request maps, groups, sorts, and transfers the accumulated transcript.
Repeated polling therefore consumes service CPU and bandwidth even in silence.

It is a **cumulative view, not a diff**. Each response is the whole transcript so far; there is no cursor or append stream. `start_ms` is meeting-relative, mapped back from each speaker's stream-relative timings.

| Condition | Status |
|---|---|
| `session_id` fails the regex | 400 `invalid session_id` |
| Session not in the registry | 404 `unknown session` |
| Missing key / no `meetings` scope | 401 / 403 |

---

## `POST /meetings/{session_id}/qna`

Answer a question from finalized speech available at request time. Uses the same
`meetings` scope as the other endpoints; no user identity is required.

**Request** (`QnaRequest`): `{"question": "What deadline did Alice suggest?"}`.
The question must contain non-whitespace text and be at most 1,000 characters.

**Response** (`QnaResponse`) — `200`:

```json
{
  "answer": "Alice suggested Friday.",
  "references": [{"speaker": "Alice", "start_ms": 1000000}],
  "window_start_ms": 900000,
  "window_end_ms": 1800000,
  "shortened": false
}
```

The window is the last **15 minutes of elapsed meeting time**, including silence.
Before 15 minutes, it covers the meeting so far. Segments are included by their
start timestamp, with both endpoints inclusive. Speech still being transcribed
is absent. The snapshot does not change while the answer is generated, including
if recording stops after the question has been accepted.

Serialized transcript input (including source IDs, speakers, and timestamps) is
capped at **60,000 characters**. This is a coarse character guard, **not an exact
input-token cap or a guarantee of the provider's context capacity**. Oversized
windows retain the newest contiguous set of complete segments that fits;
`shortened=true` and `window_start_ms` disclose the retained range. The guard
applies to transcript text before JSON escaping, not the entire HTTP payload.

References are derived from snapshot segments after validating the model's source
IDs. Supported answers require one to three distinct valid IDs. These checks
prevent invented reference metadata; they do not independently prove that an
answer is entailed by the cited speech. Unsupported questions return
`"Not discussed in the transcript available for MM:SS–MM:SS."` with no references.
Empty windows return a clear no-finalized-speech message with no LLM call.
Timestamps at one hour or more use `HH:MM:SS`.

Non-empty requests call the existing LLM `/chat` once with `thinking=false` and
`max_tokens=1024`. They use `REQUEST_TIMEOUT_S`, not a separate timeout setting.
Q&A has a dedicated process-wide worker pool, separate from audio ingestion and
minutes generation. Its maximum concurrency is **one quarter of the default shared
executor size, rounded down** (minimum one). The shared default is
`min(32, (os.cpu_count() or 1) + 4)` on Python 3.11/3.12, using
`os.process_cpu_count()` instead on 3.13+. For example, a shared maximum of 14
gives Q&A 3 workers; the shared maximum of 32 gives Q&A 8. It starts once with
the application;
the actual capacity is logged at startup. Excess requests fail immediately with
429 rather than waiting in an unbounded queue. Cancelling a request does not
release its capacity until its underlying worker finishes. Shutdown refuses new
jobs and releases the executor without blocking the event loop; running HTTP
calls finish under their existing timeout behavior.

Neither questions nor answers are persisted or logged; broad questions cover
only the returned window. LLM failures are errors, never unsupported answers.

| Condition | Status |
|---|---|
| Invalid session id / unknown session | 400 / 404 |
| Missing key / missing scope | 401 / 403 |
| Invalid question | 422 |
| Finalization has begun | 409 |
| All dedicated Q&A workers are occupied | 429 |
| Newest complete segment alone exceeds the size cap | 413 |
| Malformed completion or invalid citations | 502 |
| LLM unavailable or Q&A runner shutting down | 503 |
| LLM request timeout | 504 |

---

## `POST /meetings/{session_id}/stop`

End the session and get everything back. This is the only call that produces minutes.

The optional request body can provide a caller-selected PDF title. It is limited
to 100 characters:

```json
{"title": "Sponsorship Sync"}
```

When present, `title` takes precedence over the LLM-generated title. Omitting
the body preserves the LLM title behavior, with `Meeting Minutes` as the final
fallback.

What it does, in order: wait for the end-of-audio barrier (max 5 s) → close the Transcribe streams → assemble the final transcript → call `llm` for minutes → render the PDF → tear the session down.

**Response** (`StopResponse`) — `200`:

```json
{
  "transcript": "[00:12] Alex Chen: Let's start with sponsorship.\n[00:19] Sam Patel: I've got the deck ready.",
  "minutes": {
    "title": "Sponsorship Sync",
    "summary": "The team reviewed ...",
    "decisions": ["Target three tiers for 2026"],
    "action_items": ["Sam to send the deck by Friday"]
  },
  "audio_drain": "confirmed",
  "pdf_b64": "JVBERi0xLjQK..."
}
```

`transcript` is one line per segment, formatted `[MM:SS] speaker: text` and sorted by `start_ms` (`pipeline/transcript.py`). Segments at or past one hour use `[HH:MM:SS]` instead — reachable, since `MAX_MEETING_MS` defaults to 4 h. `pipeline/pdf.py` splits on `"] "` so it handles both; don't change the format without changing both.

`pdf_b64` is the base64-encoded minutes PDF. If rendering fails for a saved recording, it is empty and `record` still reports the text handoff. A PDF-only stop fails when rendering fails. `minutes.title` may be an empty string, in which case the PDF falls back to a generic title.

**Minutes can be incomplete even on a successful response.** Above 120,000
transcript characters, only the first and last 60,000 characters are sent for
summarization, with an omission marker between them. The returned transcript and
the PDF's transcript section still contain the full assembled text. The parser
can also salvage truncated model JSON into successful minutes while losing
content after the truncation point; this logs `salvaged truncated minutes JSON`
but adds no response warning flag. Review the full transcript when completeness
matters.

**If `llm` is unreachable, `/stop` still returns 200** — `minutes` comes back as `{"summary": "(minutes unavailable: LLM service error)", "decisions": [], "action_items": []}` with a PDF built around it. There is no error status for a failed summarization; check the `summary` string. A blank model reply also yields a placeholder summary and a PDF. A structured reply with a blank summary keeps its usable decisions and action items.

**No meeting audio is returned, ever.** Audio exists only as transcription input — never mixed, never persisted, never written to disk.

**The session is gone after this call.** It is deregistered as part of stopping, so a subsequent `/transcript` or `/stop` returns 404. Retain the PDF response. With `record` context, finalized text/metadata is handed to documentation-system before cleanup or retained temporarily in memory for retry after the reply; see [durable record context](#durable-record-context) for retention and durability limits.

This call is **slow relative to the others**: it blocks on the drain barrier, the Transcribe flush, and an LLM round trip. Budget accordingly; `REQUEST_TIMEOUT_S` (default 60) bounds the `llm` leg.

| Condition | Status |
|---|---|
| `session_id` fails the regex | 400 `invalid session_id` |
| Session not in the registry | 404 `unknown session` |
| Missing key / no `meetings` scope | 401 / 403 |

---

## `GET /health`

Unauthenticated liveness probe. Railway's healthcheck path.

```json
{"status": "ok"}
```

Answers `200` without AWS credentials or a reachable `llm`. A green healthcheck does **not** imply transcription or minutes generation work.

---

## Lifecycle at a glance

```
bot                                  meeting
 │  WS connect ?key=…&guild_id=…       │
 ├────────────────────────────────────►│  session created
 │  {"speaker_id","display_name"}      │
 ├────────────────────────────────────►│  name registered
 │  <binary audio frames> ×N           │  decode → per-speaker Transcribe stream
 ├════════════════════════════════════►│  (audio dropped after send; never stored)
 │                                     │
 │  GET /transcript      (free, any time, cumulative)
 │◄───────────────────────────────────►│
 │                                     │
 │  {"end_of_audio": true}             │
 ├────────────────────────────────────►│  barrier lifted
 │  POST /stop                         │
 ├────────────────────────────────────►│  flush → transcript → llm → PDF
 │◄──── {transcript, minutes, pdf_b64} ┤  session deregistered
```

## Constraints worth designing around

- **One process owns a session end-to-end.** No sticky routing means misrouted `/transcript` and `/stop`. Do not scale to multiple replicas without it.
- **A restart loses live sessions and unaccepted hand-offs.** Completed records accepted by documentation-system survive in its database and Google Docs.
- **`MAX_MEETING_MS`** (default 14,400,000 = 4 h) is a backstop: a session stops accepting audio past it. 4 h is also Amazon Transcribe's per-stream cap.
- **One open Transcribe stream per active speaker**, for the whole meeting. Large meetings can hit the account's concurrent-stream quota.

## Durable record context

`POST /meetings/{session_id}/stop` accepts optional `record` alongside `title`:

```json
{
  "title": "Planning",
  "record": {
    "guild_id": "123", "text_channel_id": "456", "voice_channel_id": "789",
    "requester_discord_id": "1234", "started_at": "2026-10-22T14:00:00-04:00",
    "participants": [{"discord_id": "1234", "display_name": "Angela"}]
  }
}
```

Record context requires a UUID session ID and a guild matching the live session.
Context and participant models forbid extra fields. Legacy calls without it
retain the PDF flow. The service adds end time and the existing transcript and
`Minutes` fields, then PUTs documentation-system before finalization cleanup.
No second LLM call, PDF parsing, audio persistence, or disk write is involved.
Concurrent stops share one shielded finalization task, so request cancellation
does not interrupt the hand-off.

`StopResponse` additionally contains `record: null` for legacy/PDF-only calls,
or `{status, doc_url, admin_only}`. `status` is the catalog persistence state
(often `pending`, since acceptance is durable before Google work), or
`handoff_pending` if acceptance failed. When rendering succeeds, the PDF still
returns; the finalized text is held in memory and retried with backoff for
`RECORD_HANDOFF_HOLD_S`. Expiry logs `meeting.record_handoff_failed` with only
the meeting ID. A process crash before acceptance can lose this in-memory
payload; the Discord PDF and explicit delayed-save notice are the fallback.

### Recording stop diagnostics

An authenticated stop accepts an optional W3C version 00 `traceparent`. The
existing restricted request audit includes the trace, client parent and server
span IDs, HTTP status and duration. On success it also records `audio_drain`.
Missing or invalid context is ignored.
Use the bot and meeting logs from the same environment. The stop audit can
contain the request path and caller metadata and belongs in restricted logs.

The stop response includes the server's `audio_drain` observation. An explicit
WebSocket `{"end_of_audio": true}` gives `confirmed`. A disconnect before
that marker gives `disconnected`. A wait that expires gives `timed_out`.
A missing value on an older deployment or an unavailable observation gives
`unknown` in bot diagnostics. The bot records this result on the stop request
span. Confirmation covers the order of frames on the socket. Speech quality
and transcription coverage require separate evidence.
