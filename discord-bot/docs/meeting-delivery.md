# Saved meeting link delivery

After explicit or automatic stop, Misty posts the saved Google Doc link in the
exact text channel or thread where recording started. The message names the
meeting and start time, mentions the original requester, and identifies the
minutes and full transcript. Drive access stays personal: a Discord link grants
no permissions. Admin-only records say so. `save:false` keeps the existing PDF
flow. The [recording design](../../docs/MEETING-RECORDING.md) owns consent,
audience mapping and retention.

## Recovery

The bot consumes documentation-system's authenticated saved-reference endpoints;
it never creates a Doc, re-ingests content, or reruns transcription/minutes.
`DOC_API_KEY` needs `meetings:read` and `meetings:write` alongside its existing
scopes. Discord requires View Channel, Read Message History and Send Messages
(Send Messages in Threads in a thread) at the stored destination. A missing
thread, mismatched guild or denied fetch fails delivery without redirecting it.
Before reading messages, the bot refreshes its guild membership and checks
effective View Channel and Read Message History permissions at that destination.
Missing or unresolved permissions fail delivery even if Discord would return a
successful empty history list. Restore access before retrying; an empty list
alone cannot authorize a replacement notification.

On Discord readiness, the bot polls saved records with `delivery_status=pending`
or `failed`. Work and listing failures retain a ten-minute recovery interval.
After successful empty polls, the interval backs off to 20, 40, then 60 minutes,
so an idle bot does not repeatedly wake the catalog database. Normal stop delivery
still runs immediately. Known unfinished saves and failed immediate deliveries
resume recovery on the next ten-minute local timer tick, even during backoff;
terminal persistence outcomes do not keep that fast retry active. Skipped timer
ticks make no catalog request, and slow polls never overlap.

A saved recording joins voice only after Discord returns the consent message ID and matching notice text.
Stopping while that notice or the voice join is pending closes the meeting stream before capture begins and skips report generation and delivery.
Status and Q&A wait for voice capture to start. The recorded start time excludes consent and join delays.
When stop races the WebSocket handshake, the bot queues the final audio marker and waits up to five seconds for the meeting service to acknowledge session registration. A closed socket releases the wait immediately. Older services can finalize after the wait expires.
During stop, the guild can start another recording as soon as its voice connection has drained. A channel move during that drain cuts off forwarding to the saved recording’s original audience.
If confirmation fails, the requester sees which text-channel permission to check.
PDF delivery starts as soon as the meeting service returns the report, even while
the saved-link worker is reading channel history or posting a status notice. If Discord loses the PDF send response, the bot records
`pdf.uncertain`. An explicit stop tells the requester to check the original
text channel. An automatic stop reports the uncertainty there. If rendering fails, the bot reports that the PDF could not be generated and continues the saved-link workflow. The bot sends
the PDF once. Confirmation requires a message ID and one attachment matching the upload size. A partial message receipt or a poster that returns without confirming the upload leaves delivery uncertain. An empty attachment or an explicit Discord rejection records `pdf.error`. A rejected upload reports the PDF posting failure even when saved-link delivery succeeds. The SDK
can retry an explicit rate limit, but a lost response or server error stops
that write for PDFs, saved links and recording notices. A fresh send or edit needs a receipt containing the expected link notice before the catalog records it as posted.

For saved recordings, a stop report missing the save receipt still triggers a catalog lookup by meeting ID. If neither source confirms the save state, the bot reports it as unconfirmed. PDF-only recordings skip link delivery even if the report contains a record.

The bot reads each record again before posting so removed, disabled and incomplete
records are skipped. Google/catalog
`persistence_status` and Discord `delivery_status` remain independent. A delayed
or failed save never gets a saved-link announcement. Immediate failures produce
a channel notice where possible; durable delivery failure is visible through
`GET /meeting-records?delivery_status=failed&persistence_status=saved` and logs
carry identifiers/status only. Restore destination access or catalog key scopes,
then wait for the next poll or restart the bot to retry immediately. Recovery of
saved records unknown to this process can take up to an hour during idle backoff.
If the stop response is lost, the bot reports unconfirmed recovery with the meeting ID. Check the original channel for a saved link when catalog recovery runs. Keep any delivered PDF and the meeting ID for admin recovery.

Catalog requests have one ten-second deadline covering response headers and
the JSON body. A stalled response times out so delivery recovery can continue.

Successful Discord delivery PATCHes `posted` and `discord_message_id`. If the
reply to that update is lost, recovery reads the current state before another
write. Discord has already acknowledged the link, so the bot skips the
member-facing delivery failure notice. While the process still has Discord's
receipt, recovery retries only the catalog update for a saved, enabled record.
After a restart, the bot accepts a matching message at the stored destination
as a receipt. It refreshes outdated message text without pinging the requester.
If an edit to a verified canonical link fails, the delivery remains acknowledged
and the text refresh is retried. Only a confirmed
Discord message deletion allows replacing a known receipt. If the Discord write
times out, receives a server error or returns no message ID, the bot reports
delivery as unconfirmed. The record stays eligible for recovery. An ambiguous retry of a failed record
returns its catalog delivery state to pending.
Recovery reads channel history in pages of 100 back to the recording start,
or to the beginning of history for a legacy record without a start time.
A failed page read leaves delivery eligible for retry. A deterministic enforced
nonce also deduplicates recent sends. Do not run
multiple bot workers; this feature adds no distributed delivery queue or lock.

Link messages contain no summary, decisions, participant list or transcript;
previews are suppressed and only the requester can be mentioned. Stored
`text_channel_id` is the intended notice destination from the original hand-off,
including private threads; no retry promotes it to a parent channel. Team Drive
and catalog grants remain owned by #222. Removing already posted Discord links
or PDF attachments remains the admin-owned workflow in the recording design.

If voice teardown fails during a stop, the bot still requests minutes for the
audio already received. The trace records the failed drain.

## Verification

Run `npm test`, `npm run lint` and `npm run format:check` in `discord-bot`.
The offline tests cover stop/auto-stop, separate save/delivery failures,
concurrent retry, acknowledgement failure, restart/history recovery, deleted
messages, unsafe references, exact thread placement, restricted mentions and
stalled catalog response bodies. Lost-receipt/restart coverage also models
missing history permission returning an empty list after nonce expiry, then
restored access recovering the original message without another requester ping.

Use [Misty Dev](../../docs/pr-previews.md) for a live recording and delivery
round trip in the dev Discord server.

## Investigate one recording

The [recording operator dashboard](../../docs/RECORDING-TELEMETRY.md) shows
recording cohorts, component timing, restricted traces and alert recovery.

Configure the [OTLP logs destination](../../docs/OBSERVABILITY-COLLECTION.md),
enable `RECORDING_TRACE_ENABLED=true` on the bot in the selected environment
and restart it. Filter the restricted backend by `schema=misty.recording.v1`.
Use the time of the incident to find a recording trace, then filter both the
bot and meeting logs by that trace ID. The meeting request audit contains its
HTTP status and duration. Bot elapsed times use the local clock for each span.

For a dedicated synthetic run in `local` or `staging` with recording traces
and an OTLP log destination enabled, the private start reply and saved link
include a support reference. It combines the UTC capture date and the last
16 hex digits of the recording trace ID. Recovery uses the original start
time even when a later retry crosses midnight. It includes the reference only
when the catalog or an in-memory retry identifies that recording as synthetic.
Keep the Meeting ID footer last because history recovery matches its exact
suffix. A reference identifies an attempt and does not certify that any event
reached the backend.

For Collector archives, follow the [OTLP replay procedure](../../docs/OBSERVABILITY-COLLECTION.md#recording-and-workflow-cohort-reports).
For historical stdout captures, run the following from `discord-bot/` with one
raw bot JSON message per line from **one environment**. Use a window from recording start
through the most recent delivery retry.

```sh
node scripts/recording-report.js "$TRACE_ID" < recording.jsonl
```

The report reconstructs milestones from duplicate or reordered lines. If the
trace contains multiple explicit traffic classes, filter the input to the class
under investigation before replaying it. It links
the recording span to one stop request and its response using the actual span
and parent IDs. Missing or conflicting links leave finalization unconfirmed.
A normal capture needs a linked successful stop, service confirmation that
the end-of-audio marker arrived, and confirmed PDF delivery. A saved recording
also needs save and link confirmation. A failed end-of-audio send or a drain
timeout produces an observed error. A disconnect or lost voice connection marks the attempt interrupted,
including after later delivery. Older stop responses without drain evidence
leave the outcome unconfirmed.

Recovery uses the catalog meeting UUID to correlate later attempts after a
restart. A delayed pending snapshot cannot reopen a terminal state. A
subsequent confirmed retry can supersede a failed attempt. For competing save
states the report uses the producer UTC timestamp and prefers explicit
failure on a tie. Clock skew between workers limits that ordering. A failed
or uncertain save can prevent a link attempt entirely.

A missing Discord write acknowledgment produces `link.uncertain`. A newer
uncertain send supersedes an earlier failed attempt. Existing evidence of
successful delivery remains authoritative. A successful send emits
`link.send_acknowledged` for latency. The broader `link.acknowledged`
milestone covers both a Discord send receipt and verification in message
history. A posted catalog receipt must identify the same meeting and Discord message.
An incomplete receipt keeps the message ID available for retry. If the catalog
update loses its reply, recovery re-reads the record
on its next poll. A successful catalog receipt appears as `link.posted`.
Each receipt establishes that the delivery worker verified a saved record
and can confirm save and handoff after a restart. Normal stop, drain, and PDF
delivery still need their own evidence.

With recording tracing enabled on Discord, a denied start records
`capture.start_denied` even when the meeting backend is unconfigured.
An eligible start against that fallback records `capture.start_failed`.


The reader accepts allowlisted v1 events. It skips malformed records and
lines over 2,048 characters, and reads an unterminated last line. It retains a
fixed number of event labels and span IDs. `dropped_before` counts records
lost by the bot process since its previous successful write. It cannot identify
which recording lost evidence. The report describes observed delivery and
the audio barrier. Missing speech, transcript accuracy, and provider-level
timing need separate evidence. Keep raw logs restricted.
