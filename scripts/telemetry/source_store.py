"""Persistent source identities and certified Railway read windows."""

SOURCES_SCHEMA = """create table if not exists sources(
 service text not null, source_id text not null default '', first_start text, legacy_traffic text,
 checkpoint text,observed_at text,last_success text,last_error text,last_poll_start text,last_failed_end text,
 gaps integer not null default 0,rejected integer not null default 0,drops integer not null default 0,
 primary key(service,source_id)
)"""


def configure_sources(db):
    columns = {r[1] for r in db.execute("pragma table_info(sources)")}
    legacy = columns and "source_id" not in columns
    if legacy:
        db.execute("alter table sources rename to sources_v1")
    db.execute(SOURCES_SCHEMA)
    if columns and not legacy and "legacy_traffic" not in columns:
        db.execute("alter table sources add column legacy_traffic text")
    if columns and not legacy and "last_poll_start" not in columns:
        db.execute("alter table sources add column last_poll_start text")
    if columns and not legacy and "last_failed_end" not in columns:
        db.execute("alter table sources add column last_failed_end text")
    db.execute("""create table if not exists source_windows(
        service text not null, source_id text not null, partial integer not null,
        start text not null, end text not null, primary key(service,source_id,partial,end)
    ) without rowid""")
    db.execute("create index if not exists source_window_expiry on source_windows(end)")
    db.execute(
        "create unique index if not exists railway_source_id on sources(source_id) where source_id!=''"
    )
    db.execute(
        "create index if not exists source_window_start on source_windows(start)"
    )
    # A shared emitter assigns a process-wide sequence before writing. Keep
    # two endpoints and unresolved interior holes, independent of traffic class.
    if not db.execute("pragma table_info(sequence_bounds)").fetchone():
        # Older clean windows certify the transport read only. The physical
        # sequence stream cannot be reconstructed from deduplicated events.
        db.execute("delete from source_windows where partial=0")
    db.execute("""create table if not exists sequence_bounds(
        source_id text, process_id text, boot text, low integer, high integer,
        low_at text, high_at text, last_seen text,
        primary key(source_id,process_id,boot)
    ) without rowid""")
    db.execute("""create table if not exists sequence_gaps(
        source_id text, process_id text, boot text, low integer, high integer,
        low_at text, high_at text, primary key(source_id,process_id,boot,low)
    ) without rowid""")
    db.execute("""create view if not exists sequence_gap_windows as
        select source_id,min(low_at,high_at) start,max(low_at,high_at) end from sequence_gaps""")
    # A snapshot built before a hole opened can outlive its repair. Preserve
    # the affected interval until its counts have been projected again.
    db.execute("""create table if not exists sequence_repairs(
        revision integer primary key autoincrement, start text not null, end text not null)""")
    db.execute(
        "create index if not exists sequence_repair_expiry on sequence_repairs(end)"
    )
    db.execute(
        "create index if not exists sequence_gap_expiry on sequence_gaps(max(low_at,high_at))"
    )
    if legacy:
        # Prior releases stored one cursor per logical service. Assign it once
        # to the previously bound Railway service, or to the local import feed.
        db.execute("""insert into sources(service,source_id,first_start,checkpoint,observed_at,last_success,last_error,gaps,rejected,drops)
            select s.service,coalesce(bound.value,''),anchor.value,s.checkpoint,s.observed_at,
                   s.last_success,s.last_error,s.gaps,s.rejected,s.drops from sources_v1 s
            left join meta bound on bound.key='railway_service/'||s.service
            left join meta anchor on anchor.key='railway_start/'||s.service""")
        # A process could stop after binding its first window, before any read.
        db.execute("""insert into sources(service,source_id,first_start)
            select substr(b.key,length('railway_service/')+1),b.value,anchor.value from meta b
            left join meta anchor on anchor.key='railway_start/'||substr(b.key,length('railway_service/')+1)
            where b.key glob 'railway_service/*' on conflict(service,source_id) do nothing""")
        db.execute("drop table sources_v1")
        db.execute(
            "delete from meta where key glob 'railway_service/*' or key glob 'railway_start/*'"
        )


def record_window(db, service, source_id, start, end, partial):
    """Coalesce touching reads. Keep lossy windows independent of good reads."""
    values = dict(
        service=service, source_id=source_id, partial=int(partial), start=start, end=end
    )
    overlap = """from source_windows where service=:service and source_id=:source_id and
                 partial=:partial and end>=:start and start<=:end"""
    first, last = db.execute("select min(start),max(end) " + overlap, values).fetchone()
    if first is not None:
        db.execute("delete " + overlap, values)
        values.update(start=min(start, first), end=max(end, last))
    db.execute(
        "insert into source_windows values(:service,:source_id,:partial,:start,:end)",
        values,
    )


def observe_sequence(db, source_id, event, received):
    seq = event["sequence"]
    stream = (source_id, event["process_id"], event.get("process_started_at", ""))
    bounds = db.execute(
        "select low,high,low_at,high_at from sequence_bounds where (source_id,process_id,boot)=(?,?,?)",
        stream,
    ).fetchone()
    if bounds is None:
        db.execute(
            "insert into sequence_bounds values(?,?,?,?,?,?,?,?)",
            (*stream, seq, seq, received, received, received),
        )
        return

    low, high, low_at, high_at = bounds
    if seq < low or seq > high:
        neighbor, at = (low, low_at) if seq < low else (high, high_at)
        left, right = sorted((seq, neighbor))
        if right - left > 1:
            left_at, right_at = (received, at) if seq < low else (at, received)
            db.execute(
                "insert into sequence_gaps values(?,?,?,?,?,?,?)",
                (*stream, left + 1, right - 1, left_at, right_at),
            )
        db.execute(
            """update sequence_bounds set low=min(low,?), high=max(high,?),
               low_at=case when ?<low then ? else low_at end,
               high_at=case when ?>high then ? else high_at end,
               last_seen=max(last_seen,?) where (source_id,process_id,boot)=(?,?,?)""",
            (seq, seq, seq, received, seq, received, received, *stream),
        )
        return

    # A late or replayed live receipt can fill or split an existing hole.
    hole = db.execute(
        """select low,high,low_at,high_at from sequence_gaps where (source_id,process_id,boot)=(?,?,?)
           and low<=? order by low desc limit 1""",
        (*stream, seq),
    ).fetchone()
    if not hole or hole[1] < seq:
        return
    first, last, first_at, last_at = hole
    db.execute(
        "insert into sequence_repairs(start,end) values(?,?)",
        (min(first_at, last_at, received), max(first_at, last_at, received)),
    )
    db.execute(
        "delete from sequence_gaps where (source_id,process_id,boot,low)=(?,?,?,?)",
        (*stream, first),
    )
    for left, right, left_at, right_at in (
        (first, seq - 1, first_at, received),
        (seq + 1, last, received, last_at),
    ):
        if left <= right:
            db.execute(
                "insert into sequence_gaps values(?,?,?,?,?,?,?)",
                (*stream, left, right, left_at, right_at),
            )
    db.execute(
        "update sequence_bounds set last_seen=max(last_seen,?) where (source_id,process_id,boot)=(?,?,?)",
        (received, *stream),
    )


def prune_windows(db, cutoff):
    db.execute("delete from sequence_repairs where end<?", (cutoff,))
    db.execute("update sequence_repairs set start=? where start<?", (cutoff, cutoff))
    db.execute("delete from source_windows where end < ?", (cutoff,))
    # A continuously polled service has one long interval. Bound its start
    # as well as removing expired windows so coverage respects raw retention.
    db.execute("update source_windows set start=? where start<?", (cutoff, cutoff))
    db.execute("delete from sequence_gaps where max(low_at,high_at)<?", (cutoff,))
    db.execute(
        """update sequence_gaps set low_at=max(low_at,?), high_at=max(high_at,?)
           where low_at<? or high_at<?""",
        (cutoff, cutoff, cutoff, cutoff),
    )
    db.execute("delete from sequence_bounds where last_seen<?", (cutoff,))
    db.execute(
        """update sequence_bounds set low_at=max(low_at,?), high_at=max(high_at,?)
           where low_at<? or high_at<?""",
        (cutoff, cutoff, cutoff, cutoff),
    )
