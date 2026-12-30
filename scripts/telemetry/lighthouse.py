"""Project synthetic Misty OTLP receipts into Lighthouse's JSON logs contract."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

from import_otlp import attributes, receipt
from store import LEGACY, SERVICES, UUID, utc, validate

MAX_RECORDS = 256
MAX_BYTES = 512 * 1024
PREFIX = b'{"resourceLogs":[{"scopeLogs":[{"logRecords":['
SUFFIX = b"]}]}]}"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# Intake checks its own clock again at ledger reservation. Leave room for
# transmission and clock skew so one expiring row does not reject its neighbors.
CLOCK_MARGIN = timedelta(seconds=30)


def _source(resource, environment):
    if resource.dropped_attributes_count:
        return None
    try:
        source = attributes(
            item
            for item in resource.attributes
            if item.key
            in {
                "service.name",
                "deployment.environment.name",
                "deployment.id",
                "service.version",
            }
        )
    except ValueError:
        return None
    if (
        source.get("service.name") not in SERVICES
        or source.get("deployment.environment.name") != environment
    ):
        return None
    return source


def _project(record, source, environment, now):
    if record.dropped_attributes_count:
        return None
    service = source["service.name"]
    row = receipt(record)
    if row.get("traffic") != "synthetic" or not validate(row, service, environment):
        return None

    name = row["event_name"]
    when = utc(row["ts"])
    # Drop reports must survive until coverage finalization, even if the
    # original workflow mark would ordinarily expire with the raw tier.
    timeline = (
        row["schema"] == LEGACY or name in ("start", "end") or row["dropped_before"] > 0
    )
    age = now - when
    if (
        not CLOCK_MARGIN - timedelta(seconds=60)
        <= age
        < timedelta(days=7 if timeline else 2) - CLOCK_MARGIN
    ):
        return None
    nanos = ((when - EPOCH) // timedelta(microseconds=1)) * 1000
    if record.time_unix_nano != nanos:
        return None

    if row["schema"] == LEGACY:
        # Same identity as store.insert, independent of arrival time and batch.
        payload = json.dumps(
            row, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        event_id = hashlib.sha256(payload.encode()).hexdigest()
        # Historical bot archives stored the Railway deployment in service.version.
        deployment = source.get(
            "deployment.id", source.get("service.version", "unknown")
        )
        if not isinstance(deployment, str) or not re.fullmatch(
            "unknown|" + UUID + "|[0-9a-f]{40}", deployment
        ):
            return None
    else:
        event_id = row["event_id"]
        deployment = row["deployment"]

    fields = {
        "event_id": event_id,
        "component": service,
        "operation": row.get("operation", "recording"),
        "event_name": name,
        "traffic": "synthetic",
        "deployment": deployment,
        "elapsed_ms": row["elapsed_ms"],
        "dropped_before": row["dropped_before"],
    }
    if name == "capture.started":
        # Only the start knows its UTC date. Later events join by trace ID.
        fields["support_ref"] = f"{when:%Y-%m-%d}-{row['trace_id'][-16:]}"
    if "result" in row:
        fields["outcome"] = row["result"]
    for key in ("parent_span_id", "link_trace_id", "link_span_id"):
        if key in row:
            fields[key] = row[key]
    log = {
        "timeUnixNano": str(nanos),
        "traceId": row["trace_id"],
        "spanId": row["span_id"],
        "attributes": [
            {
                "key": key,
                "value": {"intValue": str(value)}
                if isinstance(value, int)
                else {"stringValue": value},
            }
            for key, value in fields.items()
        ],
    }
    return json.dumps(log, separators=(",", ":")).encode()


def project(batch, environment, now) -> tuple[list[bytes], int]:
    """Return uncompressed POST bodies and the number of filtered log records."""
    if environment not in ("local", "staging") or now.utcoffset() != timedelta(0):
        raise ValueError("expected a local or staging source and a UTC clock")
    bodies, pending = [], []
    filtered = 0
    overhead = len(PREFIX) + len(SUFFIX)
    size = overhead
    for group in batch.resource_logs:
        source = _source(group.resource, environment)
        for scope in group.scope_logs:
            if (
                not source
                or scope.scope.name != "misty"
                or scope.scope.dropped_attributes_count
            ):
                filtered += len(scope.log_records)
                continue
            for record in scope.log_records:
                try:
                    log = _project(record, source, environment, now)
                except ValueError:
                    log = None
                if log is None or overhead + len(log) > MAX_BYTES:
                    filtered += 1
                    continue
                if pending and (
                    len(pending) == MAX_RECORDS or size + 1 + len(log) > MAX_BYTES
                ):
                    bodies.append(PREFIX + b",".join(pending) + SUFFIX)
                    pending = []
                    size = overhead
                size += len(log) + int(bool(pending))
                pending.append(log)
    if pending:
        bodies.append(PREFIX + b",".join(pending) + SUFFIX)
    return bodies, filtered
