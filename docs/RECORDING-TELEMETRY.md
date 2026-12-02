# Recording telemetry operations

William owns the recording pilot. The local tool reads a private collector store and a recording snapshot. It does not need Discord, Google or service database credentials to display a page. Use the collector from [#416](https://github.com/UTMIST/Misty/issues/416) with this dashboard.

## Run a local synthetic exercise

Use Node 20+ and Python 3.10+ from the repository root. The importer, projector, server and alert evaluator use the standard libraries. Keep a separate owner-only directory for each environment. The pilot refuses to overwrite either input path.

```sh
umask 077
pilot_dir=$(mktemp -d)
python3 scripts/telemetry/pilot.py \
  --db "$pilot_dir/raw.sqlite" --snapshot "$pilot_dir/recordings.sqlite"
```

The fixture sends the real importer a PDF-only success, an interrupted saved recording with both deliveries, and a normal saved recording with late acknowledgment. It reverses the input and repeats observations. The local exercise should show one complete PDF-only recording and one complete of two started saved recordings. Both saved recordings reached Discord.

Generate a random individual credential and save its digest. Run this command only on the private local operator terminal. The plaintext is displayed once for account setup. Repeat for each authorized person in the same access file. End a grant by removing its entry and restarting the server.

```sh
python3 - "$pilot_dir/access.json" <<'PY'
import hashlib, json, pathlib, secrets, sys
path = pathlib.Path(sys.argv[1])
grants = json.loads(path.read_text()) if path.exists() else []
user, environment, role = "william", "local", "developer"
secret = secrets.token_urlsafe(32)
grants.append(dict(user=user, environment=environment, role=role,
                   sha256=hashlib.sha256(secret.encode()).hexdigest()))
path.write_text(json.dumps(grants))
path.chmod(0o600)
print(user, secret)
PY
python3 scripts/telemetry/dashboard.py --environment local \
  --db "$pilot_dir/raw.sqlite" --snapshot "$pilot_dir/recordings.sqlite" \
  --access "$pilot_dir/access.json"
```

Open `http://127.0.0.1:8090/local/overview` and use the generated credentials. Select **Synthetic** and the hour covering the fixture. For a remote private host use an authenticated SSH tunnel to its loopback port. The server accepts HTTP Basic credentials only on loopback. Run one process, credential file and database pair per environment. A lead can open aggregate recording, component and health views. Only a developer or admin can open individual attempts. Switching an environment in the URL or copying a detail link still requires a corresponding grant.

## Investigate a recording

1. Start with the requested output, started count and completion rate. The cohort is the UTC time of capture start. A request that failed before capture appears in the outcome counts. A recovered link updates its original cohort. Delivery timing runs from a normal stop to the last requested Discord send acknowledgment. A stop timestamp before capture start leaves the delivery untimed. A link found in message history or confirmed by a later catalog poll counts as delivered, but contributes no latency sample unless the original send acknowledgment was recorded. Older traces without that evidence follow the same rule. A failed end-of-audio signal, a drain failure, or a failed or timed-out speech flush still counts as a recording error when those receipts arrive. Conflicting terminal results for a speech flush leave an otherwise complete recording unconfirmed. A Discord message receipt counts as confirmed delivery even if the subsequent catalog receipt write needs a retry. Filters preserve the selected traffic class, end time, period and previous period.
2. Open the interrupted attempt. The dashboard combines bot marks with terminal spans from the same traffic class and recording trace, or an explicit link to an observed span in that trace. Catalog acceptance confirms the handoff. For a save still in progress, the bot emits `save.accepted` once it observes a catalog-backed status. A legacy `save.pending` mark alone also covers text still held by the meeting service, so it cannot confirm acceptance. A confirmed catalog advance or a bot observation of the saved record establishes that the requested Doc was saved. That history survives a later removal or unavailable read. This is historical evidence. Later removal and present access must be checked in the catalog. Writer attempts and generic catalog failures can still be retried. A committed terminal catalog failure records a failed save even after the bot restarts. A later confirmed save resolves that failure. A catalog lookup failure leaves Discord delivery unconfirmed and eligible for retry. If Discord may have accepted a link before its response was lost, delivery stays uncertain until recovery obtains a receipt. A lost PDF upload response also leaves delivery uncertain. Check the recording channel for the attachment before taking further action. A bot observation of a failed save, uncertain create, or unavailable catalog record also confirms the handoff. The save and Discord delivery keep their own outcomes. Exhausted meeting handoff recovery is an observed failure until the catalog or bot supplies evidence of durability. Conflicting results or differing recording links across start or end receipts for the same call supply no confirmation. Discord must still acknowledge the requested PDF and link. Check the capture stop reason, service drain result, save, link and PDF independently. A voice loss stays interrupted after successful delivery. A normal stop requires linked stop and confirmed drain evidence plus all requested acknowledgments. An old client can leave the drain unknown.
3. Follow the nested operation in the call tree. Compare its results and elapsed times with the previous window. A retry is a separate call. The component view groups calls by start time and uses only terminal evidence dated before the end of each period. Conflicting retained results count once as unknown. Disputed durations have no timing sample, even when the results agree. The median uses the remaining timed calls, and p95 requires at least 20 samples. The component page links the incident owner’s service runbook.
4. For a lost Google create reply, inspect catalog reconciliation and the connector search before diagnosing another create. For Discord acknowledgment failures use the [delivery recovery procedure](../discord-bot/docs/meeting-delivery.md#recovery). For speech loss or drain timeout use [meeting troubleshooting](../services/meeting/docs/DEPLOYMENT.md#troubleshooting).

The overview refreshes every minute. Its rolling window ends at the latest recent checkpoint shared by the bot feeds in the snapshot. This accounts for the collector’s five-second read delay. A stale or failed source leaves the rolling overview and component counts unverified, even if a successful poll covered the start of the current minute. A pinned period keeps its verified historical coverage. Changing traffic or duration with the end field blank keeps the window rolling. An explicit end time pins the investigated window. A later delivery, interruption or corrected recovery link can change an earlier recording. Its start cohort has incomplete coverage until the snapshot includes the new receipt. The snapshot generation time and per-source coverage times indicate freshness. The source table shows cumulative gaps, rejected records and reported producer drops. A dropped-record count cannot identify the affected session. Missing parents, stale observations and pending delivery remain visible. Open capture requires a matching recent bot boot and a current source. A later observed boot or stale source leaves its outcome unconfirmed. Detail pages show up to 500 observations from the recording and up to 100 linked traces. The timeline identifies which limit omitted evidence. The call tree checks parent relationships and terminal timings against retained observations for each displayed call, including observations beyond the display limit. A component call duration is measured by its producer and includes its children. Older snapshots retain one terminal observation per call. Rebuild the snapshot after upgrading the collector and replay any retained source logs that contain previously rejected terminal observations.

## Collect, project and recover

Schedule the #416 reader once per minute for each trusted service, then run the projection and alert evaluation. Use `collect.py railway --help` for the required source, environment and token parameters. New bot marks carry the origin class from trusted recording context or the bot's
`TELEMETRY_TRAFFIC` setting (default `member`). Earlier classless marks inherit
the reader's source-bound `--traffic` setting. An older mixed source cannot
reconstruct its historical class split.

The bot keeps the recording context through stop, reference reads and delivery
acknowledgements. A restarted worker recreates the same trace ID from the
recording UUID and reads the saved origin class from the authenticated catalog
delivery list. If a legacy or expired record has no retained class, recovery uses
the in-memory retry class when available, then its trusted local context or
configured source class. The original class of such a record is unknown.
Set `TELEMETRY_TRUSTED_TRAFFIC_KEYS` on both meeting and catalog to the issued
internal callers allowed to carry the class. With shared telemetry disabled,
recording-only tracing still sends its parent to the private stop and delivery
endpoints, without shared HTTP spans. With recording tracing disabled the bot
emits no recording marks and recovery requests no saved class.

```sh
python3 scripts/telemetry/project.py --environment local \
  --db "$pilot_dir/raw.sqlite" --snapshot "$pilot_dir/recordings.sqlite"
```

The projector rebuilds the last 29 days from validated events into a private temporary snapshot. A successful rebuild replaces the previous snapshot atomically. Schedule a single projector per database. Track command exit status, collector checkpoints, disk use and snapshot age. All page reads use read-only SQLite connections. A snapshot built for another environment causes the request to fail closed.

To rehearse loss of collection, stop polling for longer than the configured stale interval. Keep the dashboard, alert evaluator and retention schedule running. Check that activity becomes unknown and the collection alert opens. Resume the same source and checkpoint, rerun the projector, and check the healthy source advances and the collection incident resolves. Expired Railway history leaves a gap. Recovery cannot reconstruct missing provider logs. To turn off collection permanently, stop the poller and projector, remove the reader credential and erase the private pilot files before their retention limit. To disable producer spans use the producer controls in [the collector and emitter documentation](OBSERVABILITY-COLLECTION.md).

## Alerts and recovery

If the snapshot generation time is missing or invalid, the dashboard reports a storage outage and the evaluator raises a collection breach. Recording health stays unknown until a valid snapshot is available. The evaluator reads stored observations and supports two groups. Collection health covers the bot, meeting, catalog and connectors plus snapshot freshness in one environment. Recording health counts observed interruptions or errors among started recordings within one traffic class. It needs a fresh bot and snapshot plus the configured minimum started count. Empty or stale cohorts leave an existing recording incident open. If unresolved attempts could still put the cohort over the threshold, recovery waits for new evidence.

For a local rehearsal use the sample values below. These thresholds are fixture inputs. William must choose thresholds and an approved destination for any operational environment.

```sh
python3 scripts/telemetry/alerts.py --environment local --traffic synthetic \
  --db "$pilot_dir/raw.sqlite" --snapshot "$pilot_dir/recordings.sqlite" \
  --state "$pilot_dir/incidents.sqlite" --owner William \
  --dashboard-url http://127.0.0.1:8090 --window-minutes 60 \
  --min-started 3 --failure-count 1 --max-age-seconds 300
```

The default prints the two conditions and makes no network call. To deliver real alerts, provision an approved Discord webhook through the private `RECORDING_ALERT_WEBHOOK` environment variable and add `--send`. Each message contains environment, traffic, condition, owner and dashboard/runbook links. Mentions are disabled. Use `--silence-until` with an offset-aware timestamp to suppress transitions during planned work. On expiry, evaluation uses the current observations.

The evaluator requests delivery confirmation from Discord and requires a message ID, the configured webhook ID, and the sent alert text before it records a breach or recovery. An empty or malformed response leaves the transition eligible for retry. The first acknowledged breach opens an incident. A repeated breach is suppressed. When evaluators overlap, a delayed observation cannot reverse a newer one for the same incident. A healthy observation resolves it once. A failed webhook call exits nonzero and leaves the transition eligible for retry. A lost response or a crash after remote acceptance and before the local commit can repeat a message. Monitor evaluator process failures independently. All material here is safe to exercise using the test receiver injected by the offline test suite.

## Access, retention and rollout decisions

Limit read access to raw and projected SQLite files, temporary copies and backups to the pilot operator. Direct filesystem access bypasses dashboard roles. Keep the host, volume and backups under the same environment boundary. Run both expiration commands at least daily, even when polling and projection are paused or the raw store is offline. The snapshot prune removes expired rows without advancing its last observation time.

```sh
python3 scripts/telemetry/collect.py prune --environment local --db "$pilot_dir/raw.sqlite"
python3 scripts/telemetry/project.py --prune --environment local --snapshot "$pilot_dir/recordings.sqlite"
```

Each job removes rows older than 29 days. Daily pruning keeps the maximum age at 30 days. The dashboard also limits every observation window to 29 days by its own clock. Remove offline volumes and backups before their oldest trace reaches 30 days. A longer-lived aggregate retention period needs an owner decision.

With the producer disabled and enabled, measure the same synthetic audio workload, output acknowledgments, finalization latency, queue drops, reader lag, database growth, projection wall time and Railway/provider charges. Agree an overhead limit and spend cap with William before enabling a real pilot. No budget, overhead threshold or production rollout has been approved. The staging recording, staging collection interruption and external notification delivery remain deferred. The local replay and HTTP tests exercise the code and its recovery rules.

```sh
python3 -m unittest discover -s scripts/telemetry -p test_dashboard.py
```

### Historical collection coverage

The selected period and its comparison have separate collection coverage checks.
A successful read for every configured bot feed can establish that the collector
observed zero recording events in a period. A bot can record while tracing is
disabled, so the actual recording count and overall completion rate remain
unknown. The overview reports counts and completion rates for observed attempts.
The selected traffic class must be configured on a feed or explicitly observed
on a live feed before the end of the period. Expired provider history, an unread window,
a reported drop or rejected event leaves coverage incomplete. An incomplete
period shows positive counts as observed, and empty counts and completion
rates as unknown. A missing or conflicting output request appears under **Unknown output** when a start, denial or start failure was observed. Its delivery and completion totals are unknown. Denials before capture have their own count. They do not
enter the started or completion denominator. File replays supply individual
observations. Only continuous polling establishes transport coverage for a period. Older databases
and snapshots have no historical coverage evidence until new polls are recorded.
An overlapping poll can uncover a late receipt or a lossy interval after projection.
The dashboard and recovery alert withdraw coverage for the affected period until the
snapshot reflects the new evidence. Lossy intervals remain visible after rebuilding.


A fresh snapshot can still prove a recording failure while one source is down. When new evidence arrives for a projected recording, the evaluator excludes that recording from the breach thresholds until the next projection.
Recovery requires a full recent window of verified bot coverage through the
oldest participating feed’s checkpoint in the snapshot. An unresolved window
keeps the existing incident open. The collection alert recovers once every required service has a live feed and every
participating feed has a recent checkpoint from a poll with zero rejected rows or
reported drops. File imports cannot clear the alert.
