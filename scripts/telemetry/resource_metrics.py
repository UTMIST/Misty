"""Import operator-exported Railway samples into one private collector database."""

import argparse
import csv
from contextlib import closing
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import sqlite3

from store import ENVIRONMENTS, SERVICES, connect, retained_since, sample_timestamp, utc

FIELDS = [
    "environment",
    "service",
    "observed_at",
    "cpu_cores",
    "memory_bytes",
    "deployed_at",
]
SCHEMA = """CREATE TABLE IF NOT EXISTS railway_samples(
    service TEXT NOT NULL, observed_at TEXT NOT NULL, cpu_cores REAL NOT NULL,
    memory_bytes INTEGER NOT NULL, deployed_at TEXT, PRIMARY KEY(service,observed_at))"""


def import_samples(db, env, stream, now):
    return _import_streams(db, env, [stream], now, rebuild=False)


def _import_streams(db, env, streams, now, *, rebuild):
    stored_env = db.execute("select value from meta where key='environment'").fetchone()
    if not stored_env or stored_env[0] != env:
        raise ValueError("collector environment differs")
    with db:
        if not db.in_transaction:
            db.execute("begin immediate")
        oldest = retained_since(db, now, resources=True, advance=True)
        db.execute(SCHEMA)
        if rebuild:
            db.execute("delete from railway_samples")
        else:
            db.execute(
                "delete from railway_samples where rtrim(observed_at,'Z') < ?",
                (sample_timestamp(oldest).removesuffix("Z"),),
            )
        count = sum(
            _read_csv(db, env, stream, oldest, now, rebuild) for stream in streams
        )
        if rebuild and not count:
            raise ValueError("no retained samples to rebuild")
    return count


def resource_time(value):
    stamp = utc(value)
    # datetime.fromisoformat silently discards digits after the sixth.
    if any(tail.strip("0") for tail in re.findall(r"[.,][0-9]{6}([0-9]+)", value)):
        raise ValueError("resource timestamp exceeds microsecond precision")
    return stamp


def _read_csv(db, env, stream, oldest, now, rebuild):
    rows = csv.DictReader(stream, strict=True)
    if rows.fieldnames != FIELDS:
        raise ValueError("invalid CSV header")
    count = 0
    for line, row in enumerate(rows, 1):
        if line > 10000:
            raise ValueError("maximum 10000 samples per CSV")
        if set(row) != set(FIELDS) or any(v is None for v in row.values()):
            raise ValueError("invalid CSV row")
        service = row["service"]
        stamp = resource_time(row["observed_at"])
        deploy = resource_time(row["deployed_at"]) if row["deployed_at"] else None
        cpu = float(row["cpu_cores"])
        if not re.fullmatch(r"[0-9]{1,19}", row["memory_bytes"]):
            raise ValueError("invalid memory byte count")
        memory = int(row["memory_bytes"])
        if (
            row["environment"] != env
            or service not in SERVICES
            or stamp > now
            or (deploy and deploy > stamp)
            or not math.isfinite(cpu)
            or cpu < 0
            or memory >= 2**63
        ):
            raise ValueError("invalid resource sample")
        if stamp < oldest:
            if rebuild:
                continue
            raise ValueError("resource sample outside retention")
        count += 1
        values = (
            service,
            sample_timestamp(stamp),
            cpu,
            memory,
            sample_timestamp(deploy) if deploy else None,
        )
        previous = db.execute(
            "select cpu_cores,memory_bytes,nullif(deployed_at,'') from railway_samples where service=? and observed_at=?",
            values[:2],
        ).fetchone()
        if previous and tuple(previous) != values[2:]:
            raise ValueError(
                "conflicting sample for the same service and observation time"
            )
        db.execute("insert or ignore into railway_samples values(?,?,?,?,?)", values)
    return count


def csv_streams(paths):
    for path in paths:
        if path.stat().st_size > 2_000_000:
            raise ValueError("maximum CSV size is 2 MB")
        with path.open(encoding="utf-8", newline="") as stream:
            yield stream


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    parser.add_argument("environment", choices=ENVIRONMENTS)
    parser.add_argument("csv_file", type=Path, nargs="+")
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="replace resource samples from the complete set of original CSVs",
    )
    args = parser.parse_args()
    try:
        with closing(connect(args.db, args.environment, existing=True)) as db:
            count = _import_streams(
                db,
                args.environment,
                csv_streams(args.csv_file),
                datetime.now(timezone.utc),
                rebuild=args.rebuild,
            )
    except (ValueError, csv.Error, OSError, sqlite3.Error):
        parser.exit(
            2,
            "Expected a matching collector database and valid resource samples. No samples imported.\n",
        )
    print(f"Validated {count} samples.")


if __name__ == "__main__":
    main()
