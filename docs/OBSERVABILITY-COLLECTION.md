# Misty OpenTelemetry

Misty uses the Python and JavaScript OpenTelemetry SDKs. They batch native spans,
correlated workflow and recording log records, and process metrics and export them
via OTLP/HTTP protobuf. The bot, HTTP services and background jobs instrument their
own operations. No application logger, HTTP body, audio, authorization header,
exception message or user identifier is registered for automatic export.

## Producer configuration

| Setting | Behavior |
| --- | --- |
| `TELEMETRY_ENABLED` | Set to `true` to instrument shared calls. Default off. |
| `RECORDING_TRACE_ENABLED` | Bot-only switch for capture, stop, save and delivery receipts. These can run independently of shared spans. |
| `TELEMETRY_ENV` | Set explicitly to `local`, `staging` or `production` on each participating process, including the recording bot. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Collector or backend base URL, for example `http://127.0.0.1:4318`. The SDK appends the signal path. Configure an endpoint to export. |
| `OTEL_EXPORTER_OTLP_{TRACES,LOGS,METRICS}_ENDPOINT` | Optional full URL for an individual signal. |
| `OTEL_EXPORTER_OTLP_HEADERS` | Optional secret supplied by the OTLP backend, injected into the process environment. Use HTTPS for remote endpoints. |
| `OTEL_EXPORTER_OTLP_{TRACES,LOGS,METRICS}_HEADERS` | Credentials for individual signals. Use these alone when sending signals to different origins. |
| `OTEL_SDK_DISABLED` | Set to `true` to disable SDK export. Redeploy after configuration changes. |
| `TELEMETRY_TRAFFIC` | `member` by default. Use `synthetic` for fixture traffic and `background` for workers. |
| `TELEMETRY_TRUSTED_TRAFFIC_KEYS` | Issued internal key names permitted to forward a traffic class after authentication. |
| `TELEMETRY_SERVICE` | Fallback service for Python work outside request context. |

Supply headers as comma-separated `name=value` pairs with percent-encoded
values. Use absolute HTTP(S) URLs without credentials, queries or fragments.
Both producers check all configured destinations and active credentials before
constructing exporters. An invalid override could otherwise fall back to a
different server. Common headers require one origin across every configured
endpoint, including the base URL. For multiple origins, unset common headers
and provide a separate header list per signal. Avoid mixing common and
signal-specific values since the SDKs differ in how they merge them.

Invalid destinations, malformed headers or unsafe origin combinations disable
telemetry export for that process. The application continues serving requests.
Correct the deployment settings and restart the process after a change.

The public gateway starts a fresh trace. Other services accept a single valid
W3C parent after internal authentication. Only an explicitly trusted issued key can
forward traffic class. Retries get sibling spans. Persisted recording context lets
recovery link to the original trace. The database and Discord own delivery state.
An OTLP acknowledgment concerns only the telemetry batch. On graceful ASGI shutdown or catalog job exit, Python producers give all
three signals a shared 500 ms deadline to flush independently. A slow or
unavailable receiver can leave its last batch missing. Standalone Python
producers should call `flush()` before exiting.

## Run locally

From the repository root, start the disposable Grafana stack with
`docker compose -f observability/compose.yaml up -d`. Open
`http://127.0.0.1:3000/d/misty-workflows`. Both published ports bind to loopback.
Set the three producer settings above for your local process and point it at port
4318. Select the matching environment and traffic in Grafana. Stop the stack with
`docker compose -f observability/compose.yaml down -v` after the exercise.

The workflow dashboard exposes answer delivery, catalog search completeness,
discovery and refresh summaries, gateway login outcomes, recording receipts,
and dependency failures. Expand a Loki record to inspect its allowlisted measures
and follow its trace in Tempo. Process CPU is measured in cores and resident
memory in bytes. These series cover the whole process across traffic classes.
The Collector scrape and export failure panels describe the collection pipeline.
Missing activity, an empty result panel or a successful scrape cannot establish
delivery or complete source coverage.

## Recording and workflow cohort reports

For the existing aggregate reports and restricted recording investigation, run
the optional Collector Contrib relay. Its file exporter writes the same OTLP
receipts it forwards to the backend. Use one private directory and relay per
environment. The default listener is loopback. Limit access to the service
network and authenticate exporters before exposing any remote receiver.

```sh
umask 077
export MISTY_OTLP_ARCHIVE=$(mktemp -d)
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
otelcol-contrib --config observability/collector.yaml
```

Point the **producers** at port 4319 when using the relay. The relay forwards
to port 4318. Copy a completed export or use a rotated JSONL file. Import each
retained file into a fresh environment-specific database. Replaying the same file
is idempotent. The importer rolls back the file on an incomplete final line,
conflicting receipt identity, reported attribute loss or a mismatch between
the receipt timestamp and the OTLP event time. Misty emits milliseconds.
Replay and the Lighthouse relay accept up to microsecond precision, including
zero padding. They reject finer precision in the time or UTC offset to avoid
silent truncation. The Collector can observe the event later. Receipts
arriving late can revise an older cohort.

```sh
uv run --frozen --package platform-auth python scripts/telemetry/import_otlp.py \
  --environment local --db "$MISTY_OTLP_ARCHIVE/raw.sqlite" "$MISTY_OTLP_ARCHIVE/receipts.jsonl"
python3 scripts/telemetry/project.py --environment local \
  --db "$MISTY_OTLP_ARCHIVE/raw.sqlite" --snapshot "$MISTY_OTLP_ARCHIVE/workflows.sqlite"
```

The reports preserve partial answers, contradictory or stale catalog summaries,
recovery links, and the distinction between a Discord send and a catalog
acknowledgment. OTLP push delivery cannot certify an entire wall-clock interval.
Archive replay never advances historical poll watermarks. Missing terminal spans
stay unresolved, including after abrupt process death or SDK queue loss.
The legacy source-coverage alert therefore stays unverified on archive inputs.
Use the backend's Collector health, refused/dropped batches and independent
service readiness monitors to investigate collection outages.
[Recording investigation and role-scoped reports](RECORDING-TELEMETRY.md)

## Synthetic Lighthouse export

The optional [Collector configuration](../observability/lighthouse.yaml)
copies logs to a loopback relay. The standard backend still receives all three
signals and the archive retains the original logs. Lighthouse accepts a smaller
set of fields over uncompressed OTLP/HTTP JSON at `/v1/logs`. A producer SDK's
protobuf endpoint is incompatible with that intake.
[Architecture and delivery guarantees](OBSERVABILITY-DESIGN.md#why-lighthouse-receives-a-separate-log-stream)

### Prepare an isolated trial

1. Use a dedicated local or staging installation. Follow the
   [Lighthouse staging runbook](https://github.com/UTMIST/Lighthouse/blob/main/rollups/README.md#synthetic-staging)
   to enroll the hourly worker and issue a bearer for `misty/staging`. Use
   `misty/local` for a local intake test without staging rollups. Deploy
   Lighthouse's environment check first. Older versions ignore the relay's
   `X-Lighthouse-Environment` header. Intake derives the producer and environment
   from the credential and requires the header to match. The relay sets it
   from `--environment` and ignores incoming headers. Use a matching Misty
   token mounted as a private, read-only file.
   Keep it out of SDK headers, the Collector configuration and command arguments.
2. Confirm an approved private HTTPS route to intake. Plain HTTP is accepted
   only on IP loopback. The MCP read gateway and its sign-in credentials serve
   a separate purpose. A host's loopback listener is unreachable from Railway
   without a private route.
3. Run only synthetic workloads on the participating processes. Set
   `TELEMETRY_ENV=staging`, `TELEMETRY_TRAFFIC=synthetic` and
   `TELEMETRY_ENABLED=true`, plus `RECORDING_TRACE_ENABLED=true` on the bot.
   Restrict traffic forwarding to the named internal keys for this trial.
   Never label a shared deployment's member activity synthetic.

Run the command from a Misty checkout so it can read the shared telemetry
contract. Start the relay in the Collector's private network namespace. Any process
with loopback access could submit logs using this relay's authority. Keep the
namespace restricted to trusted processes and leave port 4320 unpublished.
Set `intake_url` to the approved full URL ending in `/v1/logs` and
`token_file` to the mounted token path.

```sh
uv run --frozen --package platform-auth python scripts/telemetry/lighthouse_relay.py \
  --environment staging --url "$intake_url" --token-file "$token_file"
```

In a second process, use the archive and primary backend settings from
[the cohort setup](#recording-and-workflow-cohort-reports). Validate and run
one Collector Contrib with both files. Its exporter must support byte-sized
queue batches, as in v0.160.0. Limit this private receiver to trusted Misty
producers. A single record larger than 1 MiB cannot be split and can cause the
Collector to discard adjacent records before the relay can filter them.

```sh
otelcol-contrib validate --config observability/collector.yaml --config observability/lighthouse.yaml
otelcol-contrib --config observability/collector.yaml --config observability/lighthouse.yaml
```

### Verify and disable

Use the dated support reference from the synthetic recording confirmation or
saved link to [find the start and follow its trace](https://github.com/UTMIST/Lighthouse/blob/main/gateway/context/lighthouse.md#find-a-recording).
Only `capture.started` carries the reference. Later receipts join by trace ID,
even across midnight. Check for voice loss independently of save and delivery.
Lighthouse retains raw fields for 48 hours. Recording transitions, workflow
boundaries and positive drop reports survive for seven days from source time.
Staging publishes hourly counts only. Unknown coverage is expected without
independent evidence.

The relay checks the environment, traffic, service, scope, receipt schema and
source time before sending allowlisted fields. It leaves 30 seconds of margin
at both intake clock limits. Each request carries at most 256 records and
512 KiB. Monitor filtered counts, intake status, relay status and Collector
export failures. On a POSIX host the standalone relay gives the entire batch
18 seconds for delivery, including alternate addresses and response reads,
within the Collector's 20-second request timeout.

The Lighthouse copy has one consumer and an 8 MiB in-memory queue measured
in serialized bytes. The Collector batches up to 128 records and splits at
1 MiB before export. Neither limit bounds total process memory. The Collector
retries ambiguous responses and HTTP 408, 429, 502, 503 or 504 with the same
IDs for up to 60 seconds per request. The relay maps 408 to 503 for older
Collectors and passes through numeric `Retry-After` delays. The relay ignores
error bodies, so even a large proxy error page preserves retry behavior.
An oversized request returns 413. An HTTP 200 intake acknowledgment larger
than 4 KiB returns 400. Both are permanent failures. Filtered records and
intake partial rejections count toward OTLP partial success and do not
trigger retries.

An intake 401 indicates a rejected credential, 403 a scope mismatch, 409 a
conflicting event ID and 422 a rejected batch. Check the token, environment,
clocks and traffic labels before resuming. The relay logs numeric statuses
and keeps response bodies private. A permanent rejection can lose a whole
batch. Queues can overflow and restarts can lose pending records.
Neither a zero reported drop count nor a successful replay proves continuity.

Coordinate synthetic runs with Lighthouse's cold backup schedule. Intake
can be offline longer than the 60-second retry budget. Pause the synthetic
driver and let the Collector queue and Lighthouse outbox drain before a
planned stop. Resume after verifying intake and a new end-to-end receipt.
If the retry budget was exhausted, record the affected interval as a gap.
Replaying a local archive into Misty reports does not resend it to Lighthouse.

To disable the copy, restart the Collector with only `collector.yaml`, stop
the relay, then revoke the scoped token and stop the staging worker as described
in the Lighthouse runbook. Confirm normal backend and archive delivery.

## Staging cutover and rollback

Use a private, access-controlled backend per environment. Restrict raw logs
and traces to maintainers and expose aggregate reports separately for leads.
Agree on retention, ingestion budget and deletion of backups before enabling
member traffic. The local stack is for development. Revoke the Railway viewer
token and stop its scheduled reader at cutover. Keep historical stores
read-only and separate. Prune report databases daily with `collect.py prune`
and rebuild snapshots. The relay rotates its raw export at 16 MiB and retains
at most 16 backups for seven days. Configure expiry separately at the backend.

First run a synthetic recording and login. Confirm the expected services, parents,
traffic class, receipt ordering, and lack of private fields. Stop the receiver,
repeat the exercise, then restore it. Check that application delivery still works,
uncertain results stay unresolved, and new observations arrive after recovery.
Disable producer export and recording instrumentation to roll back. Restoring the
old reader also requires a producer version that emitted the historical format.
[OTLP exporter configuration](https://opentelemetry.io/docs/specs/otel/protocol/exporter/)

## Offline verification

```sh
uv sync --frozen --all-packages --all-extras
(cd discord-bot && npm ci)
.venv/bin/python scripts/telemetry/verify_login.py
.venv/bin/python scripts/telemetry/verify_jobs.py
.venv/bin/python scripts/telemetry/verify_otel.py
.venv/bin/python scripts/telemetry/verify_otel.py --collector /path/to/otelcol-contrib
.venv/bin/python scripts/telemetry/verify_lighthouse.py
.venv/bin/python scripts/telemetry/verify_lighthouse.py \
  --collector /path/to/otelcol-contrib --lighthouse ../Lighthouse
.venv/bin/python -m unittest discover -s scripts/telemetry
```

The wire fixtures use ephemeral loopback endpoints and synthetic service data.
The catalog job check withholds trace, log and metric replies through process
exit. It checks the CLI status and correlates final spans with receipts.
The optional binary check also verifies the Collector's real protobuf forwarding
and file-export encoding. Historical JSON fixtures can still be replayed with
`collect.py import`. The Lighthouse check rejects the first delivery with HTTP
408 and verifies that replay preserves its identity. Without a Collector the
test client retries after checking the relay's HTTP 503. With `--collector`,
the Collector performs that retry and the fixture checks the primary and archive.

With `--lighthouse`, Misty passes the sanitized bodies on standard input to
`pilot/misty_ingest.py` in a trusted [Lighthouse checkout](https://github.com/UTMIST/Lighthouse).
The script runs in an isolated interpreter and exercises the checkout's
real intake and writer over loopback. A simulated Core
endpoint confirms raw writes and returns an invalid HTTP 200 for timeline
writes. The check rejects a mismatched credential scope, reopens the SQLite
ledger, restores timeline delivery and checks first arrivals, deduplication and
the staging worker's hourly result. It removes only the trace-linked voice
loss, verifies that a restarted worker refuses the incomplete history, then
restores the event and retries. The normal single-repository CI job needs
no access to Lighthouse.

To also exercise the internal Collector and native storage API, supply
trusted local binaries matching the two repositories' pinned versions.

```sh
.venv/bin/python scripts/telemetry/verify_lighthouse.py \
  --collector /path/to/misty/otelcol-contrib --lighthouse ../Lighthouse \
  --native /path/to/lighthouse/otelcol-contrib /path/to/influxdb3
```

Lighthouse's `pilot/misty_native.py` replays the same sanitized relay batches
on loopback. It starts an in-memory Core node and the Lighthouse Collector
with a temporary configuration. It checks both outboxes with an invalid
writer token, reopens the ledger with delivery restored, and verifies the
failed batch's IDs and first acceptance times in both tiers before replay.
After replay it checks deduplication, support-reference lookup and repeated
staging rollups using SQL. All credentials and state are temporary. This test
skips Compose, deployed network routes and MCP sign-in.

### Acceptance on a disposable Lighthouse installation

Use a dedicated synthetic environment and enroll the hour containing the
first start. Verify the storage and read path separately from the loopback
fixture above. Keep all failure injection off shared infrastructure.

1. Record a synthetic interruption, followed by a confirmed save and link.
   Save the start reference and the original Collector export for comparison.
2. With the internal Lighthouse Collector paused, check that Misty's primary
   backend and archive still receive new observations. Confirm pending rows
   in the intake ledger. Restart intake with its volume attached and restore
   the internal Collector. Check that the pending count returns to zero.
3. Query both retained tiers through the read-only gateway. For repeated
   deliveries verify one row per scoped event ID and the same `accepted_ns`.
   Follow the start's trace across midnight if necessary. Check that the
   voice-loss, save and link events are separately visible.
4. Select the latest hourly revision after the UTC hour closes. A single
   interrupted recording with a delivered link should contribute one observed,
   one affected and zero unknown outcomes. Coverage still needs independent
   evidence. Confirm the daily series is unchanged.
5. Verify that a reader removed from the access list loses access. Exercise
   Misty and Lighthouse in separate runtimes when testing current gateway
   code. Their MCP libraries have independent version constraints.
