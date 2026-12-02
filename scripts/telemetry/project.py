"""Build an environment-scoped, read-only UI snapshot from the local collector."""

import argparse
import fcntl
import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from urllib.parse import quote

from store import (
    RETENTION,
    StoreMismatch,
    check_collector,
    first_event_time,
    sample_timestamp,
    utc,
)

ENVIRONMENTS = ("local", "staging", "production")
TRAFFIC = ("synthetic", "member", "background")
# An independently installed workflow supplies its projection and HTTP view.
FEATURES = tuple(
    name
    for name in ("recording", "health")
    if Path(__file__).with_name(name + "_projection.py").is_file()
)


def iso(dt):
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def parsed(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("UTC offset required")
    return dt


def stored_time(value, field):
    try:
        return utc(value)
    except ValueError as exc:
        raise sqlite3.DatabaseError(f"invalid {field}") from exc


def snapshot_generated_at(db):
    row = db.execute("select value from meta where key='generated'").fetchone()
    return stored_time(row[0] if row else None, "snapshot generation time")


def readonly(path, environment, *, kind=None):
    db = sqlite3.connect(
        "file:" + quote(str(Path(path).resolve())) + "?mode=ro", uri=True
    )
    db.row_factory = sqlite3.Row
    try:
        db.execute("pragma query_only=on")
        db.execute("begin")
        if kind == "collector":
            check_collector(db, environment)
            return db
        row = db.execute("select value from meta where key='environment'").fetchone()
        if not row or row[0] != environment:
            raise StoreMismatch("environment mismatch")
        if kind == "snapshot":
            tables = {
                r[0].lower()
                for r in db.execute("select name from sqlite_master where type='table'")
            }
            meta = dict(
                db.execute(
                    "select key,value from meta where key in ('storage_kind','generated')"
                )
            )
            # Older snapshots have no type marker but always contain the
            # aggregate tables for at least one installed workflow.
            if "storage_kind" in meta:
                recognized = meta["storage_kind"] == "misty.telemetry.snapshot"
            else:
                recognized = {"health_runs", "health_minutes"} <= tables or {
                    "attempts",
                    "spans",
                } <= tables
            if not recognized or tables.intersection(
                {"events", "sources", "summaries"}
            ):
                raise StoreMismatch(
                    "expected a dashboard snapshot without collector tables"
                )
            stored_time(meta.get("generated"), "snapshot generation time")
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def locked_snapshot(output, env):
    directory = output.parent.stat()
    if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise ValueError("snapshot directory must be owner-only")
    fd = os.open(str(output) + ".lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if output.is_symlink():
            raise ValueError("snapshot path must be a regular file")
        existing = output.exists()
        if existing:
            with closing(readonly(output, env, kind="snapshot")):
                pass
        yield existing


def build(source, output, env, now=None):
    output = Path(output)
    if output.exists() and Path(source).samefile(output):
        raise ValueError("source and snapshot must be different files")
    with locked_snapshot(output, env) as existing:
        rebuild(source, output, env, now, replace_existing=existing)


def prune_job_ends(db, cutoff, has_openings):
    # Only jobs with multiple terminal observations need secondary rows. Rebase
    # their summary on the first surviving receipt, exactly as a raw rebuild does.
    jobs = db.execute(
        """select id,operation,started from health_jobs where ts<? and exists
           (select 1 from health_job_ends where job=health_jobs.id and ts>=?)""",
        (cutoff, cutoff),
    ).fetchall()
    for job, op, started in jobs:
        receipt, ts, result, measures, owner, start_owner = db.execute(
            """select receipt,ts,result,measures,refresh_group,start_group from health_job_ends
               where job=? and ts>=? order by ts,receipt limit 1""",
            (job, cutoff),
        ).fetchone()
        conflict, measures_conflict, lineage = db.execute(
            """select min(case when result!=? then ts end), min(case when measures!=? then ts end),
                      min(case when refresh_group is not ? then ts end)
               from health_job_ends where job=? and ts>=?""",
            (result, measures, owner, job, cutoff),
        ).fetchone()
        if (
            op == "catalog.freshness"
            and started
            and started >= cutoff
            and start_owner != owner
            and not (
                has_openings
                and db.execute(
                    "select 1 from health_run_starts where run=? limit 1", (job,)
                ).fetchone()
            )
        ):
            disagreement = max(started, ts)
            lineage = min(lineage or disagreement, disagreement)
        db.execute(
            """update health_jobs set ts=?,result=?,measures=?,refresh_group=?,conflict_at=?,
               measures_conflict_at=?,lineage_conflict_at=? where id=?""",
            (ts, result, measures, owner, conflict, measures_conflict, lineage, job),
        )
        # A clock reversal can leave the run's start in retention while its
        # first terminal expires. Match the interval used by the catalog view.
        db.execute("update health_runs set ended=? where id=?", (ts, job))
        db.execute("delete from health_job_ends where receipt=?", (receipt,))
    db.execute("delete from health_job_ends where ts<?", (cutoff,))


def prune_snapshot(output, env, now=None):
    output = Path(output)
    oldest = (now or datetime.now(timezone.utc)) - RETENTION
    cutoff = first_event_time(oldest)
    # Independently scheduled during collection and projection outages. Leave
    # the generation time untouched: expiration does not restore freshness.
    with (
        locked_snapshot(output, env),
        closing(
            sqlite3.connect(
                "file:" + quote(str(output.resolve())) + "?mode=rw",
                uri=True,
                timeout=10,
            )
        ) as db,
    ):
        db.execute("pragma secure_delete=on")
        tables = {
            r[0]
            for r in db.execute("select name from sqlite_master where type='table'")
        }
        if "health_runs" in tables and "health_reversed_observations" not in tables:
            # Older snapshots discarded individual timings. Flag these starts
            # before rebasing catalog job ends changes their interval.
            db.execute(
                """update health_runs set sealed=-2, result=case when ended<? then 'unknown' else result end
                   where started>=? and (ended<? or admitted_at<?)""",
                (cutoff, cutoff, cutoff, cutoff),
            )
        if "health_job_ends" in tables:
            prune_job_ends(db, cutoff, "health_run_starts" in tables)
        elif (
            "health_jobs" in tables
            and db.execute(
                "select 1 from health_jobs where ts<? limit 1", (cutoff,)
            ).fetchone()
        ):
            # Earlier projectors did not keep subsequent receipts. After expiring
            # a job's first end we cannot certify the surviving catalog history.
            db.execute("delete from meta where key='health_freshness_ownership'")
        if "health_run_starts" in tables:
            db.execute("delete from health_run_starts where ts<?", (cutoff,))
            for table in ("health_jobs", "health_runs"):
                db.execute(
                    f"""update {table} set started=(select min(ts) from health_run_starts where run={table}.id)
                               where started<? and exists(select 1 from health_run_starts where run={table}.id)""",
                    (cutoff,),
                )
        # An older snapshot can contain data for a workflow no longer installed.
        # Expire its rows even when its projection and the raw store are absent.
        for table, stamp in (
            ("recording_windows", "end"),
            ("recording_cursor", "ts"),
            ("recording_classes", "last_seen"),
            ("attempts", "cohort"),
            ("spans", "start"),
            ("health_runs", "started"),
            ("health_minutes", "minute"),
            ("health_jobs", "ts"),
            ("health_source_windows", "end"),
            ("health_marks", "ts"),
            ("health_reversed_observations", "ts"),
            ("health_resources", "observed_at"),
        ):
            if table in tables:
                bound = cutoff
                if table == "health_resources":
                    stamp = "rtrim(observed_at,'Z')"
                    bound = sample_timestamp(oldest).removesuffix("Z")
                db.execute(f"delete from {table} where {stamp} < ?", (bound,))
        if "started" in {
            row[1] for row in db.execute("pragma table_info(health_jobs)")
        }:
            # A retained terminal can outlive the receipt that dated its read.
            db.execute("update health_jobs set started=null where started<?", (cutoff,))
        if "health_reversed_observations" in tables:
            db.execute(
                "delete from health_reversed_observations where run not in (select id from health_runs)"
            )
        if "health_source_windows" in tables:
            db.execute(
                "update health_source_windows set start=? where start<?",
                (cutoff, cutoff),
            )
        if "recording_classes" in tables:
            db.execute(
                "update recording_classes set first_seen=? where first_seen<?",
                (cutoff, cutoff),
            )
        if "recording_windows" in tables:
            db.execute(
                "update recording_windows set start=? where start<?", (cutoff, cutoff)
            )
        db.commit()


def rebuild(source, output, env, now, *, replace_existing):
    if Path(source).resolve() == Path(output).resolve():
        raise ValueError("source and snapshot must be different files")
    now = now or datetime.now(timezone.utc)
    cutoff = first_event_time(now - RETENTION)
    with ExitStack() as cleanup:
        raw = cleanup.enter_context(closing(sqlite3.connect("")))
        raw.row_factory = sqlite3.Row
        with closing(readonly(source, env, kind="collector")) as source_db:
            source_db.backup(raw)
        fd, temporary = tempfile.mkstemp(
            dir=Path(output).parent, prefix=".telemetry-snapshot-"
        )
        cleanup.callback(Path(temporary).unlink, missing_ok=True)
        os.close(fd)
        with closing(sqlite3.connect(temporary)) as snap:
            snap.execute("create table meta(key text primary key,value text)")
            snap.executemany(
                "insert into meta values (?,?)",
                [
                    ("environment", env),
                    ("generated", iso(now)),
                    ("storage_kind", "misty.telemetry.snapshot"),
                ],
            )
            for feature in FEATURES:
                projection = import_module(feature + "_projection")
                if feature == "health":
                    projection.materialize(
                        raw,
                        snap,
                        cutoff,
                        resource_cutoff=sample_timestamp(now - RETENTION),
                    )
                else:
                    projection.materialize(raw, snap, cutoff)
            snap.commit()
        if replace_existing:
            os.replace(temporary, output)
        else:
            # A collector can create the destination during projection without
            # taking the dashboard lock. Publish a first snapshot exclusively.
            os.link(temporary, output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    choice = p.add_mutually_exclusive_group(required=True)
    choice.add_argument("--db", help="build from the private collector store")
    choice.add_argument(
        "--prune",
        action="store_true",
        help="expire old snapshot rows even when collection is offline",
    )
    p.add_argument("--snapshot", required=True)
    p.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    a = p.parse_args()
    if a.prune:
        prune_snapshot(a.snapshot, a.environment)
    else:
        build(a.db, a.snapshot, a.environment)
