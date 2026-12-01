"""Materialize recording attempts and component spans from validated events."""

import json
from pathlib import Path
import subprocess
import tempfile

import recording_coverage
from store import utc

READER = Path(__file__).resolve().parents[2] / "discord-bot/scripts/recording-report.js"


def materialize(raw, snap, cutoff):
    recording_coverage.materialize(raw, snap, cutoff)
    snap.executescript("""
        create table attempts(trace_id text, traffic text, cohort text, started integer,
          mode text, outcome text, stop text, drain text, save text, link text, pdf text, latency_ms integer,last_seen text,handoff text,primary key(traffic,trace_id));
        create index cohort on attempts(traffic,cohort);
        create table spans(trace_id text,span_id text,parent text,link_trace text,link_span text,
          service text, operation text,traffic text,start text,finish text,result text,elapsed_ms integer,
          first_result text,first_elapsed_ms integer,result_conflict_at text,latency_conflict_at text,
          primary key(service,traffic,operation,trace_id,span_id));
        create index component on spans(traffic,service,operation,start);
    """)
    # A newly observed boot makes a start in an older process inconclusive.
    # Legacy recording lines lack boot IDs. Only classify them as open if
    # a bot boot in this environment is known to predate capture.
    boots = dict(
        raw.execute(
            """select service,max(json_extract(payload,'$.process_started_at'))
        from events where ts>=? and json_extract(payload,'$.process_started_at') is not null
        group by service""",
            (cutoff,),
        )
    )
    for (traffic,) in raw.execute(
        "select distinct traffic from events where service='discord-bot' and ts>=?",
        (cutoff,),
    ):
        project_recordings(raw, snap, traffic, cutoff, boots.get("discord-bot"))
    # Timed spans have one stable operation. Starts and ends may arrive in any order.
    # Missing ends keep their start and unknown outcome. Count retries as separate spans.
    rows = raw.execute(
        """with observations as (
            select trace_id,span_id,parent_span_id,link_trace_id,link_span_id,service,operation,traffic,
                   ts,event_name,result,elapsed_ms,json_extract(payload,'$.process_started_at') boot,
                   first_value(result) over first_end initial_result,
                   first_value(elapsed_ms) over first_end initial_ms
            from events where ts>=? and json_extract(payload,'$.schema')='misty.telemetry.v1'
            window first_end as (partition by service,traffic,operation,trace_id,span_id
                order by case when event_name='end' then 0 else 1 end,ts,event_id)
        )
        select trace_id,span_id,min(parent_span_id),min(link_trace_id),min(link_span_id),
          service,operation,traffic,
          coalesce(min(case when event_name='start' then ts end),min(ts)),
          min(case when event_name='end' then ts end),
          min(case when event_name='end' then initial_result end),
          min(case when event_name='end' then initial_ms end),
          min(case when event_name='end' and result!=initial_result then ts end),
          min(case when event_name='end' and (result!=initial_result or elapsed_ms!=initial_ms) then ts end),
          max(case when event_name='start' then boot end)
        from observations group by service,traffic,operation,trace_id,span_id""",
        (cutoff,),
    )
    for row in rows:
        first_result, first_elapsed, result_conflict, latency_conflict, boot = row[10:]
        result = first_result if first_result and not result_conflict else "unknown"
        if not first_result and boot and boots.get(row[5]) == boot:
            result = "open"
        elapsed = None if latency_conflict else first_elapsed
        snap.execute(
            "insert into spans values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                *row[:10],
                result,
                elapsed,
                first_result,
                first_elapsed,
                result_conflict,
                latency_conflict,
            ),
        )


def project_recordings(raw, snap, traffic, cutoff, bot_boot):
    with tempfile.TemporaryFile() as events, tempfile.TemporaryFile() as reports:
        # Each shared span supplies at most one agreed terminal. A writer call or
        # an acknowledged handoff alone does not establish a saved Google Doc.
        for _, payload in raw.execute(
            """with terminals as (
                select trace_id,span_id,service,operation,
                       min(case when event_name='end' then result end) result,
                       min(case when event_name='end' then ts end) ts,
                       min(link_trace_id) origin,min(link_span_id) origin_span
                from events where traffic=:traffic and ts>=:cutoff and event_name in ('start','end')
                 and ((service='meeting' and operation in ('meeting.handoff','meeting.handoff_recovery'))
                   or (service='documentation-system' and operation in ('catalog.accept','catalog.advance')))
                group by trace_id,span_id,service,operation
                 having count(distinct case when event_name='end' then result end)=1
                 and count(distinct coalesce(link_trace_id,''))=1 and count(distinct coalesce(link_span_id,''))=1
            ), evidence as (
                select coalesce(origin,trace_id) target,ts,
                  case when operation='catalog.advance' and result='confirmed' then 'saved'
                       when operation='catalog.advance' and result='save_failed' then 'save_failed'
                       when operation='catalog.accept' and result='success' then 'accepted'
                       when operation in ('meeting.handoff','meeting.handoff_recovery') and result='confirmed' then 'accepted'
                       when operation='meeting.handoff_recovery' and result='failed' then 'exhausted' end state
                from terminals where origin is null or origin=trace_id or exists (
                  select 1 from events parent where parent.trace_id=terminals.origin
                    and parent.span_id=terminals.origin_span and parent.traffic=:traffic and parent.ts>=:cutoff)
            )
            select trace_id,json_set(payload,'$.ts',ts) from events where service='discord-bot' and traffic=:traffic
                and ts>=:cutoff and json_extract(payload,'$.schema')='misty.recording.v1'
            union all select target,json_object('trace_id',target,'ts',ts,'persistence',state)
                from evidence where state is not null order by 1""",
            {"traffic": traffic, "cutoff": cutoff},
        ):
            events.write(payload.encode() + b"\n")
        events.seek(0)
        subprocess.run(
            ["node", str(READER), "--grouped"],
            stdin=events,
            stdout=reports,
            check=True,
        )
        reports.seek(0)
        for line in reports:
            r = json.loads(line)
            row = raw.execute(
                """select
               min(case when event_name like 'record.%requested' then ts end) requested,
               min(case when event_name='capture.started' then ts end) started,
               min(case when event_name in ('capture.start_denied','capture.start_failed') then ts end) refused_or_failed,
               min(case when event_name in ('capture.stop_requested','capture.empty_channel') then ts end) stopped,
               min(case when event_name='pdf.posted' then ts end) pdf,
               min(case when event_name='link.send_acknowledged' then ts end) link,max(ts) last_seen
               from events where trace_id=? and service='discord-bot' and traffic=? and ts>=?""",
                (r["trace_id"], traffic, cutoff),
            ).fetchone()
            cohort = row["started"] or row["requested"] or row["refused_or_failed"]
            if not cohort:  # orphan recovery cannot create a second recording
                continue
            latency = None
            receipts = [row["pdf"]]
            if r["mode"] == "record.saved_requested":
                receipts.append(row["link"])
            if (
                row["started"]
                and r["mode"] != "unknown"
                and r["stop"] in ("capture.stop_requested", "capture.empty_channel")
                and row["stopped"] >= row["started"]
                and r["pdf"] == "pdf.posted"
                and all(ts and ts >= row["stopped"] for ts in receipts)
            ):
                # Delivery is measurable even when another stage, e.g. drain, failed.
                latency = round(
                    (utc(max(receipts)) - utc(row["stopped"])).total_seconds() * 1000
                )
            outcome = r["outcome"]
            last_seen = max(
                row["last_seen"], r.get("last_persistence") or row["last_seen"]
            )
            # A report can be delivered using words retained before a speech failure.
            # Reconcile each producer span independently so a replay counts once.
            flush_seen = False
            if row["started"]:
                for low, high, stamp in raw.execute(
                    """select min(result),max(result),max(ts) from events
                       where trace_id=? and traffic=? and service='meeting'
                         and operation='meeting.speech_flush' and event_name='end' and ts>=?
                       group by span_id""",
                    (r["trace_id"], traffic, cutoff),
                ):
                    flush_seen = True
                    last_seen = max(last_seen, stamp)
                    if low == high and low in ("timed_out", "failed"):
                        if outcome != "interrupted":
                            outcome = "observed_error"
                    elif low != high and outcome == "complete":
                        outcome = "unconfirmed"
            if (
                outcome == "unconfirmed"
                and row["started"]
                and r["stop"] == "unknown"
                and not flush_seen
                and not r.get("last_persistence")
                and set(r["events"])
                <= {
                    "record.saved_requested",
                    "record.pdf_requested",
                    "capture.started",
                }
                and bot_boot
                and row["started"] >= bot_boot
            ):
                outcome = "open"
            snap.execute(
                "insert into attempts values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["trace_id"],
                    traffic,
                    cohort,
                    bool(row["started"]),
                    r["mode"],
                    outcome,
                    r["stop"],
                    r["drain"],
                    r["save"],
                    r["link"],
                    r["pdf"],
                    latency,
                    last_seen,
                    r["handoff"],
                ),
            )
