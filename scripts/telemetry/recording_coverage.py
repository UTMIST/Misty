"""Use coverage from the same collector snapshot as the projected attempts."""

from datetime import timedelta

from project import iso, parsed


def materialize(raw, snap, cutoff):
    snap.executescript("""
        create table recording_sources(service text,source_id text,legacy_traffic text,
          primary key(service,source_id)) without rowid;
        create table recording_classes(source_id text,traffic text,first_seen text,last_seen text,primary key(source_id,traffic)) without rowid;
        create table recording_windows(service text,source_id text,partial integer,start text,end text,
          primary key(service,source_id,partial,end)) without rowid;
        create index recording_window_end on recording_windows(end);
    """)
    if not raw.execute(
        "select 1 from sqlite_master where name='source_windows'"
    ).fetchone():
        return
    snap.executemany(
        "insert into recording_sources values(?,?,?)",
        raw.execute(
            "select service,source_id,legacy_traffic from sources where source_id!=''"
        ),
    )
    if raw.execute(
        "select 1 from sqlite_master where name='recording_source_classes'"
    ).fetchone():
        snap.executemany(
            "insert into recording_classes values(?,?,?,?)",
            raw.execute(
                "select source_id,traffic,max(first_seen,?),last_seen from recording_source_classes where last_seen>=?",
                (cutoff, cutoff),
            ),
        )
    snap.executemany(
        "insert into recording_windows values(?,?,?,?,?)",
        raw.execute(
            "select service,source_id,partial,max(start,?),end from source_windows where end>=?",
            (cutoff, cutoff),
        ),
    )


def recent_bot_checkpoint(snap, now, generated, max_age):
    if not snap.execute(
        "select 1 from sqlite_master where name='recording_windows'"
    ).fetchone():
        return None
    stamp = snap.execute("""select case when count(*)=count(last_end) then min(last_end) end
        from (select s.source_id,max(w.end) last_end from recording_sources s
              left join recording_windows w on w.service=s.service and w.source_id=s.source_id
              where s.service='discord-bot' group by s.source_id)""").fetchone()[0]
    if stamp:
        end = min(now, parsed(generated), parsed(stamp))
        if now - end <= timedelta(seconds=max_age):
            return end
    return None


def covers(snap, raw, service, left, right, *, traffic=None, duration=None):
    if duration is not None and right - left != duration:
        return False
    if not snap.execute(
        "select 1 from sqlite_master where name='recording_windows'"
    ).fetchone():
        return False
    feeds = {
        r[0]
        for r in snap.execute(
            "select source_id from recording_sources where service=?", (service,)
        )
    }
    if not feeds or "source_id" not in {
        r[1] for r in raw.execute("pragma table_info(sources)")
    }:
        return False
    live = {
        r[0]
        for r in raw.execute(
            "select source_id from sources where service=? and source_id!=''",
            (service,),
        )
    }
    if live != feeds:
        return False
    until = iso(right)
    if (
        snap.execute("select value from meta where key='generated'").fetchone()[0]
        < until
    ):
        return False
    # A complete read is positive transport evidence. An overlapping read with
    # a drop or rejection can still leave the event stream incomplete.
    row = snap.execute(
        """
        select max(:traffic is null or s.legacy_traffic=:traffic or exists (
          select 1 from recording_classes c where c.source_id=s.source_id and c.traffic=:traffic and c.first_seen<:right)),
          min(
          exists(select 1 from recording_windows w where w.service=s.service and w.source_id=s.source_id
                 and w.partial=0 and w.start<=:left and w.end>=:right)
          and not exists(select 1 from recording_windows w where w.service=s.service and w.source_id=s.source_id
                 and w.partial=1 and w.start<:right and w.end>=:left)
        ) from recording_sources s where service=:service
    """,
        dict(
            service=service,
            traffic=traffic,
            left=iso(left),
            right=until,
        ),
    ).fetchone()
    return bool(row[0] and row[1])
