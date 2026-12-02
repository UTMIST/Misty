"""Materialize feature cohorts, completed jobs, marks and resource observations."""

from itertools import groupby
import json


def materialize(raw, snap, cutoff, *, resource_cutoff=None):
    snap.executescript("""
        create table if not exists meta(key text primary key,value text);
        create table health_minutes(traffic text, minute text, service text, operation text, route text, admitted integer,
          result text, latency integer, n integer,
          primary key(traffic,minute,service,operation,route,admitted,result,latency)) without rowid;
        create table health_runs(id integer primary key,traffic text, started text, minute text, sealed integer,
          service text,operation text,route text,admitted_at text,ended text,result text,latency integer,conflict_at text,latency_conflict_at text);
        create index health_bounds on health_runs(traffic,started);
        create index health_crossings on health_runs(traffic,sealed,started);
        create index health_catalog_intervals on health_runs(started,ended)
          where operation in ('catalog.refresh','catalog.discovery');
        create table health_reversed_observations(run integer,ts text,name text,result text,elapsed integer);
        create table health_run_starts(run integer, ts text, route text, owner integer);
        create index run_openings on health_run_starts(run,ts);
        create index reversed_run_time on health_reversed_observations(run,ts);
        create table health_jobs(id integer primary key,traffic text,operation text,ts text,started text,result text,measures text,conflict_at text,measures_conflict_at text,refresh_group integer,lineage_conflict_at text);
        create index job_end on health_jobs(traffic,operation,ts);
        create index job_retention on health_jobs(ts);
        create table health_job_ends(receipt integer primary key,job integer,ts text,result text,measures text,refresh_group integer,start_group integer);
        create index job_ends_by_time on health_job_ends(job,ts);
        create table health_marks(traffic text,ts text,name text,n integer, primary key(traffic,ts,name)) without rowid;
        create table health_source_windows(service text,source_id text,partial integer,start text,end text,
          primary key(service,source_id,partial,end)) without rowid;
        create table health_resources(service text,observed_at text,cpu_cores real,memory_bytes integer,deployed_at text,
          primary key(service,observed_at)) without rowid;
    """)
    if raw.execute(
        "select 1 from sqlite_master where type='index' and name='span_opening'"
    ).fetchone():
        snap.execute("insert into meta values ('health_freshness_ownership','2')")
    # Certify only the reads in the same raw snapshot as the projected counts.
    if raw.execute("pragma table_info(source_windows)").fetchone():
        snap.executemany(
            "insert into health_source_windows values(?,?,?,?,?)",
            raw.execute(
                "select service,source_id,partial,max(start,?),end from source_windows where end>=?",
                (cutoff, cutoff),
            ),
        )
        if raw.execute("pragma table_info(sequence_gap_windows)").fetchone():
            if raw.execute("pragma table_info(sequence_repairs)").fetchone():
                snap.execute(
                    "insert into meta values ('health_repair_revision',?)",
                    raw.execute(
                        "select coalesce(max(revision),0) from sequence_repairs"
                    ).fetchone(),
                )
            snap.execute("insert into meta values ('health_sequence_coverage','1')")
            snap.executemany(
                """insert into health_source_windows values(?,?,?,?,?)
                   on conflict(service,source_id,partial,end) do update set start=min(start,excluded.start)""",
                raw.execute(
                    """select s.service,g.source_id,1,max(g.start,?),g.end from sequence_gap_windows g
                       join sources s on s.source_id=g.source_id where g.end>=?""",
                    (cutoff, cutoff),
                ),
            )
    # Stream one span at a time. No document, account or trace identifiers enter
    # these aggregate tables. A span with only an end cannot start a cohort.
    events = raw.execute(
        """
        select service,traffic,operation,trace_id,span_id,event_name,ts,result,elapsed_ms,payload
        from events where ts>=? and (operation in ('answer','http.request') or
          operation like 'answer.%' or operation like 'catalog.%' or operation like 'login.%')
        order by service,traffic,operation,trace_id,span_id,ts,case when event_name='start' then 0 else 1 end,event_id
    """,
        (cutoff,),
    )
    # Refresh cron runs have one root trace. The asynchronous API sample links
    # back to it through the guard-release request. Keep only a snapshot-local
    # number in the aggregate database so the UI can compare their intervals.
    refresh_groups = {}

    def owner_number(traffic, trace):
        if trace is None:
            return None
        return refresh_groups.setdefault((traffic, trace), len(refresh_groups) + 1)

    grouped = groupby(events, key=lambda row: tuple(row[:5]))
    for run_id, (identity, group) in enumerate(grouped, 1):
        service, traffic, op, trace, _ = identity
        start = admitted = ended = conflict = result = None
        route = ""
        latency = 0
        latency_conflict = measures_conflict = None
        last = None
        job_measures = refresh_group = first_owner = lineage_conflict = None
        start_owner = None
        later_ends = []
        openings = []
        for row in group:
            name, ts, value, elapsed, payload = row[5:]
            last = ts
            if name == "start":
                opening = json.loads(payload)
                owner = (
                    opening.get("link_trace_id") if op == "catalog.freshness" else None
                )
                openings.append((ts, opening.get("route", ""), owner))
                if start is None:
                    start, route, start_owner = openings[0]
            elif name == "admitted" and admitted is None:
                admitted = ts
            elif name == "end":
                measures = None
                if op in ("catalog.discovery", "catalog.refresh", "catalog.freshness"):
                    observation = json.loads(payload)
                    measures = json.dumps(
                        observation.get("measures", {}),
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                origin = owner_group = None
                if op in ("catalog.refresh", "catalog.freshness"):
                    origin = (
                        observation.get("link_trace_id")
                        if op == "catalog.freshness"
                        else trace
                    )
                    owner_group = owner_number(traffic, origin)
                if ended is None:
                    first_owner, refresh_group = origin, owner_group
                    ended, result, latency, job_measures = ts, value, elapsed, measures
                else:
                    if measures is not None:
                        later_ends.append((ts, value, measures, owner_group))
                    if (
                        op == "catalog.freshness"
                        and observation.get("link_trace_id") != first_owner
                        and lineage_conflict is None
                    ):
                        lineage_conflict = ts
                    if value != result and conflict is None:
                        conflict = ts
                    if elapsed != latency and latency_conflict is None:
                        latency_conflict = ts
                    if measures != job_measures and measures_conflict is None:
                        measures_conflict = ts
            elif (op, name) in (
                ("answer.model", "tool_round"),
                ("answer.delivery", "part_sent"),
            ):
                snap.execute(
                    """insert into health_marks values(?,?,?,1)
                  on conflict(traffic,ts,name) do update set n=n+1""",
                    (traffic, ts, name),
                )
        multiple_starts = len(openings) > 1
        if multiple_starts:
            snap.executemany(
                "insert into health_run_starts values(?,?,?,?)",
                (
                    (
                        run_id,
                        stamp,
                        template,
                        owner_number(traffic, owner),
                    )
                    for stamp, template, owner in openings
                ),
            )
        if job_measures is not None:
            if (
                op == "catalog.freshness"
                and start is not None
                and not multiple_starts
                and start_owner != first_owner
            ):
                disagreement = max(start, ended)
                lineage_conflict = min(lineage_conflict or disagreement, disagreement)
            snap.execute(
                "insert into health_jobs values(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    traffic,
                    op,
                    ended,
                    start,
                    result,
                    job_measures,
                    conflict,
                    measures_conflict,
                    refresh_group,
                    lineage_conflict,
                ),
            )
            if later_ends:
                opening_group = owner_number(traffic, start_owner)
                snap.executemany(
                    "insert into health_job_ends values(null,?,?,?,?,?,?)",
                    ((run_id, *end, opening_group) for end in later_ends),
                )
        if not start:
            continue
        minute = start[:16] + ":00.000Z"
        sealed = int(last[:16] == start[:16])
        if (
            multiple_starts
            or (ended and ended < start)
            or (admitted and admitted < start)
        ):
            # A clock correction can make observations expire before their cohort.
            # Keep their content-free values so even an offline view can reaggregate.
            sealed = -1
            snap.executemany(
                "insert into health_reversed_observations values(?,?,?,?,?)",
                raw.execute(
                    """select ?,ts,event_name,result,elapsed_ms from events
                       where trace_id=? and span_id=? and service=? and traffic=? and operation=?
                         and ts>=? and event_name in ('end','admitted')""",
                    (run_id, trace, identity[4], service, traffic, op, cutoff),
                ),
            )
        snap.execute(
            "insert into health_runs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                traffic,
                start,
                minute,
                sealed,
                service,
                op,
                route,
                admitted,
                ended,
                result,
                latency,
                conflict,
                latency_conflict,
            ),
        )
        if sealed == 1:
            known = result if ended and not conflict else "unknown"
            snap.execute(
                """insert into health_minutes values(?,?,?,?,?,?,?,?,1)
                on conflict do update set n=n+1""",
                (
                    traffic,
                    minute,
                    service,
                    op,
                    route,
                    int(admitted is not None),
                    known,
                    latency
                    if ended
                    and not conflict
                    and not latency_conflict
                    and known != "unknown"
                    else -1,
                ),
            )
    if raw.execute(
        "select 1 from sqlite_master where type='table' and name='railway_samples'"
    ).fetchone():
        snap.executemany(
            "insert into health_resources values(?,?,?,?,?)",
            raw.execute(
                "select service,observed_at,cpu_cores,memory_bytes,deployed_at from railway_samples where rtrim(observed_at,'Z')>=?",
                ((resource_cutoff or cutoff).removesuffix("Z"),),
            ),
        )
