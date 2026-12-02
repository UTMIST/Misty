# Collecting the telemetry pilot

William owns the pilot. The collector reads one Railway service in one environment
per invocation. It writes allowlisted operational events, source health and hourly
component totals to SQLite on a private volume. Staging enablement, a spend limit
and an overhead budget require a separate decision.

## Producer configuration

Set process environment variables on participating services. The bot's dedicated
recording marks use their existing recording tracer. The shared Node and Python
spans have these controls.

| Variable | Meaning |
| --- | --- |
| `TELEMETRY_ENABLED` | Exactly `true` enables shared spans. Default off. |
| `TELEMETRY_ENV` | Required when enabled. Choose `local`, `staging` or `production`. |
| `TELEMETRY_TRAFFIC` | `member` by default. Use `synthetic` for a dedicated test source and `background` for workers. |
| `TELEMETRY_TRUSTED_TRAFFIC_KEYS` | Optional comma-separated attested internal key names that may set traffic on this Python service. Use separate issued keys for jobs and user-facing callers. Default empty. |
| `TELEMETRY_SERVICE` | Canonical service name for Python work outside an HTTP request when the caller does not specify a service. |
| `RAILWAY_DEPLOYMENT_ID` | Deployment UUID supplied by Railway. Unavailable or invalid values become `unknown`. |

Python requests accept one valid W3C version-00 parent after internal authentication.
For mixed internal HTTP traffic, configure the destination's trusted key names.
A valid parent plus one `x-misty-traffic` header from a listed issued key sets
the request class. Bootstrap keys, repeated headers and public callers cannot
change it. Otherwise the service uses its configured default. The public gateway
starts a fresh trace. The route label comes from FastAPI's
matched template and must exist in the contract. Unmatched routes share `other`.
Private HTTP clients create child spans per request and disable redirect following
for traced requests. Public provider SDKs receive their ordinary provider headers.
Use an explicit trace ID plus a link to a persisted span for detached work.

## Reader and access

Give the collector an OAuth bearer with `project:viewer` consent for the single
intended Railway project. Inject it through the secret environment variable
`RAILWAY_VIEWER_TOKEN`. The operator supplies or rotates this access token.
The reader sends one GraphQL query to the fixed Railway Public API origin, rejects
redirects and checks environment and service UUIDs on returned rows. It reads
environment logs across deployments. [Railway scopes](https://docs.railway.com/integrations/oauth/scopes-and-user-consent) ·
[Railway environment logs](https://docs.railway.com/integrations/api/manage-environments) ·
[Environment log filters](https://docs.railway.com/observability/logs#environment-logs)

Choose a distinct persistent DB and mode-0700 directory per environment. The file
is mode 0600. Limit the OS account, volume access and detailed trace views to
developers and admins. Publish aggregate output through the scoped dashboard.
Run under the volume owner. Do not place unfiltered Railway dumps on the volume.

```sh
mkdir -m 700 /path/to/private-pilot
python3 scripts/telemetry/collect.py railway \
  --db /path/to/private-pilot/events.sqlite --environment staging \
  --environment-id "$PILOT_ENVIRONMENT_UUID" --service meeting \
  --service-id "$PILOT_MEETING_UUID" --traffic synthetic
```

Schedule one poll per physical Railway service UUID at least once a minute.
For the catalog API, discovery cron and refresh cron, use the same
`--service documentation-system` and a different `--service-id` for each.
All three use the same environment database. Each UUID has its own first
window, checkpoint, failures and loss counters. A UUID is bound to one
logical service. A live Discord bot UUID also binds its legacy recording traffic
fallback class from `--traffic` for older marks that omit it. File imports have
a separate status row per logical service and leave every live cursor untouched.

Opening an older database assigns its existing history to the Railway UUID
previously bound to that logical service. Unbound history stays with file
imports. Older stores shared one checkpoint across imports and polls, so that
history cannot identify which input last moved it. New physical feeds begin
at their own first window.

A poll
covers up to 60 seconds, ending five seconds behind wall time, with five seconds
of overlap. Poll more frequently to catch up after downtime. The first poll starts
one window before its target end. The store pins that starting position before
reading so that restarting or reducing the window retries the same unread time. Supply an explicit historical `--until` to
choose an earlier starting location. Supply `--available-since` from the
provider's actual retention window. If coverage expired, the reader advances from
the earliest available time and records the gap. Without a supplied provider floor,
the reader can only detect expiration at its own retention floor.

On saturation, reduce `--window-seconds` and then `--overlap-seconds` until the
reader can certify a full page. A window with 200 or more source lines, a response
over 8 MiB, a timed-out request, invalid provider tags, repeated transport field names or a damaged transport file
preserves the last committed checkpoint, observations and summary. The reader
also treats HTTP partial responses, truncated chunks and a body shorter than
its declared length as failed reads, even when the received JSON parses. Errors update
the source health independently. Overlapping live polls commit their receipts in short
SQLite transactions after Railway responds. A late read can add evidence while
preserving a newer checkpoint and observation time. A successful prune records the
earliest retained timestamp. A delayed poll counts receipts that aged out during
its read as expired, and its coverage begins at the retained boundary. A failed page remains visible
until a successful read covers its endpoint, even when overlapping polls finish
out of order. A row with a telemetry schema
and malformed attributes counts as rejected and makes its read window partial.
A Railway row missing its selected message or attribute fields fails the whole poll and retains the previous checkpoint.
A schema-bearing message supplied as an object or attributes supplied as an object
instead of a key/value list also count as rejected. Duplicate JSON fields in a
telemetry message make the window partial. A
truncated message with a recognizable Misty schema can be recovered from valid
structured attributes on the same row. When both representations carry a
schema, the structured fields can be a subset of the message. A conflicting
field rejects the observation and marks the read window partial.
Extremely dense windows require a provider-side
export with an independently verified bounded window or a reader upgrade. A hard
process crash can lose the undelivered emitter tail. A successful empty poll
confirms the reader covered that source window. It cannot certify an idle producer
was running. Late provider receipts beyond the overlap require a replay import.
If an older collector rejected a terminal observation that differed only in its
parent span, replay the retained source log after upgrading and rebuild the
snapshot to expose the disputed relationship. The call still counts once.

```sh
python3 scripts/telemetry/collect.py status --environment staging --db /path/to/private-pilot/events.sqlite
python3 scripts/telemetry/collect.py summary --environment staging --db /path/to/private-pilot/events.sqlite
python3 scripts/telemetry/collect.py prune --environment staging --db /path/to/private-pilot/events.sqlite
```

Run prune independently at least daily, including when polling is disabled.
Raw events and aggregates expire at 29 days to allow a daily cleanup before the
30-day maximum. Pruning recomputes the oldest partial hour from retained observations.
Use the same expiry schedule for snapshots and backups. Monitor the cleanup job
outside this DB. Delete or expire the volume on retirement. Manual copies and
provider log retention have separate controls. If the collector host is offline
long enough to miss expiry, remove expired storage before returning it to use.

## Event contract and measurements

The JSON allowlist and reader validator define the wire contract. Each Node and
Python shared span produces `start` and `end` with the schema
`misty.telemetry.v1`. IDs are opaque nonzero lowercase hex. A parent identifies
a caller in the same trace. A link carries both trace and span IDs. UTC `ts` is
the producer's wall time. `received_at` is the Railway receipt timestamp.
`elapsed_ms` comes from a monotonic clock. A new process has a fresh
`process_id`. Shared emitters also report process start, offered sequence and
drops since the preceding successful write. Every field, result, operation,
numeric measure and route must be recognized. Independent recording marks use
`misty.recording.v1` from the selected bot source. The reader honors the recording's
origin traffic class when the mark includes it. For older marks without a class, the reader uses the
trusted physical source's `--traffic` value. Historical mixed traffic on a
classless source cannot be separated.
[Wire labels](../packages/auth/platform_auth/telemetry_contract.json) ·
[Record validation and store schema](../scripts/telemetry/store.py)

The pilot emits all eligible observations. Required workflow marks and terminal
component spans stay unsampled. Missing terminal evidence gives an unknown
outcome. Partial trees remain visible. Process sequence gaps and reported drops
are evidence of loss. The live collector checks for missing numbers between two
accepted observations from the same physical feed, process ID and boot across all
traffic classes. A lone sequence number establishes an initial boundary. Processes
that omit sequence numbers supply no sequence-gap evidence. Unresolved gaps mark
the interval between their neighboring Railway receipt times as partial.
A live overlap can narrow or close a gap in either arrival order. File imports
cannot close a live gap. The raw status field `sequence_gaps` counts unresolved
ranges for that feed. The workflow health view flags retained gaps on the source row. Historical
coverage reflects a repair after the next snapshot. With the recording alert
evaluator installed, a gap intersecting the latest poll breaches collection health.
Older stores begin tracking sequences with their first live poll after upgrade,
including duplicate receipts from an overlap. Upgrading a collector that did
not track sequences retires its old clean-window certifications. Events,
checkpoints and recorded partial windows survive. New live reads can certify
the intervals they cover. The collector expires gap evidence
and idle process boundaries with the raw retention window.

A replay uses the immutable event ID (or an exact recording
payload digest). If a classless recording mark replays under a different source
traffic class, the collector keeps the first classification, rejects the replay,
and marks the affected live read window partial. To correct a mistaken import,
rebuild from retained receipts with the verified source class.
The first shared event binds its span to one service,
traffic class, and operation. Later receipts with a different value are
rejected. To repair a store that already contains mixed spans from an older
collector, reimport the original receipts into a new private database while
they remain within retention.

The hourly summary counts each span once at its earliest
retained end. Conflicting results count as one unknown. Matching results with
different elapsed times keep their result and supply no latency sample.
`latency_count` counts timed spans. Divide `total_ms` by `latency_count` for
mean latency. When `latency_count` is zero, `total_ms` and `max_ms` are zero
and the latency is unknown. A real zero-duration observation has a positive
sample count. Conflicting catalog measure payloads leave the job’s counts
unknown while preserving any agreed result.

| Signal and source | Owner | Unit and denominator | Allowed dimensions | Expected freshness |
| --- | --- | --- | --- | --- |
| Recording outcomes from bot capture, drain, save, PDF and Doc-link marks | Bot maintainer | Attempts per distinct started recording. Count pre-capture denial separately. | Environment, traffic, mode, outcome | Next poll and projection. Recovery can revise the same attempt. |
| Component throughput and errors from shared span ends | Service maintainer | Completed calls per hour, errors per observed completed call. Each retry has its own span. | Environment, traffic, service, operation, bounded result | Next poll, target 1 minute |
| Component duration from shared span ends | Service maintainer | Monotonic milliseconds per completed call. Stored totals and maxima admit an arithmetic mean. | Same component dimensions. Restricted detail also holds route and deployment. | Next poll |
| Finalization discard reasons from meeting.finalize end | Meeting maintainer | Observed handler counters per finalized session. Preserve each reason's original frame/message/finalization unit. | Environment, traffic, fixed reason | Next poll after stop |
| Answer, search and login lifecycle from workflow spans | Workflow maintainer | Distinct observed admissions/ends per workflow, downstream attempts per span | Environment, traffic, operation, bounded result/mark | Next poll |
| Discovery and refresh from runner spans | Catalog maintainer | Run outcomes per ended run, attempted and failed item counts per run | Environment, traffic, runner, bounded measure | Next poll after run |
| Freshness from catalog.freshness end | Catalog maintainer | Current or unknown eligible items per dimension divided by eligible count | Environment, traffic, content/index/access | After completed inventory |
| Reader coverage from sources table | William | Seconds since covered time per service, cumulative gap/reject/drop counters | Environment, service, fixed status | Check after each poll. Over 180 seconds old or more than 60 seconds ahead of the reader clock is stale. |

`events` contains private attempt detail. `summaries` counts shared span ends
once. It stores hours in UTC and has no trace IDs. `sources.checkpoint` and
`last_success` are the latest committed coverage times. `observed_at` is the last
poll attempt. The CLI marks a checkpoint stale when it is over 180 seconds old
or more than 60 seconds ahead of the reader clock. An unseen source is unknown.
A failed read retains that feed’s last success. A smaller successful retry advances the checkpoint while a failure
beyond that checkpoint stays visible. A successful retry through the failed
end clears the error.
`status` and the workflow health page list every participating feed, including
dependencies outside the default workflow list. File imports
have an empty `source_id` in CLI output. Successful Railway windows record
their exact read bounds. Windows containing dropped or rejected observations
carry a partial-coverage flag. File imports and pre-upgrade checkpoints do
not certify complete historical windows.

## Offline replay

Run from the repository root. The fixture contains the expected trees and
outcomes for six recordings, including retries, a cancelled finalizer, interrupted
audio, delayed confirmation and a restart with no final span end. The generator
returns duplicates and puts ends before starts. Select an anchor one minute in
the past so all events fall inside the import window.

```sh
pilot_dir=$(mktemp -d)
anchor=$(python3 -c 'from datetime import datetime,timedelta,timezone; print((datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat())')
for service in discord-bot meeting documentation-system; do
  python3 scripts/telemetry/recording_fixture.py --anchor "$anchor" --service "$service" > "$pilot_dir/$service.jsonl"
  python3 scripts/telemetry/collect.py import --db "$pilot_dir/events.sqlite" \
    --environment local --service "$service" --traffic synthetic --input "$pilot_dir/$service.jsonl"
done
python3 scripts/telemetry/collect.py summary --environment local --db "$pilot_dir/events.sqlite"
python3 -m unittest discover -s scripts/telemetry -p test_collect.py
```

Import treats each input file as a trusted, complete transport window through its
target end. An explicit `--until` includes receipts at that instant, down to
microseconds. Railway polls use the millisecond boundaries sent to its API.
Unknown application logs are ignored in memory. Unsupported schemas or malformed
recognized events increment rejects. Keep local replays on a separate volume.
[Example and expected outcomes](../scripts/telemetry/fixtures/recording-v1.json)
