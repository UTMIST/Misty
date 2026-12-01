"""Wireframe denominators, source age, route grouping and private resource import."""

import csv
import json
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4
from unittest.mock import patch

from contextlib import closing
from collect import pull
from dashboard import report_page
from health_projection import materialize
from resource_metrics import FIELDS, import_samples
from store import RETENTION, connect, insert, iso, prune, validate

END = datetime(2026, 11, 20, 14, tzinfo=timezone.utc)


class HealthTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = connect(Path(folder.name) / "collector.sqlite", "local")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.start = END - timedelta(hours=1)
        self.previous = self.start - timedelta(hours=1)

    def attempt(
        self,
        operation,
        result=None,
        *,
        service="discord-bot",
        traffic="synthetic",
        at=None,
        admitted=False,
        mark=None,
        ms=4600,
        measures=None,
        route=None,
    ):
        trace = uuid4().hex
        sid = uuid4().hex[:16]
        at = at or self.start + timedelta(minutes=12)
        base = dict(
            schema="misty.telemetry.v1",
            trace_id=trace,
            span_id=sid,
            service=service,
            process_id="1" * 16,
            environment="local",
            traffic=traffic,
            deployment="unknown",
            operation=operation,
            dropped_before=0,
        )
        if route:
            base["route"] = route
        names = [("start", "started", 0)]
        if admitted:
            names.append(("admitted", "success", 0))
        if mark:
            names.append((mark, "success", 0))
        if result:
            names.append(("end", result, ms))
        with self.db:
            for name, value, elapsed in names:
                event = dict(
                    base,
                    event_id=uuid4().hex,
                    event_name=name,
                    result=value,
                    elapsed_ms=elapsed,
                    ts=iso(at + timedelta(milliseconds=elapsed)),
                )
                if name == "end" and measures:
                    event["measures"] = measures
                assert validate(event, service, "local")
                insert(self.db, event, service, traffic, event["ts"])
        return trace

    def page(self, end=END, *, now=END):
        with closing(sqlite3.connect(":memory:")) as snapshot:
            snapshot.row_factory = sqlite3.Row
            materialize(self.db, snapshot, iso(END - timedelta(days=29)))
            snapshot.execute("insert into meta values('generated',?)", (iso(END),))

            # The online lead route may inspect the latest source coverage.
            # Deny every read of the raw events, resource samples or summaries.
            def authorize(action, table, column, db, trigger):
                if action == sqlite3.SQLITE_READ and table not in (
                    "meta",
                    "sources",
                    "source_windows",
                    "sequence_gaps",
                    "sequence_gap_windows",
                    "sequence_repairs",
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            self.db.set_authorizer(authorize)
            try:
                return report_page(
                    snapshot,
                    self.db,
                    "local",
                    "health",
                    {"end": iso(end), "hours": "1", "traffic": "synthetic"},
                    "lead",
                    now,
                    300,
                )
            finally:
                self.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

    def test_served_health_clips_current_and_previous_to_exact_retention(self):
        from store import sample_timestamp

        now = END + timedelta(microseconds=123456)
        floor = now - RETENTION
        header = ",".join(FIELDS) + "\n"
        resources = []
        for offset in (-456, -1, 0, 1, 544):
            stamp = sample_timestamp(floor + timedelta(microseconds=offset))
            resources.append(f"local,gateway,{stamp},1,1,\n")
        # The snapshot still includes the older observations at the time it was built.
        import_samples(self.db, "local", StringIO(header + "".join(resources)), END)
        for offset in (-456, 544):
            at = floor + timedelta(microseconds=offset)
            self.attempt("answer", "full", admitted=True, ms=0, at=at)
            self.attempt("answer.model", "success", mark="tool_round", ms=0, at=at)

        for minutes, clipped in ((30, "Current"), (90, "Previous")):
            with self.subTest(clipped=clipped):
                page = self.page(floor + timedelta(minutes=minutes), now=now)
                for heading, counts in (
                    ("Received", "<td>1</td><td>1</td><td>1</td>"),
                    ("Tool rounds requested", "<td>1</td><td>0</td><td>1</td>"),
                ):
                    table = page.split(f"<th>{heading}</th>", 1)[1].split(
                        "</table>", 1
                    )[0]
                    self.assertIn(f"<tr><td>{clipped}</td>{counts}", table)
                self.assertIn(f"<td>{clipped}</td><td>gateway</td><td>3</td>", page)

    def test_fractional_boundary_and_spans_crossing_minutes(self):
        stop = END - timedelta(seconds=15)
        start = stop - timedelta(hours=1)
        self.attempt(
            "answer",
            "full",
            at=start - timedelta(milliseconds=1),
            admitted=True,
            ms=100,
        )
        self.attempt("answer", "full", at=start, admitted=True, ms=70000)
        self.attempt(
            "answer",
            "partial",
            at=stop - timedelta(milliseconds=1),
            admitted=True,
            ms=500,
        )
        page = self.page(stop)
        self.assertIn("<td>Current</td><td>2</td><td>2</td><td>1</td><td>0</td>", page)
        self.assertIn("<td>1</td><td>70000</td>", page)
        self.assertIn("<td>Previous</td><td>1</td><td>1</td><td>0</td>", page)

    def test_wireframe_reconciles_and_excludes_other_traffic_and_late_results(self):
        for _ in range(22):
            self.attempt("answer", "full", admitted=True)
        for _ in range(2):
            self.attempt("answer", "denied")
        self.attempt("answer", "cancelled", admitted=True)
        lost = self.attempt(
            "answer", "full", admitted=True, at=END - timedelta(milliseconds=5)
        )
        self.attempt("answer", "full", admitted=True, traffic="member")
        self.attempt(
            "answer", "full", admitted=True, at=self.previous + timedelta(minutes=1)
        )
        for outcome in (
            "complete_results",
            "complete_results",
            "complete_no_hits",
            "incomplete_results",
            "incomplete_no_hits",
            "unverified_results",
            "unverified_no_hits",
            "no_hits",
            "results",
            "no_channel_teams",
            "denied",
            "embedding_error",
            "failed",
            "cancelled",
            None,
        ):
            self.attempt("catalog.search", outcome, service="documentation-system")
        for result in (
            "success",
            "denied",
            "rate_limited",
            "failed",
            "cancelled",
            None,
        ):
            self.attempt(
                "http.request", result, service="gateway", route="/v1/auth/email/start"
            )
        page = self.page()
        self.assertIn("<td>Current</td><td>26</td><td>24</td><td>22</td>", page)
        self.assertIn(
            "<td>Current</td><td>0</td><td>0</td><td>22</td><td>4600</td>", page
        )
        self.assertIn("<td>Previous</td><td>1</td><td>1</td><td>1</td>", page)
        self.assertIn(
            "<td>Current</td><td>15</td><td>2</td><td>1</td><td>1/3</td><td>2</td><td>4</td>"
            "<td>1</td><td>1</td><td>0</td><td>2</td><td>1</td><td>1</td>",
            page,
        )
        for result in ("failed", "cancelled", "unknown"):
            self.assertIn(f"<td>catalog.search</td><td>{result}</td><td>1</td>", page)
        self.assertIn(
            "<td>/v1/auth/email/start</td><td>6</td><td>1</td><td>1</td><td>1</td><td>0</td><td>1</td><td>1</td><td>1</td><td>5</td><td>4600</td>",
            page,
        )
        self.assertNotIn(lost, page)
        self.assertIn("No resource samples imported", page)
        self.assertIn("Missing or stale sources", page)

    def test_unclassified_outcomes_and_cross_minute_route_latency(self):
        self.attempt("answer", "success", admitted=True)
        for result, ms in (("success", 100), ("unknown", 70000), ("full", 150)):
            self.attempt(
                "http.request",
                result,
                ms=ms,
                service="gateway",
                route="/v1/auth/email/start",
            )
        page = self.page()
        self.assertIn(
            "<td>Current</td><td>1</td><td>1</td>"
            + "<td>0</td>" * 10
            + "<td>1</td><td>Unknown</td></tr>",
            page,
        )
        self.assertIn(
            "<td>/v1/auth/email/start</td><td>3</td><td>1</td>"
            + "<td>0</td>" * 5
            + "<td>2</td><td>1</td><td>100</td><td>Unknown</td></tr>",
            page,
        )

    def test_file_import_after_a_gap_keeps_its_own_history(self):
        with TemporaryDirectory() as folder:
            events = Path(folder) / "empty.jsonl"
            events.touch()
            args = Namespace(
                command="import",
                input=events,
                environment="local",
                service="gateway",
                traffic="synthetic",
                until=iso(END - timedelta(hours=2)),
                available_since=None,
            )
            pull(self.db, args, END)
            args.until = iso(END)
            args.available_since = iso(END - timedelta(hours=1))
            self.assertEqual(pull(self.db, args, END)["gaps"], 1)
        self.assertIn(
            f"<td>gateway / file import</td><td>{iso(END)}</td><td>Imported</td><td>1</td>",
            self.page(),
        )

    def test_file_replays_and_lossy_polls_cannot_certify_live_collection(self):
        services = (
            "discord-bot",
            "documentation-system",
            "gateway",
            "team-tracking",
            "verification",
        )
        ids = {s: str(uuid4()) for s in services}
        env_id = str(uuid4())
        with TemporaryDirectory() as folder:
            events = Path(folder) / "empty.jsonl"
            events.touch()
            args = Namespace(
                command="import",
                input=events,
                environment="local",
                traffic="synthetic",
                until=iso(END),
                available_since=None,
                window_seconds=60,
                overlap_seconds=0,
                environment_id=env_id,
            )
            for args.service in services:
                pull(self.db, args, END)
            page = self.page()
            for service in services:
                self.assertIn(
                    f"<td>{service}</td><td>Unknown</td><td>No receipt</td>", page
                )
                self.assertIn(f"<td>{service} / file import</td>", page)
            self.assertIn("Missing or stale sources", page)

            args.command = "railway"
            before = END - timedelta(seconds=20)
            args.until = iso(before)
            for args.service, args.service_id in ids.items():
                rows = (
                    [
                        {
                            "timestamp": iso(before),
                            "message": '{"schema":"misty.unknown"}',
                        }
                    ]
                    if args.service == "gateway"
                    else []
                )
                with patch("collect.railway_rows", return_value=rows):
                    pull(self.db, args, END)
            page = self.page()
            self.assertIn(
                f"<td>gateway / {ids['gateway']}</td><td>{iso(before)}</td><td>Partial read</td>",
                page,
            )
            self.assertIn("Missing or stale sources", page)

            args.service, args.service_id, args.until = (
                "gateway",
                ids["gateway"],
                iso(END),
            )
            with patch("collect.railway_rows", return_value=[]):
                pull(self.db, args, END)
            with self.db:
                self.db.execute(
                    "update sources set last_error='read_failed' where source_id=''"
                )
            page = self.page()
            self.assertIn(
                f"<td>gateway / {ids['gateway']}</td><td>{iso(END)}</td><td>Current</td>",
                page,
            )
            self.assertIn("gateway / file import", page)
            self.assertNotIn("Missing or stale sources", page)

    def test_displayed_periods_require_continuous_live_reads_from_every_feed(self):
        from source_store import record_window

        services = (
            "discord-bot",
            "documentation-system",
            "gateway",
            "team-tracking",
            "verification",
        )
        feeds = [(service, str(uuid4())) for service in services]

        def check(current, previous):
            page = self.page()
            for period, status in (("Current", current), ("Previous", previous)):
                row = (
                    page.split("<th>Received</th>", 1)[1]
                    .split(f"<tr><td>{period}</td>", 1)[1]
                    .split("</tr>", 1)[0]
                )
                self.assertTrue(row.endswith(f"<td>{status}</td>"), row)
            return page

        minute = iso(END - timedelta(minutes=1))
        with self.db:
            for service, feed in feeds:
                self.db.execute(
                    "insert into sources(service,source_id,last_success) values(?,?,?)",
                    (service, feed, iso(END)),
                )
                record_window(self.db, service, feed, minute, iso(END), False)
        check("Partial", "Unknown")
        from health import _period_coverage

        with closing(sqlite3.connect(":memory:")) as snapshot:
            materialize(self.db, snapshot, iso(END - RETENTION))
            with self.db:
                for service, feed in feeds:
                    record_window(
                        self.db, service, feed, iso(self.previous), minute, False
                    )
            self.assertEqual(
                _period_coverage(snapshot, feeds, iso(self.start), iso(END)), "Partial"
            )
            snapshot.execute("drop table health_source_windows")
            self.assertEqual(
                _period_coverage(snapshot, feeds, iso(self.start), iso(END)), "Unknown"
            )
        check("Complete", "Complete")
        with self.db:
            self.db.execute(
                "insert into sources(service,last_success) values('connectors',?)",
                (iso(END),),
            )
        page = check("Partial", "Partial")
        self.assertIn(
            f"connectors / file import</td><td>{iso(END)}</td><td>Imported", page
        )
        extra = str(uuid4())
        with self.db:
            self.db.execute(
                "insert into sources(service,source_id,last_success) values('connectors',?,?)",
                (extra, iso(END)),
            )
            record_window(
                self.db, "connectors", extra, iso(self.previous), iso(END), False
            )
            record_window(
                self.db,
                "connectors",
                extra,
                iso(self.previous),
                iso(self.start - timedelta(milliseconds=1)),
                True,
            )
        check("Complete", "Partial")
        # A rejected receipt from a point poll at the left boundary belongs
        # to the current period; the collector accepts both poll endpoints.
        with self.db:
            record_window(
                self.db, "connectors", extra, iso(self.start), iso(self.start), True
            )
        check("Partial", "Partial")
        with self.db:
            self.db.execute(
                "delete from source_windows where service='connectors' and start=end"
            )

            sibling = str(uuid4())
            self.db.execute(
                "insert into sources(service,source_id) values('documentation-system',?)",
                (sibling,),
            )
            record_window(
                self.db, "documentation-system", sibling, iso(self.start), minute, False
            )
            record_window(
                self.db,
                "documentation-system",
                sibling,
                iso(END - timedelta(seconds=30)),
                iso(END),
                False,
            )
        check("Partial", "Partial")

    def test_sequence_gap_discovery_and_repair_between_snapshots(self):
        from health import _period_coverage
        from source_store import record_window

        feed = str(uuid4())
        left, right = iso(self.start), iso(END)
        participants = {("gateway", feed)}
        self.db.execute(
            "insert into sources(service,source_id,last_success) values('gateway',?,?)",
            (feed, right),
        )
        record_window(self.db, "gateway", feed, left, right, False)
        self.db.commit()

        def coverage(view):
            return _period_coverage(view, participants, left, right, self.db)

        with (
            closing(sqlite3.connect(":memory:")) as clean,
            closing(sqlite3.connect(":memory:")) as lossy,
        ):
            materialize(self.db, clean, iso(self.previous))
            self.assertEqual(coverage(clean), "Complete")
            self.db.execute(
                "insert into sequence_gaps values(?,?,?,?,?,?,?)",
                (feed, "proc", "boot", 2, 2, right, right),
            )
            self.assertEqual(coverage(clean), "Complete")
            self.db.execute("update sequence_gaps set low_at=?,high_at=?", (left, left))
            self.assertEqual(coverage(clean), "Partial")
            self.assertIn("Open sequence gap", self.page())
            materialize(self.db, lossy, iso(self.previous))
            self.db.execute("delete from sequence_gaps")
            self.assertEqual(coverage(lossy), "Partial")
            self.assertNotIn("Open sequence gap", self.page())
            record_window(self.db, "gateway", feed, left, left, True)
            self.assertEqual(coverage(clean), "Partial")

    def test_gap_opened_and_repaired_between_builds_keeps_old_counts_partial(self):
        from health import _period_coverage

        args = Namespace(
            command="railway",
            service="gateway",
            service_id=str(uuid4()),
            environment="local",
            environment_id=str(uuid4()),
            traffic="synthetic",
            until=iso(END),
            available_since=None,
            window_seconds=60,
            overlap_seconds=60,
        )
        left = iso(END - timedelta(minutes=1))
        middle = iso(END - timedelta(seconds=30))
        right = iso(END)

        def poll(sequence):
            stamp = iso(END - timedelta(seconds=20 - sequence))
            receipt = dict(
                schema="misty.telemetry.v1",
                service="gateway",
                environment="local",
                deployment="unknown",
                traffic="synthetic",
                process_id="a" * 16,
                sequence=sequence,
                ts=stamp,
                event_id=uuid4().hex,
                trace_id=uuid4().hex,
                span_id=uuid4().hex[:16],
                operation="login.confirm",
                event_name="start",
                result="started",
                elapsed_ms=0,
                dropped_before=0,
            )
            with patch(
                "collect.railway_rows",
                return_value=[{"timestamp": stamp, "message": json.dumps(receipt)}],
            ):
                self.assertEqual(pull(self.db, args, END)["added"], 1)

        def coverage(view, start=left, end=right):
            return _period_coverage(
                view, {("gateway", args.service_id)}, start, end, self.db
            )

        with (
            closing(sqlite3.connect(":memory:")) as before,
            closing(sqlite3.connect(":memory:")) as after,
        ):
            poll(1)
            materialize(self.db, before, left)
            self.assertEqual(coverage(before), "Complete")
            poll(3)
            self.assertEqual(coverage(before), "Partial")
            poll(2)
            self.assertEqual(coverage(before), "Partial")
            self.assertEqual(coverage(before, left, middle), "Complete")
            materialize(self.db, after, left)
            self.assertEqual(coverage(after), "Complete")
            self.assertEqual(
                before.execute("select count(*) from health_runs").fetchone()[0], 1
            )
            self.assertEqual(
                after.execute("select count(*) from health_runs").fetchone()[0], 3
            )
            after.execute("delete from meta where key='health_repair_revision'")
            self.assertEqual(coverage(after, left, middle), "Partial")

    def test_freshness_uses_real_summaries_and_detects_a_missed_run(self):
        values = {
            "eligible": 40,
            "content_current": 38,
            "content_unknown": 2,
            "index_current": 37,
            "index_unknown": 1,
            "access_current": 39,
            "access_unknown": 0,
        }

        def summary(age):
            self.attempt(
                "catalog.freshness",
                "success",
                service="documentation-system",
                measures=values,
                at=END - timedelta(minutes=age),
                ms=0,
            )

        summary(115)
        self.assertIn("115 min old", self.page())
        self.assertIn("Current document state unknown", self.page())
        summary(35)
        self.assertNotIn("Current document state unknown", self.page())
        self.assertIn("<td>index</td><td>40</td><td>37</td><td>1</td>", self.page())
        self.attempt(
            "catalog.refresh",
            "gaps",
            service="documentation-system",
            at=END - timedelta(minutes=20),
            measures={"attempted": 40, "item_failed": 2, "index_failed": 0},
        )
        self.assertIn("Current document state unknown", self.page())
        self.assertIn("<td>40</td><td>2</td><td>0</td>", self.page())

    def test_invalid_coverage_and_rejected_inputs_stay_visible(self):
        # The wire contract bounds integers separately. An upstream producer can
        # still send counts that cannot describe a single snapshot.
        measures = {
            "eligible": 1,
            "content_current": 1,
            "content_unknown": 1,
            "index_current": 1,
            "index_unknown": 0,
            "access_current": 1,
            "access_unknown": 0,
        }
        self.attempt(
            "catalog.freshness",
            "success",
            service="documentation-system",
            measures=measures,
        )
        with self.db:
            self.db.execute(
                "insert into sources(service,last_success,gaps,drops,rejected) values(?,?,?,?,?)",
                ("documentation-system", iso(END), 2, 3, 4),
            )
        page = self.page()
        self.assertIn("Current document state unknown", page)
        self.assertNotIn("<td>content</td><td>1</td><td>1</td><td>1</td>", page)
        self.assertIn("<td>Imported</td><td>2</td><td>3</td><td>4</td>", page)

    def test_all_configured_physical_sources_contribute_to_coverage_warnings(self):
        api, cron = (
            "1" * 8 + "-aaaa-aaaa-aaaa-" + "1" * 12,
            "2" * 8 + "-aaaa-aaaa-aaaa-" + "2" * 12,
        )
        with self.db:
            self.db.executemany(
                "insert into sources(service,source_id,last_success,last_error,gaps) values(?,?,?,?,?)",
                [
                    ("documentation-system", api, iso(END), None, 0),
                    ("documentation-system", cron, None, "saturated", 1),
                    ("llm", "", None, "read_failed", 0),
                ],
            )
        with self.db:
            self.db.execute(
                "insert into source_windows values(?,?,?,?,?)",
                ("documentation-system", api, 0, iso(self.start), iso(END)),
            )
        page = self.page()
        self.assertIn(
            f"documentation-system / {api}</td><td>{iso(END)}</td><td>Current", page
        )
        self.assertIn(
            f"documentation-system / {cron}</td><td>Unknown</td><td>Read failed", page
        )
        self.assertIn(
            "<td>llm / file import</td><td>Unknown</td><td>Read failed</td>", page
        )
        self.assertIn("Historical gaps, drops and rejections", page)
        from dashboard_ui import sources

        aggregate = {
            r["service"]: (r, state) for r, state in sources(self.db, END, 180)
        }
        self.assertEqual(aggregate["documentation-system"][1], "Read failed")
        self.assertEqual(aggregate["documentation-system"][0]["gaps"], 1)

    def test_legacy_store_keeps_observations_without_attributing_a_live_source(self):
        with self.db:
            self.db.execute("alter table sources rename to previous_sources")
            self.db.execute("""create table sources(service text, last_success text,
                             last_error text, gaps integer, drops integer, rejected integer)""")
            self.db.execute(
                "insert into sources values('gateway',?,null,1,2,3)", (iso(END),)
            )
            self.db.execute("drop table source_windows")
        page = self.page()
        self.assertIn("gateway / unidentified source", page)
        self.assertIn("<td>gateway</td><td>Unknown</td><td>No receipt</td>", page)
        self.assertIn("<td>1</td><td>2</td><td>3</td>", page)

    def test_initial_read_failure_and_recovery(self):
        source = str(uuid4())
        self.assertIn(
            "<td>gateway</td><td>Unknown</td><td>No receipt</td>", self.page()
        )
        with self.db:
            self.db.execute(
                "insert into sources(service,source_id,last_error) values('gateway',?,'read_failed')",
                (source,),
            )
        self.assertIn(
            f"<td>gateway / {source}</td><td>Unknown</td><td>Read failed</td>",
            self.page(),
        )
        with self.db:
            self.db.execute(
                "update sources set last_success=?,last_error=NULL where service='gateway'",
                (iso(END),),
            )
        self.assertIn(
            f"<td>gateway / {source}</td><td>{iso(END)}</td><td>Unverified read</td>",
            self.page(),
        )
        with self.db:
            self.db.execute(
                "insert into source_windows values(?,?,?,?,?)",
                ("gateway", source, 0, iso(self.start), iso(END)),
            )
        self.assertIn(
            f"<td>gateway / {source}</td><td>{iso(END)}</td><td>Current</td>",
            self.page(),
        )

    def test_distinct_resource_samples_within_one_millisecond_reach_the_dashboard(self):
        base = self.start
        observations = [
            (base - timedelta(microseconds=1), 8),
            (base, 1),
            (base + timedelta(microseconds=321), 3),
            (END - timedelta(milliseconds=1), 3),
            (END - timedelta(microseconds=1), 5),
            (END, 20),
        ]
        data = StringIO()
        writer = csv.writer(data)
        writer.writerow(FIELDS)
        for stamp, cpu in observations:
            writer.writerow(
                [
                    "local",
                    "gateway",
                    stamp.isoformat(),
                    cpu,
                    cpu * 1048576,
                    stamp.isoformat(),
                ]
            )
        for _ in range(2):
            data.seek(0)
            import_samples(self.db, "local", data, END)
        page = self.page()
        latest = "2026-11-20T13:59:59.999999Z"
        self.assertIn(
            f"<td>Current</td><td>gateway</td><td>4</td><td>3.000</td><td>5.0</td><td>{latest}</td><td>0</td><td>{latest}</td>",
            page,
        )
        self.assertIn("<td>Previous</td><td>gateway</td><td>1</td><td>8.000</td>", page)
        prune(self.db, base + RETENTION)
        self.assertEqual(
            self.db.execute("select count(*) from railway_samples").fetchone()[0], 5
        )

    def test_stored_blank_deployment_is_unknown_and_can_be_replayed(self):
        from resource_metrics import SCHEMA

        stamp = iso(self.start)
        with self.db:
            self.db.execute(SCHEMA)
            self.db.execute(
                "insert into railway_samples values(?,?,?,?,?)",
                ("gateway", stamp, 1, 1048576, ""),
            )
        with self.subTest(check="dashboard"):
            self.assertIn(f"<td>{stamp}</td><td>60</td><td>Unknown</td>", self.page())
        with self.subTest(check="replay"):
            data = StringIO(",".join(FIELDS) + f"\nlocal,gateway,{stamp},1,1048576,\n")
            self.assertEqual(import_samples(self.db, "local", data, END), 1)
            self.assertEqual(
                self.db.execute("select count(*) from railway_samples").fetchone()[0], 1
            )
            conflicting = StringIO(
                ",".join(FIELDS) + f"\nlocal,gateway,{stamp},1,1048576,{stamp}\n"
            )
            with self.assertRaisesRegex(ValueError, "conflicting sample"):
                import_samples(self.db, "local", conflicting, END)

    def test_resource_cli_rejects_snapshot_and_empty_store_before_writing(self):
        from project import build

        raw = Path(self.db.execute("pragma database_list").fetchone()[2])
        snapshot = raw.with_name("snapshot")
        build(raw, snapshot, "local", END)
        empty = raw.with_name("empty")
        empty.touch(mode=0o600)
        export = raw.with_name("samples.csv")
        export.write_text(
            ",".join(FIELDS)
            + "\nlocal,gateway,"
            + iso(datetime.now(timezone.utc))
            + ",1,200,\n"
        )
        missing = raw.with_name("missing")
        cli = [sys.executable, Path(__file__).with_name("resource_metrics.py")]
        for flags in ([], ["--rebuild"]):
            for path, environment in (
                (snapshot, "local"),
                (empty, "local"),
                (missing, "local"),
                (raw, "staging"),
            ):
                with self.subTest(path=path.name, environment=environment, flags=flags):
                    before = path.read_bytes() if path.exists() else None
                    result = subprocess.run(
                        [*cli, path, environment, export, *flags],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("No samples imported", result.stderr)
                    self.assertEqual(
                        path.read_bytes() if path.exists() else None, before
                    )
            result = subprocess.run(
                [*cli, raw, "local", export, *flags], capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                self.db.execute(
                    "select count(*),sum(memory_bytes) from railway_samples"
                ).fetchone()[:],
                (1, 200),
            )

    def test_rebuild_resource_cli_from_original_exports_is_atomic(self):
        from resource_metrics import SCHEMA

        day = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        prefix = day + "T12:00:00."
        deployed = day + "T11:00:00."
        with self.db:
            self.db.execute(SCHEMA)
            self.db.executemany(
                "insert into railway_samples values(?,?,?,?,?)",
                [
                    ("gateway", prefix + "123Z", 1, 100, ""),
                    ("gateway", prefix + "987Z", 2, 200, deployed + "456Z"),
                ],
            )
        self.attempt("answer", "full")
        raw = Path(self.db.execute("pragma database_list").fetchone()[2])
        cli = [
            sys.executable,
            str(Path(__file__).with_name("resource_metrics.py")),
            str(raw),
            "local",
        ]

        def samples():
            return [
                tuple(row)
                for row in self.db.execute(
                    "select observed_at,deployed_at from railway_samples order by observed_at"
                )
            ]

        original = samples()
        with TemporaryDirectory() as d:
            first, second = Path(d) / "first.csv", Path(d) / "second.csv"
            header = ",".join(FIELDS) + "\n"
            first.write_text(header + f"local,gateway,{prefix}123456Z,1,100,\n")
            second.write_text(header + "invalid\n")

            def run(*args):
                return subprocess.run([*cli, *args], capture_output=True, text=True)

            self.assertNotEqual(run("--rebuild", first, second).returncode, 0)
            self.assertEqual(samples(), original)
            quoted_row = f'local,gateway,{prefix}987654Z,2,200,"{deployed}456789Z"'
            second.write_text(header + quoted_row[:-1])
            for args in [(first, second), ("--rebuild", first, second)]:
                result = run(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(samples(), original)
            second.write_text(header + quoted_row)
            for args in [("--rebuild", first, second), (first, second)]:
                result = run(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    samples(),
                    [
                        (prefix + "123456Z", None),
                        (prefix + "987654Z", deployed + "456789Z"),
                    ],
                )
            self.assertEqual(
                self.db.execute("select count(*) from events").fetchone()[0], 2
            )

    def test_fractional_offsets_and_large_finite_cpu_reach_the_health_view(self):
        base = (END - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:")
        rows = [
            f"local,gateway,{base}10+00:00:00.500000,1e308,50,",
            f"local,gateway,{base}09.500000Z,1e308,50,",
            f"local,gateway,{base}10.000000-00:00:00.500000,1e308,50,",
        ]
        import_samples(
            self.db, "local", StringIO("\n".join([",".join(FIELDS), *rows])), END
        )
        self.assertEqual(
            [
                r[0]
                for r in self.db.execute(
                    "select observed_at from railway_samples order by observed_at"
                )
            ],
            [base + "09.500Z", base + "10.500Z"],
        )
        self.assertIn(f"<td>gateway</td><td>2</td><td>{1e308:.3f}</td>", self.page())

    def test_resource_import_rejects_precision_loss_in_either_timestamp(self):
        header = ",".join(FIELDS) + "\n"
        base = iso(END - timedelta(minutes=2)).split(".")[0]
        for suffix in ("123456789Z", "1234567+00:00"):
            for observed, deployed in ((suffix, ""), ("999999Z", base + "." + suffix)):
                with self.subTest(observed=observed, deployed=deployed):
                    data = f"local,gateway,{base}.{observed},0.5,50,{deployed}\n"
                    with self.assertRaises(ValueError):
                        import_samples(self.db, "local", StringIO(header + data), END)
        for suffix in ("123456000Z", "123456Z"):
            data = f"local,gateway,{base}.{suffix},0.5,50,\n"
            import_samples(self.db, "local", StringIO(header + data), END)
        self.assertEqual(
            self.db.execute("select count(*) from railway_samples").fetchone()[0], 1
        )

    def test_older_resource_import_respects_committed_retention(self):
        floor = END - RETENTION
        header = ",".join(FIELDS) + "\n"

        def sample(at):
            return StringIO(header + f"local,gateway,{at.isoformat()},1,42,\n")

        prune(self.db, END + timedelta(microseconds=1))
        with self.assertRaisesRegex(ValueError, "outside retention"):
            import_samples(self.db, "local", sample(floor), END)
        self.assertEqual(import_samples(self.db, "local", sample(END), END), 1)
        import_samples(self.db, "local", sample(END), END + timedelta(microseconds=2))
        with self.assertRaisesRegex(ValueError, "outside retention"):
            import_samples(
                self.db, "local", sample(floor + timedelta(microseconds=1)), END
            )
        self.assertEqual(
            self.db.execute("select count(*) from railway_samples").fetchone()[0], 1
        )

    def test_failed_first_resource_import_rolls_back_table_creation(self):
        invalid = StringIO(",".join(FIELDS) + "\ninvalid\n")
        with self.assertRaises(ValueError):
            import_samples(self.db, "local", invalid, END)
        self.assertIsNone(
            self.db.execute(
                "select name from sqlite_master where name='railway_samples'"
            ).fetchone()
        )

    def test_resource_import_is_atomic_replay_safe_and_bound_to_environment(self):
        def data(rows):
            stream = StringIO()
            w = csv.writer(stream)
            w.writerow(FIELDS)
            w.writerows(rows)
            stream.seek(0)
            return stream

        row = [
            "local",
            "gateway",
            iso(END - timedelta(minutes=4)),
            0.25,
            104857600,
            iso(END - timedelta(hours=2)),
        ]
        import_samples(self.db, "local", data([row, row]), END)
        page = self.page()
        self.assertIn("<td>0.250</td><td>100.0</td>", page)
        self.assertIn("<td>4</td>", page)
        for index, value in (
            (0, "staging"),
            (1, "private-member"),
            (2, iso(END + timedelta(seconds=2))),
            (2, "0001-01-01T00:00:00+01:00"),
            (5, "9999-12-31T23:59:59-01:00"),
            (3, "NaN"),
            (4, -1),
            (5, iso(END + timedelta(seconds=2))),
        ):
            bad = row.copy()
            bad[index] = value
            extra = row.copy()
            extra[2] = iso(END - timedelta(minutes=9))
            with self.assertRaises(ValueError):
                import_samples(self.db, "local", data([extra, bad]), END)
        with self.assertRaises(ValueError):
            import_samples(self.db, "staging", data([row]), END)
        conflict = row.copy()
        conflict[3] = 0.5
        with self.assertRaises(ValueError):
            import_samples(self.db, "local", data([conflict]), END)
        self.assertEqual(
            self.db.execute("select count(*) from railway_samples").fetchone()[0], 1
        )
        boundary = row.copy()
        boundary[2] = iso(END - RETENTION)
        boundary[5] = ""
        expired = boundary.copy()
        expired[2] = iso(END - RETENTION - timedelta(milliseconds=1))
        with self.assertRaises(ValueError):
            import_samples(self.db, "local", data([boundary, expired]), END)
        self.assertEqual(
            self.db.execute("select count(*) from railway_samples").fetchone()[0], 1
        )
        import_samples(self.db, "local", data([boundary]), END)
        prune(self.db, END)
        self.assertEqual(
            self.db.execute("select count(*) from railway_samples").fetchone()[0], 2
        )
        prune(self.db, END + timedelta(milliseconds=1))
        self.assertEqual(
            self.db.execute("select observed_at from railway_samples").fetchone()[0],
            row[2],
        )


if __name__ == "__main__":
    unittest.main()
