# Real-time voice interaction design (#334)

How a member asks Misty a question aloud during a recorded call and gets a short
spoken answer, without her talking over people or answering after the
conversation has moved on.

**Status: proposal for review.** Nothing here is implemented. No live
measurement has been performed; every timing value below is a proposed target or
a tuning default, not an observation. Rows in the
[decision matrix](#decision-matrix) are marked Proposed or Open until the
requester and maintainers agree.

Related: [#334](https://github.com/UTMIST/Misty/issues/334),
[#226](https://github.com/UTMIST/Misty/issues/226) (voice document requests),
[#225](https://github.com/UTMIST/Misty/issues/225) (live `/qna`),
[#211](https://github.com/UTMIST/Misty/issues/211) (meeting epic),
[meeting access design](meeting-output-access-design.md) (#285),
[MEETING-RECORDING.md](MEETING-RECORDING.md).

## At a glance

1. Voice interaction exists only during a recording that was started with voice
   turned on. The recording notice says so.
2. A member starts an utterance with "Misty". If they pause after her name,
   she plays a short sound and waits for the question. If they keep talking,
   she listens without a sound. Either way her mute icon clears.
3. When that member stops talking, Misty prepares a short answer from the
   recent meeting transcript.
4. She speaks only if the room is quiet and the answer is still fresh. Otherwise
   she stays silent, and the requester can ask for the answer as private text.
5. Anyone can stop her by talking, by saying "stop", or with a command. A stopped
   answer never resumes.
6. Misty posts nothing in the VC's chat for a voice turn. Feedback is her mute
   icon, an activation sound, and a thinking sound on slow answers; controls
   are slash commands with private replies.
7. The meeting record shows what Misty actually played, labelled as hers, and
   never treats her words as a human decision or as evidence.

## What constrains the design today

These are facts about the current code, not proposals.

| Fact | Where | Consequence |
| --- | --- | --- |
| Only finalized words leave the Transcribe adapter; partial results are dropped. | [`transcribe.py`](../services/meeting/src/stt/transcribe.py) (`consume`) | No provisional speech exists for turn-taking. |
| Segments are built on read from a 1.5 s pause and a 5 s cap. | [`sessions.py`](../services/meeting/src/sessions.py) (`words_to_segments`) | A segment is a display unit, not a conversational turn. |
| Each speaker's stream carries speech frames only; silence is never sent. Transcribe ends such an idle stream with a "no new audio was received" error, which the adapter treats as a normal end and reopens on the next speech. | [`transcribe.py`](../services/meeting/src/stt/transcribe.py) (`consume`), [MEETING-RECORDING.md](MEETING-RECORDING.md#data-flow) | A speaker's last words may stay non-final until they speak again. See [F1](#structural-findings). |
| The WebSocket carries audio and control from bot to service. The one frame the service sends is an optional `session_ready` text receipt after registration. The transcript is polled. | [meeting API](../services/meeting/docs/API.md) | Service-to-bot frames have a precedent, but no event stream exists. |
| The bot joins self-muted, has no audio player, and skips itself and bots when capturing. | [`recorder.js`](../discord-bot/src/meeting/recorder.js) | Speaking and recording Misty's speech both need explicit new behaviour. |
| `llm` `/chat` returns one complete completion. | [LLM API](../services/llm/docs/API.md#post-chat) | Time to first audio includes the whole generation. |
| Q&A runs on a dedicated bounded runner, away from audio ingestion and `/stop`. | [meeting architecture](../services/meeting/docs/ARCHITECTURE.md#live-meeting-qa) | Voice work needs the same isolation. |
| `/qna` answers are private and limited to the recorded VC's chat. | [meeting access design](meeting-output-access-design.md#qa) | A spoken answer is a different, shared audience that this policy does not yet cover. |

## Interaction design

### Turning voice on

- Voice is a per-recording option, `/record start voice:on`, off by default in
  the first release. Starting it needs the same linked account and voice
  presence as starting a recording.
- The recording-start notice and the late-joiner notice state that Misty may
  answer aloud when addressed. This extends notices R8 and the late-joiner
  notice in the [access design](meeting-output-access-design.md); it does not
  replace them.
- Anyone in the recorded VC can turn voice off for the rest of the meeting
  with `/voice off`. Turning it off is de-escalating, like `/record stop`, so
  it is not gated on a linked account.
- Misty stays self-muted while idle, even with voice on, exactly as she does
  during a recording today. Her mute icon is the
  [listening indicator](#feedback-and-controls).
- **No voice interaction outside a recording** in the first release. Audio only
  reaches a speech provider under an active recording with a posted notice.
  Listening for a wake phrase without one would be continuous capture with no
  notice. A local wake-word detector in the bot would avoid the provider but
  adds a processing dependency the bot deliberately does not carry; treat that
  as a separate design.

### Being addressed

Three ways to summon her were compared.

| Option | Strength | Weakness |
| --- | --- | --- |
| Explicit control (a command arms the next utterance) | No false activation; identity comes from the interaction | Hands leave the conversation; slower |
| Wake phrase at the start of an utterance | Natural; no context switch | Recognition errors; "Misty is broken" also starts with her name |
| Follow-up window with no wake phrase | Feels conversational | Highest false-activation risk in a group |

**Proposed:** the wake phrase is the main path, the explicit control is always
available, and the follow-up window is not in the first release.

- **Wake phrase.** "Misty" or "Hey Misty" must be the first words of an
  utterance, after that speaker has been silent for at least 700 ms. A mention
  in the middle of a sentence does nothing.
- **Explicit control.** `/voice ask` arms the caller's next utterance. This is
  also the baseline for the trial in
  [Evaluation](#measurement-and-evaluation-plan).
- **Incidental mentions.** In the first release, every utterance that begins
  with her name is treated as a request. "Misty is broken again" arms her and
  she tries to answer it; members stop her by talking. Recognizing such a
  remark and ignoring it is a [stretch goal](#stretch-goals).
- **Identity.** The requester is the Discord user whose audio stream carried
  the wake phrase. Names spoken in the audio are never used. Each speaker has
  their own stream, so another person's words cannot enter the request.
- **Recognition.** The wake word depends on Transcribe hearing "Misty". Add it
  to the shared vocabulary proposed in
  [TRANSCRIBE-VOCABULARY-PLAN.md](TRANSCRIBE-VOCABULARY-PLAN.md) and measure
  missed activations before relying on it.

### Feedback and controls

**Misty posts no message in the VC's chat for a voice turn:** no status line,
no buttons, no sources, no errors. Feedback is her mute icon and two short
sounds, and controls are slash commands whose replies only the caller sees.

- **Activation sound, only after a pause.** The two ways of addressing her
  get different feedback:

  | The member says… | Misty… |
  | --- | --- |
  | "Misty", then pauses | Plays a short sound, about 150 ms, and listens for the question. |
  | "Misty, what did we decide…" without pausing | Plays nothing and listens. A sound here would land on top of their question. |

  A pause is `T_wake` of silence from that speaker after her name (default
  600 ms, tuning range 400–800 ms). That is longer than the natural break in
  "Misty, what…" and short enough to feel immediate. The sound is skipped if
  the speaker has resumed by the time it would play. It comes from a clip
  bundled with the bot, so it needs no provider call. `/voice ask` plays the
  sound too.
- **Listening indicator.** Misty clears her self-mute when a turn is armed and
  sets it again when the turn ends. The muted-microphone icon beside her name
  disappears for everyone in the call while she is listening, thinking, or
  speaking. This is the only confirmation a member gets when they did not
  pause, so it applies to both cases. See
  [the options compared](#visual-indicator-options).
- **Speaking indicator.** Discord lights her avatar ring while she plays audio.
  Nothing needs building.
- **Thinking sound, only when she is slow.** If no answer audio is ready
  `T_think` after the request is committed, she plays one short, soft sound
  from a bundled clip. See [When she speaks](#when-she-speaks).
- **No end sound.** When a turn ends without a spoken answer, she simply
  re-mutes. The mute icon returning is the signal that she is no longer
  working on it. If the trial shows members miss that, a closing sound is the
  first thing to try.
- **A declined request gets no feedback of its own.** If another turn is
  active, she is already un-muted for that turn, and nothing more happens.
- Neither sound is speech. They are not written to the meeting record and
  cannot start or interrupt a turn.

| Command | Effect | Who |
| --- | --- | --- |
| `/voice ask` | Arms the caller's next utterance | A member connected to the recorded VC |
| `/voice stop` | Stops the current answer and cancels the active turn | Anyone connected to the recorded VC |
| `/voice off` | Turns voice off for the rest of the meeting | Anyone connected to the recorded VC |
| `/voice answer` | Shows the caller the text and sources of the answer to their own most recent request | The requester, with the same access check as `/qna` |

Command names are illustrative. Every reply is private to the caller, so a
member who is deafened, or who missed a sound, can still find out what
happened by running one.

#### Visual indicator options

Discord gives a bot no pop-up or overlay in a call, so nothing matches Siri's
icon exactly. These are the surfaces a bot can change, cheapest first. The
Discord behaviours are from the platform's documented features and have not
been tried in this repo; confirm them in the playback spike.

| Option | Cost | Seen by | Assessment |
| --- | --- | --- | --- |
| Clear and set her own self-mute | One gateway voice-state update; no new permission | Everyone in the call, beside her name | **Proposed.** Cheap and in the place people look. Subtle: it is an icon disappearing, not one appearing. |
| Light her avatar ring while listening, by transmitting silence | Audio frames for the length of the turn | Everyone in the call | Closest to a glow. Candidate for the trial. It makes the ring mean both "listening" and "speaking", and needs checking that Discord lights the ring for silent audio. |
| Voice channel status text ("Listening to Alex") | One REST call each change; needs the Set Voice Channel Status permission | Everyone who can see the channel, including people not in the call | Not proposed. It overwrites a status members set themselves and shows activity outside the call. |
| Change her server nickname or presence | REST call or gateway update | The whole server; presence is global across servers | Not proposed. Too broad, rate limited, and wrong for a per-call state. |
| Typing indicator in the VC's chat | One REST call per 10 s | Only members with the chat panel open | Not proposed. It promises a message that never arrives. |

### Knowing when the request is complete

A finalized transcript segment is not the end of a turn. The request is
committed when all of these hold for the armed speaker:

1. Their audio has been silent for `T_end` (default 900 ms, tuning range
   700–1200 ms).
2. Their provisional transcript has not changed for 300 ms.
3. There are words after the wake phrase.

If only her name arrives, the pause triggers the activation sound and Misty
waits 4 s for a question. If none comes she re-mutes and returns to idle with
no further sound.

Resumed speech has three cases:

| The requester resumes… | Result |
| --- | --- |
| before commit | Still the same request; keep listening. |
| after commit, before playback starts | Prepared work is cancelled. The new words join the same turn under a new revision, and the turn commits again at the next pause. |
| after playback starts | It is an [interruption](#interruption). |

The second case is what handles "pauses halfway, then corrects a name": the
answer to the uncorrected request is dropped before anyone hears it.

**No speculative model calls in the first release.** Work starts at commit.
Starting earlier at a lower silence threshold and cancelling on resumed speech
is a later option if the turn-end wait proves to dominate. Deepgram's own
guidance says that pattern raises model calls by 50–70%.

### When she speaks

Before any audio plays, a publish gate must pass. It is evaluated by the bot,
using facts the bot holds itself, immediately before playback:

1. **Current.** The turn has not been cancelled or superseded, and the
   recording is not stopping.
2. **Fresh.** No more than `T_expire` (default 8 s) has passed since commit.
3. **Floor free.** Nobody in the VC has spoken for 400 ms.
4. **Still valid.** Misty is in the same recorded VC, voice is still on, and
   the requester is still connected.

If the floor is taken, Misty waits, but never past the expiry deadline. If the
gate cannot pass in time she does not speak and re-mutes. The
requester can run `/voice answer` to read the text privately. A queued answer
never plays later.

Slow work is handled in two steps, each at most once per turn:

| Time since commit | Behaviour |
| --- | --- |
| `T_think` (default 3 s), floor free, no audio yet | One short thinking sound from a bundled clip. |
| `T_expire` (default 8 s) | Speech is abandoned and she re-mutes. The answer, if it arrives, is available through `/voice answer`. |

The thinking sound exists only for the slow case, so whether it is needed
depends on the measured delay:

- Set `T_think` just above the measured median time to first audio, so it
  plays on slow turns and not on typical ones. Three seconds assumes the
  2.5 s median target is met.
- If the 95th percentile comes in under about 2 s, drop the sound: the answer
  arrives before silence feels long.
- It is a sound, not a spoken "one moment": shorter, quieter, and consistent
  with the activation sound.
- It plays once. A sound that loops until the answer arrives is the
  alternative to compare in the listening trial; it reassures more and
  intrudes more.
- It does not play while others are talking. The requester is not waiting in
  silence then, and the mute icon already shows she is working.

### Interruption

**Proposed rule: sustained human speech stops her for good.**

- Any human speech in the VC that lasts 300 ms while Misty is speaking stops
  playback. The 300 ms filters clicks and coughs.
- `/voice stop`, `/voice off`, and `/record stop` stop her immediately, with no
  delay.
- "Stop", "never mind", and "cancel" are recognized from the transcript and
  cancel a turn in any state. They are slower than the speech rule, which will
  usually have stopped her already.
- A stopped answer is terminal. The rest is discarded and is never resumed or
  replayed. The requester can ask again or run `/voice answer`.

Pausing for a brief "mm-hm" and then resuming was considered and left out of the
first release. It is less predictable, and resuming is exactly the behaviour the
issue's interruption scenario forbids when it goes wrong. Measure how often a
backchannel kills a useful answer before adding it.

Stopping involves three separate responsibilities:

| Responsibility | Owner | Mechanism |
| --- | --- | --- |
| Stop local playback | Bot | Stops the audio player directly; no network round trip. |
| Cancel upstream work | Meeting service, on the bot's cancel event | Drops the answer job result and aborts synthesis. A model call already in flight may finish; its result is discarded. |
| Discard queued or late audio | Both | Each side keeps the turn's terminal state and refuses anything that arrives for it afterwards. |

**Turn identity.** Every turn has an id unique within the session and a
revision. The revision is 1 when the turn is armed and increments each time the
requester resumes after a commit. Only the service changes it. Every event,
model job, synthesis request, audio chunk, and record entry carries both. A
terminal turn is never reopened and its id is never reused; asking again
creates a new turn. A retried request for a terminal turn is refused.

The revision is fixed once the service serves the first speech fetch for it.
From then on the turn is speaking, and the requester talking is an
interruption, not a correction. The service decides by the order in which it
handles the two, so an answer to superseded wording can never be fetched.
[Event contract](#event-contract) says which events belong to a revision and
which end the whole turn.

**Competing requests.** One turn is active per recording. A second wake phrase
while a turn is being prepared is declined with no feedback of its own. A
wake phrase spoken over her answer stops the answer and arms a new turn for
that speaker. There is no queue: a queued
answer is late by construction.

**Echo.** Discord does not return Misty's own audio to her, and the recorder
skips her user id. The remaining risk is a participant on open speakers whose
microphone re-broadcasts her voice.

- Misty's answers never contain her own wake phrase, so echo cannot arm a turn.
- Echo can still look like human speech and stop her. Count interruptions where
  the interrupter's transcript matches what she was saying, and report that
  rate from the trial.
- Echoed words land in that participant's transcript. The first release does
  not remove them. A human segment is flagged as suspected echo when it
  overlaps her playback, or a short tail after it, and its words match the
  sentence she was playing. Overlap alone is not enough: someone who talks over
  her with their own words is interrupting, not echoing.
- The flag is a structured field on the segment. It feeds the measured rate,
  and it also keeps the segment out of evidence; see
  [Keeping her claims from becoming evidence](#keeping-her-claims-from-becoming-evidence).

### What her voice does

| Option | Assessment |
| --- | --- |
| Text only | Already exists as `/qna`. Does not answer the issue. |
| Brief spoken answer, sources as private text on request | **Proposed.** Keeps her off the floor quickly and keeps links usable. |
| Fuller spoken conversation | Not until the brief form is shown to be useful in a group. |

- **Length.** One to three sentences, about 40 words, capped at roughly 15 s.
  The model call is capped accordingly, well below the 1,024 output tokens
  `/qna` allows.
- **Content.** Answer first. No preamble, no restating the question, no "great
  question".
- **Sources.** For a transcript answer she attributes aloud, in ordinary
  words: "Sam said that about ten minutes ago." Exact references are in
  `/voice answer` and in the meeting record.
- **Links, code, and long identifiers** are never read aloud. She says they are
  available with `/voice answer`.
- **Uncertainty** is spoken plainly: "That hasn't come up in the last fifteen
  minutes."
- **Pronunciation.** Names and acronyms come from a reviewed pronunciation
  list in the provider's supported form. Reuse the term list from the
  vocabulary plan rather than keeping a second one.
- **Delivery unit.** The answer is split into sentences. A sentence is the unit
  of synthesis, queueing, cancellation, and record-keeping.

## Turn lifecycle

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Armed: wake phrase or ask command
    Armed --> Listening: request words follow
    Armed --> Idle: no question within 4 s
    Listening --> Listening: requester keeps talking
    Listening --> Preparing: silent for T_end and transcript settled
    Preparing --> Listening: requester resumes, new revision
    Preparing --> Ready: answer text and first audio available
    Preparing --> Declined: flagged as an incidental mention, stretch goal
    Preparing --> Failed: error or timeout
    Preparing --> Expired: deadline passed
    Ready --> Speaking: publish gate passes
    Ready --> Expired: floor never free before deadline
    Speaking --> Completed: last sentence played
    Speaking --> Interrupted: human speech, stop phrase, or stop command
    Speaking --> Failed: voice connection lost
    Speaking --> Cancelled: voice off, recording stop, VC move, requester left
    Armed --> Cancelled: stop, voice off, VC move, requester left
    Listening --> Cancelled: stop, voice off, VC move, requester left
    Preparing --> Cancelled: stop, voice off, VC move, requester left
    Ready --> Cancelled: stop, voice off, VC move, requester left
    Completed --> [*]
    Interrupted --> [*]
    Expired --> [*]
    Declined --> [*]
    Failed --> [*]
    Cancelled --> [*]
```

`Completed`, `Interrupted`, `Expired`, `Declined`, `Failed`, and `Cancelled`
are terminal. No transition leaves them. `Declined` is reached only once the
incidental-mention [stretch goal](#stretch-goals) is built.

The successful turn, followed by an interruption of the spoken answer:

```mermaid
sequenceDiagram
    participant M as Requester
    participant B as Bot voice surface
    participant S as Meeting service
    participant T as Transcribe
    participant L as llm service
    participant V as Speech provider

    M->>B: "Misty, what did we decide about the venue?"
    B->>S: Opus frames with ts_ms
    S->>T: PCM, same stream as today
    T-->>S: provisional results
    S-->>B: turn armed, turn id 7
    B->>M: clears mute icon, no sound because the requester kept talking
    Note over S: silent for T_end, transcript settled
    S-->>B: turn committed, revision 1
    S->>L: answer request on the voice runner
    L-->>S: short answer with source ids
    S->>V: synthesize sentence 1
    V-->>S: audio
    S-->>B: answer ready
    Note over B: publish gate passes
    B->>S: fetch speech, turn 7, revision 1, sentence 1
    B->>M: plays sentence 1
    B->>S: playback progress, sentence 1 played
    M->>B: starts talking during sentence 2
    Note over B: 300 ms of human speech
    B->>B: stop player, drop queued sentences
    B->>S: playback stopped, interrupted at sentence 2
    S->>V: abort remaining synthesis
    Note over S: record keeps sentence 1 only
    T-->>S: final results reach the canonical transcript as today
```

How each required scenario moves through the lifecycle:

| Scenario | Path | What members experience |
| --- | --- | --- |
| Successful turn | Idle → Armed → Listening → Preparing → Ready → Speaking → Completed | Mute icon clears, a sound only if they paused after her name, then a short answer. |
| Resumed speech | Preparing → Listening (new revision) → Preparing | The answer to the unfinished request is never heard. |
| Two speakers | Requester's stream alone defines the request; the floor check delays Ready → Speaking | She waits for a gap, or expires silently. |
| Interruption | Speaking → Interrupted | She stops within the target time; nothing plays later. |
| Stale response | Preparing or Ready → Expired | No speech; the mute icon returns; the text is available on request. |
| Disconnect | Speaking → Failed, or any state → Cancelled | Playback ends. Nothing resumes on reconnect. The record keeps the sentences reported as played, and only those. |
| Access change | Any state → Cancelled on a VC move or the requester leaving; otherwise the gate's rechecks apply | See [Audience and access](#audience-and-access). |
| Stop and finalization | Any state → Cancelled | Playback stops before the capture drain; finalization does not wait for answer work. |

## Architecture

### Three shapes

| Shape | Fit | Verdict |
| --- | --- | --- |
| 1. Keep the finals-only pipeline; add turn control and speech | Smallest change. The bot would poll `/transcript`. | Use as the measured baseline only. Finalization of a trailing utterance has no bound today ([F1](#structural-findings)), and polling adds its interval. |
| 2. Share provisional and final events from the existing stream with a dedicated interaction controller | No second audio path or speech-to-text vendor. Canonical text stays finals-only. | **Proposed.** Costs an explicit event contract, turn identity, and cancellation rules, which this document defines. |
| 3. Managed voice agent | Turn-taking and speech come integrated. | Rejected for the first release. See below. |

Why a managed agent does not fit a group call:

- **One user per conversation.** The ElevenLabs Agents documentation does not
  describe multi-party calls, and its noisy-environment feature treats a second
  voice as interference. The Deepgram pages read do not state multi-speaker
  behaviour for Flux or the Voice Agent.
- **Identity.** Mixing the call into one stream discards the per-speaker
  identity Discord gives us. One agent per speaker multiplies sessions and
  lets several agents answer.
- **Access.** Retrieval and tool calls would run inside the vendor's runtime,
  with arguments the model chooses, outside our authenticated service
  boundaries.
- **Ownership.** The vendor would hold a second transcript of the meeting.
- **Cost.** Both vendors bill agent sessions by connection time, including idle
  time. See [Cost](#cost).

Within shape 2, the provisional events can come from two sources:

| Source | For | Against |
| --- | --- | --- |
| 2a. Partial results from the existing Transcribe stream | No new vendor, no duplicated audio, no added speech-to-text cost | Turn-end is our own rule; trailing behaviour is unverified |
| 2b. A second, faster speech-to-text path per speaker (for example Deepgram Flux) | Model-based end-of-turn events | Every speech minute is sent and billed twice; a second vendor receives meeting audio; request text and canonical text can disagree |

**Proposed: 2a.** Adopt 2b only if measurement shows 2a cannot meet the agreed
turn-end target.

### Components and ownership

The existing boundary holds: the bot owns everything that touches Discord, and
the meeting service owns everything derived from audio.

| Component | Lives in | Owns | Must not |
| --- | --- | --- | --- |
| Interaction controller | `meeting`, new pure-logic module beside `sessions.py` | Wake detection, turn-end detection, turn identity and state, the assistant event log | Do I/O or import a vendor SDK; collaborators are injected through `wiring.py` |
| Provisional speech listener | `meeting`, Transcribe adapter | Handing partial results to the controller | Write partial words into the canonical word list |
| Answer runner | `meeting`, dedicated bounded runner | The model call for a voice turn through `llm` | Use the default executor or the `/qna` runner's capacity |
| Speech synthesizer | `meeting`, injected provider adapter | Turning a sentence into audio; aborting on cancel | Be called from the bot directly |
| Voice output surface | `discord-bot`, beside `recorder.js` | Audio player, floor detection, the publish gate, local stop, playback progress, the self-mute indicator, the two sounds, and the `/voice` commands | Transcribe, summarize, or call a speech provider |

Two placements are open for the owners to decide:

- **Speech synthesis in `meeting` or in `llm`.** `meeting` already holds the
  AWS credential chain and owns turn identity and cancellation. `llm` is the
  platform's choke point for model providers. Proposed: `meeting`, because
  routing audio through a second service adds a streaming contract and a hop to
  the latency path.
- **Audio transport.** Proposed: a streamed HTTP response per sentence, keyed
  by turn id. The bot cancels by aborting the request, and playback audio never
  shares a send buffer with the ingest socket. Audio frames on the existing
  WebSocket are the alternative.

### Event contract

Events are small JSON text frames on the existing session WebSocket, in both
directions. The service already sends one frame this way, the bare
`session_ready` text receipt, so the direction is not new. Shapes are
illustrative; the implementing change defines them in
the [meeting API](../services/meeting/docs/API.md) and keeps both sides in
step, as the [wire contract](MEETING-RECORDING.md#the-wire-contract-keep-both-sides-in-lock-step)
requires.

| Direction | Event | Carries | Applies to |
| --- | --- | --- | --- |
| Service → bot | `turn.armed` | turn id, revision 1, speaker id | Turn |
| Service → bot | `turn.committed` | turn id, revision | Revision |
| Service → bot | `turn.answer_ready` | turn id, revision, sentence count, commit time | Revision |
| Service → bot | `turn.ended` | turn id, final revision, terminal state | Turn |
| Bot → service | `turn.arm` | speaker id, from `/voice ask` | New turn |
| Bot → service | `turn.cancel` | turn id, revision the bot last saw, reason | Turn |
| Bot → service | `playback.progress` | turn id, revision, sentence index, `started` or `played` | Revision |
| Bot → service | `playback.stopped` | turn id, revision, sentence index, reason | Revision; ends the turn |

Speech fetches carry the turn id, revision, and sentence index, and follow the
revision rules below.

Revisions and ordering:

- **A new revision replaces the old one.** `turn.committed` with a higher
  revision voids everything prepared for the lower ones. Nothing cancels a
  single revision; a correction is the only thing that ends one.
- **Cancel and end apply to the whole turn.** `turn.cancel` and `turn.ended`
  end the turn whatever revision it has reached. Every cancel the bot sends
  comes from a person or a state change that means "stop" (a stop command,
  voice off, a VC move, the requester leaving), so a cancel sent while the first
  wording was current still ends the turn after a correction. The revision
  on these two events is for the record and diagnostics, never for matching.
- **Revision-scoped events must match.** The bot takes the highest revision in
  any service frame as current, and drops a frame or audio for a lower one. The
  service drops a playback report or speech fetch whose revision is not the
  current one. Dropped frames are counted, not fatal.
- **Frames cross, they do not reorder.** Each direction of the WebSocket is
  ordered. The cases to handle are a frame passing one travelling the other
  way, a duplicate, and a frame for a turn that has already ended.
- **Terminal is final.** The first terminal state the service reaches is the
  one recorded. A later cancel, end, or `playback.stopped` for that turn is
  acknowledged by doing nothing. A bot that receives `turn.ended` for a turn it
  is playing stops the player.
- **A late `played` report is still a fact.** A `played` report for the turn's
  final revision is accepted after the turn has ended, until the recording is
  finalized. It records something that already happened and does not reopen the
  turn. A report that arrives after finalization is dropped.
- **Progress only moves forward.** A report for a sentence index at or below
  one already reported as played, or any progress after `playback.stopped`, is
  ignored.

Rules:

- No event carries transcript text, answer text, or audio. The bot fetches
  answer text only when the requester runs `/voice answer`, and fetches audio per
  sentence.
- The bot acts only on frames it recognizes, so an older bot ignores the new
  ones, and a service without voice sends none. Voice is off unless both sides
  support it.
- Malformed or unknown frames are skipped, never fatal, in line with the
  existing protocol guidance.
- The service is the record's authority; the bot is playback's authority.
  Either side can end a turn, and both treat a terminal state as final.

### Isolation from capture and stop

- Voice answer work and synthesis run on their own bounded runners. Capacity
  stays held until the underlying worker finishes, as with `/qna`.
- The controller reads provisional results; it never delays, buffers, or
  replays capture audio. A sentence of synthesized speech held for playback is
  bounded by the answer cap and discarded on any terminal state. It is not
  meeting audio and is never stored.
- `/record stop` cancels the active turn first, then follows the existing
  drain, end-of-audio, and finalize sequence unchanged.
- New turns are refused as soon as stop is requested, as `/qna` is.

## Latency

### Budget

Measured from the end of the requester's intended turn to the first meaningful
audio. The activation and thinking sounds do not count as meaningful.

| Stage | Owner | What is known |
| --- | --- | --- |
| Capture and transport | Bot, network | 20 ms Opus frames over a private-network WebSocket. Not measured. |
| Provisional transcription | Transcribe | Not measured. |
| Turn-end wait | Controller | A design floor equal to `T_end` plus the 300 ms settle. |
| Authorization and snapshot | Meeting service | In-process read of the transcript. Not measured. |
| Model generation | `llm` | One non-streaming call. `/qna` latency is itself still unmeasured (#225). |
| Speech synthesis | Speech provider | Time to first audio for one sentence. Not measured. |
| Discord playback | Bot | Player start-up. Not measured. |

Also tracked: interruption to silence, wake word to indicator, and the share of
turns that expire.

### Structural findings

These follow from reading the code. They identify where to measure first; they
are not measurements.

- **F1. Finalization of a trailing utterance has no bound.** Transcribe makes a
  result final at a natural break such as a pause. Our streams stop sending
  audio the moment a speaker stops, so the service may never hear the pause.
  AWS's guidance is to send silence when there is no speech; the pages checked
  do not say what happens to a trailing utterance if nothing more is sent. If
  the last words wait for the next speech or the idle timeout, shape 1 cannot
  work and `/qna` is missing recent speech today.
- **F2. The transcript is pull-only.** Shape 1 adds a polling interval to every
  turn.
- **F3. Generation is all-or-nothing.** The answer cannot start playing until
  the model has finished. A short output cap is the available lever; token
  streaming would be a new `llm` contract.
- **F4. Prompt size.** `/qna` sends up to 60,000 characters of transcript.
  Voice may need a smaller window to meet its target; measure before deciding.
- **F5. The turn-end wait is the one stage we choose.** Lowering `T_end` trades
  latency against cutting people off.

### Proposed targets

To be agreed, then evaluated. None has been measured.

| Measure | Median | 95th percentile |
| --- | --- | --- |
| End of turn → first meaningful audio | 2.5 s | 5 s |
| Wake word spoken → mute icon clears | 0.7 s | 1.2 s |
| Wake word then pause → activation sound | 1.0 s | 1.5 s |
| Human speech onset → Misty silent | 0.4 s | 0.7 s |
| `/voice stop` received → Misty silent | 0.2 s | 0.3 s |

### Measurement and evaluation plan

Timings are recorded per turn id on monotonic clocks, as counts and
milliseconds only, never text or audio. This matches the voice measurements
already proposed in the
[observability design](OBSERVABILITY-DESIGN.md#components-for-proposed-features).

| Step | What it settles | Needs |
| --- | --- | --- |
| M1. Trailing finalization | F1. One speaker says a scripted sentence, then stays silent for 20 s. Record the time from last speech to the final words appearing, ten times. Repeat with zero-filled silence sent in real time after speech ends. | Dev instance, measurement PR, one person |
| M2. `/qna` baseline | Stage times for the existing answer path. Shared with the open latency item in #225. | Dev instance |
| M3. Offline controller harness | Turn logic against scripted event timelines with fake clock, speech-to-text, model, synthesizer, and player. Becomes the regression suite. | Nothing external |
| M4. Speech provider spike | Time to first audio and voice quality for the candidate providers on fixed synthetic sentences. | Dev instance with Polly and Speak permission; a trial account for any alternative provider |
| M5. Group-call trial | The targets above and the interaction quality measures below. | Dev instance, a prototype PR, three or four consenting members |

No step has been run yet.

#### Running on the dev instance

The live steps run on the persistent `dev` environment described in
[pr-previews.md](pr-previews.md). Selecting a pull request deploys its code to
every service there, with the environment's own provider credentials and its
own Discord application. A tester needs no personal AWS or model keys.

| Need | On the dev instance |
| --- | --- |
| Transcribe and model provider credentials | Already configured on the environment |
| A Discord bot with voice in a test server | The dev application and its dedicated server |
| Deploying measurement code | Select a PR with the **Preview Discord PR** workflow, run from `staging`. Repository write access is enough |
| Reading results | Not provided. The services have no public address, so `/transcript` cannot be polled from outside. See below |
| Polly | To confirm: `polly:SynthesizeSpeech` on the meeting service's AWS identity |
| Speak permission for the dev bot | To confirm: Misty has never spoken, so her invite may not include it |
| A linked account for the tester | To confirm: `/record start` needs one in the dev directory |

What the selector requires and does:

- The PR is open, targets `staging`, comes from this repository, and carries
  the preview support. A draft PR qualifies.
- One PR is live at a time. Switching disconnects the dev bot and restarts
  every backend, so stop recordings first and tell anyone else using it.
- Databases persist across selections. Migrations run forward and are not
  reversed.

Getting numbers out, since nothing outside can call the services:

| Route | Needs | Use for |
| --- | --- | --- |
| Back through Discord: the service returns content-free timing with the stop response, as it already does for the audio-drain outcome, and the bot shows it privately to the person who stopped the recording | Nothing beyond the measurement PR | M1, M4 |
| Existing telemetry spans, which already cover the `/qna` request and its model call | `TELEMETRY_ENABLED` set on the dev services, and read access to the environment's logs | M2 stage times |
| Discord's own timestamps, from the command to the reply | Nothing | M2 end to end |

Order of work:

1. **Confirm the environment boots current code.** Select a PR that carries
   current `staging` and changes no behaviour. Start a recording, speak, stop,
   and confirm minutes arrive. This also shows whether the tester is linked.
2. **Check F1 with no code.** Say one scripted sentence, stay silent, and ask
   `/qna` what was last said at 3 s, 8 s, and 20 s. `/qna` reads only finalized
   speech, so a sentence that is missing at 3 s and present later confirms F1.
   This gives a yes or no, not a number.
3. **Open a measurement PR.** A draft off `staging`, never merged, that records
   for each Transcribe result whether it was partial or final and the time
   since audio was last sent on that stream. Counts and milliseconds only.
   Select it and run M1 and M2.
4. **Add the speech spike to the same PR.** A test-server-only command that
   synthesizes fixed synthetic sentences and plays them in the dev voice
   channel. It gives M4's time to first audio, lets people hear the voice, and
   settles the three Discord behaviours listed under
   [Not yet verified](#not-yet-verified).
5. **M5 runs here later**, on the prototype's PR.

**Group-call script for M5.** Fifteen minutes, scripted roles, synthetic
content, each scenario repeated at least five times:

1. A clean question, once as "Misty", a pause, then the question, and once
   with no pause after her name.
2. A question with a mid-sentence pause and a corrected name.
3. Two people talking while a third asks.
4. "Misty" mentioned mid-sentence, and a remark that begins with her name,
   such as "Misty is broken again".
5. A question followed immediately by unrelated discussion.
6. An interruption after her first sentence.
7. A cough or "mm-hm" during her answer.
8. A member joining and a member leaving while she prepares.
9. `/record stop` while she is speaking.

Report median and 95th percentile per stage, false and missed activations,
false interruptions, expired turns, whether the requester noticed that an
unanswered turn had ended, and a one-to-five rating from each participant for
"useful" and "intrusive". Run the script once with the wake
phrase and once with `/voice ask`; add a follow-up-window run only if
the first two are acceptable.

**Proposed spend cap for M1–M5: US$25 in total.** Speech synthesis for the
whole trial is a few thousand characters; the cap mostly bounds model calls and
mistakes.

## Transcription integration

### Human speech into the live loop

- Provisional results are a second output of the same Transcribe stream. They
  go only to the interaction controller, which keeps just the current
  utterance per speaker and drops it when the turn ends.
- The canonical word list still receives final results only. `/transcript`,
  `/qna`, minutes, the PDF, and the saved Doc are unchanged.
- The request text is the provisional hypothesis at commit. It is used to
  answer and is then discarded. The record shows the requester's question the
  way it shows all speech: from final results.
- **Do not enable partial-result stabilization at first.** AWS states that
  higher stability returns results faster with slightly lower accuracy, and
  stabilized words stop being revised. That would trade canonical transcript
  accuracy for interaction speed. Start with ordinary partial results and
  enable stabilization only if their churn breaks turn-end detection, checking
  the effect on word error rate with the transcription evaluation proposed for
  #341.
- **Trailing silence.** If M1 confirms F1, sending a bounded run of zero-filled
  silence after a speaker stops would let Transcribe finalize. It must be sent
  in real time and stop the instant speech resumes, or it will skew the
  [speaker timeline anchors](../services/meeting/docs/ARCHITECTURE.md#speaker-timeline-anchoring).
  It is billed as audio. This is an audio-path change and needs the service's
  live verification checklist.

### Misty's speech into the record

| Option | Assessment |
| --- | --- |
| Omit it | The record would show humans reacting to something absent. |
| Separate assistant event stream | Keeps provenance exact and lets minutes and Q&A treat her differently. |
| Merged display with provenance | What a reader wants to see. |

**Proposed:** store a separate assistant event stream and render it merged, in
time order, clearly labelled.

- Entries are built from the generated text and the bot's playback reports.
  Misty's audio is never transcribed.
- Each sentence has a state:

  | State | Meaning | In the record |
  | --- | --- | --- |
  | generated | Text exists | No |
  | queued | Audio handed to the player | No |
  | played | The bot reported the sentence finished | Yes |
  | cut off | Playback stopped during this sentence, for any reason | Marker only; see below |
  | failed | Synthesis failed, or playback never started | No |

- "Played" means Misty's voice connection sent it. The record does not claim
  any listener heard it.
- **One rule decides what is kept: a sentence is in the record if and only if
  the bot reported it played.** The turn's terminal state does not change that.
  A turn that is interrupted, cancelled, or fails after sentence one played
  keeps sentence one.
- A turn that ends anywhere but `Completed` with at least one played sentence
  shows those sentences and a marker saying the answer was cut short. The
  marker names the cause only as interrupted, stopped, or failed.
- A sentence that was cut off is not rendered, because sentence-level progress
  cannot say how much of it was spoken. Sentences never played are not kept
  after the turn ends. Word-level timing from a provider could later show the
  spoken part of a cut sentence.
- A turn with no played sentence leaves nothing in the record, whatever its
  terminal state. Expired and declined turns are always in this group, and so
  are turns cancelled or failed before playback.
- Text shown through `/voice answer` is private and not persisted, like `/qna`.
- Rendering uses the existing line shape, for example
  `[12:41] Misty (assistant): …`. Provenance is a structured field on the
  entry, not the label: a member can set a nickname that imitates the label,
  but cannot set the field.
- An entry keeps the sources its answer cited, so a reader can trace it.

### Keeping her claims from becoming evidence

- **Minutes.** Assistant entries are passed to the minutes prompt as labelled
  context. A decision or action item must be supported by human speech. If a
  member says "yes, let's do that" after her suggestion, the decision is the
  member's, attributed to the member.
- **Live Q&A and later voice answers.** Assistant entries are visible as
  context but cannot be cited. Citation validation accepts human segments only.
- **Suspected echo.** A human segment flagged as
  [suspected echo](#interruption) is her words in a participant's stream, not
  that participant's statement. It stays in the transcript, flagged. It is
  passed to the minutes prompt labelled as suspected echo and cannot support a
  decision or action item. Citation validation rejects it, as it rejects an
  assistant entry.
- **Agreement is not echo.** The flag needs both the overlap with her playback
  and matching words. "Yes, let's do that" said over her or after her is the
  member's own speech and counts. A member who repeats her sentence after she
  has finished is outside the playback window and counts too. The cost of the
  rule is narrow: a member who says her exact words while she is saying them is
  treated as echo, and has to say it again.
- The playback window comes from the bot's `started` and `played` reports. The
  length of the tail and the strictness of the match are set from the trial's
  echo measurements.
- **Saved records.** The saved Doc is cataloged for retrieval, so her lines
  could come back later as document evidence. Whether meeting-record content
  should exclude or mark assistant lines when it is chunked is an open question
  for the documentation-system owner.
- Offline tests can check these contracts. They cannot establish that a live
  model follows them; that needs evaluation.

## Audience and access

A spoken answer reaches everyone connected to the recorded VC at that moment.
That is a different audience from the private `/qna` reply decided in the
[access design](meeting-output-access-design.md), so it needs its own rule.

| Output | Audience | Authority |
| --- | --- | --- |
| Spoken answer | Members connected to the recorded VC during playback | See the two source types below |
| The recorded VC's chat | Nobody | A voice turn posts nothing there |
| `/voice answer` | The requester only | The same access check as `/qna`, before sending |
| Assistant entries in the PDF and Doc | The meeting record's existing audience | Unchanged from the access design |

**Transcript-grounded answers (first release).** The source is the same bounded
recent window `/qna` uses. Speaking it tells people in the call what was said
in that call, including to someone who joined a few minutes ago. This extends
who can receive Q&A content from members who can use the VC's chat to members
connected to the VC. That extension needs explicit agreement from the access
design's owners.

**Document-grounded answers (later, with #226).**

- Retrieval uses the recorded VC's channel context and the `act-as-channel`
  scope, as the
  [retrieval contract](../services/documentation-system/docs/API.md#authorized-retrieval-post-search)
  requires. The requester's personal grants never authorize reading a document
  to the call.
- Channel, guild, and requester identity are taken from the session and Discord,
  never from model output.
- A VC with no configured teams yields no document answers.
- A document only the requester can see is not spoken. `/voice answer` can
  serve it privately under the requester's own person context.
- Re-checking authorization immediately before playback needs a cheap
  channel-context check for specific document ids. No such operation exists
  today; it is a prerequisite for this phase.

**Audience changes.**

| Change | Behaviour |
| --- | --- |
| Someone joins during preparation or playback | Continue. They receive the late-joiner notice, which mentions voice. |
| A listener leaves or is removed | Nothing to do; they no longer hear it. |
| The requester leaves before playback | Cancel. |
| Misty is moved to another VC | Cancel, and capture closes as the access design already requires. |
| Voice is turned off or the recording stops | Cancel. |
| The requester loses chat access before running `/voice answer` | Withhold, as `/qna` does. |

Nothing in this design logs questions, answers, transcript text, or audio.

## Providers

Documentation findings, checked 2026-12-01. They are not benchmarks of Misty.
Vendor latency figures are excluded on purpose.

| Candidate | Relevant capability | Gaps for our use |
| --- | --- | --- |
| Amazon Transcribe (existing) | Partial results with an optional stability level; billed per second with no minimum | Turn-end is our own logic; trailing-utterance behaviour unverified |
| Amazon Polly | Four engines. `ogg_opus` output at 48 kHz, which is Discord's own format. Lexicons for pronunciation. Word timing ("speech marks") on standard, neural, and long-form | The incremental-text streaming API supports only the generative engine, which has no speech marks. Text retention is not stated on the pages read |
| Deepgram Flux (speech-to-text) | Start-of-turn, eager end-of-turn, turn-resumed, and end-of-turn events with tunable thresholds; accepts Opus | Multi-speaker behaviour not stated; a second vendor and a second audio path |
| Deepgram speech output | Interrupt message returns the text actually spoken and the text remaining | Default data retention not stated; an opt-out from model improvement exists per request |
| ElevenLabs speech output | Incremental text over WebSocket with flush; word-level alignment; pronunciation dictionaries | Cancellation is not documented: closing the socket forces buffered text to generate. Output formats not stated on the page. Zero-retention mode is listed only for a different product |
| ElevenLabs Agents | Turn timeout, eagerness, interruption toggle, one filler per slow turn | Assumes one user; treated as shape 3 |

Operating effort, beyond the code each option needs:

| Option | New account, secret, or terms | Ongoing work |
| --- | --- | --- |
| Partial results from the existing Transcribe stream | None | Tuning our own turn-end rule |
| Polly | None; one added IAM permission | One synthesis adapter; a pronunciation lexicon |
| Deepgram Flux as a second speech-to-text path | Vendor account, API key, billing, retention terms | A second per-speaker stream lifecycle with its own reconnects; reconciling two transcripts |
| Deepgram or ElevenLabs speech output | Vendor account, API key, billing, retention terms | One synthesis adapter; a pronunciation list in the vendor's format |
| Managed agent | Vendor account; agent configuration held at the vendor | Bridging audio per speaker, bridging tool authorization, reconciling a second transcript |

**Recommendation for the trial, not a selection:**

1. Start M4 with Polly. AWS already processes the meeting's audio, so no new
   vendor receives meeting content, the credential chain exists, and the output
   format needs no transcoding.
2. Include one alternative voice in the listening trial so that "good enough"
   is a comparison rather than a guess.
3. Before sending answer text to any provider other than AWS, confirm its
   retention and training terms in writing. Answer text is derived from meeting
   content.

Record the model, endpoint, plan, date, and workload with every comparison.

## Cost

Prices are from the vendors' public pages on 2026-12-01 and must be re-checked
before any estimate is relied on.

| Item | Price | Notes |
| --- | --- | --- |
| Transcribe streaming | US$0.01 per minute in the pricing page's US East example | The tier table was not confirmed. Per-second billing. Partial results add no cost |
| Trailing silence, if adopted | Same per-minute rate | Proportional to pauses, per speaker |
| Deepgram Flux | US$0.0065 per minute, pay as you go | Per second of processed audio; duplicates every speech minute |
| Polly | Per million characters: standard US$4, neural US$16, generative US$30 | Speech marks are billed again at the same rate |
| Deepgram Aura-2 | US$0.030 per 1,000 characters | |
| ElevenLabs Flash | US$0.04 per 1,000 characters | |
| Deepgram Voice Agent | US$0.075 per minute of connection | Idle time is billed |
| ElevenLabs Agents | US$0.08 per minute | |

A worked example, assuming twelve spoken answers of 300 characters in one
meeting hour (3,600 characters): Polly neural about US$0.06, Polly generative
about US$0.11, Deepgram Aura-2 about US$0.11, ElevenLabs Flash about US$0.14.
A managed agent connection for the same hour is US$4.50–4.80 before any model
cost, per connection.

Also budget for:

- One model call per committed turn, plus calls whose answers are discarded
  after a resumed request, an expiry, or an interruption.
- Speculative calls, if ever enabled.
- Synthesis for sentences that are generated but never played.
- Concurrent Transcribe streams, which are already a quota concern, and one
  playback at a time per server.

## First release

In scope:

- Voice on per recording, off by default, with notices.
- Wake phrase and `/voice ask`; mute-icon listening indicator; activation
  sound after a pause; thinking sound on slow answers; no chat messages.
- Transcript-grounded answers, one to three sentences.
- Stop on sustained speech, stop phrase, and `/voice stop`.
- Expiry with private text fallback.
- Assistant entries in the transcript, minutes input, PDF, and saved Doc.
- Per-stage timing measurements.

Not in scope: voice outside recording, follow-up without a wake phrase,
pause-and-resume, speculative preparation, document-grounded spoken answers,
reading documents aloud, a second speech-to-text path, and managed agents.

### Stretch goals

Wanted, but not required for the first release.

**Ignore incidental wake phrases.** An utterance that begins with her name but
is not a request, such as "Misty is broken again" or "Misty was down
yesterday", is flagged as a non-question and ignored.

- **Behaviour.** No sound, no spoken answer, and no record entry. Her mute
  icon clears when she hears her name, as for any utterance, and returns as
  soon as the remark is flagged. The turn ends as `Declined`.
- **Two ways to detect it:**

  | Approach | For | Against |
  | --- | --- | --- |
  | The answer request also returns a "was this a request?" flag | No extra model call; smallest change | The flag arrives only with the answer, so the mute icon stays clear for the whole generation |
  | A separate small classification at commit, before the answer request | She re-mutes sooner, and no answer is generated for a remark | An extra model call on every turn, and its latency on real requests |

  Start with the first. Move to the second only if the lingering mute icon or
  the wasted generation proves to matter.
- **What to measure.** Two error rates, from the trial's incidental-mention
  scenario and the offline cases: remarks she answers anyway, and real
  requests she wrongly ignores. Ignoring a real request is the worse error,
  because the member gets no feedback, so when unsure she answers.
- **A wrongly ignored request** is recovered by asking again or with
  `/voice ask`, which is never classified.

**Disable and rollback.**

- A service setting disables voice entirely; with it off, the option is
  rejected at start and no provisional results are consumed.
- The bot treats a service without voice support as voice-off.
- Any member can turn voice off for the current meeting.
- Voice failing never fails the recording. A turn that fails ends that turn
  only.

## Offline acceptance cases

All run against fakes with a controlled clock. None calls AWS, Discord, a model,
or a speech provider.

**Activation**

- "Misty" mid-sentence does not arm.
- First release: "Misty is broken again" arms and is treated as a request.
- Stretch goal: the same utterance is flagged as a non-question and ends with
  no speech, no sound, and no record entry, with her mute icon restored.
- Stretch goal: a request armed with `/voice ask` is never flagged.
- Stretch goal: an unclear utterance is answered, not ignored.
- Her name followed by `T_wake` of silence plays the activation sound once
  and clears the mute icon.
- Her name followed immediately by a question clears the mute icon and plays
  no sound.
- A speaker who resumes just as the pause elapses hears no sound.
- Her name with no question returns to idle 4 s after the sound, re-muted.
- Every terminal state leaves her self-muted.
- A wake phrase while voice is off, or from a known bot, does nothing.
- `/voice ask` arms only the caller's next utterance.
- A turn in any state, including failure, posts no message to any channel.
- An expired or failed turn plays no closing sound and leaves her self-muted.
- The thinking sound plays once when no audio is ready at `T_think` and the
  floor is free, and not at all when the answer is ready sooner, when someone
  is talking, or after the turn has ended.

**Pauses and corrections**

- A pause shorter than `T_end` does not commit.
- Speech resuming after commit cancels the prepared answer and commits a new
  revision; the first revision's answer and audio are refused when they arrive.
- A final transcript segment boundary alone never commits a turn.

**Cancellation races**

- Cancel arriving before, during, and after the model call each leaves no
  playback and no record entry.
- A retried speech fetch for a terminal turn is refused.
- Interruption at each sentence boundary and mid-sentence leaves exactly the
  fully played sentences in the record.
- Sentence one is reported played and synthesis of sentence two then fails:
  the record keeps sentence one with a cut-short marker.
- Sentence one is reported played and the turn is then cancelled by voice-off,
  by a VC move, and by the requester leaving: each keeps sentence one with a
  cut-short marker.
- A turn that fails or is cancelled during sentence one leaves no record entry.
- A `played` report that arrives after the turn has ended is recorded; one that
  arrives after finalization is not.
- Two wake phrases within the same instant produce one turn.

**Duplicate and late audio**

- Audio for an older revision or a terminal turn is dropped by the bot and
  refused by the service.
- An answer that becomes ready after expiry is never played, including after a
  later turn completes.
- A duplicate `turn.answer_ready` does not play twice.

**Revisions and ordering**

- A cancel carrying revision 1 that arrives after revision 2 was committed ends
  the turn; revision 2's answer is never played.
- A speech fetch for revision 1 after revision 2 was committed is refused.
- The requester speaking after the first speech fetch was served interrupts the
  answer and does not create a revision.
- A playback report whose revision is not current is dropped and changes
  neither the turn's state nor the record.
- `turn.cancel` crossing `turn.ended` leaves the state the service reached
  first.
- A `played` report for a sentence already reported, and any progress after
  `playback.stopped`, changes nothing.

**Echo**

- Speech during playback whose text matches the current sentence does not arm
  a turn and is counted as suspected echo.
- A participant's segment that overlaps her playback and matches her sentence
  cannot support a decision in the minutes input and is rejected as a citation.
- A participant who says "yes, let's do that" during or after her suggestion is
  not flagged, and the segment is accepted as evidence.
- A participant who repeats her sentence after playback ended is not flagged.
- A segment that overlaps her playback with different words is an interruption
  and is not flagged.
- The activation and thinking sounds cannot start or stop a turn.

**Transcript provenance**

- Provisional words never appear in `/transcript`, the Q&A snapshot, minutes
  input, or the final transcript.
- Assistant entries carry the structured assistant field regardless of display
  names, including a human named "Misty (assistant)".
- An interrupted answer renders played sentences and a marker, never the
  unplayed remainder.
- A citation pointing at an assistant entry is rejected.
- The minutes input labels assistant entries as context.

**Permissions**

- `/voice answer` returns only the caller's own most recent turn, re-checks
  chat access before sending, and withholds on failure.
- The requester leaving, a VC move, and voice-off each cancel before playback.
- No event frame or log line contains transcript text, answer text, or audio.

**Capture and stop**

- With every voice runner occupied by a stalled call, audio ingestion continues
  and `/stop` returns a complete transcript tail.
- `/record stop` during playback stops playback first, records the played
  sentences, and finalizes without waiting for answer work.
- A dropped session WebSocket ends the active turn and records only sentences
  already reported as played.

## Decision matrix

| Question | Position | Status |
| --- | --- | --- |
| Does Misty speak at all? | Yes, short answers, only when addressed | Proposed |
| On by default? | No. Per recording, opt in | Proposed |
| Outside recording? | No | Proposed |
| How is she addressed? | Wake phrase at the start of an utterance; `/voice ask` | Proposed |
| Incidental mentions such as "Misty is broken"? | Treated as requests in the first release; detected and ignored as a stretch goal | Proposed |
| Activation feedback? | Mute icon clears in every case; a short sound only when the member pauses after her name; no sound when a turn ends, she re-mutes | Proposed |
| Does a voice turn post in VC chat? | No. Sound and the mute icon for feedback, slash commands with private replies for control | Proposed |
| Follow-up without the wake phrase? | Not in the first release | Proposed |
| When is a request complete? | Speaker silent for `T_end`, transcript settled | Proposed; values need tuning |
| What interrupts her? | 300 ms of human speech, a stop phrase, or `/voice stop` | Proposed |
| Does an interrupted answer resume? | Never | Proposed |
| Slow response? | One thinking sound if nothing is ready after about 3 s, then expiry at 8 s, she re-mutes, private text on request | Proposed; keep or drop the sound once the delay is measured |
| Architecture? | Shape 2a: provisional events from the existing stream | Proposed |
| Where does synthesis run? | `meeting` | Open: `meeting` and `llm` owners |
| Speech provider? | None selected; trial starts with Polly | Open until M4 and M5 |
| Her speech in the record? | Separate event stream, merged display, played sentences only | Proposed |
| Her speech as evidence? | Context only; not citable; not a decision | Proposed |
| Assistant lines in cataloged records? | Exclude or mark when chunking | Open: documentation-system owner |
| May recent transcript content be spoken to everyone in the VC? | Yes | Open: access design owners |
| Latency and cancellation targets? | See [Proposed targets](#proposed-targets) | Open until measured |
| Trial scope and spend cap? | M1–M5, US$25 | Open |

## Implementation follow-ups

Work groupings, not created issues. Owners are for maintainers to assign; zones
are from [CODE-OWNERSHIP.md](CODE-OWNERSHIP.md).

| # | Work | Zone | Depends on |
| --- | --- | --- | --- |
| 1 | Measurement PR for M1, M2, and M4, run on the dev instance and not merged | `services/meeting`, `discord-bot` | The dev instance booting current `staging`; agreed spend |
| 2 | Provisional-result listener in the Transcribe adapter, canonical path unchanged | `services/meeting` | — |
| 3 | Interaction controller as pure logic, with the M3 harness | `services/meeting` | 2 |
| 4 | Bidirectional turn events on the session WebSocket and their API documentation | `services/meeting` and `discord-bot`, deliberately one change | 3 |
| 5 | Speech synthesizer adapter and per-sentence speech endpoint | `services/meeting` | Placement decision; M4 |
| 6 | Voice output surface: player, floor check, publish gate, local stop, self-mute indicator, activation and thinking sounds, `/voice` commands | `discord-bot` | 4, 5 |
| 7 | Assistant events in the transcript, minutes input, Q&A snapshot, PDF, and saved record | `services/meeting`; `services/documentation-system` if the record schema changes | 3 |
| 8 | Voice option, notices, and voice-off control | `discord-bot` | The access design's notice work |
| 9 | M5 group-call trial and agreement on targets | — | 1–8 on the dev instance |
| 10 | Document-grounded spoken answers | `services/documentation-system`, `services/meeting`, `discord-bot` | #226; a channel-context re-check for document ids |
| 11 | Stretch: detect and ignore incidental wake phrases | `services/meeting` | 3; the M5 error rates |

Coordination:

- **#226** should reuse the wake phrase, requester identity, and turn lifecycle
  defined here rather than define its own trigger. Its text-channel result is a
  turn whose output is text only.
- **Access design (#285).** Items 6 and 8 touch the same startup notice,
  late-joiner notice, and VC-chat permissions as that design's tickets.
- **#225.** M2 and the outstanding `/qna` latency measurement are the same
  work.
- **#341.** The wake word and pronunciation list should share its term list
  and its evaluation.

## Not yet verified

- F1, the trailing-utterance behaviour of the current stream.
- Every latency figure in this document.
- That `@discordjs/voice` plays Polly's Ogg Opus output without transcoding and
  reports playback progress precisely enough for sentence-level records.
- That changing self-mute on a live voice connection leaves audio receive
  undisturbed and shows promptly in members' clients.
- Whether Discord lights a bot's avatar ring for silent audio.
- Wake-word recognition accuracy for "Misty" on Discord audio.
- Echo rates with participants on open speakers.
- Retention and training terms for answer text at each speech provider.
- Transcribe's price tier for our region and volume.
- That the dev instance still boots current `staging`, that its AWS identity
  may call Polly, and that its bot may speak in the test server.

## References

- AWS: [partial results](https://docs.aws.amazon.com/transcribe/latest/dg/streaming-partial-results.html),
  [streaming audio guidance](https://docs.aws.amazon.com/transcribe/latest/dg/streaming.html),
  [Polly `SynthesizeSpeech`](https://docs.aws.amazon.com/polly/latest/dg/API_SynthesizeSpeech.html),
  [Polly `StartSpeechSynthesisStream`](https://docs.aws.amazon.com/polly/latest/dg/API_StartSpeechSynthesisStream.html),
  [Transcribe pricing](https://aws.amazon.com/transcribe/pricing/),
  [Polly pricing](https://aws.amazon.com/polly/pricing/)
- Deepgram: [Flux for agents](https://developers.deepgram.com/docs/flux/agent),
  [Flux quickstart](https://developers.deepgram.com/docs/flux/quickstart),
  [interrupt handling](https://developers.deepgram.com/docs/flux-tts/interrupt-handling),
  [pricing](https://deepgram.com/pricing),
  [model improvement opt-out](https://developers.deepgram.com/docs/the-deepgram-model-improvement-partnership-program)
- ElevenLabs: [realtime speech over WebSocket](https://elevenlabs.io/docs/eleven-api/guides/how-to/websockets/realtime-tts),
  [conversation flow](https://elevenlabs.io/docs/eleven-agents/customization/conversation-flow),
  [API pricing](https://elevenlabs.io/pricing/api)
