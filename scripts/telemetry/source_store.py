"""Persistent source identities and certified Railway read windows."""

SOURCES_SCHEMA = """create table if not exists sources(
 service text not null, source_id text not null default '', first_start text, legacy_traffic text,
 checkpoint text,observed_at text,last_success text,last_error text,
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


def prune_windows(db, cutoff):
    db.execute("delete from source_windows where end < ?", (cutoff,))
    # A continuously polled service has one long interval. Bound its start
    # as well as removing expired windows so coverage respects raw retention.
    db.execute("update source_windows set start=? where start<?", (cutoff, cutoff))
