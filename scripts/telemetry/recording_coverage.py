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
    latest = raw.execute(
        "select event_id, ts from events not indexed where ts>=? order by rowid desc limit 1",
        (cutoff,),
    ).fetchone()
    snap.execute("create table recording_cursor(event_id text, ts text)")
    snap.execute("insert into recording_cursor values(?,?)", latest or (None, None))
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

    if has_sequence_gaps(raw):
        # Fold currently unresolved holes into this snapshot's partial windows.
        # A later replay repairs coverage after the next projection.
        snap.executemany(
            """insert into recording_windows values(?,?,?,?,?)
               on conflict(service,source_id,partial,end) do update set start=min(start,excluded.start)""",
            raw.execute(
                """select s.service,g.source_id,1,max(g.start,?),g.end from sequence_gap_windows g
                   join sources s on s.source_id=g.source_id where g.end>=?""",
                (cutoff, cutoff),
            ),
        )


def has_sequence_gaps(db):
    return (
        db.execute("select 1 from sqlite_master where name='sequence_gaps'").fetchone()
        is not None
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
    bounds = dict(service=service, traffic=traffic, left=iso(left), right=until)
    if not raw.execute(
        "select 1 from sqlite_master where name='source_windows'"
    ).fetchone():
        return False
    if raw.execute(
        """select 1 from source_windows where service=:service and partial=1
                       and start<:right and end>=:left limit 1""",
        bounds,
    ).fetchone():
        return False
    if (
        has_sequence_gaps(raw)
        and raw.execute(
            """select 1 from sources s join sequence_gap_windows g on g.source_id=s.source_id
           where s.service=:service and g.start<:right and g.end>=:left limit 1""",
            bounds,
        ).fetchone()
    ):
        return False
    after = snapshot_cursor(snap, raw)
    if after is None:
        return False
    if raw.execute(
        """select 1 from events not indexed where rowid>:after and ts>=:left and ts<:right
            and (service=:service or (:service='discord-bot' and operation in
                 ('catalog.accept','catalog.advance','meeting.handoff','meeting.handoff_recovery')))
            and (:traffic is null or traffic=:traffic) limit 1""",
        dict(bounds, after=after),
    ).fetchone():
        return False
    if service == "discord-bot" and traffic is not None:
        # A recording belongs to its start cohort even when its delivery or
        # recovery comes hours later. Any span in the recording trace can be
        # the missing parent of a saved receipt. A changed link can also
        # retract evidence for the original target.
        if any(
            snap.execute(
                "select 1 from attempts where traffic=? and trace_id=? and cohort>=? and cohort<?",
                (traffic, target, bounds["left"], until),
            ).fetchone()
            for (target,) in changed_recordings(raw, after, traffic)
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


def snapshot_cursor(snap, raw):
    if not snap.execute(
        "select 1 from sqlite_master where name='recording_cursor'"
    ).fetchone():
        return None
    cursor = snap.execute("select event_id from recording_cursor").fetchone()
    if cursor is None:
        return None
    after = 0
    if cursor[0]:
        anchor = raw.execute(
            "select rowid from events where event_id=?", (cursor[0],)
        ).fetchone()
        if not anchor:
            return None
        after = anchor[0]
    return after


def changed_recordings(raw, after, traffic):
    return raw.execute(
        """select trace_id from events not indexed where rowid>:after and traffic=:traffic
           union
           select coalesce(peer.link_trace_id,peer.trace_id) from events e not indexed
             join events peer on peer.trace_id=e.trace_id and peer.span_id=e.span_id
               and peer.traffic=e.traffic and peer.operation=e.operation
             where e.rowid>:after and e.traffic=:traffic and e.operation in
               ('catalog.accept','catalog.advance','meeting.handoff','meeting.handoff_recovery')""",
        dict(after=after, traffic=traffic),
    )
