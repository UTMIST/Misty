"""Wireframe denominators, source age, route grouping and private resource import."""

import csv
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import sqlite3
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

    def page(self, end=END):
        with closing(sqlite3.connect(":memory:")) as snapshot:
            snapshot.row_factory = sqlite3.Row
            materialize(self.db, snapshot, iso(END - timedelta(days=29)))
            snapshot.execute("create table meta(key text,value text)")
            snapshot.execute("insert into meta values('generated',?)", (iso(END),))

            # The online lead route may inspect the latest source coverage.
            # Deny every read of the raw events, resource samples or summaries.
            def authorize(action, table, column, db, trigger):
                if action == sqlite3.SQLITE_READ and table not in (
                    "meta",
                    "sources",
                    "source_windows",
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
                    END,
                    300,
                )
            finally:
                self.db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)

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
            + "<td>1</td></tr>",
            page,
        )
        self.assertIn(
            "<td>/v1/auth/email/start</td><td>3</td><td>1</td>"
            + "<td>0</td>" * 5
            + "<td>2</td><td>1</td><td>100</td></tr>",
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
            f"<td>gateway / file import</td><td>{iso(END)}</td><td>Current</td><td>1</td>",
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
        self.assertIn("<td>Current</td><td>2</td><td>3</td><td>4</td>", page)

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
