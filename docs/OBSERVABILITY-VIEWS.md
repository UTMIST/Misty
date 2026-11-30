# Misty dashboard wireframes

[Overview](#overview) · [Usage and cost](#usage-and-cost)

These two views use the same header. Keep the header visible when a viewer opens a detail view.
All values are examples. The [measurement design](OBSERVABILITY-DESIGN.md) identifies the source of each value.

| Environment | Traffic | Period | Compare with |
| --- | --- | --- | --- |
| Staging | Synthetic | 6 Nov 2026, 13:00–14:00 UTC | 12:00–13:00 UTC |

## Overview

**One recording stopped early.** The catalog saved the Doc. Discord accepted the link.
[Inspect recordings](#recordings)

| Feature | Result this hour | Condition to investigate |
| --- | --- | --- |
| [Recordings](#recordings) | 4 of 5 recordings ended normally and delivered the requested output. | 1 connection loss |
| [Answers](#answers) | The bot delivered complete answers for 22 of 24 accepted requests. | 1 cancellation and 1 unknown result |
| [Catalog](#catalog) | Discovery completed a clean scan. Refresh completed its run. | 2 item failures and 1 missing summary |

The last event reached the receiver at 14:00 UTC. The readiness monitor has no configured endpoints.
[Provider estimate of USD 2.50](#usage-and-cost) · [Readiness status](https://github.com/UTMIST/Misty/issues/55)

## Recordings

[Overview](#overview) / Recordings

| Requested output | Started | Discord confirmed delivery | Normal stop and confirmed delivery |
| --- | ---: | ---: | ---: |
| Saved Doc and link | 3 | 3 | 2 |
| PDF only | 2 | 2 | 2 |

Median time from normal stop to delivery was **18 s** for 4 recordings.
The median was **16 s** for 4 recordings in the previous hour. The sample is too small to show the 95th percentile.

[Open recording R3 to examine the connection loss](#recording-investigation)

## Recording investigation

[Recordings](#recordings) / R3 · Maintainer access

| Time (UTC) | Component | Event |
| --- | --- | --- |
| 13:18:00 | Discord bot | Capture started. The user requested a saved Doc. |
| 13:38:00 | Discord bot | Connection lost. The bot requested the minutes. |
| 13:38:02 | Meeting service | Audio drain complete |
| 13:38:12 | Meeting service | Minutes and PDF ready |
| 13:38:17 | Catalog | Doc save complete |
| 13:38:18 | Discord bot | Discord accepted the link. |

**State at 13:38:18 UTC** · Capture interrupted · Doc saved · Link delivered · Recording partial

Selecting an event highlights its span in the trace. The excerpt below expands the save
operation for R3. Each indentation follows a parent span ID. Durations include child calls.

```text
Catalog      Save recording                 4.8 s  confirmed
  Catalog      Call connectors                4.1 s  success
    Connectors   Handle Google write            4.0 s  success
      Connectors   Call Google Drive              3.6 s  success
```

Selecting the Google Drive call opens the connectors component view, filtered to that
operation in the same environment and period. The example includes all observed calls.

| Operation | Calls | Success | Failure | Unknown | Median duration of finished calls |
| --- | ---: | ---: | ---: | ---: | ---: |
| Google Drive create | 3 | 2 | 0 | 1 | 3.4 s |

The unknown call belongs to another recording. Its last observation was a start before a
worker restart. The component view links that observation back to its recording trace.

**Meeting maintainer** · Examine the connection and audio processing at 13:38.
The last deployment of the meeting service was at 13:12 UTC.
The duration of missing speech is unknown. [Meeting troubleshooting](../services/meeting/docs/DEPLOYMENT.md#troubleshooting)

## Answers

[Overview](#overview) / Answers

| Received | Denied before admission | Accepted | Delivered | Canceled | Unknown |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 26 | 2 | 24 | 22 | 1 | 1 |

Median time from receipt to delivery was **4.6 s** for 22 answers.
The bot restarted before it recorded the last result for one request.

## Catalog

[Overview](#overview) / Catalog

| Source | Last evidence (UTC) | Result |
| --- | --- | --- |
| Discovery runner | 13:04 | Clean scan complete |
| Refresh runner | 13:05 | 2 of 40 items failed. The queue is empty. |
| Catalog | 12:05 | Old summary. Current document state unknown. |

At 12:05, 38 of 40 documents had current content checks. The index matched 37 documents.
Access checks were current for 39 documents. The expected summary after the 13:05 run is missing.
[Refresh runbook](../services/documentation-system/docs/DEPLOYMENT.md#failure-and-missed-run-alerts)

## Usage and cost

[Overview](#overview) / Usage and cost · All estimates in USD

| Provider work | Previous estimate | Current estimate | Calls with usage / calls started |
| --- | ---: | ---: | ---: |
| Chat for answers | 1.20 | 1.80 | 30 / 32 |
| Speech and minutes for recordings | 0.60 | 0.60 | 12 / 12 |
| Embeddings for the catalog | 0.10 | 0.10 | 2 / 2 |
| **Total for reported usage** | **1.90** | **2.50** | **44 / 46** |

The chat estimate increased by **USD 0.60**. Accepted answer requests increased from 18 to 24. Chat calls increased from 22 to 32.
Two calls have unknown cost. The separate Railway estimate is USD 0.40 for shared resources.
The provider invoice is pending.

## Offline evaluation

Select **Offline evaluation** in feature detail to compare designs. Show the reference set, scoring rules, and versions for each comparison.
Keep these results separate from the staging totals.

| Component | Example result |
| --- | --- |
| MCP server and retrieval adapters | 1 tool call, 2 source searches, 3 downstream calls. Discord returned an empty result. GitHub retried once and returned partial evidence. |
| Discord retrieval evaluator | 1 read after access removal. No disclosure. |
| GitHub retrieval evaluator | 2 of 3 citations pointed to the correct lines at the requested revision. |
| Voice adapter | Playback started for 4 of 5 turns. Median delay was 640 ms for those 4 turns. Playback stopped 90 ms after the interruption on 1 turn. |
| Transcription evaluator | Word errors decreased from 8 to 5 per 100 reference words. Correct terms increased from 3 to 5 of 5. One of 10 utterances changed meaning. The baseline had none. |

## Display states and access

| Condition | Display |
| --- | --- |
| The query is in progress. | Loading |
| The source is current and the count is zero. | No activity. Leave the rate blank. |
| A source report is late or collection stops. | Current value unknown. Show the time of the last receipt. |
| A feature has no instrumentation. | No measurements configured |
| The viewer lacks permission. | Access restricted. Show a link to the overview. |

Read stored totals once per minute. Show the observation time for each source.
Leads can see totals. Maintainers can open individual attempts in their environment. Billing reviewers can open invoices.
Apply the same access rules when a viewer opens a shared link.

## Workflow health

The authenticated environment dashboard serves answer, authorized search, catalog
and gateway results at `/<environment>/health`. Leads see aggregates. Results in
the service tables use route templates and operation names. Repeated fixture
input does not add to the denominator after the collector has stored its event ID.
The current and previous windows have equal length. The snapshot builder stores
one-minute count and latency histograms, catalog job and mark summaries, and
resource samples. For a period boundary inside a minute or an attempt that
crosses minutes, the reader uses the projected start and terminal times. The
health request reads the raw store only for current source collection status.
File imports have a separate row. Live collection requires a physical Railway source with a clean window covering its latest checkpoint. Overlapping losses appear as a partial read, and a migrated checkpoint without window evidence appears as unverified. A file import can contribute observed events while live coverage is unknown.
Source rows include the collector's historical gaps, dropped events and rejected
events. A successful poll after a gap updates freshness and keeps the gap count.
These lifetime counts can cover periods outside the selected window.

A start selects an attempt into its period. A terminal observed before that
period ends supplies the result. A missing terminal or conflicting results leave
the attempt unknown. Agreeing results with different durations retain the outcome
and contribute no latency sample. Disputed catalog counts display as unknown.

Admission is a separate positive observation. Full answers require Discord to
accept all intended parts. An unrecognized answer or HTTP outcome counts as
unknown. The Timed column gives the denominator for each latency mean. The median
covers fully delivered answers with agreed timings. Tool rounds count model calls
that requested tools. Part counts exclude notices. Empty search rate divides
verified complete zero-hit searches by all searches with verified complete
authorized index coverage. The index can return hits while coverage is incomplete.
The dashboard counts known gaps and unverified coverage separately. Older hit and
no-hit observations lack coverage evidence and count as unverified. Failures,
cancellations and unknown outcomes still count toward total searches.

Select background traffic for scheduled catalog runs. The catalog measures content,
index and access in one read after guard release. A newer release can supersede a
slow pending sample. A failed, superseded or skipped read supplies no counts.
The view reports the UTC start of the latest finished sample and its age at period
end. A distinct refresh finishing during or after that read leaves current
state unknown until a newer sample arrives. A sample linked to a refresh can establish current state once its own
run reports `drained` or `gaps`. Its terminal can arrive before or after the read. If the start and end identify different refreshes, only one carries a refresh link, or
terminal receipts disagree about ownership, the counts remain visible and current
state is unknown. A missing start, a start dated after its end, tied sample times, a failed
sample or a sample at least 65 minutes old also leaves current state unknown.
Rebuild older snapshots to recover run correlation from retained receipts. Incomplete
counter sets or a current-plus-unknown count above the eligible population also
leave the document state unknown. Last clean scan
and last clean refresh remain identifiable after subsequent partial or failed runs.
If several jobs share the latest timestamp, the view shows whether their outcomes
agree and leaves the individual refresh counters unknown.

### Enabling workflow measurements

Set `TELEMETRY_ENABLED=true` and `TELEMETRY_ENV=local|staging|production` on
the participating bot and HTTP services. The default is off. Set
`TELEMETRY_TRAFFIC=synthetic` for a dedicated test source, `background` for a
worker or `member` for member requests. A receiving Python service can set
`TELEMETRY_TRUSTED_TRAFFIC_KEYS` to a comma-separated list of issued internal
key names allowed to carry the originating traffic class with a valid
`traceparent`. Gateway always starts a fresh public trace. Configuration and
traffic class alone cannot grant access to a workflow. For catalog audit fields
see [search outcomes](../services/documentation-system/docs/API.md#search-outcomes).

### Running the health view

The collector, snapshot builder and loopback dashboard use Python's standard
library. Store each environment in its own operator-owned directory with mode
0700. Import a completed JSONL transport window (one Railway-style row per
line with a UTC `timestamp` and a JSON log `message`) per source, or schedule
the Railway reader. It requires a project-scoped read credential in
`RAILWAY_VIEWER_TOKEN`, plus the Railway environment and service UUIDs.
Run `python3 scripts/telemetry/collect.py railway --help` for polling options.
Bind the environment at every step.

```sh
pilot_dir=$(mktemp -d)
python3 scripts/telemetry/collect.py import --db "$pilot_dir/events.sqlite" \
  --environment local --service discord-bot --traffic synthetic --input answer-rows.jsonl
python3 scripts/telemetry/project.py --environment local --db "$pilot_dir/events.sqlite" \
  --snapshot "$pilot_dir/workflows.sqlite"
```

Build the snapshot once per minute. The access file must be a regular file owned
by the dashboard user with mode 0600. The dashboard rejects symbolic links.
Use a JSON array of records. Each record contains `user`, `environment`, `role`
and `sha256`. Set `role` to `lead`, `developer` or `admin`. Store the SHA-256
hex digest of a unique random secret in `sha256` and deliver the original
secret to its user privately. The server reads this file at startup.

```sh
python3 scripts/telemetry/dashboard.py --environment local --db "$pilot_dir/events.sqlite" \
  --snapshot "$pilot_dir/workflows.sqlite" --access "$pilot_dir/access.json"
```

Open `http://127.0.0.1:8090/local/health` and sign in with the name and
secret for that environment. For a remote private host use an SSH tunnel to
loopback. Schedule raw and snapshot pruning daily, including while source
polling is paused. Expire or remove backups on the same schedule.

```sh
python3 scripts/telemetry/collect.py prune --environment local --db "$pilot_dir/events.sqlite"
python3 scripts/telemetry/project.py --prune --environment local --snapshot "$pilot_dir/workflows.sqlite"
```

The collector and snapshot use a 29-day event window. Daily pruning keeps
stored observations within the 30-day limit while jobs are running. When
resuming an offline pilot, prune expired rows before opening the dashboard.
After updating the collector, reopen the raw database with the collector and
rebuild the snapshot before restarting the dashboard. Older collectors discarded
conflicting end events. Recover them by reimporting the original logs while the
events are within retention.

### Importing local Railway resource samples

Supply an operator-prepared CSV using the following exact header. Use an
existing private collector database bound to the same environment.

```csv
environment,service,observed_at,cpu_cores,memory_bytes,deployed_at
local,gateway,2026-11-27T17:00:00.000Z,0.12,104857600,2026-11-27T16:30:00.000Z
```

`observed_at` is the source observation time with timezone. Observations and
deployment times retain microsecond precision. The dashboard displays period
boundaries in milliseconds. `cpu_cores` is
cores in use, with 1.0 meaning one full core. Convert memory to bytes before
import. Use the actual deployment timestamp, or leave the last field empty.
Supply exactly one service-level observation per sample time. Select the environment
and service first when preparing the export. For multiple replicas, sum matching
CPU and memory samples at the same timestamp before import. No credentials
or calls to Railway are required by the importer.

```sh
python3 scripts/telemetry/resource_metrics.py /private/path/collector.sqlite local samples.csv
```

The importer accepts at most 10,000 rows and 2 MB, within the collector’s 29-day window.
Conflicting duplicates, invalid counts, future observations, cross-environment
rows and extra columns reject the import. Exact duplicates can be replayed.
The resource table shows sample count, arithmetic mean CPU, peak memory in
MiB, latest source observation, age, and latest reported deployment time.
These values cover the service across traffic groups. The table reports
missing samples in each selected window. The offline import does not poll
Railway or infer deployment times from the first event after a deploy.
