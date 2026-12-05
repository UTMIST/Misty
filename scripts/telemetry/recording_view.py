"""Render stored recording outcomes, restricted timelines and component views."""

from datetime import timedelta
import json
import math
import re

from dashboard_ui import DETAIL_ROLES, esc, link, table
from project import iso
from recording_coverage import covers

RUNBOOK = "https://github.com/UTMIST/Misty/blob/staging/docs/RECORDING-TELEMETRY.md"
RUNBOOKS = {
    "meeting": "services/meeting/docs/DEPLOYMENT.md#troubleshooting",
    "documentation-system": "services/documentation-system/docs/DEPLOYMENT.md#meeting-record-persistence",
    "connectors": "services/connectors/docs/DEPLOYMENT.md",
    "discord-bot": "discord-bot/docs/meeting-delivery.md#recovery",
}


def percentiles(values):
    values = sorted(v for v in values if v is not None)
    n = len(values)
    if not n:
        return n, None, None
    median = (values[(n - 1) // 2] + values[n // 2]) / 2
    return n, median, values[math.ceil(n * 0.95) - 1] if n >= 20 else None


def observed_count(value, covered):
    if covered:
        return value
    return f"{value} observed" if value else "Unknown"


def render_recording(db, raw, view, params, role, base, period, flags, aged):
    traffic = period.traffic
    start, end, previous = period.start, period.end, period.previous
    retention_floor = period.retention_floor
    q = period.query
    body = ""
    healthy = (
        any(
            r["service"] == "discord-bot" and status == "Current" for r, status in flags
        )
        and not aged
    )

    def period_covered(service, name, left, right, current, *, traffic=None):
        if name == "Selected" and not params.get("end") and not current:
            return False
        return covers(
            db,
            raw,
            service,
            left,
            right,
            traffic=traffic,
            duration=timedelta(hours=period.hours),
        )

    if view == "overview":
        counts = []
        coverage = {}
        for name, left, right in [
            ("Selected", start, end),
            ("Previous", previous, start),
        ]:
            covered = period_covered(
                "discord-bot", name, left, right, healthy, traffic=traffic
            )
            coverage[name] = covered
            for mode, title in [
                ("record.saved_requested", "Saved Doc, link and PDF"),
                ("record.pdf_requested", "PDF only"),
                ("unknown", "Unknown output"),
            ]:
                rows = db.execute(
                    "select outcome,started,latency_ms,pdf,link from attempts where traffic=? and mode=? and cohort>=? and cohort<?",
                    (traffic, mode, iso(left), iso(right)),
                ).fetchall()
                if mode == "unknown" and not rows:
                    continue
                started = sum(r["started"] for r in rows)
                done = sum(r["outcome"] == "complete" for r in rows)
                delivered = sum(
                    r["started"]
                    and r["pdf"] == "pdf.posted"
                    and (
                        mode == "record.pdf_requested"
                        or r["link"] in ("link.posted", "link.acknowledged")
                    )
                    for r in rows
                )
                n, median, p95 = percentiles(r["latency_ms"] for r in rows)
                counts.append(
                    [
                        name,
                        title,
                        observed_count(
                            sum(
                                not r["started"] and r["outcome"] == "denied"
                                for r in rows
                            ),
                            covered,
                        ),
                        observed_count(started, covered),
                        observed_count(delivered, covered)
                        if mode != "unknown"
                        else "—",
                        observed_count(done, covered) if mode != "unknown" else "—",
                        f"{done / started:.1%}"
                        if started and covered and mode != "unknown"
                        else "—",
                        ms(median),
                        ms(p95),
                        n,
                    ]
                )
        body += (
            "<h2>Recording outcomes</h2>"
            "<p>Counts include observed attempts. Total activity and the overall completion rate "
            "are unknown because log collection cannot verify continuous bot tracing.</p>"
        )
        if not flags:
            body += '<p class="note">No measurements configured.</p>'
        elif not healthy:
            body += '<p class="note">Recording source unavailable or stale. Current activity is unknown.</p>'
        if (
            coverage["Selected"]
            and not db.execute(
                "select 1 from attempts where traffic=? and cohort>=? and cohort<? limit 1",
                (traffic, iso(start), iso(end)),
            ).fetchone()
        ):
            body += "<p>No recording attempts observed in the selected period.</p>"
        for name, covered in coverage.items():
            if not covered:
                body += f'<p class="note">{name} period coverage is incomplete. Recording activity is unknown where evidence is missing.</p>'
        body += table(
            [
                "Period",
                "Output",
                "Denied before capture",
                "Started",
                "Discord delivery confirmed",
                "Complete",
                "Completion among observed starts",
                "Median delivery",
                "p95 delivery",
                "Timed samples",
            ],
            counts,
        )
        states = db.execute(
            "select case when outcome='open' and ?=0 then 'unconfirmed' else outcome end as state,count(*) n from attempts where traffic=? and cohort>=? and cohort<? group by state order by state",
            (healthy, traffic, iso(start), iso(end)),
        )
        body += table(["Outcome", "Attempts"], [(esc(r[0]), r[1]) for r in states])
        components = db.execute(
            "select service,operation,count(*) n from spans where traffic=? and start>=? and start<? group by service,operation order by service,operation",
            (traffic, iso(start), iso(end)),
        )
        body += "<h2>Component calls</h2>" + table(
            ["Service", "Operation", "Observed calls"],
            [
                (
                    esc(r["service"]),
                    link(
                        base + "component",
                        {**q, "service": r["service"], "operation": r["operation"]},
                        r["operation"],
                    ),
                    r["n"],
                )
                for r in components
            ],
        )
        missing = sorted(set(RUNBOOKS) - {r["service"] for r, _ in flags})
        if missing:
            body += (
                '<p class="note">No measurements configured for '
                + esc(", ".join(missing))
                + ".</p>"
            )
        if any(r["gaps"] or r["drops"] or r["rejected"] for r, _ in flags):
            body += '<p class="note">Partial history. Collection recorded gaps, dropped observations or rejected records. Check the source counters below.</p>'
        if role in DETAIL_ROLES:
            rows = db.execute(
                "select trace_id,cohort,case when outcome='open' and ?=0 then 'unconfirmed' else outcome end,stop from attempts where traffic=? and cohort>=? and cohort<? order by cohort desc limit 100",
                (healthy, traffic, iso(start), iso(end)),
            )
            body += "<h2>Recent attempts</h2>" + table(
                ["Recording trace", "Started (UTC)", "Outcome", "Stop"],
                [
                    (
                        link(base + "attempt/" + r[0], q, r[0]),
                        esc(r[1]),
                        esc(r[2]),
                        esc(r[3]),
                    )
                    for r in rows
                ],
            )
        body += "<h2>Collection</h2>" + table(
            [
                "Service",
                "Status",
                "Last successful coverage (UTC)",
                "Historical gaps",
                "Dropped",
                "Rejected",
            ],
            [
                (
                    esc(r["service"]),
                    s,
                    esc(r["last_success"] or "Unknown"),
                    r["gaps"],
                    r["drops"],
                    r["rejected"],
                )
                for r, s in flags
            ],
        )
    elif view.startswith("attempt/"):
        if role not in DETAIL_ROLES:
            raise PermissionError
        trace = view[8:]
        if not re.fullmatch("[a-f0-9]{32}", trace):
            raise LookupError
        row = db.execute(
            "select * from attempts where trace_id=? and traffic=? and cohort>=? and cohort<?",
            (trace, traffic, iso(max(start, retention_floor)), iso(end)),
        ).fetchone()
        if not row:
            raise LookupError
        outcome = (
            "unconfirmed"
            if row["outcome"] == "open" and not healthy
            else row["outcome"]
        )
        body += (
            "<h2>Recording investigation</h2><p><code>"
            + esc(trace)
            + "</code></p>"
            + table(
                [
                    "Outcome",
                    "Capture stop",
                    "Server drain",
                    "Handoff",
                    "Save",
                    "Link",
                    "PDF",
                ],
                [
                    [
                        esc(outcome),
                        esc(row["stop"]),
                        esc(row["drain"]),
                        esc(row["handoff"] if "handoff" in row.keys() else "unknown"),
                        *(esc(row[k]) for k in ("save", "link", "pdf")),
                    ]
                ],
            )
        )
        body += "<p>Last recording observation at " + esc(row["last_seen"]) + ".</p>"
        # Follow async links from the recording in this environment. UNION also
        # terminates cycles. The collector has already validated the payload.
        floor = iso(retention_floor)
        traces = [
            r[0]
            for r in raw.execute(
                """with recursive traces(id) as (
                    values(?) union select e.trace_id from events e join traces on e.link_trace_id=traces.id
                    where e.ts>=? and e.traffic in (?,'background') order by 1 limit 102)
                    select id from traces""",
                (trace, floor, traffic),
            )
        ]
        if len(traces) > 101:
            body += '<p class="note">Timeline limited to the recording and 100 linked traces.</p>'
        rows = raw.execute(
            """select ts,service,operation,event_name,result,trace_id,span_id,parent_span_id,link_span_id,link_trace_id,elapsed_ms,traffic
               from events where trace_id in (select value from json_each(?)) and ts>=? and traffic in (?,'background')
               order by ts,event_id limit 501""",
            (json.dumps(traces[:101]), floor, traffic),
        ).fetchall()
        if len(rows) > 500:
            body += (
                '<p class="note">Timeline limited to the first 500 observations.</p>'
            )
        rows = rows[:500]
        body += "<h2>Milestones</h2>" + table(
            ["Time (UTC)", "Service", "Event", "Result", "Elapsed"],
            [
                [
                    esc(r["ts"]),
                    esc(r["service"]),
                    esc(r["event_name"]),
                    esc(r["result"] or "—"),
                    ms(r["elapsed_ms"]),
                ]
                for r in rows
            ],
        )
        body += "<h2>Call tree</h2>" + span_tree(rows, db, raw, base, period)
    elif view == "component":
        service = params.get("service", "")
        op = params.get("operation", "")
        if not service or not op or max(len(op), len(service)) > 128:
            raise ValueError
        body += "<h2>" + esc(service) + " / " + esc(op) + "</h2>"
        current = (
            any(r["service"] == service and status == "Current" for r, status in flags)
            and not aged
        )
        if not current:
            body += '<p class="note">Component source unavailable or stale. Current activity is unknown.</p>'
        fields = {r[1] for r in db.execute("pragma table_info(spans)")}
        evidence = (
            "first_result,first_elapsed_ms,result_conflict_at,latency_conflict_at"
        )
        if "first_result" not in fields:
            # Older snapshots retained one end. Its timestamp still bounds the result.
            evidence = "result as first_result,elapsed_ms as first_elapsed_ms,null as result_conflict_at,null as latency_conflict_at"
        for name, left, right in [
            ("Selected", start, end),
            ("Previous", previous, start),
        ]:
            until = iso(right)
            rows = db.execute(
                f"select finish,result,{evidence} from spans where service=? and operation=? and traffic=? and start>=? and start<?",
                (service, op, traffic, iso(left), until),
            )
            outcomes = {}
            times = []
            for row in rows:
                result, elapsed = component_at(row, until, current)
                outcomes[result] = outcomes.get(result, 0) + 1
                if elapsed is not None:
                    times.append(elapsed)
            n, p50, p95 = percentiles(times)
            count = (
                str(sum(outcomes.values()))
                if outcomes or period_covered(service, name, left, right, current)
                else "Unknown number of"
            )
            body += (
                f"<h3>{name} period</h3><p>{count} observed calls · Median {ms(p50)} · p95 {ms(p95)} · {n} timed samples.</p>"
                + table(
                    ["Result", "Calls"],
                    [(esc(k), v) for k, v in sorted(outcomes.items())],
                )
            )
        if service in RUNBOOKS:
            body += (
                '<p><a href="https://github.com/UTMIST/Misty/blob/staging/'
                + RUNBOOKS[service]
                + '">'
                + esc(service)
                + " operator runbook</a></p>"
            )
    else:
        raise LookupError
    return body + '<p><a href="' + RUNBOOK + '">Recording operator runbook</a></p>'


def component_at(row, until, current):
    if row["finish"] is None:
        return ("open" if current and row["result"] == "open" else "unknown"), None
    if row["finish"] >= until:
        return "unknown", None
    if row["result_conflict_at"] and row["result_conflict_at"] < until:
        return "unknown", None
    if row["latency_conflict_at"] and row["latency_conflict_at"] < until:
        return row["first_result"], None
    return row["first_result"], row["first_elapsed_ms"]


def span_tree(rows, db, raw, base, period):
    q = period.query
    spans = {}
    disputed_parents = set()
    children = {}
    for r in rows:
        key = (r["trace_id"], r["span_id"])
        previous = spans.get(key)
        if previous and any(
            previous[k] != r[k]
            for k in ("parent_span_id", "link_trace_id", "link_span_id")
        ):
            disputed_parents.add(key)
        if previous is None or r["event_name"] == "end":
            spans[key] = r
    # The timeline is capped, and a later raw receipt may already supersede
    # the snapshot. Check every retained terminal for each visible shared span.
    shared_keys = [key for key, r in spans.items() if r["operation"] != "recording"]
    durations = {}
    for trace, span, disputed, elapsed in raw.execute(
        """select e.trace_id,e.span_id,
                  count(distinct coalesce(e.parent_span_id,''))>1
                    or count(distinct coalesce(e.link_trace_id,''))>1
                    or count(distinct coalesce(e.link_span_id,''))>1,
                  case when count(distinct case when e.event_name='end' then e.result end)=1
                        and count(distinct case when e.event_name='end' then e.elapsed_ms end)=1
                       then min(case when e.event_name='end' then e.elapsed_ms end) end
           from json_each(?) v cross join events e
           where e.trace_id=json_extract(v.value,'$[0]') and e.span_id=json_extract(v.value,'$[1]')
             and e.ts>=? and e.traffic in (?,'background') and e.operation!='recording'
           group by e.trace_id,e.span_id""",
        (json.dumps(shared_keys), iso(period.retention_floor), period.traffic),
    ):
        durations[trace, span] = elapsed
        if disputed:
            disputed_parents.add((trace, span))
    # Only link to a component if this snapshot actually lists that specific
    # span in the selected period and traffic class. The raw timeline can lead
    # the snapshot and can also contain late or background recovery work.
    candidates = [
        (r["service"], r["operation"], r["trace_id"], r["span_id"])
        for r in spans.values()
        if r["traffic"] == period.traffic and r["operation"] != "recording"
    ]
    linked = set(
        tuple(pair)
        for pair in db.execute(
            """select s.trace_id,s.span_id from json_each(?) v join spans s on
           s.service=json_extract(v.value,'$[0]') and s.operation=json_extract(v.value,'$[1]')
           and s.trace_id=json_extract(v.value,'$[2]') and s.span_id=json_extract(v.value,'$[3]')
           where s.traffic=? and s.start>=? and s.start<?""",
            (
                json.dumps(candidates),
                period.traffic,
                iso(period.start),
                iso(period.end),
            ),
        )
    )
    roots = []
    for key, r in spans.items():
        parent = (
            (r["trace_id"], r["parent_span_id"])
            if r["parent_span_id"]
            else (r["link_trace_id"], r["link_span_id"])
        )
        if key in disputed_parents:
            roots.append((key, "Disputed parent or linked span"))
        elif parent in spans:
            children.setdefault(parent, []).append(key)
        else:
            roots.append(
                (key, "Missing parent or linked span" if parent[1] else "Root")
            )
    visible = []
    visited = set()
    # Iterative walk remains bounded even if an imported history contains a cycle.
    for root, label in roots + [(k, "Cyclic or unresolved link") for k in spans]:
        stack = [(root, 0, label)]
        while stack:
            key, depth, note = stack.pop()
            if key in visited:
                continue
            visited.add(key)
            r = spans[key]
            if r["service"] == "discord-bot" and r["operation"] == "recording":
                op = esc(r["event_name"])
            elif key not in linked:
                op = esc(r["operation"])
            else:
                op = link(
                    base + "component",
                    {**q, "service": r["service"], "operation": r["operation"]},
                    r["operation"],
                )
            visible.append(
                [
                    '<span style="padding-left:'
                    + str(min(12, depth))
                    + 'em">'
                    + op
                    + "</span>",
                    esc(r["service"]),
                    esc(r["span_id"]),
                    esc(note),
                    ms(durations.get(key)),
                ]
            )
            for child in reversed(children.get(key, [])):
                stack.append(
                    (
                        child,
                        depth + 1,
                        "Child" if spans[child]["parent_span_id"] else "Async link",
                    )
                )
    return table(["Operation", "Service", "Span", "Relationship", "Elapsed"], visible)


def ms(value):
    return "—" if value is None else f"{value:g} ms"
