"""Compare the health page with a chronological model of one environment's catalog."""

from contextlib import closing
from datetime import timedelta
from itertools import product
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from dashboard import report_page
from project import build, prune_snapshot, readonly
from store import RETENTION, connect, iso
from test_terminal_conflicts import NOW, START, event, ingest, span


def expected(history, end):
    # A standalone sample covers all changes completed before its read began.
    # A job can change documents at any time until it finishes. Traffic labels
    # select rows for display, while every job writes to the same catalog.
    refreshing = False
    generation = 0
    published = None
    visible_completions = 0
    for when, kind, value in sorted(history):
        if when >= end:
            break
        if kind == "read":
            pending = (value, generation if not refreshing else None)
        elif kind == "publish":
            published = pending
        else:
            refreshing = kind == "start"
            generation += 1
            visible_completions += kind == "finish" and value == "synthetic"
    content, sampled_generation = published
    return content, sampled_generation == generation, visible_completions


class CatalogHistoryTest(unittest.TestCase):
    def test_disputed_openings_survive_replay_and_expire_independently(self):
        from health import _catalog, _cohort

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
        for timestamp, reverse in product((1, 3), (False, True)):
            with (
                self.subTest(timestamp=timestamp, reverse=reverse),
                TemporaryDirectory() as d,
            ):
                raw, offline, rebuilt = (
                    Path(d) / n for n in ("raw", "offline", "rebuilt")
                )
                linked = event(
                    sample,
                    "start",
                    "started",
                    1,
                    link_trace_id="c" * 32,
                    link_span_id="d" * 16,
                )
                plain = event(sample, "start", "started", timestamp)
                finish = event(sample, "end", "success", 4, measures=counts)
                receipts = [linked, plain, finish]
                with closing(connect(raw, "local")) as db:
                    # Upgrade a collector with the old single-opening index.
                    db.execute("drop index if exists span_opening")
                    db.execute(
                        "create unique index if not exists span_start on events(trace_id,span_id) where event_name='start'"
                    )
                    self.assertEqual(ingest(db, d, receipts[-1])["added"], 1)
                with closing(connect(raw, "local")) as db:
                    result = ingest(
                        db, d, *(reversed(receipts) if reverse else receipts)
                    )
                    self.assertEqual(
                        (result.get("added"), result.get("duplicate")), (2, 1)
                    )
                    self.assertEqual(ingest(db, d, *receipts)["duplicate"], 3)
                build(raw, offline, "local", NOW)
                for floor in (0, 2, 4):
                    boundary = START + timedelta(seconds=floor)
                    prune_snapshot(offline, "local", boundary + RETENTION)
                    build(raw, rebuilt, "local", boundary + RETENTION)
                    for path in (offline, rebuilt):
                        with closing(readonly(path, "local")) as snap:
                            end = iso(START + timedelta(seconds=5))
                            page = _catalog(snap, "synthetic", end)
                            self.assertIn("<td>content</td><td>1</td><td>1</td>", page)
                            self.assertEqual(
                                "Current document state unknown" in page,
                                not (floor == 2 and timestamp == 3),
                            )
                            rows, _ = _cohort(
                                snap, "synthetic", iso(boundary), end, iso(boundary)
                            )
                            self.assertEqual(
                                sum(r["n"] for r in rows), int(floor <= timestamp)
                            )

    def test_snapshot_prune_expires_read_start_before_its_terminal(self):
        from health import _catalog

        sample = span("catalog.freshness", "documentation-system")
        counts = dict(
            eligible=2,
            content_current=2,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=1,
        )
        cutoff = START + timedelta(seconds=2)
        with TemporaryDirectory() as d:
            raw, view = Path(d) / "raw", Path(d) / "view"
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(sample, "start", "started", 1),
                    event(sample, "end", "success", 3, measures=counts),
                )
            build(raw, view, "local", NOW)
            prune_snapshot(view, "local", cutoff + RETENTION)
            with closing(readonly(view, "local")) as db:
                page = _catalog(db, "synthetic", iso(START + timedelta(seconds=4)))
                self.assertIn("Read start unknown", page)
                self.assertIn("Current document state unknown", page)
                self.assertIn("<td>content</td><td>2</td><td>2</td>", page)

    def test_offline_prune_matches_rebuild_when_earlier_job_ends_expire(self):
        from health import _catalog

        service = "documentation-system"
        run = span("catalog.refresh", service)
        sample = span("catalog.freshness", service)
        counts = dict(
            eligible=1,
            content_current=1,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=0,
        )
        with TemporaryDirectory() as d:
            raw, offline, rebuilt = (
                Path(d) / name for name in ("raw", "offline", "rebuilt")
            )
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(run, "end", "drained", 1, measures={"attempted": 3}),
                    event(sample, "start", "started", 4),
                    event(sample, "end", "success", 5, measures=counts),
                    event(run, "end", "failed", 6, measures={"attempted": 4}),
                    event(run, "end", "gaps", 9, measures={"attempted": 5}),
                )
            build(raw, offline, "local", NOW)
            for seconds in (2, 6, 7, 9, 10):
                now = START + timedelta(seconds=seconds) + RETENTION
                prune_snapshot(offline, "local", now)
                build(raw, rebuilt, "local", now)
                with (
                    closing(readonly(offline, "local")) as a,
                    closing(readonly(rebuilt, "local")) as b,
                ):
                    for end in range(max(seconds, 5) + 1, 12):
                        period_end = iso(START + timedelta(seconds=end))
                        self.assertEqual(
                            _catalog(a, "synthetic", period_end),
                            _catalog(b, "synthetic", period_end),
                            (seconds, end),
                        )
                    if seconds == 2:
                        page = _catalog(
                            a, "synthetic", iso(START + timedelta(seconds=7))
                        )
                        self.assertIn("Current document state unknown", page)
                        self.assertIn("<td>failed</td>", page)

    def test_pruning_older_snapshot_with_missing_job_receipts_requires_rebuild(self):
        from health import _catalog

        with TemporaryDirectory() as d:
            raw, view = Path(d) / "raw", Path(d) / "view"
            service = "documentation-system"
            run = span("catalog.refresh", service)
            sample = span("catalog.freshness", service)
            counts = dict(
                eligible=1,
                content_current=1,
                content_unknown=0,
                index_current=1,
                index_unknown=0,
                access_current=1,
                access_unknown=0,
            )
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(run, "end", "failed", 1),
                    event(sample, "start", "started", 4),
                    event(sample, "end", "success", 5, measures=counts),
                )
            build(raw, view, "local", NOW)
            with closing(sqlite3.connect(view)) as legacy:
                legacy.execute("drop table health_job_ends")
            now = START + timedelta(seconds=2) + RETENTION
            prune_snapshot(view, "local", now)
            period_end = iso(START + timedelta(seconds=6))
            with closing(readonly(view, "local")) as db:
                page = _catalog(db, "synthetic", period_end)
                self.assertIn("Current document state unknown", page)
                self.assertIn("<td>content</td><td>1</td><td>1</td>", page)
            build(raw, view, "local", now)
            with closing(readonly(view, "local")) as db:
                self.assertNotIn(
                    "Current document state unknown",
                    _catalog(db, "synthetic", period_end),
                )

    def test_expiring_reversed_terminal_preserves_later_refresh_completion(self):
        from health import _catalog

        service = "documentation-system"
        run, sample = (
            span(op, service) for op in ("catalog.refresh", "catalog.freshness")
        )
        counts = dict(
            eligible=1,
            content_current=1,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=0,
        )
        with TemporaryDirectory() as d:
            raw, view, rebuilt = (Path(d) / name for name in ("raw", "view", "rebuilt"))
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(run, "end", "failed", 1),
                    event(run, "start", "started", 3),
                    event(run, "end", "drained", 4),
                    event(sample, "start", "started", 5),
                    event(sample, "end", "success", 6, measures=counts),
                )
            build(raw, view, "local", NOW)
            now = START + timedelta(seconds=2) + RETENTION
            prune_snapshot(view, "local", now)
            build(raw, rebuilt, "local", now)
            with (
                closing(readonly(view, "local")) as a,
                closing(readonly(rebuilt, "local")) as b,
            ):
                at = iso(START + timedelta(seconds=7))
                self.assertNotIn(
                    "Current document state unknown", _catalog(b, "synthetic", at)
                )
                self.assertEqual(
                    _catalog(a, "synthetic", at), _catalog(b, "synthetic", at)
                )

    def test_retention_reconciles_component_rows_after_a_clock_reversal(self):
        run = span("catalog.refresh", "documentation-system")
        with TemporaryDirectory() as d:
            raw, view = Path(d) / "raw", Path(d) / "view"
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(run, "end", "failed", 1, 100),
                    event(run, "start", "started", 3),
                    event(run, "end", "drained", 4, 240),
                )
            build(raw, view, "local", NOW)

            def component(now):
                with (
                    closing(readonly(raw, "local")) as source,
                    closing(readonly(view, "local")) as snap,
                ):
                    page = report_page(
                        snap,
                        source,
                        "local",
                        "health",
                        {"end": iso(START + timedelta(seconds=8))},
                        "lead",
                        now,
                        300,
                    )
                    return page.split("<td>catalog.refresh</td>", 1)[1].split(
                        "</tr>", 1
                    )[0]

            self.assertIn("<td>unknown</td>", component(NOW))
            now = START + timedelta(seconds=2) + RETENTION
            expected = "<td>drained</td><td>1</td><td>1</td><td>240</td>"
            self.assertIn(expected, component(now))
            prune_snapshot(view, "local", now)
            self.assertIn(expected, component(now))
            build(raw, view, "local", now)
            self.assertIn(expected, component(now))

    def test_legacy_cohort_with_an_expired_reversed_end_requires_new_evidence(self):
        run = span("catalog.refresh", "documentation-system")
        with TemporaryDirectory() as d:
            raw, view = Path(d) / "raw", Path(d) / "view"
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(run, "end", "drained", 1, 100),
                    event(run, "start", "started", 3),
                )
            build(raw, view, "local", NOW)
            with closing(sqlite3.connect(view)) as legacy, legacy:
                legacy.execute("drop table health_reversed_observations")
                legacy.execute("update health_runs set sealed=1")
                legacy.execute("""insert into health_minutes select traffic,minute,service,
                    operation,route,0,result,latency,1 from health_runs""")
            now = START + timedelta(seconds=2) + RETENTION
            for pruned in (False, True):
                if pruned:
                    prune_snapshot(view, "local", now)
                with (
                    closing(readonly(raw, "local")) as source,
                    closing(readonly(view, "local")) as snap,
                ):
                    page = report_page(
                        snap,
                        source,
                        "local",
                        "health",
                        {"end": iso(START + timedelta(seconds=8))},
                        "lead",
                        now,
                        300,
                    )
                    self.assertIn("<td>catalog.refresh</td><td>unknown</td>", page)

    def test_fractional_retention_releases_disputed_job_at_first_retained_millisecond(
        self,
    ):
        from store import prune

        run = span("catalog.refresh", "documentation-system")
        with TemporaryDirectory() as d:
            raw, offline, rebuilt = (Path(d) / f for f in ("raw", "offline", "rebuilt"))
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(run, "end", "failed", 1),
                    event(run, "end", "drained", 1.001),
                )
                build(raw, offline, "local", NOW)
                for micros, outcome, events in ((0, "unknown", 2), (1, "drained", 1)):
                    now = START + timedelta(seconds=1, microseconds=micros) + RETENTION
                    prune_snapshot(offline, "local", now)
                    build(raw, rebuilt, "local", now)
                    prune(db, now)
                    self.assertEqual(
                        db.execute("select count(*) from events").fetchone()[0], events
                    )
                    self.assertEqual(
                        db.execute("select result from summaries").fetchone()[0],
                        outcome,
                    )
                    for view in (offline, rebuilt):
                        with (
                            closing(readonly(view, "local")) as snap,
                            closing(readonly(raw, "local")) as source,
                        ):
                            page = report_page(
                                snap,
                                source,
                                "local",
                                "health",
                                {"end": iso(START + timedelta(seconds=2))},
                                "lead",
                                now,
                                300,
                            )
                            self.assertIn(
                                f"<td>{outcome}</td>",
                                page.split("<h2>Catalog evidence</h2>")[1],
                            )
                            self.assertNotIn("Catalog history requires", page)

    def test_third_discovery_outcome_invalidates_intervening_summary(self):
        service = "documentation-system"
        run, sample, newer = (
            span(op, service)
            for op in ("catalog.discovery", "catalog.freshness", "catalog.freshness")
        )
        counts = {
            "eligible": 1,
            **{
                f"{k}_{state}": int(state == "current")
                for k in ("content", "index", "access")
                for state in ("current", "unknown")
            },
        }
        with TemporaryDirectory() as d:
            raw, view = (Path(d) / f for f in ("raw", "view"))
            with closing(connect(raw, "local")) as source:
                ingest(
                    source,
                    d,
                    event(run, "end", "clean", 1),
                    event(run, "end", "failed", 2),
                    event(sample, "start", "started", 3),
                    event(sample, "end", "success", 4, measures=counts),
                    event(run, "end", "gaps", 5),
                    event(newer, "start", "started", 7),
                    event(newer, "end", "success", 8, measures=counts),
                )
            build(raw, view, "local", NOW)
            with (
                closing(readonly(view, "local")) as snap,
                closing(readonly(raw, "local")) as source,
            ):
                for end, current in ((5, True), (6, False), (9, True)):
                    page = report_page(
                        snap,
                        source,
                        "local",
                        "health",
                        {"end": iso(START + timedelta(seconds=end))},
                        "lead",
                        NOW,
                        300,
                    )
                    self.assertEqual(
                        "Current document state unknown" not in page, current, end
                    )

    def test_stale_page_omits_expired_jobs_and_read_start_at_fractional_floor(self):
        service = "documentation-system"
        run, sample = (
            span(op, service) for op in ("catalog.refresh", "catalog.freshness")
        )
        counts = dict(
            eligible=2,
            content_current=1,
            content_unknown=0,
            index_current=1,
            index_unknown=0,
            access_current=1,
            access_unknown=0,
        )
        with TemporaryDirectory() as d:
            raw, view = Path(d) / "raw", Path(d) / "view"
            with closing(connect(raw, "local")) as db:
                ingest(
                    db,
                    d,
                    event(run, "end", "drained", 1, measures={"attempted": 12457}),
                    event(sample, "start", "started", 2),
                    event(sample, "end", "success", 3, measures=counts),
                )
            build(raw, view, "local", NOW)

            def page_at(floor):
                with (
                    closing(readonly(raw, "local")) as source,
                    closing(readonly(view, "local")) as snap,
                ):
                    return report_page(
                        snap,
                        source,
                        "local",
                        "health",
                        {
                            "end": iso(START + timedelta(seconds=9)),
                            "hours": "1",
                            "traffic": "synthetic",
                        },
                        "lead",
                        START + timedelta(seconds=floor) + RETENTION,
                        300,
                    )

            self.assertIn("<td>12457</td>", page_at(1))
            boundary = page_at(2.000001)
            self.assertNotIn("<td>12457</td>", boundary)
            self.assertIn("Read start unknown", boundary)
            self.assertIn("<td>content</td><td>2</td><td>1</td>", boundary)
            expired = page_at(3.000001)
            self.assertIn("No catalog summary received", expired)
            self.assertNotIn("<td>content</td>", expired)
            with closing(connect(raw, "local")) as db:
                ingest(db, d, event(run, "end", "failed", 6))
            build(raw, view, "local", NOW)
            self.assertIn("Catalog history requires a retention prune", page_at(2))
            prune_snapshot(view, "local", START + timedelta(seconds=2) + RETENTION)
            pruned = page_at(2)
            self.assertIn("<td>failed</td>", pruned)
            self.assertIn("Current document state unknown", pruned)
            self.assertNotIn("Catalog history requires", pruned)

    def test_standalone_samples_across_refreshes(self):
        service = "documentation-system"
        counts = dict(
            eligible=9,
            content_unknown=1,
            index_current=8,
            index_unknown=0,
            access_current=9,
            access_unknown=0,
        )
        for traffic, loses_end, reverse in product(
            ("synthetic", "background", "member"), (False, True), (False, True)
        ):
            with (
                self.subTest(traffic=traffic, loses_end=loses_end, reverse=reverse),
                TemporaryDirectory() as d,
            ):
                history = []
                receipts = []
                for content, start in enumerate((1, 6, 11), start=1):
                    sample = span("catalog.freshness", service)
                    history.extend(
                        [(start, "read", content), (start + 1, "publish", content)]
                    )
                    receipts.extend(
                        [
                            event(sample, "start", "started", start),
                            event(
                                sample,
                                "end",
                                "success",
                                start + 1,
                                1000,
                                measures=dict(counts, content_current=content),
                            ),
                        ]
                    )
                run = dict(span("catalog.refresh", service), traffic=traffic)
                history.append((4, "start", traffic))
                receipts.append(event(run, "start", "started", 4))
                if not loses_end:
                    history.append((9, "finish", traffic))
                    receipts.append(event(run, "end", "drained", 9, 5000))
                raw, snapshot = Path(d) / "events", Path(d) / "snapshot"
                with closing(connect(raw, "local")) as db:
                    ingest(db, d, *(reversed(receipts) if reverse else receipts))
                build(raw, snapshot, "local", NOW)
                with (
                    closing(readonly(raw, "local")) as source,
                    closing(readonly(snapshot, "local")) as view,
                ):
                    for cutoff in range(3, 14):
                        content, clean, completions = expected(history, cutoff)
                        page = report_page(
                            view,
                            source,
                            "local",
                            "health",
                            {
                                "end": iso(START + timedelta(seconds=cutoff)),
                                "hours": "1",
                                "traffic": "synthetic",
                            },
                            "lead",
                            NOW,
                            300,
                        )
                        self.assertEqual(
                            "Current document state unknown" in page, not clean, cutoff
                        )
                        self.assertIn(
                            f"<td>content</td><td>9</td><td>{content}</td><td>1</td>",
                            page,
                        )
                        self.assertEqual("<td>drained</td>" in page, bool(completions))
