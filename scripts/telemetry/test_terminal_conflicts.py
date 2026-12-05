"""Exercise contradictory wire observations through collection, replay and the lead projection."""

import json
import sqlite3
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

import collect
from health import _catalog, _cohort
from health_projection import materialize
from store import RETENTION, connect, iso, prune

NOW = datetime(2026, 11, 20, 15, tzinfo=timezone.utc)
START = NOW - timedelta(hours=1, seconds=10)


def event(base, name, result, seconds, elapsed=0, **fields):
    return dict(
        base,
        event_id=uuid4().hex,
        event_name=name,
        result=result,
        ts=iso(START + timedelta(seconds=seconds)),
        elapsed_ms=elapsed,
        **fields,
    )


def span(operation, service):
    return dict(
        schema="misty.telemetry.v1",
        trace_id=uuid4().hex,
        span_id=uuid4().hex[:16],
        process_id="a" * 16,
        service=service,
        operation=operation,
        deployment="unknown",
        traffic="synthetic",
        environment="local",
        dropped_before=0,
    )


def ingest(db, folder, *events, service=None):
    path = Path(folder) / "wire.jsonl"
    path.write_text(
        "".join(
            json.dumps({"timestamp": p["ts"], "message": json.dumps(p)}) + "\n"
            for p in events
        )
    )
    return collect.pull(
        db,
        Namespace(
            command="import",
            service=service or events[0]["service"],
            environment="local",
            traffic="synthetic",
            until=iso(NOW),
            available_since=None,
            input=path,
        ),
        NOW,
    )


class TerminalConflictsTest(unittest.TestCase):
    def test_later_opening_cannot_certify_a_completed_freshness_read(self):
        sample = span("catalog.freshness", "documentation-system")
        counts = dict(
            eligible=1,
            content_current=1,
            index_current=1,
            access_current=1,
            content_unknown=0,
            index_unknown=0,
            access_unknown=0,
        )
        receipts = [
            event(sample, "start", "started", 1),
            event(sample, "end", "success", 2, measures=counts),
            event(sample, "start", "started", 3),
        ]
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as db,
            closing(sqlite3.connect(":memory:")) as view,
        ):
            self.assertEqual(ingest(db, d, *reversed(receipts))["added"], 3)
            view.row_factory = sqlite3.Row
            materialize(db, view, iso(START))
            for cutoff, unknown in ((3, False), (4, True)):
                page = _catalog(
                    view, "synthetic", iso(START + timedelta(seconds=cutoff))
                )
                self.assertIn("<td>content</td><td>1</td><td>1</td>", page)
                self.assertEqual("Current document state unknown" in page, unknown)

    def test_disputed_http_templates_and_parent_edges_survive_ingest(self):
        request = span("http.request", "team-tracking")
        first = event(request, "start", "started", 1, route="/people/by-email")
        second = event(request, "start", "started", 3, route="/people/{person_id}")
        end = event(request, "end", "success", 2)
        other_parent = dict(end, event_id=uuid4().hex, parent_span_id="b" * 16)
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as raw,
            closing(sqlite3.connect(":memory:")) as snap,
        ):
            self.assertEqual(
                ingest(raw, d, second, other_parent, end, first)["added"], 4
            )
            snap.row_factory = sqlite3.Row
            materialize(raw, snap, iso(START))
            for floor, stop, route in (
                (0, 3, first["route"]),
                (0, 4, "other"),
                (3, 4, second["route"]),
            ):
                left = iso(START + timedelta(seconds=floor))
                rows, _ = _cohort(
                    snap, "synthetic", left, iso(START + timedelta(seconds=stop)), left
                )
                self.assertEqual([(r["route"], r["n"]) for r in rows], [(route, 1)])

    def test_replay_order_legacy_upgrade_and_hourly_totals(self):
        answer = span("answer", "discord-bot")
        start = event(answer, "start", "started", 0)
        admitted = event(answer, "admitted", "success", 1)
        first = event(answer, "end", "full", 2, 2000)
        second = event(answer, "end", "failed", 15, 15000)
        independent = event(span("answer", "discord-bot"), "end", "full", 3, 110)
        for old in (False, True):
            for early, late in ((first, second), (second, first)):
                with (
                    self.subTest(old=old, first=early["result"]),
                    TemporaryDirectory() as d,
                ):
                    path = Path(d) / "collector.sqlite"
                    with closing(connect(path, "local")) as db:
                        if old:
                            db.executescript("""
                                drop index span_opening;
                                drop index span_end_observation;
                                create unique index terminal on events(trace_id,span_id,event_name)
                                 where event_name in ('start','end');
                            """)
                        self.assertEqual(ingest(db, d, independent, early)["added"], 2)
                    with (
                        closing(connect(path, "local")) as db,
                        closing(sqlite3.connect(":memory:")) as snap,
                    ):
                        receipts = ingest(db, d, late, admitted, start, early)
                        self.assertEqual(
                            (receipts["added"], receipts["duplicate"]), (3, 1)
                        )
                        self.assertEqual(
                            ingest(db, d, early, late, start, admitted, independent)[
                                "duplicate"
                            ],
                            5,
                        )
                        self.assertEqual(
                            db.execute(
                                "select bucket,result,count,total_ms,max_ms from summaries order by result"
                            ).fetchall(),
                            [
                                ("2026-11-20T13:00:00.000Z", "full", 1, 110, 110),
                                ("2026-11-20T13:00:00.000Z", "unknown", 1, 0, 0),
                            ],
                        )
                        snap.row_factory = sqlite3.Row
                        materialize(db, snap, iso(START))
                        before, median = _cohort(
                            snap, "synthetic", iso(START), second["ts"]
                        )
                        self.assertEqual((before[0]["result"], median), ("full", 2000))
                        after, median = _cohort(snap, "synthetic", iso(START), iso(NOW))
                        self.assertEqual(
                            [
                                (r["result"], r["n"], r["admitted"], r["total_ms"])
                                for r in after
                            ],
                            [("unknown", 1, 1, 0)],
                        )
                        self.assertIsNone(median)

    def test_catalog_conflict_invalidates_success_and_measures_at_disagreement(self):
        base = span("catalog.refresh", "documentation-system")
        start, good, bad = (
            event(base, "start", "started", 0),
            event(base, "end", "drained", 2, 2000, measures={"attempted": 73}),
            event(base, "end", "failed", 3, 3000),
        )
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as db,
            closing(sqlite3.connect(":memory:")) as snap,
        ):
            self.assertEqual(ingest(db, d, bad, good, start)["added"], 3)
            snap.row_factory = sqlite3.Row
            materialize(db, snap, iso(START))
            self.assertEqual(
                snap.execute("select count(*) from health_jobs").fetchone()[0], 1
            )
            before = _catalog(snap, "synthetic", bad["ts"])
            self.assertIn("<td>drained</td>", before)
            self.assertIn("<td>73</td>", before)
            after = _catalog(snap, "synthetic", iso(NOW))
            self.assertIn(
                f"<td>{bad['ts']}</td><td>unknown</td><td>Unknown</td><td>Unknown</td>",
                after,
            )
            self.assertNotIn("<td>73</td>", after)
            rows, _ = _cohort(
                snap, "synthetic", iso(START - timedelta(minutes=1)), iso(NOW)
            )
            self.assertEqual([(r["result"], r["n"]) for r in rows], [("unknown", 1)])

    def test_tied_job_completions_keep_evidence_independent_of_trace_order(self):
        for first_id, second_id in (("a", "b"), ("b", "a")):
            with (
                self.subTest(first=first_id),
                TemporaryDirectory() as d,
                closing(connect(Path(d) / "raw", "local")) as db,
                closing(sqlite3.connect(":memory:")) as snap,
            ):
                good, bad, newer = (
                    dict(
                        span("catalog.refresh", "documentation-system"), trace_id=i * 32
                    )
                    for i in (first_id, second_id, "c")
                )
                clean = event(
                    good, "end", "drained", 5, 5000, measures={"attempted": 20}
                )
                failed = event(bad, "end", "failed", 5, 4000, measures={"attempted": 3})
                later = event(newer, "end", "gaps", 9, 1000, measures={"attempted": 7})
                self.assertEqual(ingest(db, d, later, failed, clean)["added"], 3)
                snap.row_factory = sqlite3.Row
                materialize(db, snap, iso(START))
                tied = _catalog(snap, "synthetic", later["ts"])
                self.assertIn("2 refresh runs share the latest observation time", tied)
                self.assertIn(
                    f"<td>Mixed outcomes</td><td>{clean['ts']}</td><td>{clean['ts']}</td>",
                    tied,
                )
                for disputed in (3, 20):
                    self.assertNotIn(f"<td>{disputed}</td>", tied)
                latest = _catalog(snap, "synthetic", iso(NOW))
                self.assertIn(
                    f"<td>gaps</td><td>{later['ts']}</td><td>{clean['ts']}</td>", latest
                )
                self.assertIn("<td>7</td>", latest)
                self.assertNotIn("share the latest observation time", latest)

    def test_discovery_can_change_the_population_after_a_freshness_read(self):
        service = "documentation-system"
        scan = dict(span("catalog.discovery", service), traffic="background")
        older, newer = (span("catalog.freshness", service) for _ in range(2))
        counts = dict(
            eligible=1,
            content_current=1,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=0,
        )
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as db,
            closing(sqlite3.connect(":memory:")) as snap,
        ):
            ingest(
                db,
                d,
                event(older, "start", "started", 0),
                event(older, "end", "success", 1, measures=counts),
                event(scan, "start", "started", 3),
                event(scan, "end", "continued", 5),
                event(newer, "start", "started", 7),
                event(newer, "end", "success", 8, measures=counts),
            )
            snap.row_factory = sqlite3.Row
            materialize(db, snap, iso(START))
            for cutoff, unknown in ((3, False), (4, True), (6, True), (9, False)):
                with self.subTest(cutoff=cutoff):
                    page = _catalog(
                        snap, "synthetic", iso(START + timedelta(seconds=cutoff))
                    )
                    self.assertIn("<td>content</td><td>1</td><td>1</td>", page)
                    self.assertEqual("Current document state unknown" in page, unknown)

    def test_disputed_job_completion_after_sample_invalidates_it_at_the_conflict(self):
        service = "documentation-system"
        counts = dict(
            eligible=1,
            content_current=1,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=0,
        )
        for operation, result in (
            ("catalog.discovery", "clean"),
            ("catalog.refresh", "drained"),
        ):
            for reverse in (False, True):
                with (
                    self.subTest(operation=operation, reverse=reverse),
                    TemporaryDirectory() as d,
                    closing(connect(Path(d) / "raw", "local")) as db,
                    closing(sqlite3.connect(":memory:")) as snap,
                ):
                    job = dict(span(operation, service), traffic="background")
                    sample, later = (
                        span("catalog.freshness", service) for _ in range(2)
                    )
                    receipts = [
                        event(job, "end", result, 1),
                        event(sample, "start", "started", 2),
                        event(sample, "end", "success", 3, measures=counts),
                        event(job, "end", "failed", 4),
                        event(later, "start", "started", 5),
                        event(later, "end", "success", 6, measures=counts),
                    ]
                    self.assertEqual(
                        ingest(db, d, *(receipts[::-1] if reverse else receipts))[
                            "added"
                        ],
                        6,
                    )
                    snap.row_factory = sqlite3.Row
                    materialize(db, snap, iso(START))
                    for end, unknown in ((4, False), (5, True), (7, False)):
                        with self.subTest(end=end):
                            page = _catalog(
                                snap, "synthetic", iso(START + timedelta(seconds=end))
                            )
                            self.assertIn("<td>content</td><td>1</td><td>1</td>", page)
                            self.assertEqual(
                                "Current document state unknown" in page, unknown
                            )

    def test_delayed_freshness_uses_its_refresh_lineage_and_observed_terminals(self):
        service = "documentation-system"
        first = span("catalog.refresh", service)
        other = span("catalog.refresh", service)
        sample = dict(
            span("catalog.freshness", service),
            link_trace_id=first["trace_id"],
            link_span_id="a" * 16,  # the guard-release HTTP span inside this run
        )
        measures = {
            "eligible": 2,
            "content_current": 1,
            "content_unknown": 0,
            "index_current": 1,
            "index_unknown": 0,
            "access_current": 2,
            "access_unknown": 0,
        }
        wire = [
            event(first, "start", "started", 0),
            event(sample, "start", "started", 2),
            event(first, "end", "drained", 4, 4000),
            event(sample, "end", "success", 5, 3000, measures=measures),
        ]
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as db,
        ):

            def page():
                with closing(sqlite3.connect(":memory:")) as snap:
                    snap.row_factory = sqlite3.Row
                    materialize(db, snap, iso(START))
                    return _catalog(snap, "synthetic", iso(NOW))

            self.assertEqual(ingest(db, d, *reversed(wire))["added"], len(wire))
            self.assertNotIn("Current document state unknown", page())
            # Another run finished while the prior run's read was in flight.
            # Its start was lost. The old sample cannot attest the intervening run.
            terminal = event(other, "end", "drained", 4, 1000)
            self.assertEqual(ingest(db, d, terminal)["added"], 1)
            self.assertIn("Current document state unknown", page())
            self.assertEqual(
                ingest(db, d, event(other, "start", "started", 3))["added"], 1
            )
            self.assertIn("Current document state unknown", page())
            fresh = dict(
                sample,
                trace_id=uuid4().hex,
                span_id=uuid4().hex[:16],
                link_trace_id=other["trace_id"],
            )
            self.assertEqual(
                ingest(
                    db,
                    d,
                    event(fresh, "start", "started", 6),
                    event(fresh, "end", "success", 7, 1000, measures=measures),
                )["added"],
                2,
            )
            self.assertNotIn("Current document state unknown", page())

            # A late terminal from an older, superseded read must not obscure
            # the successful newer sample. Equal start times remain ambiguous.
            stale = span("catalog.freshness", service)
            ingest(
                db,
                d,
                event(stale, "start", "started", 1),
                event(stale, "end", "incomplete", 8, 7000),
            )
            self.assertNotIn("Current document state unknown", page())
            tied = span("catalog.freshness", service)
            ingest(
                db,
                d,
                event(tied, "start", "started", 6),
                event(tied, "end", "success", 8, 2000, measures=measures),
            )
            self.assertIn("Concurrent catalog summaries", page())
            self.assertNotIn("<td>index</td>", page())
            missing_start = span("catalog.freshness", service)
            ingest(
                db,
                d,
                event(missing_start, "end", "success", 9, 1000, measures=measures),
            )
            self.assertIn("Current document state unknown", page())
            self.assertIn("Current at sample", page())

    def test_unfinished_refresh_invalidates_sample_at_selected_cutoff(self):
        service = "documentation-system"
        sample = span("catalog.freshness", service)
        refresh = span("catalog.refresh", service)
        counts = dict(
            eligible=1,
            content_current=1,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=0,
        )

        def page(db, seconds):
            with closing(sqlite3.connect(":memory:")) as snap:
                snap.row_factory = sqlite3.Row
                materialize(db, snap, iso(START))
                return _catalog(
                    snap, "synthetic", iso(START + timedelta(seconds=seconds))
                )

        for traffic in ("synthetic", "background"):
            with (
                self.subTest(traffic=traffic),
                TemporaryDirectory() as d,
                closing(connect(Path(d) / "raw", "local")) as db,
            ):
                refresh["traffic"] = traffic
                ingest(
                    db,
                    d,
                    event(sample, "start", "started", 2),
                    event(sample, "end", "success", 3, 1000, measures=counts),
                    event(refresh, "start", "started", 4),
                )
                warning = "Current document state unknown"
                self.assertNotIn(warning, page(db, 4))
                self.assertIn(warning, page(db, 5))
                self.assertIn("<td>content</td><td>1</td><td>1</td>", page(db, 5))
                newer = span("catalog.freshness", service)
                ingest(
                    db,
                    d,
                    event(newer, "start", "started", 8),
                    event(newer, "end", "success", 9, 1000, measures=counts),
                )
                self.assertIn(warning, page(db, 10))
                # A delayed terminal resolves the interval, including in past views.
                ingest(db, d, event(refresh, "end", "drained", 7, 3000))
                for cutoff in (5, 7, 8):
                    self.assertIn(warning, page(db, cutoff))
                self.assertNotIn(warning, page(db, 10))
                ingest(db, d, event(refresh, "start", "started", 10))
                self.assertNotIn(warning, page(db, 10))
                self.assertIn(warning, page(db, 11))

    def test_freshness_waits_for_its_own_completed_refresh(self):
        service = "documentation-system"
        measures = dict(
            eligible=1,
            content_current=1,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=0,
        )
        for result in (None, "incomplete", "failed", "drained", "gaps"):
            for begin, finish in ((0, 1), (0, 4), (2, 4), (3, 4)):
                with (
                    self.subTest(result=result, begin=begin, finish=finish),
                    TemporaryDirectory() as d,
                    closing(connect(Path(d) / "raw", "local")) as db,
                    closing(sqlite3.connect(":memory:")) as snap,
                ):
                    snap.row_factory = sqlite3.Row
                    run = span("catalog.refresh", service)
                    sample = dict(
                        span("catalog.freshness", service),
                        link_trace_id=run["trace_id"],
                        link_span_id="1" * 16,
                    )
                    ingest(
                        db,
                        d,
                        event(run, "start", "started", begin),
                        *([event(run, "start", "started", 0)] if begin else []),
                        *([event(run, "end", result, finish)] if result else []),
                        event(sample, "start", "started", 2),
                        event(sample, "end", "success", 3, measures=measures),
                    )
                    materialize(db, snap, iso(START))
                    page = _catalog(snap, "synthetic", iso(NOW))
                    assert "<td>content</td><td>1</td><td>1</td>" in page
                    assert ("Current document state unknown" in page) == (
                        begin > 2 or result not in ("drained", "gaps")
                    )

    def test_conflicting_refresh_links_keep_counts_but_cannot_certify_freshness(self):
        service = "documentation-system"
        run = span("catalog.refresh", service)
        sample = span("catalog.freshness", service)
        measures = dict(
            eligible=2,
            content_current=2,
            content_unknown=0,
            index_current=1,
            index_unknown=1,
            access_current=2,
            access_unknown=0,
        )
        good = event(
            sample,
            "end",
            "success",
            3,
            measures=measures,
            link_trace_id=run["trace_id"],
            link_span_id="1" * 16,
        )
        for second in (3, 4):
            with (
                self.subTest(second=second),
                TemporaryDirectory() as d,
                closing(connect(Path(d) / "raw", "local")) as db,
                closing(sqlite3.connect(":memory:")) as snap,
            ):
                snap.row_factory = sqlite3.Row
                other = event(
                    sample,
                    "end",
                    "success",
                    second,
                    measures=measures,
                    link_trace_id=uuid4().hex,
                    link_span_id="2" * 16,
                )
                stats = ingest(
                    db,
                    d,
                    event(run, "end", "drained", 1),
                    event(
                        sample,
                        "start",
                        "started",
                        2,
                        link_trace_id=run["trace_id"],
                        link_span_id="1" * 16,
                    ),
                    good,
                    other,
                    good,
                )
                self.assertEqual(stats["added"], 4)
                self.assertEqual(stats["duplicate"], 1)
                materialize(db, snap, iso(START))
                if second > 3:
                    before = iso(START + timedelta(seconds=second))
                    self.assertNotIn(
                        "Current document state unknown",
                        _catalog(snap, "synthetic", before),
                    )
                page = _catalog(snap, "synthetic", iso(NOW))
                self.assertIn("<td>content</td><td>2</td><td>2</td>", page)
                self.assertIn("Current document state unknown", page)

    def test_freshness_start_and_end_must_identify_the_same_refresh(self):
        run = span("catalog.refresh", "documentation-system")
        sample = span("catalog.freshness", "documentation-system")
        counts = {
            name: 1 if name == "eligible" else 0
            for name in (
                "eligible",
                "content_current",
                "content_unknown",
                "index_current",
                "index_unknown",
                "access_current",
                "access_unknown",
            )
        }
        owner = {"link_trace_id": run["trace_id"], "link_span_id": "a" * 16}
        other = {**owner, "link_trace_id": uuid4().hex}
        for opening, closing_link in [
            (owner, owner),
            ({}, {}),
            (other, owner),
            ({}, owner),
            (owner, {}),
        ]:
            with (
                self.subTest(opening=opening, closing=closing_link),
                TemporaryDirectory() as d,
                closing(connect(Path(d) / "raw", "local")) as db,
                closing(sqlite3.connect(":memory:")) as snap,
            ):
                snap.row_factory = sqlite3.Row
                stats = ingest(
                    db,
                    d,
                    event(run, "end", "drained", 1),
                    event(
                        sample,
                        "end",
                        "success",
                        3,
                        measures=counts,
                        **closing_link,
                    ),
                    event(sample, "start", "started", 2, **opening),
                )
                self.assertEqual(stats["added"], 3)
                materialize(db, snap, iso(START))
                page = _catalog(snap, "synthetic", iso(NOW))
                self.assertIn("<td>content</td><td>1</td><td>0</td>", page)
                self.assertEqual(
                    "Current document state unknown" in page, opening != closing_link
                )

    def test_catalog_does_not_publish_a_read_start_from_the_future(self):
        sample = span("catalog.freshness", "documentation-system")
        counts = {
            "eligible": 1,
            "content_current": 0,
            "content_unknown": 1,
            "index_current": 0,
            "index_unknown": 1,
            "access_current": 0,
            "access_unknown": 1,
        }
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as db,
            closing(sqlite3.connect(":memory:")) as snap,
        ):
            snap.row_factory = sqlite3.Row
            start = event(sample, "start", "started", 4)
            end = event(sample, "end", "success", 2, measures=counts)
            self.assertEqual(ingest(db, d, end, start)["added"], 2)
            materialize(db, snap, iso(START))
            for seconds in (3, 5):
                page = _catalog(
                    snap, "synthetic", iso(START + timedelta(seconds=seconds))
                )
                self.assertIn("Read start unknown", page)
                self.assertIn("Current document state unknown", page)
                self.assertNotIn(start["ts"], page)
                self.assertIn("<td>content</td><td>1</td><td>0</td>", page)

    def test_old_snapshot_keeps_serving_undisputed_catalog_jobs(self):
        with closing(sqlite3.connect(":memory:")) as old:
            old.row_factory = sqlite3.Row
            old.executescript("""
                create table health_jobs(traffic text,operation text,ts text,started text,result text,measures text);
                insert into health_jobs values('synthetic','catalog.refresh','2026-11-20T13:59:52.000Z',
                  '2026-11-20T13:59:50.000Z','drained','{"attempted":12}');
            """)
            page = _catalog(old, "synthetic", iso(NOW))
            self.assertIn("<td>drained</td>", page)
            self.assertIn("<td>12</td>", page)

    def test_old_snapshot_keeps_sample_counts_until_rebuild_can_verify_owner(self):
        run = span("catalog.refresh", "documentation-system")
        sample = dict(
            span("catalog.freshness", "documentation-system"),
            link_trace_id=run["trace_id"],
            link_span_id="b" * 16,
        )
        counts = dict(
            eligible=8,
            content_current=7,
            index_current=6,
            access_current=5,
            content_unknown=0,
            index_unknown=0,
            access_unknown=0,
        )
        start = event(sample, "start", "started", 1)
        end = event(sample, "end", "success", 2, 1000, measures=counts)
        warning = "Current document state unknown"

        def shows_unknown(snapshot):
            snapshot.row_factory = sqlite3.Row
            page = _catalog(snapshot, "synthetic", iso(NOW))
            self.assertIn("<td>content</td><td>8</td><td>7</td>", page)
            return warning in page

        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as raw,
        ):
            ingest(raw, d, start, end)
            with closing(sqlite3.connect(":memory:")) as old:
                old.executescript("""
                    create table meta(key text primary key,value text);
                    create table health_jobs(traffic,operation,ts,started,result,measures);
                    create table health_runs(traffic,operation,started,ended);
                """)
                old.execute(
                    "insert into health_jobs values(?,?,?,?,?,?)",
                    (
                        "synthetic",
                        "catalog.freshness",
                        end["ts"],
                        start["ts"],
                        "success",
                        json.dumps(counts),
                    ),
                )
                self.assertTrue(shows_unknown(old))
            with closing(sqlite3.connect(":memory:")) as snap:
                materialize(raw, snap, iso(START))
                self.assertTrue(shows_unknown(snap))
                ingest(raw, d, event(run, "end", "drained", 3))
                self.assertTrue(shows_unknown(snap))
            with closing(sqlite3.connect(":memory:")) as rebuilt:
                materialize(raw, rebuilt, iso(START))
                self.assertFalse(shows_unknown(rebuilt))
                # Rebuilding from a collector that still discards disputed
                # starts cannot certify the sample either.
                raw.execute("drop index span_opening")
                raw.execute(
                    "create unique index span_start on events(trace_id,span_id) where event_name='start'"
                )
                with closing(sqlite3.connect(":memory:")) as old_collector_view:
                    materialize(raw, old_collector_view, iso(START))
                    self.assertTrue(shows_unknown(old_collector_view))
                # Intermediate projectors retained a group and conflict time but
                # could silently discard a missing link on one of the receipts.
                rebuilt.execute(
                    "delete from meta where key='health_freshness_ownership'"
                )
                self.assertTrue(shows_unknown(rebuilt))

    def test_duration_disagreement_excludes_only_its_sample_before_and_after_sealing(
        self,
    ):
        for late_seconds in (2, 3, 15):
            with (
                self.subTest(late_seconds=late_seconds),
                TemporaryDirectory() as d,
                closing(connect(Path(d) / "raw", "local")) as db,
                closing(sqlite3.connect(":memory:")) as snap,
            ):
                base = span("answer", "discord-bot")
                another = span("answer", "discord-bot")
                start = event(base, "start", "started", 0)
                first = event(base, "end", "full", 2, 500)
                late = event(base, "end", "full", late_seconds, 800)
                zero = event(another, "end", "full", 1, 0)
                wire = [late, zero, event(another, "start", "started", 0), first, start]
                self.assertEqual(ingest(db, d, *wire)["added"], 5)
                self.assertEqual(ingest(db, d, *reversed(wire))["duplicate"], 5)
                self.assertEqual(
                    db.execute(
                        "select result,count,total_ms,max_ms,latency_count from summaries"
                    ).fetchall(),
                    [("full", 2, 0, 0, 1)],
                )
                snap.row_factory = sqlite3.Row
                materialize(db, snap, iso(START))

                def timed(end):
                    rows, median = _cohort(
                        snap, "synthetic", iso(START - timedelta(minutes=1)), end
                    )
                    return [
                        (r["result"], r["n"], r["latency_n"], r["total_ms"])
                        for r in rows
                    ], median

                if late_seconds > 2:
                    self.assertEqual(timed(late["ts"]), ([("full", 2, 2, 500)], 250))
                self.assertEqual(timed(iso(NOW)), ([("full", 2, 1, 0)], 0))

    def test_measure_disagreement_keeps_job_outcome_and_latency(self):
        base = span("catalog.refresh", "documentation-system")
        first = event(base, "end", "drained", 2, 200, measures={"attempted": 7})
        for late_second in (2, 3):
            disputed = event(
                base, "end", "drained", late_second, 200, measures={"attempted": 9}
            )
            with (
                TemporaryDirectory() as d,
                closing(connect(Path(d) / "raw", "local")) as db,
                closing(sqlite3.connect(":memory:")) as snap,
            ):
                self.assertEqual(
                    ingest(db, d, first, disputed, event(base, "start", "started", 0))[
                        "added"
                    ],
                    3,
                )
                self.assertEqual(ingest(db, d, disputed, first)["duplicate"], 2)
                snap.row_factory = sqlite3.Row
                materialize(db, snap, iso(START))
                if late_second > 2:
                    self.assertIn(
                        "<td>7</td>", _catalog(snap, "synthetic", disputed["ts"])
                    )
                html = _catalog(snap, "synthetic", iso(NOW))
                self.assertIn("<td>drained</td>", html)
                self.assertNotIn("<td>7</td>", html)
                self.assertNotIn("<td>9</td>", html)
                self.assertIn("<td>Unknown</td><td>Unknown</td><td>Unknown</td>", html)
                self.assertEqual(
                    db.execute(
                        "select result,count,total_ms,latency_count from summaries"
                    ).fetchall(),
                    [("drained", 1, 200, 1)],
                )

    def test_concurrent_writers_and_upgrade_of_preexisting_numeric_disagreement(self):
        base = span("answer", "discord-bot")
        start = event(base, "start", "started", 0)
        left = event(base, "end", "full", 2, 20)
        right = event(base, "end", "full", 3, 30)
        with TemporaryDirectory() as d:
            path = Path(d) / "raw"
            with closing(connect(path, "local")):
                pass
            ready = Barrier(2)

            def writer(payload):
                with (
                    TemporaryDirectory(dir=d) as folder,
                    closing(connect(path, "local")) as db,
                ):
                    ready.wait(timeout=5)
                    return ingest(db, folder, start, payload)

            with ThreadPoolExecutor(2) as pool:
                result = list(pool.map(writer, [left, right]))
            self.assertEqual(sum(r["added"] for r in result), 3)
            self.assertEqual(sum(r.get("duplicate", 0) for r in result), 1)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(
                    db.execute(
                        "select result,count,latency_count from summaries"
                    ).fetchall(),
                    [("full", 1, 0)],
                )
                db.executescript("""alter table summaries drop column latency_count;
                   update summaries set total_ms=20,max_ms=20;
                   drop index span_end_observation;
                   create unique index span_end_observation on events(trace_id,span_id,ts,result) where event_name='end';""")
            with closing(connect(path, "local")) as upgraded:
                self.assertEqual(
                    upgraded.execute(
                        "select count,latency_count,total_ms,max_ms from summaries"
                    ).fetchall(),
                    [(1, 0, 0, 0)],
                )
                third = event(base, "end", "full", 2, 40)
                self.assertEqual(ingest(upgraded, d, third)["added"], 1)
                self.assertEqual(
                    ingest(upgraded, d, left, right, third)["duplicate"], 3
                )

    def test_prune_keeps_partial_hour_and_reassigns_first_surviving_end(self):
        base = span("answer", "discord-bot")
        events = [
            event(base, "end", "full", 1, 20),
            event(base, "end", "failed", 20, 30),
            event(span("answer", "discord-bot"), "end", "failed", 8, 7),
            event(span("answer", "discord-bot"), "end", "failed", 7, 999),
        ]
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as db,
        ):
            ingest(db, d, *events)
            now = START + RETENTION + timedelta(seconds=8)
            prune(db, now)
            prune(db, now)
            self.assertEqual(
                db.execute(
                    "select bucket,result,count,total_ms,max_ms,latency_count from summaries order by bucket"
                ).fetchall(),
                [
                    ("2026-11-20T13:00:00.000Z", "failed", 1, 7, 7, 1),
                    ("2026-11-20T14:00:00.000Z", "failed", 1, 30, 30, 1),
                ],
            )
            self.assertEqual(db.execute("select count(*) from events").fetchone(), (2,))

    def test_first_shared_event_binds_traffic_service_and_operation_in_both_orders(
        self,
    ):
        base = span("catalog.search", "documentation-system")
        for change in (
            {"traffic": "member"},
            {"operation": "catalog.refresh"},
            {"operation": "http.client", "service": "meeting"},
        ):
            for swapped in (False, True):
                with (
                    self.subTest(change=change, swapped=swapped),
                    TemporaryDirectory() as d,
                    closing(connect(Path(d) / "raw", "local")) as db,
                ):
                    start = event(base, "start", "started", 0)
                    end = event(dict(base, **change), "end", "success", 1, 10)
                    first, other = (end, start) if swapped else (start, end)
                    self.assertEqual(ingest(db, d, first)["added"], 1)
                    self.assertEqual(ingest(db, d, other)["rejected"], 1)
                    self.assertEqual(ingest(db, d, first)["duplicate"], 1)
                    self.assertEqual(
                        db.execute("select sum(rejected) from sources").fetchone(), (1,)
                    )
                    self.assertEqual(
                        db.execute(
                            "select service,traffic,operation,event_name from events"
                        ).fetchall(),
                        [
                            (
                                first["service"],
                                first["traffic"],
                                first["operation"],
                                first["event_name"],
                            )
                        ],
                    )
                    self.assertEqual(
                        db.execute("select count(*) from summaries").fetchone(),
                        (int(swapped),),
                    )

    def test_legacy_recording_marks_do_not_bind_shared_span_metadata(self):
        shared = event(span("answer", "discord-bot"), "end", "full", 2, 100)
        legacy = dict(
            schema="misty.recording.v1",
            ts=shared["ts"],
            trace_id=shared["trace_id"],
            span_id=shared["span_id"],
            elapsed_ms=0,
            dropped_before=0,
            event_name="capture.started",
        )
        with (
            TemporaryDirectory() as d,
            closing(connect(Path(d) / "raw", "local")) as db,
        ):
            self.assertEqual(ingest(db, d, legacy, service="discord-bot")["added"], 1)
            self.assertEqual(ingest(db, d, shared)["added"], 1)
            self.assertEqual(ingest(db, d, shared, legacy)["duplicate"], 2)
