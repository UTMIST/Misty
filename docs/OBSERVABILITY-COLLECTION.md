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
is idempotent. An incomplete final line or conflicting receipt identity rolls
back that file. Receipts arriving late can revise an older cohort.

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
.venv/bin/python -m unittest discover -s scripts/telemetry
```

The wire fixtures use ephemeral loopback endpoints and synthetic service data.
The optional binary check also verifies the Collector's real protobuf forwarding
and file-export encoding. Historical JSON fixtures can still be replayed with
`collect.py import`.
