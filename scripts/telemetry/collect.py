"""Import or poll one trusted service. Never print provider bodies or credentials."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from source_store import observe_sequence, record_window
from store import (
    ENVIRONMENTS,
    LEGACY,
    RETENTION,
    SERVICES,
    SHARED,
    TRAFFIC,
    UUID,
    bind,
    connect,
    insert,
    iso,
    prune,
    first_event_time,
    retained_since,
    utc,
    validate,
)

LIMIT = 200
MAX_BYTES = 8 * 1024 * 1024
QUERY = """query PilotLogs($env:String!,$filter:String!,$start:String!,$end:String!,$limit:Int!){
 environmentLogs(environmentId:$env,filter:$filter,anchorDate:$end,beforeDate:$start,
                 beforeLimit:$limit,afterLimit:0){
 timestamp message attributes {key value} tags {serviceId environmentId deploymentId}
 }}"""


class ReadFailure(Exception):
    """Only fixed error codes may reach the store or stderr."""


class InvalidAttributes(ValueError):
    """A row identifies itself as telemetry but its attributes cannot be decoded."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def transport_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ReadFailure("read_failed")
    return obj


def railway_rows(args, start, end):
    token = os.getenv("RAILWAY_VIEWER_TOKEN")
    if not token:
        raise ReadFailure("read_failed")
    body = json.dumps(
        {
            "query": QUERY,
            "variables": {
                "env": args.environment_id,
                "filter": "@service:" + args.service_id,
                "start": iso(start),
                "end": iso(end),
                "limit": LIMIT,
            },
        }
    ).encode()
    request = Request(
        "https://backboard.railway.com/graphql/v2",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
        },
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            if response.status != 200:
                raise ReadFailure("read_failed")
            length = response.headers.get("Content-Length")
            data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ReadFailure("saturated")
        # HTTPResponse.read(limit) can return early at EOF without raising.
        if length is not None and (
            not re.fullmatch(r"[0-9]+", length) or len(data) != int(length)
        ):
            raise ReadFailure("read_failed")
        document = json.loads(data, object_pairs_hook=transport_object)
        if document.get("errors"):
            raise ReadFailure("read_failed")
        rows = document["data"]["environmentLogs"]
        if not isinstance(rows, list):
            raise ReadFailure("read_failed")
        if len(rows) >= LIMIT:
            raise ReadFailure("saturated")
        for row in rows:
            # A missing selected field can conceal the entire event. Retry this
            # window before treating the row as an ordinary application log.
            attributes = row["attributes"]
            if not isinstance(row["message"], str) or not isinstance(attributes, list):
                raise ReadFailure("read_failed")
            if any(
                not isinstance(attr, dict)
                or not isinstance(attr.get("key"), str)
                or "value" not in attr
                for attr in attributes
            ):
                raise ReadFailure("read_failed")
            tags = row["tags"]
            if (
                tags["serviceId"] != args.service_id
                or tags["environmentId"] != args.environment_id
            ):
                raise ReadFailure("read_failed")
        return rows
    except (
        HTTPException,
        KeyError,
        RecursionError,
        ValueError,
        TypeError,
        AttributeError,
        TimeoutError,
        OSError,
        URLError,
    ) as exc:
        raise ReadFailure("read_failed") from exc


def imported(path):
    total = 0
    with path.open("rb") as source:
        while line := source.readline(64 * 1024 + 1):
            total += len(line)
            if len(line) > 64 * 1024 or total > MAX_BYTES:
                raise ReadFailure("saturated")
            try:
                yield json.loads(line, object_pairs_hook=transport_object)
            except (ValueError, RecursionError) as exc:
                # Broken transport window could be a truncated response. Retry it intact.
                raise ReadFailure("read_failed") from exc


def unpack(row):
    """Railway can return JSON as a message or parse it into log attributes."""
    duplicate_fields = False
    damaged_event = False

    def object_fields(pairs):
        nonlocal duplicate_fields
        obj = dict(pairs)
        duplicate_fields |= len(pairs) != len(obj)
        return obj

    message_event = None
    message = row.get("message")
    if isinstance(message, dict) and "schema" in message:
        raise InvalidAttributes
    if isinstance(message, str) and message.lstrip().startswith("{"):
        try:
            record = json.loads(message, object_pairs_hook=object_fields)
        except (ValueError, RecursionError):
            record = None
            damaged_event = bool(re.search(r'"schema"\s*:\s*"misty\.', message))
        if isinstance(record, dict) and "schema" in record:
            if duplicate_fields:
                raise InvalidAttributes
            message_event = record
    attributes = row.get("attributes", [])
    if isinstance(attributes, dict) and (
        "schema" in attributes or attributes.get("key") == "schema"
    ):
        raise InvalidAttributes
    attrs = {}
    if not isinstance(attributes, list) or not any(
        isinstance(a, dict) and a.get("key") == "schema" for a in attributes
    ):
        if damaged_event:
            raise InvalidAttributes
        return message_event
    for a in attributes:
        if (
            not isinstance(a, dict)
            or not isinstance(a.get("key"), str)
            or a["key"] in attrs
        ):
            raise InvalidAttributes
        k, v = a["key"], a.get("value")
        if k in ("elapsed_ms", "dropped_before", "sequence", "measures") and isinstance(
            v, str
        ):
            try:
                duplicate_fields = False
                v = json.loads(v, object_pairs_hook=object_fields)
                if duplicate_fields:
                    raise InvalidAttributes
            except (ValueError, RecursionError):
                raise InvalidAttributes from None
        attrs[k] = v
    if message_event is not None:
        # Railway may mirror only some fields. Compare JSON values so a
        # boolean cannot masquerade as an integer, including inside measures.
        for key, value in attrs.items():
            if key not in message_event or json.dumps(
                value, sort_keys=True
            ) != json.dumps(message_event[key], sort_keys=True):
                raise InvalidAttributes
        return message_event
    return attrs


def pull(db, args, now):
    prune(db, now)
    observed = iso(now)
    source_id = args.service_id if args.command == "railway" else ""
    legacy_traffic = args.traffic if args.service == "discord-bot" else None
    counts = Counter()
    drops = 0
    reported_loss = False
    last = None
    try:
        end = utc(args.until) if args.until else now - timedelta(seconds=5)
        if end > now or end < now - RETENTION:
            raise ValueError("poll end must be within retention and in the past")
        floor = (
            max(utc(args.available_since), now - RETENTION)
            if args.available_since
            else now - RETENTION
        )
        if floor > end:
            raise ValueError("available-since exceeds window")
        if args.command == "railway":
            if not re.fullmatch(UUID, source_id) or not re.fullmatch(
                UUID, args.environment_id
            ):
                raise ValueError("invalid Railway source")
            # Remember where coverage was supposed to begin even if the first
            # provider call fails. A later retry must not slide past an unread page.
            with db:
                bind(db, "railway_environment", args.environment_id)
                bound = db.execute(
                    "select service,legacy_traffic from sources where source_id=?",
                    (source_id,),
                ).fetchone()
                if bound and (
                    bound[0] != args.service or bound[1] not in (None, legacy_traffic)
                ):
                    raise ValueError("source binding mismatch")
                db.execute(
                    """insert into sources(service,source_id,first_start,legacy_traffic) values(?,?,?,?)
                       on conflict(service,source_id) do update set first_start=coalesce(sources.first_start,excluded.first_start),
                         legacy_traffic=coalesce(sources.legacy_traffic,excluded.legacy_traffic)
                       where sources.first_start is null or (sources.legacy_traffic is null and excluded.legacy_traffic is not null)""",
                    (
                        args.service,
                        source_id,
                        iso(end - timedelta(seconds=args.window_seconds)),
                        legacy_traffic,
                    ),
                )
        else:
            db.execute("begin immediate")
            db.execute(
                "insert into sources(service,source_id) values(?,?) on conflict(service,source_id) do nothing",
                (args.service, source_id),
            )
        last, first = db.execute(
            "select checkpoint,first_start from sources where service=? and source_id=?",
            (args.service, source_id),
        ).fetchone()
        prior = utc(last) if last else None
        gap = prior is not None and prior < floor
        if args.command == "railway":
            covered_from = prior or utc(first)
            gap = covered_from < floor
            end = min(
                end, max(covered_from, floor) + timedelta(seconds=args.window_seconds)
            )
            start = covered_from - timedelta(seconds=args.overlap_seconds)
        else:
            start = now - RETENTION
        start = max(start, floor)
        if args.command == "railway":
            # Match the millisecond boundaries actually sent to Railway.
            start = utc(iso(start))
            end = utc(iso(end))
        if start > end:
            raise ValueError("end precedes the start of this source")
        if args.command == "railway" and prior and end < prior:
            raise ValueError("a live poll cannot rewind its checkpoint")
        records = (
            railway_rows(args, start, end)
            if args.command == "railway"
            else imported(args.input)
        )
        update_observation = True
        update_health = True
        if args.command == "railway":
            # Railway I/O is complete. Serialize only the local commit so a slow
            # physical feed cannot hold the database write lock across its read.
            db.execute("begin immediate")
            current, health_at, failed_end = db.execute(
                "select checkpoint,observed_at,last_failed_end from sources where service=? and source_id=?",
                (args.service, source_id),
            ).fetchone()
            prior = utc(current) if current else None
            gap = (prior or utc(first)) < floor
            update_observation = not health_at or observed >= health_at
            # A smaller retry can advance the cursor before it covers the failure.
            update_health = (
                (
                    update_observation
                    or (failed_end is not None and (not prior or end > prior))
                )
                and (not prior or end >= prior)
                and (not failed_end or iso(end) >= failed_end)
            )
        # Another writer may have pruned the store while this read was in flight.
        retained = retained_since(db, now)
        first_retained_key = first_event_time(retained)
        for row in records:
            if not isinstance(row, dict):
                raise ReadFailure("read_failed")
            try:
                received = utc(row.get("timestamp"))
            except (ValueError, OverflowError) as exc:
                raise ReadFailure("read_failed") from exc
            if not start <= received <= end:
                if args.command == "railway":
                    raise ReadFailure("read_failed")
                continue
            if received < retained:
                counts["expired"] += 1
                continue
            try:
                p = unpack(row)
            except InvalidAttributes:
                counts["rejected"] += 1
                continue
            if p and "schema" in p and p["schema"] not in (SHARED, LEGACY):
                counts["rejected"] += 1
                continue
            if not p or "schema" not in p:
                counts["ignored"] += 1
                continue
            try:
                stamp = utc(p.get("ts"))
                valid = validate(p, args.service, args.environment)
            except (ValueError, TypeError, OverflowError):
                valid = False
            if not valid or not now - RETENTION <= stamp <= now:
                counts["rejected"] += 1
                continue
            if iso(stamp) < first_retained_key:
                # The old event is gone, but its in-window transport receipt
                # still witnesses this physical feed's sequence and drop report.
                status, lost = "expired", 0
            else:
                status, lost = insert(db, p, args.service, args.traffic, iso(received))
            counts[status] += 1
            if (
                source_id
                and status != "rejected"
                and p["schema"] == LEGACY
                and p.get("traffic") in TRAFFIC
            ):
                db.execute(
                    """insert into recording_source_classes values(?,?,?,?)
                       on conflict(source_id,traffic) do update set first_seen=min(first_seen,excluded.first_seen),
                         last_seen=max(last_seen,excluded.last_seen)""",
                    (source_id, p["traffic"], iso(received), iso(received)),
                )
            if (
                source_id
                and status != "rejected"
                and p["schema"] == SHARED
                and "sequence" in p
            ):
                observe_sequence(db, source_id, p, iso(received))
            reported_loss |= p["dropped_before"] > 0
            drops += lost
        window_start = max(iso(start), first_retained_key)
        if args.command == "railway" and window_start <= iso(end):
            record_window(
                db,
                args.service,
                source_id,
                window_start,
                iso(end),
                reported_loss or counts["rejected"] > 0,
            )
        checkpoint = iso(max(prior, end) if prior else end)
        db.execute(
            """update sources set checkpoint=?,last_success=?,
                   last_poll_start=case when ? then ? else last_poll_start end,
                   observed_at=case when ? then ? else observed_at end,
                   last_error=case when ? then ? else last_error end,
                   last_failed_end=case when ? then null else last_failed_end end,
                   gaps=gaps+?,rejected=rejected+?,drops=drops+? where service=? and source_id=?""",
            (
                checkpoint,
                checkpoint,
                update_health and bool(source_id),
                window_start if window_start <= iso(end) else None,
                update_observation,
                observed,
                update_health,
                "window_expired" if gap else None,
                update_health,
                int(gap),
                counts["rejected"],
                drops,
                args.service,
                source_id,
            ),
        )
        db.commit()
    except (OSError, ReadFailure, RecursionError) as exc:
        db.rollback()
        error = str(exc) if isinstance(exc, ReadFailure) else "read_failed"
        failed_end = iso(end) if source_id else None
        with db:
            db.execute(
                """insert into sources(service,source_id,observed_at,last_error,last_failed_end) values(?,?,?,?,?)
                       on conflict(service,source_id) do update set
                       observed_at=max(coalesce(sources.observed_at,excluded.observed_at),excluded.observed_at),
                       last_error=case when sources.observed_at>excluded.observed_at and sources.last_failed_end is not null
                                       then sources.last_error else excluded.last_error end,
                       last_failed_end=case when sources.last_failed_end>excluded.last_failed_end
                                            then sources.last_failed_end else excluded.last_failed_end end
                       where (sources.observed_at is null or sources.observed_at<excluded.observed_at
                           or (excluded.last_failed_end>coalesce(sources.checkpoint,'')
                               and excluded.last_failed_end>coalesce(sources.last_failed_end,''))
                           or (sources.observed_at=excluded.observed_at and
                               (sources.last_failed_end is null or sources.last_failed_end<=excluded.last_failed_end)))
                       and (sources.checkpoint is ? or sources.checkpoint<excluded.last_failed_end)""",
                (args.service, source_id, observed, error, failed_end, last),
            )
        raise ReadFailure(error) from None
    finally:
        if db.in_transaction:
            db.rollback()
    return dict(counts, checkpoint=checkpoint, drops=drops, gaps=int(gap))


def status(db, now):
    db.row_factory = sqlite3.Row
    rows = db.execute("select * from sources order by service,source_id").fetchall()
    seen = {r["service"] for r in rows}
    for service in sorted(set(SERVICES) - seen):
        yield {"service": service, "state": "unknown", "age_seconds": None}
    for row in rows:
        age = None
        state = row["last_error"] or "stale"
        if row["last_success"] is not None:
            try:
                age = (now - utc(row["last_success"])).total_seconds()
            except ValueError:
                state = "read_failed"
            else:
                if not row["last_error"] and -60 <= age <= 180:
                    state = "fresh"
        holes = db.execute(
            "select count(*) from sequence_gaps where source_id=?", (row["source_id"],)
        ).fetchone()[0]
        yield dict(
            row,
            age_seconds=max(0, int(age)) if age is not None else None,
            state=state,
            sequence_gaps=holes,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("import", "railway", "prune", "summary", "status"):
        p = commands.add_parser(name)
        p.add_argument("--db", type=Path, required=True)
        p.add_argument("--environment", choices=ENVIRONMENTS, required=True)
        if name in ("prune", "summary", "status"):
            continue
        p.add_argument("--service", choices=SERVICES, required=True)
        p.add_argument(
            "--traffic",
            choices=TRAFFIC,
            required=True,
            help="Trusted legacy recording source traffic class",
        )
        p.add_argument("--until")
        p.add_argument(
            "--available-since", help="Earliest Railway log time retained by the source"
        )
        if name == "import":
            p.add_argument("--input", type=Path, required=True)
        else:
            p.add_argument("--environment-id", required=True)
            p.add_argument("--service-id", required=True)
            p.add_argument("--window-seconds", type=int, default=60)
            p.add_argument("--overlap-seconds", type=int, default=5)
    args = parser.parse_args()
    if args.command == "railway" and (
        not re.fullmatch(UUID, args.environment_id)
        or not re.fullmatch(UUID, args.service_id)
        or not 1 <= args.window_seconds <= 3600
        or not 0 <= args.overlap_seconds <= 300
    ):
        parser.error("invalid source identifiers or window size")
    db = connect(args.db, args.environment)
    try:
        now = datetime.now(timezone.utc)
        if args.command in ("railway", "import"):
            print(json.dumps(pull(db, args, now), sort_keys=True))
        else:
            prune(db, now)
            if args.command == "status":
                for item in status(db, now):
                    print(json.dumps(item, sort_keys=True))
            if args.command == "summary":
                db.row_factory = sqlite3.Row
                for row in db.execute(
                    "select * from summaries order by bucket,service,operation,result,traffic"
                ):
                    print(json.dumps(dict(row), sort_keys=True))
    finally:
        db.close()


if __name__ == "__main__":
    try:
        main()
    except ReadFailure as exc:
        sys.exit(str(exc))
    except (ValueError, OSError, sqlite3.Error) as exc:
        # Even parser exceptions can contain a raw payload or transport URL.
        sys.exit(
            "invalid collector configuration or storage unavailable ("
            + type(exc).__name__
            + ")"
        )
