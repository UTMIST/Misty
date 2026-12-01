"""Aggregate feature and service health on the environment-bound dashboard."""

from collections import Counter
from datetime import datetime, timedelta
from html import escape
import json

from dashboard_ui import sources
from store import RETENTION, first_event_time


ANSWER_OUTCOMES = (
    "full",
    "partial",
    "withheld",
    "denied",
    "rate_limited",
    "timeout",
    "cancelled",
    "action",
    "failed",
    "unavailable",
)
HTTP_OUTCOMES = (
    "success",
    "denied",
    "rate_limited",
    "invalid_request",
    "failed",
    "cancelled",
)


def _table(headings, rows):
    def cells(values, tag):
        return "".join(f"<{tag}>{escape(str(value))}</{tag}>" for value in values)

    return (
        '<div class="scroll"><table><thead><tr>'
        + cells(headings, "th")
        + "</tr></thead><tbody>"
        + "".join("<tr>" + cells(row, "td") + "</tr>" for row in rows)
        + "</tbody></table></div>"
    )


def _minutes(stamp, end):
    return max(
        0,
        int(
            (
                datetime.fromisoformat(end.replace("Z", "+00:00"))
                - datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            ).total_seconds()
            // 60
        ),
    )


def _cohort(db, traffic, start, end, floor=""):
    # Complete one-minute buckets use stored counts and latency histograms.
    # Read projected attempts only at a fractional boundary or when their
    # lifetime crosses a minute. A terminal after the selected end stays unknown.
    left = datetime.fromisoformat(start.replace("Z", "+00:00"))
    rounded = left.replace(second=0, microsecond=0)
    if rounded != left:
        rounded += timedelta(minutes=1)
    first = rounded.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    last = end[:16] + ":00.000Z"
    # Snapshots produced by the earlier projector have no separate timing conflict.
    has_latency_conflict = any(
        r[1] == "latency_conflict_at"
        for r in db.execute("pragma table_info(health_runs)")
    )
    timing = "latency_conflict_at" if has_latency_conflict else "null"
    buckets = True
    reversed_rows = ""
    if db.execute("pragma table_info(health_reversed_observations)").fetchone():
        start_key, route_key = "r.started", "r.route"
        if db.execute("pragma table_info(health_run_starts)").fetchone():
            start_key = "coalesce((select min(ts) from health_run_starts where run=r.id and ts>=:floor),r.started)"
            route_key = """coalesce((select case when min(route)=max(route) then min(route)
                        when count(*)>0 then 'other' end from health_run_starts
                        where run=r.id and ts>=:floor and ts<:end),r.route)"""
        reversed_rows = f"""union all
            select r.service,r.operation,{route_key},max(case when o.name='admitted' then 1 else 0 end),
                   case when count(distinct case when o.name='end' then o.result end)=1
                        then min(case when o.name='end' then o.result end) else 'unknown' end,
                   case when count(distinct case when o.name='end' then o.elapsed end)=1
                        then min(case when o.name='end' then o.elapsed end) else -1 end,1
            from health_runs r left join health_reversed_observations o
              on o.run=r.id and o.ts>=:floor and o.ts<:end
            where r.traffic=:traffic and {start_key}>=:start and {start_key}<:end and r.sealed=-1
            group by r.id"""
    elif db.execute(
        """select 1 from health_runs where started>=:start and started<:end and
           (ended<:floor or admitted_at<:floor or sealed=-2) limit 1""",
        dict(start=start, end=end, floor=floor),
    ).fetchone():
        # Earlier projectors folded these spans into the minute totals. Read this
        # period from individual starts when its older evidence has expired.
        buckets = False
    rows = db.execute(
        f"""
        with cohort as (
          select service,operation,route,admitted,result,latency,n from health_minutes
            where :buckets and traffic=:traffic and minute>=:first and minute<:last
          union all
          select service,operation,route,coalesce(admitted_at>=:floor and admitted_at<:end,0) as admitted,
            case when ended>=:floor and ended<:end and (conflict_at is null or conflict_at>=:end) then result else 'unknown' end,
            case when ended>=:floor and ended<:end and (conflict_at is null or conflict_at>=:end)
                 and ({timing} is null or {timing}>=:end) then latency else -1 end,
            1 from health_runs where traffic=:traffic and started>=:start and started<:end and (not :buckets or (sealed>=0 and (sealed=0 or minute<:first or minute>=:last)))
          {reversed_rows}
        )
        select service,operation,route,admitted,result,latency,sum(n) as n
        from cohort group by service,operation,route,admitted,result,latency
    """,
        dict(
            traffic=traffic,
            first=first,
            last=last,
            start=start,
            end=end,
            floor=floor,
            buckets=buckets,
        ),
    ).fetchall()
    # Fold the histogram once into the UI totals while retaining exact full-answer percentiles.
    groups = {}
    durations = Counter()
    for r in rows:
        key = (r["service"], r["operation"], r["route"], r["admitted"], r["result"])
        out = groups.setdefault(
            key,
            dict(
                zip(("service", "operation", "route", "admitted", "result"), key),
                n=0,
                total_ms=0,
                latency_n=0,
            ),
        )
        out["n"] += r["n"]
        if r["latency"] < 0 or r["result"] == "unknown":
            continue
        out["total_ms"] += r["latency"] * r["n"]
        out["latency_n"] += r["n"]
        if r["operation"] == "answer" and r["result"] == "full":
            durations[r["latency"]] += r["n"]
    count = sum(durations.values())
    ranks = [(count - 1) // 2, count // 2] if count else []
    seen = 0
    middle = 0
    for elapsed, n in sorted(durations.items()):
        middle += elapsed * sum(seen <= rank < seen + n for rank in ranks)
        seen += n
    return list(groups.values()), middle / 2 if count else None


def _outcomes(rows, operation):
    counts = Counter()
    for r in rows:
        if r["operation"] == operation:
            counts[r["result"]] += r["n"]
    return counts


def _catalog(db, traffic, end, floor=""):
    parts = ["<h2>Catalog evidence</h2>"]
    if (
        floor
        and db.execute(
            "select 1 from health_jobs where ts<? limit 1", (floor,)
        ).fetchone()
    ):
        # Only the offline pruner/rebuilder rebases conflicting terminals.
        # Withhold the catalog section if older evidence could affect this
        # period until the next scheduled prune. Other sections remain usable.
        has_ends = db.execute("pragma table_info(health_job_ends)").fetchone()
        if (
            not has_ends
            or db.execute(
                """select 1 from health_jobs j join health_job_ends e on e.job=j.id
               where j.ts<? and e.ts>=? and e.ts<? limit 1""",
                (floor, floor, end),
            ).fetchone()
        ):
            return (
                parts[0]
                + "<p>Catalog history requires a retention prune or rebuild. Current document state unknown.</p>"
            )
    # Snapshots built before collection could retain a conflicting end have
    # no conflict_at column. Keep serving them until the next atomic rebuild.
    fields = {row[1] for row in db.execute("pragma table_info(health_jobs)")}
    conflict = "conflict_at" if "conflict_at" in fields else "null"
    measures_conflict = (
        "measures_conflict_at" if "measures_conflict_at" in fields else "null"
    )
    refresh_group = "refresh_group" if "refresh_group" in fields else "null"
    lineage = "lineage_conflict_at" if "lineage_conflict_at" in fields else "null"
    opening = "started"
    run_opening = "started"
    opening_dispute = "0"
    if db.execute("pragma table_info(health_run_starts)").fetchone():
        # Date a sample from its earliest retained opening. A job must have
        # completed after every opening visible at this reporting cutoff.
        opening = """coalesce((select case health_jobs.operation when 'catalog.freshness'
                          then min(ts) else max(ts) end from health_run_starts
                          where run=health_jobs.id and ts>=:floor and ts<:end),started)"""
        run_opening = """coalesce((select max(ts) from health_run_starts where run=health_runs.id
                              and ts>=:floor and ts<:end),started)"""
        opening_dispute = """exists(select 1 from health_run_starts where run=health_jobs.id
                              and ts>=:floor and ts<:end
                              and (owner is not health_jobs.refresh_group or ts>health_jobs.ts))"""
    has_terminals = bool(db.execute("pragma table_info(health_job_ends)").fetchone())
    last_dispute = (
        """(select max(e.ts) from health_job_ends e
            where e.job=health_jobs.id and e.ts<:end)"""
        if has_terminals
        else conflict
    )
    jobs = f"""with observed as (
      select traffic,operation,case when {opening}>=:floor and {opening}<=ts then {opening} end as started,{refresh_group} as refresh_group,{lineage} as lineage_conflict_at,{opening_dispute} as opening_dispute,case when {conflict}<:end then coalesce({last_dispute},{conflict}) else ts end as ts,
        case when {conflict}<:end then 'unknown' else result end as result,
        case when {conflict}<:end or {measures_conflict}<:end then '{{}}' else measures end as measures
      from health_jobs where ts>=:floor and ts<:end
    ), jobs as (select * from observed where traffic=:traffic and operation=:operation) """
    bounds = {"floor": floor, "end": end, "traffic": traffic}
    for operation, label, good in (
        ("catalog.discovery", "Discovery", "clean"),
        ("catalog.refresh", "Refresh", "drained"),
    ):
        params = dict(bounds, operation=operation, good=good)
        latest = db.execute(
            jobs
            + """select ts,count(*) as runs,
                     case when count(distinct result)=1 then min(result) else 'Mixed outcomes' end as result,
                     case when count(*)=1 then min(measures) else '{}' end as measures
                 from jobs group by ts order by ts desc limit 1""",
            params,
        ).fetchone()
        success, finished = db.execute(
            jobs
            + """select max(case when result=:good then ts end),
                     max(case when result in (:good, 'gaps') then ts end) from jobs""",
            params,
        ).fetchone()
        row = (
            label,
            latest["ts"] if latest else "Unknown",
            latest["result"] if latest else "Unknown",
            finished or "Unknown",
            success or "Unknown",
        )
        parts.append(
            _table(
                (
                    "Job",
                    "Last observed",
                    "Result",
                    "Last completed",
                    "Last clean completion",
                ),
                [row],
            )
        )
        if latest and latest["runs"] > 1:
            parts.append(
                f"<p>{latest['runs']} {label.lower()} runs share the latest observation time.</p>"
            )
        if latest and operation == "catalog.refresh":
            m = json.loads(latest["measures"])
            parts.append(
                _table(
                    ("Attempted", "Item failures", "Index failures"),
                    [
                        [
                            m.get(k, "Unknown")
                            for k in ("attempted", "item_failed", "index_failed")
                        ]
                    ],
                )
            )
    last = db.execute(
        jobs
        + """select *,count(*) over(partition by coalesce(started,ts)) as peers from jobs
          order by coalesce(started,ts) desc limit 1""",
        dict(bounds, operation="catalog.freshness"),
    ).fetchone()
    if not last:
        return (
            "".join(parts)
            + "<p>No catalog summary received. Current state unknown.</p>"
        )
    if last["peers"] > 1:
        return (
            "".join(parts)
            + "<p>Concurrent catalog summaries. Current document state unknown.</p>"
        )
    sample_time = last["started"] or last["ts"]
    age = _minutes(sample_time, end)
    if last["started"]:
        parts.append(
            f"<p>Catalog summary at {escape(sample_time)} · {age} min old at period end.</p>"
        )
    else:
        parts.append(
            f"<p>Catalog summary ended at {escape(last['ts'])}. Read start unknown.</p>"
        )
    measures = json.loads(last["measures"])
    # Only this release's own refresh may end during or after its sample.
    # A different completed run can change the data during the database read.
    # Its terminal is sufficient evidence even when its start was lost.
    catalog_changed = db.execute(
        jobs
        + f"""select 1 where exists (select 1 from observed where
                (ts>=:sample or (:legacy and result='unknown')) and (operation='catalog.discovery' or
                    (operation='catalog.refresh' and (traffic!=:traffic or :owner is null or refresh_group is not :owner))))
             or exists (select 1 from health_runs where operation in ('catalog.refresh','catalog.discovery')
                and {run_opening}>=:floor and {run_opening}<:end and (ended is null or ended>=:end or ended<{run_opening}))
             or (:owner is not null and (
                not exists (select 1 from jobs where refresh_group=:owner)
                or exists (select 1 from jobs where refresh_group=:owner
                    and (started>:sample or result not in ('drained','gaps')))
             ))""",
        dict(
            bounds,
            operation="catalog.refresh",
            sample=sample_time,
            legacy=not has_terminals,
            owner=last["refresh_group"],
        ),
    ).fetchone()

    eligible = measures.get("eligible")
    pairs = [
        (measures.get(name + "_current"), measures.get(name + "_unknown"))
        for name in ("content", "index", "access")
    ]
    if (
        type(eligible) is not int
        or eligible < 0
        or any(
            type(current) is not int
            or type(unknown) is not int
            or min(current, unknown) < 0
            or current + unknown > eligible
            for current, unknown in pairs
        )
    ):
        return (
            "".join(parts)
            + "<p>Incomplete or inconsistent catalog counts. Current document state unknown.</p>"
        )
    # Older projections can look like standalone samples even when the raw
    # receipts carried a refresh link. Column presence alone cannot identify
    # the projection that checked both receipts.
    ownership_checked = db.execute(
        "select 1 from meta where key='health_freshness_ownership' and value='2'"
    ).fetchone()
    if (
        not ownership_checked
        or not last["started"]
        or catalog_changed
        or last["opening_dispute"]
        or (last["lineage_conflict_at"] and last["lineage_conflict_at"] < end)
        or age >= 65
        or last["result"] != "success"
    ):
        parts.append("<p>Current document state unknown.</p>")
    rows = []
    for name in ("content", "index", "access"):
        rows.append(
            (
                name,
                measures["eligible"],
                measures.get(name + "_current", "Unknown"),
                measures.get(name + "_unknown", "Unknown"),
            )
        )
    return "".join(parts) + _table(
        ("Last observed measure", "Eligible", "Current at sample", "Unknown at sample"),
        rows,
    )


def _resources(db, start, end, previous_start):
    parts = [
        "<h2>Railway resource samples</h2><p>Environment-wide samples across traffic groups.</p>"
    ]
    if not db.execute("select 1 from health_resources limit 1").fetchone():
        return (
            "".join(parts)
            + "<p>No resource samples imported. CPU, memory and deployment time unknown.</p>"
        )
    rows = []
    # Without the trailing Z, an exact millisecond sorts before later samples
    # in that millisecond, including rows written by the older importer.
    for period, left, right in (
        ("Current", start, end),
        ("Previous", previous_start, start),
    ):
        for service, last, n, cpu, mem, deploy in db.execute(
            """
            with samples as (
              select *,max(cpu_cores) over(partition by service) as peak from health_resources
              where rtrim(observed_at,'Z')>=? and rtrim(observed_at,'Z')<?
            )
            select service,max(rtrim(observed_at,'Z')) || 'Z',count(*),
                   coalesce(avg(cpu_cores/nullif(peak,0))*max(peak),0),max(memory_bytes),
                   max(rtrim(nullif(deployed_at,''),'Z')) || 'Z'
            from samples group by service order by service
        """,
            (left.removesuffix("Z"), right.removesuffix("Z")),
        ):
            rows.append(
                (
                    period,
                    service,
                    n,
                    f"{cpu:.3f}",
                    f"{mem / 1048576:.1f}",
                    last,
                    _minutes(last, right),
                    deploy or "Unknown",
                )
            )
    for period in ("Current", "Previous"):
        if not any(row[0] == period for row in rows):
            parts.append(
                f"<p>{period} period has no resource samples. Resource use unknown.</p>"
            )
    return "".join(parts) + (
        _table(
            (
                "Period",
                "Service",
                "Samples",
                "Mean CPU cores",
                "Peak MiB",
                "Last sample UTC",
                "Age (min)",
                "Latest deployment UTC",
            ),
            rows,
        )
        if rows
        else "<p>No samples in either period. Resource use unknown.</p>"
    )


def _period_coverage(db, participants, left, right, source_db=None):
    if (
        left >= right
        or not db.execute("pragma table_info(health_source_windows)").fetchone()
    ):
        return "Unknown"
    # The collector coalesces touching clean windows per physical feed. Any
    # overlapping lossy read takes precedence, even after a later clean poll.
    covered = {}
    for service, feed, complete, lossy in db.execute(
        """select service,source_id,max(partial=0 and start<=? and end>=?),max(partial)
           from health_source_windows where start<? and
               ((partial=0 and end>? and start<end) or (partial=1 and end>=?))
           group by service,source_id""",
        (left, right, right, left, left),
    ):
        covered[service, feed] = complete and not lossy
    if all(covered.get(feed) for feed in participants):
        # A later read can reveal a loss inside a previously clean interval.
        # A repair only certifies totals after the next snapshot incorporates it.
        revision = db.execute(
            "select value from meta where key='health_repair_revision'"
        ).fetchone()
        if (
            revision is None
            or source_db is None
            or not source_db.execute("pragma table_info(sequence_repairs)").fetchone()
            or source_db.execute(
                """select 1 from source_windows where partial=1 and start<? and end>=?
                   union all select 1 from sequence_gap_windows where start<? and end>=?
                   union all select 1 from sequence_repairs where revision>? and start<? and end>=? limit 1""",
                (right, left, right, left, revision[0], right, left),
            ).fetchone()
        ):
            return "Partial"
        return "Complete"
    return "Partial" if covered else "Unknown"


def render_health(
    db, traffic, start, end, previous_start, now, stale_seconds=300, source_db=None
):
    resource_bounds = (start, end, previous_start)

    start, previous_start = (
        first_event_time(datetime.fromisoformat(boundary.replace("Z", "+00:00")))
        for boundary in (start, previous_start)
    )
    parts = ["<h2>Workflow health</h2>"]
    source_status = []
    source_db = source_db or db
    has_windows = (
        source_db.execute("pragma table_info(source_windows)").fetchone() is not None
    )
    open_gaps = (
        dict(
            source_db.execute(
                "select source_id,count(*) from sequence_gap_windows group by source_id"
            )
        )
        if source_db.execute("pragma table_info(sequence_gap_windows)").fetchone()
        else None
    )
    live_incomplete = False
    feeds = sources(
        source_db,
        datetime.fromisoformat(now.replace("Z", "+00:00")),
        stale_seconds,
        per_feed=True,
    )
    expected = {
        "discord-bot",
        "documentation-system",
        "gateway",
        "team-tracking",
        "verification",
    }
    expected.update(row["service"] for row, _ in feeds)
    participants = set()
    for row, status in feeds:
        service = row["service"]
        if row.get("source_id"):
            participants.add((service, row["source_id"]))
            expected.discard(service)
            label = f"{service} / {row['source_id']}"
            if status == "Current":
                partial = (
                    source_db.execute(
                        """select max(partial) from source_windows where service=:service
                       and source_id=:source_id and start<=:last_success and end>=:last_success""",
                        row,
                    ).fetchone()[0]
                    if has_windows
                    else None
                )
                if partial is None or open_gaps is None:
                    status = "Unverified read"
                elif partial:
                    status = "Partial read"
                elif open_gaps.get(row["source_id"]):
                    status = "Open sequence gap"
            live_incomplete |= status != "Current"
        else:
            origin = "file import" if "source_id" in row else "unidentified source"
            label = f"{service} / {origin}"
            if status == "Current":
                status = "Imported" if "source_id" in row else "Unverified read"
        source_status.append(
            (
                label,
                row["last_success"] or "Unknown",
                status,
                row["gaps"],
                row["drops"],
                row["rejected"],
            )
        )
    for service in expected:
        participants.add((service, None))
        source_status.append((service, "Unknown", "No receipt", "—", "—", "—"))
    source_status.sort()
    parts.append(
        _table(
            (
                "Service / Railway source",
                "Last successful collection UTC",
                "Collection state",
                "Historical gaps",
                "Dropped events",
                "Rejected events",
            ),
            source_status,
        )
    )
    if expected or live_incomplete:
        parts.append(
            "<p>Missing or stale sources and partial or unverified reads leave live activity unknown. Counts below cover observed events only.</p>"
        )
    if any(
        any(isinstance(value, int) and value for value in row[3:])
        for row in source_status
    ):
        parts.append(
            "<p>Historical gaps, drops and rejections cover the collector's lifetime. A recent successful read cannot recover missing records.</p>"
        )
    coverage = {
        name: _period_coverage(db, participants, left, right, source_db)
        for name, left, right in (
            ("Current", start, end),
            ("Previous", previous_start, start),
        )
    }

    parts.append(
        "<p>Transport coverage describes the reads used to build this snapshot. "
        "Complete covers registered feeds. A scheduled job whose service ID has never been polled "
        "is invisible to this check. Known losses since the build can lower coverage. Later receipts enter "
        "the counts at the next build.</p>"
    )

    def activity_table(columns, rows):
        return _table(
            (*columns, "Transport coverage at snapshot"),
            [(*row, coverage[row[0]]) for row in rows],
        )

    if any(state != "Complete" for state in coverage.values()):
        parts.append(
            "<p>Partial or unknown coverage: counts are observed events only. "
            "A zero in those periods cannot establish inactivity.</p>"
        )
    catalog_floor = datetime.fromisoformat(now.replace("Z", "+00:00")) - RETENTION
    floor = first_event_time(catalog_floor)
    currents, current_median = _cohort(db, traffic, start, end, floor)
    previous, previous_median = _cohort(db, traffic, previous_start, start, floor)
    summary = []
    searches = []
    components = []
    routes = []
    work = []
    for period, rows in (("Current", currents), ("Previous", previous)):
        left, right = (start, end) if period == "Current" else (previous_start, start)
        answers = _outcomes(rows, "answer")
        median = current_median if period == "Current" else previous_median
        marks = dict(
            db.execute(
                "select name,sum(n) from health_marks where traffic=? and ts>=? and ts<? group by name",
                (traffic, left, right),
            )
        )
        work.append(
            (
                period,
                marks.get("tool_round", 0),
                marks.get("part_sent", 0),
                sum(
                    r["latency_n"]
                    for r in rows
                    if r["operation"] == "answer" and r["result"] == "full"
                ),
                round(median) if median is not None else "—",
            )
        )
        accepted = sum(
            r["n"] for r in rows if r["operation"] == "answer" and r["admitted"]
        )
        answer_total = sum(answers.values())
        classified = [answers[outcome] for outcome in ANSWER_OUTCOMES]
        summary.append(
            [
                period,
                answer_total,
                accepted,
                *classified,
                answer_total - sum(classified),
            ]
        )
        search = _outcomes(rows, "catalog.search")
        complete = search["complete_results"] + search["complete_no_hits"]
        incomplete = search["incomplete_results"] + search["incomplete_no_hits"]
        # Older results/no_hits carry no per-request coverage observation.
        unverified = sum(
            search[key]
            for key in (
                "unverified_results",
                "unverified_no_hits",
                "results",
                "no_hits",
            )
        )
        failures = sum(
            search[key]
            for key in (
                "directory_unavailable",
                "embedding_error",
                "storage_unavailable",
                "internal_error",
                "failed",
            )
        )
        total = sum(search.values())
        unknown = total - (
            complete
            + incomplete
            + unverified
            + search["no_channel_teams"]
            + search["denied"]
            + search["invalid_request"]
            + failures
            + search["cancelled"]
        )
        searches.append(
            (
                period,
                total,
                search["complete_results"],
                search["complete_no_hits"],
                f"{search['complete_no_hits']}/{complete}" if complete else "—",
                incomplete,
                unverified,
                search["no_channel_teams"],
                search["denied"],
                search["invalid_request"],
                failures,
                search["cancelled"],
                unknown,
            )
        )
        route_counts = {}
        for r in rows:
            op, result, n = r["operation"], r["result"], r["n"]
            if op == "http.request":
                key = (r["service"], r["route"] or "other")
                totals = route_counts.setdefault(key, Counter())
                if result in HTTP_OUTCOMES:
                    totals[result] += n
                    totals["duration"] += r["total_ms"]
                    totals["timed"] += r["latency_n"]
                else:
                    totals["unknown"] += n
            elif op.startswith(("answer.", "login.", "catalog.")):
                components.append(
                    (
                        period,
                        r["service"],
                        op,
                        result,
                        n,
                        r["latency_n"],
                        round(r["total_ms"] / r["latency_n"])
                        if r["latency_n"]
                        else "—",
                    )
                )
        for (service, route), values in sorted(route_counts.items()):
            elapsed = values.pop("duration", 0)
            timed = values.pop("timed", 0)
            all_count = sum(values.values())
            routes.append(
                (
                    period,
                    service,
                    route,
                    all_count,
                    *(values[outcome] for outcome in HTTP_OUTCOMES),
                    values["unknown"],
                    timed,
                    round(elapsed / timed) if timed else "—",
                )
            )
    parts.append(
        activity_table(
            (
                "Period",
                "Received",
                "Admitted",
                "Full",
                "Partial",
                "Withheld",
                "Denied",
                "Rate limited",
                "Timeout",
                "Cancelled",
                "Action",
                "Failed",
                "Unavailable",
                "Unknown",
            ),
            summary,
        )
    )
    parts.append(
        "<h2>Authorized search</h2>"
        + activity_table(
            (
                "Period",
                "Searches",
                "Complete with hits",
                "Complete with no hits",
                "Empty / complete",
                "Index incomplete",
                "Coverage unverified",
                "No channel teams",
                "Denied",
                "Invalid",
                "Failure",
                "Cancelled",
                "Unknown",
            ),
            searches,
        )
    )
    parts.append(
        activity_table(
            (
                "Period",
                "Tool rounds requested",
                "Answer parts acknowledged",
                "Full latency samples",
                "Median receipt-to-delivery ms",
            ),
            work,
        )
    )
    parts.append(_catalog(db, traffic, end, floor))
    parts.append(
        "<h2>Workflow components</h2>"
        + (
            activity_table(
                (
                    "Period",
                    "Service",
                    "Operation",
                    "Result",
                    "Calls",
                    "Timed",
                    "Mean ms",
                ),
                components,
            )
            if components
            else "<p>No component observations.</p>"
        )
    )
    parts.append(
        "<h2>HTTP route templates</h2>"
        + (
            activity_table(
                (
                    "Period",
                    "Service",
                    "Template",
                    "Requests",
                    "Success",
                    "Denied",
                    "Rate limited",
                    "Invalid",
                    "Server error",
                    "Cancelled",
                    "Unknown",
                    "Timed",
                    "Mean ms",
                ),
                routes,
            )
            if routes
            else "<p>No route observations.</p>"
        )
    )
    parts.append(_resources(db, *resource_bounds))
    return "".join(parts)
