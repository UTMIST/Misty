"""Replay a private OTel Collector file export into the workflow reports."""

import argparse
import base64
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collect import ReadFailure, transport_object
from google.protobuf.json_format import ParseDict, ParseError
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from store import (
    ENVIRONMENTS,
    SERVICES,
    connect,
    insert,
    iso,
    prune,
    retained_since,
    utc,
    validate,
)

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def attributes(items):
    values = {}
    for item in items:
        kind = item.value.WhichOneof("value")
        if item.key in values or kind not in ("string_value", "int_value"):
            raise ValueError("invalid receipt attribute")
        values[item.key] = getattr(item.value, kind)
    return values


def receipt(record):
    if record.dropped_attributes_count:
        raise ValueError("incomplete receipt attributes")
    row = attributes(record.attributes)
    if {"trace_id", "span_id", "measures"} & row.keys():
        raise ValueError("duplicated OTLP identity or measures")
    row.update(trace_id=record.trace_id.hex(), span_id=record.span_id.hex())
    measures = {
        k.removeprefix("misty.measure."): row.pop(k)
        for k in list(row)
        if k.startswith("misty.measure.")
    }
    if measures:
        row["measures"] = measures
    if record.body.string_value != row.get("event_name") or (
        record.event_name and record.event_name != row.get("event_name")
    ):
        raise ValueError("conflicting observation")
    return row


def receipt_time(record, row):
    # The SDK timestamp and workflow clock identify the same observation.
    # observed_time_unix_nano can legitimately reflect a later collection.
    when = utc(row["ts"])
    # datetime silently truncates both clock and offset beyond six digits.
    if any(tail.strip("0") for tail in re.findall(r"[.,][0-9]{6}([0-9]+)", row["ts"])):
        raise ValueError("receipt timestamp exceeds microsecond precision")
    if record.time_unix_nano != ((when - EPOCH) // timedelta(microseconds=1)) * 1000:
        raise ValueError("conflicting receipt time")
    return when


def replay(db, path, environment, now):
    counts = Counter()
    prune(db, now)
    with path.open("rb") as source, db:
        db.execute("begin immediate")
        floor = retained_since(db, now)
        while line := source.readline(8 * 1024 * 1024 + 1):
            if len(line) > 8 * 1024 * 1024 or not line.endswith(b"\n"):
                raise ValueError("incomplete or oversized OTLP batch")
            data = json.loads(line, object_pairs_hook=transport_object)
            # OTLP JSON uses hexadecimal identifiers. Protobuf JSON parsers
            # expect base64 for bytes, including otherwise-valid hex strings.
            for group in data.get("resourceLogs", []):
                for scope in group.get("scopeLogs", []):
                    if scope.get("scope", {}).get("name") != "misty":
                        continue
                    for item in scope.get("logRecords", []):
                        for key, width in (("traceId", 32), ("spanId", 16)):
                            value = item.get(key)
                            if not isinstance(value, str) or not re.fullmatch(
                                f"[0-9a-fA-F]{{{width}}}", value
                            ):
                                raise ValueError("invalid OTLP identifier")
                            item[key] = base64.b64encode(bytes.fromhex(value)).decode(
                                "ascii"
                            )
            batch = ParseDict(data, ExportLogsServiceRequest())
            for group in batch.resource_logs:
                res = attributes(
                    a
                    for a in group.resource.attributes
                    if a.key in {"service.name", "deployment.environment.name"}
                )
                service = res.get("service.name")
                if (
                    group.resource.dropped_attributes_count
                    or service not in SERVICES
                    or res.get("deployment.environment.name") != environment
                ):
                    raise ValueError("unexpected OTLP source")
                for scope in group.scope_logs:
                    if scope.scope.name != "misty":
                        continue
                    if scope.scope.dropped_attributes_count:
                        raise ValueError("incomplete receipt scope")
                    for record in scope.log_records:
                        row = receipt(record)
                        if (
                            not validate(row, service, environment)
                            or "traffic" not in row
                        ):
                            raise ValueError("invalid Misty receipt")
                        when = receipt_time(record, row)
                        if when > now + timedelta(seconds=60):
                            raise ValueError("receipt clock ahead of reader")
                        if when < floor:
                            counts["expired"] += 1
                            continue
                        state, _ = insert(db, row, service, row["traffic"], iso(now))
                        if state == "rejected":
                            raise ValueError("conflicting receipt identity")
                        counts[state] += 1
    # OTLP batches prove receipt of individual observations only. Never advance a
    # source watermark or certify complete coverage for an unobserved interval.
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    db = connect(args.db, args.environment)
    try:
        for file in args.files:
            print(dict(replay(db, file, args.environment, datetime.now(timezone.utc))))
    except (
        ValueError,
        TypeError,
        AttributeError,
        RecursionError,
        ReadFailure,
        ParseError,
        OSError,
    ):
        parser.exit(
            1,
            "Invalid or unavailable OTLP archive. The current file was rolled back.\n",
        )
    finally:
        db.close()
