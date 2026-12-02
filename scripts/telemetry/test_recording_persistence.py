"""Replay bot recording marks and independent owner receipts through the collector and UI."""

from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from alerts import evaluate
from collect import pull
from dashboard import report_page
from pilot import fixture
from project import build, readonly
from recording_coverage import covers
from store import connect, iso


class RecordingPersistenceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.raw = Path(temp.name) / "events"
        self.snapshot = Path(temp.name) / "snapshot"
        self.now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
        self.trace = f"{3:032x}"
        self.bot = []
        for service, envelope in fixture(self.now):
            item = json.loads(envelope["message"])
            if item["trace_id"] == self.trace and service == "discord-bot":
                if item["event_name"] not in (
                    "save.confirmed",
                    "link.send_acknowledged",
                    "link.posted",
                ):
                    self.bot.append(item)
        self.write("discord-bot", self.bot)
        # A clean physical bot poll certifies the complete alert window. An
        # offline import alone is enough to prove an error but cannot clear it.
        args = Namespace(
            command="railway",
            service="discord-bot",
            environment="local",
            environment_id=str(uuid4()),
            service_id=str(uuid4()),
            traffic="synthetic",
            until=iso(self.now),
            available_since=None,
            window_seconds=3600,
            overlap_seconds=0,
        )
        with (
            closing(connect(self.raw, "local")) as db,
            patch("collect.railway_rows", return_value=[]),
        ):
            pull(db, args, self.now)

    def write(self, service, events):
        path = self.raw.with_suffix(".jsonl")
        path.write_text(
            "".join(
                json.dumps({"timestamp": e["ts"], "message": json.dumps(e)}) + "\n"
                for e in list(reversed(events)) + events
            )
        )
        args = Namespace(
            command="import",
            service=service,
            environment="local",
            traffic="synthetic",
            until=iso(self.now),
            available_since=None,
            input=path,
        )
        with closing(connect(self.raw, "local")) as db:
            counts = pull(db, args, self.now)
            self.assertEqual(counts.get("rejected", 0), 0)
            self.assertGreaterEqual(counts["duplicate"], len(events))

    def end(self, service, operation, result, **fields):
        return dict(
            dict(
                schema="misty.telemetry.v1",
                service=service,
                operation=operation,
                result=result,
                event_name="end",
                event_id=uuid4().hex,
                span_id=uuid4().hex[:16],
                trace_id=self.trace,
                traffic="synthetic",
                process_id="1" * 16,
                environment="local",
                deployment="unknown",
                elapsed_ms=12,
                dropped_before=0,
                ts=iso(self.now - timedelta(seconds=2)),
            ),
            **fields,
        )

    def state(self):
        build(self.raw, self.snapshot, "local", self.now)
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snapshot, "local")) as snap,
        ):
            [row] = snap.execute(
                "select outcome,save,handoff,link,pdf,cohort from attempts"
            ).fetchall()
            signal = evaluate(raw, snap, "synthetic", self.now, 60, 1, 1, 300)[
                "recording"
            ][0]
            context = {"traffic": "synthetic", "hours": "1"}
            detail = report_page(
                snap,
                raw,
                "local",
                "attempt/" + self.trace,
                context,
                "developer",
                self.now,
                300,
            )
            # Raw milestones remain visible. Each actual link targets an operator view.
            self.assertNotIn("operation=recording", detail)
            self.assertIn("capture.started", detail)
            return tuple(row), signal

    def test_speech_flush_timeout_preserves_delivery_but_prevents_completion(self):
        self.write("discord-bot", [dict(self.bot[-1], event_name="link.posted")])
        self.assertEqual(self.state()[0][0], "complete")
        flush = self.end("meeting", "meeting.speech_flush", "timed_out")
        self.write("meeting", [flush])
        row, alert = self.state()
        self.assertEqual(
            (row[0], row[3], row[4], alert),
            ("observed_error", "link.posted", "pdf.posted", "breach"),
        )
        self.write("meeting", [dict(flush, event_id=uuid4().hex, result="success")])
        row, alert = self.state()
        self.assertEqual((row[0], alert), ("unconfirmed", "unknown"))

    def test_delivery_clock_cannot_start_before_capture(self):
        # A backwards producer-clock adjustment leaves the delivery receipts
        # intact, but wall time cannot measure this stop-to-delivery interval.
        rows = []
        for service, envelope in fixture(self.now):
            item = json.loads(envelope["message"])
            if service == "discord-bot" and item["trace_id"] == f"{1:032x}":
                if item["event_name"] == "capture.stop_requested":
                    item["ts"] = iso(self.now - timedelta(minutes=55))
                rows.append(item)
        self.write("discord-bot", rows)
        build(self.raw, self.snapshot, "local", self.now)
        with closing(readonly(self.snapshot, "local")) as snap:
            row = snap.execute(
                "select outcome,pdf,latency_ms from attempts where trace_id=?",
                (f"{1:032x}",),
            ).fetchone()
            self.assertEqual(tuple(row), ("complete", "pdf.posted", None))

    def test_delivery_timing_survives_drain_timeout_only_when_receipts_exist(self):
        # The real stop path returns minutes after a drain timeout and can post the PDF.
        rows = []
        for service, envelope in fixture(self.now):
            if service != "discord-bot":
                continue
            item = json.loads(envelope["message"])
            if item["trace_id"] not in {f"{1:032x}", f"{2:032x}"}:
                continue
            if item["event_name"] == "stop.drain_confirmed":
                item["event_name"] = "stop.drain_timed_out"
            rows.append(item)
        self.write("discord-bot", rows)
        build(self.raw, self.snapshot, "local", self.now)
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snapshot, "local")) as snap,
        ):
            results = [
                tuple(row)
                for row in snap.execute(
                    "select outcome,latency_ms from attempts order by trace_id"
                )
            ]
            overview = report_page(
                snap,
                raw,
                "local",
                "overview",
                {"traffic": "synthetic"},
                "lead",
                self.now,
                300,
            )
        self.assertIn(
            "<td>PDF only</td><td>0</td><td>1</td><td>1</td><td>0</td>"
            "<td>0.0%</td><td>1200 ms</td><td>—</td><td>1</td>",
            overview,
        )
        # Normal PDF delivery, voice loss, and saved output still missing its link.
        self.assertEqual(
            results,
            [("observed_error", 1200), ("interrupted", None), ("unconfirmed", None)],
        )

    def test_catalog_terminal_failure_survives_bot_restart_and_can_recover(self):
        catalog = "documentation-system"
        self.write(catalog, [self.end(catalog, "catalog.advance", "failed")])
        self.assertEqual(self.state()[1], "unknown")
        self.write(catalog, [self.end(catalog, "catalog.advance", "save_failed")])
        row, signal = self.state()
        self.assertEqual(
            (row[:3], signal), (("observed_error", "save.failed", "accepted"), "breach")
        )
        self.write(catalog, [self.end(catalog, "catalog.advance", "confirmed")])
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snapshot, "local")) as snap,
        ):
            self.assertEqual(
                evaluate(raw, snap, "synthetic", self.now, 60, 1, 1, 300)["recording"][
                    0
                ],
                "unknown",
            )
        row, signal = self.state()
        self.assertEqual((row[1], signal), ("save.confirmed", "unknown"))

    def check_catalog_state_after_exhaustion(self, event, expected_signal):
        self.write(
            "meeting", [self.end("meeting", "meeting.handoff_recovery", "failed")]
        )
        row, signal = self.state()
        self.assertEqual((row[2], signal), ("exhausted", "breach"))
        self.write("discord-bot", [dict(self.bot[-1], event_name=event)])
        row, signal = self.state()
        self.assertEqual((row[1], row[2], signal), (event, "accepted", expected_signal))

    def test_bot_receipt_confirms_pending_save_after_handoff_exhaustion(self):
        self.write(
            "meeting", [self.end("meeting", "meeting.handoff_recovery", "failed")]
        )
        row, signal = self.state()
        self.assertEqual((row[2], signal), ("exhausted", "breach"))
        self.write("discord-bot", [dict(self.bot[-1], event_name="save.accepted")])
        row, signal = self.state()
        self.assertEqual(
            (row[1], row[2], signal), ("save.pending", "accepted", "unknown")
        )

    def test_uncertain_create_proves_handoff(self):
        self.check_catalog_state_after_exhaustion("save.uncertain", "unknown")

    def test_unavailable_catalog_record_proves_handoff(self):
        self.check_catalog_state_after_exhaustion("save.unavailable", "unknown")

    def test_failed_save_proves_handoff_but_keeps_save_breach(self):
        self.check_catalog_state_after_exhaustion("save.failed", "breach")

    def test_explicit_failure_wins_a_tie_with_unavailable_status(self):
        self.write(
            "discord-bot",
            [
                dict(self.bot[-1], event_name=event)
                for event in ("save.failed", "save.unavailable")
            ],
        )
        row, signal = self.state()
        self.assertEqual((row[1], signal), ("save.failed", "breach"))

    def test_lost_discord_reply_withdraws_a_prior_delivery_breach(self):
        # A definite rejection is followed by a retry with a lost reply. A
        # restarted worker later finds the Discord message and records its receipt.
        def mark(name, seconds_ago):
            return dict(
                self.bot[-1],
                event_name=name,
                ts=iso(self.now - timedelta(seconds=seconds_ago)),
            )

        self.write("discord-bot", [mark("save.confirmed", 5), mark("link.failed", 4)])
        row, alert = self.state()
        self.assertEqual((row[3], alert), ("link.failed", "breach"))
        self.write("discord-bot", [mark("link.uncertain", 3)])
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snapshot, "local")) as snap,
        ):
            self.assertEqual(
                evaluate(raw, snap, "synthetic", self.now, 60, 1, 1, 300)["recording"][
                    0
                ],
                "unknown",
            )
        row, alert = self.state()
        self.assertEqual(
            (row[0], row[3], alert), ("unconfirmed", "link.uncertain", "unknown")
        )
        self.write("discord-bot", [mark("link.posted", 1)])
        row, alert = self.state()
        self.assertEqual(
            (row[0], row[3], alert), ("complete", "link.posted", "healthy")
        )

    def test_exhausted_handoff_alerts_until_durability_is_observed(self):
        meeting, catalog = "meeting", "documentation-system"
        initial, signal = self.state()
        self.assertEqual(
            (initial[0], initial[1], signal), ("unconfirmed", "save.pending", "unknown")
        )
        self.write(meeting, [self.end(meeting, "meeting.handoff_recovery", "failed")])
        exhausted, signal = self.state()
        self.assertEqual(
            exhausted[:5],
            ("observed_error", "unknown", "exhausted", "link.pending", "pdf.posted"),
        )
        self.assertEqual(signal, "breach")
        self.write(catalog, [self.end(catalog, "catalog.accept", "success")])
        accepted, signal = self.state()
        self.assertEqual(
            (accepted[0], accepted[1], accepted[2], signal),
            ("unconfirmed", "save.pending", "accepted", "unknown"),
        )
        self.write(catalog, [self.end(catalog, "catalog.advance", "confirmed")])
        self.write(
            "discord-bot",
            [
                dict(
                    self.bot[-1],
                    event_name=mark,
                    ts=iso(self.now - timedelta(seconds=1)),
                )
                for mark in ("save.pending", "save.unavailable")
            ],
        )
        saved, signal = self.state()
        self.assertEqual(
            saved[:5],
            ("unconfirmed", "save.confirmed", "accepted", "link.pending", "pdf.posted"),
        )
        self.assertEqual(signal, "unknown")
        self.write(
            "discord-bot",
            [
                dict(
                    self.bot[-1],
                    event_name="link.acknowledged",
                    ts=iso(self.now - timedelta(seconds=1)),
                )
            ],
        )
        delivered, signal = self.state()
        self.assertEqual(
            (delivered[0], delivered[3], delivered[5], signal),
            ("complete", "link.acknowledged", initial[5], "healthy"),
        )

    def test_verified_link_receipt_supersedes_exhausted_handoff_after_restart(self):
        meeting = "meeting"
        self.write(meeting, [self.end(meeting, "meeting.handoff_recovery", "failed")])
        self.assertEqual(self.state()[1], "breach")
        # The recovery worker verified the saved record and Discord message.
        # It stopped before emitting another catalog or bot save observation.
        self.write(
            "discord-bot",
            [
                dict(
                    self.bot[-1],
                    event_name="link.acknowledged",
                    span_id="b" * 16,
                    ts=iso(self.now - timedelta(seconds=1)),
                )
            ],
        )
        row, alert = self.state()
        self.assertEqual(
            row[:5],
            (
                "complete",
                "save.confirmed",
                "accepted",
                "link.acknowledged",
                "pdf.posted",
            ),
        )
        self.assertEqual(alert, "healthy")

    def test_recording_save_requires_start_and_end_to_agree_on_the_link(self):
        service = "documentation-system"
        end = self.end(
            service,
            "catalog.advance",
            "confirmed",
            trace_id=uuid4().hex,
            link_trace_id=self.trace,
            link_span_id=self.bot[0]["span_id"],
        )
        self.write(service, [end])
        self.assertEqual(self.state()[0][1], "save.confirmed")
        start = dict(
            end,
            event_name="start",
            result="started",
            event_id=uuid4().hex,
            ts=iso(self.now - timedelta(seconds=3)),
            link_trace_id=uuid4().hex,
        )
        self.write(service, [start])
        self.assertEqual(self.state()[0][1], "save.pending")

    def test_disputed_start_receipt_retracts_save_confirmation(self):
        service = "documentation-system"
        end = self.end(service, "catalog.advance", "confirmed")
        start = dict(end, event_name="start", result="started", event_id=uuid4().hex)
        self.write(service, [start, end])
        self.assertEqual(self.state()[0][1], "save.confirmed")
        # A second start receipt disputes the original recording association.
        self.write(
            service,
            [
                dict(
                    start,
                    event_id=uuid4().hex,
                    link_trace_id=uuid4().hex,
                    link_span_id=self.bot[0]["span_id"],
                )
            ],
        )
        self.assertEqual(self.state()[0][1], "save.pending")

    def test_late_link_correction_invalidates_coverage_for_the_original_recording(self):
        service = "documentation-system"
        original = self.end(
            service,
            "catalog.advance",
            "confirmed",
            trace_id=uuid4().hex,
            link_trace_id=self.trace,
            link_span_id=self.bot[0]["span_id"],
        )
        self.write(service, [original])
        self.assertEqual(self.state()[0][1], "save.confirmed")
        end = self.now
        self.now += timedelta(seconds=1)
        correction = dict(
            original, ts=iso(self.now), event_id=uuid4().hex, link_trace_id=uuid4().hex
        )
        self.write(service, [correction])
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snapshot, "local")) as snap,
        ):
            self.assertFalse(
                covers(
                    snap,
                    raw,
                    "discord-bot",
                    end - timedelta(hours=1),
                    end,
                    traffic="synthetic",
                )
            )
        self.assertEqual(self.state()[0][1], "save.pending")

    def test_late_parent_receipt_makes_a_previously_unlinked_save_count(self):
        parent = self.end("meeting", "meeting.finalize", "success")
        receipt = self.end(
            "documentation-system",
            "catalog.advance",
            "confirmed",
            trace_id=uuid4().hex,
            link_trace_id=self.trace,
            link_span_id=parent["span_id"],
        )
        self.write("documentation-system", [receipt])
        self.assertEqual(self.state()[0][1], "save.pending")
        self.write("meeting", [parent])
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snapshot, "local")) as snap,
        ):
            self.assertFalse(
                covers(
                    snap,
                    raw,
                    "discord-bot",
                    self.now - timedelta(hours=1),
                    self.now,
                    traffic="synthetic",
                )
            )
        self.assertEqual(self.state()[0][1], "save.confirmed")

    def test_disputed_save_link_at_same_millisecond_does_not_confirm_recording(self):
        service = "documentation-system"
        receipt = self.end(service, "catalog.advance", "confirmed")
        self.write(service, [receipt])
        self.assertEqual(self.state()[0][1], "save.confirmed")
        disputed = dict(
            receipt,
            event_id=uuid4().hex,
            link_trace_id=uuid4().hex,
            link_span_id=uuid4().hex[:16],
        )
        self.write(service, [disputed])
        self.assertEqual(self.state()[0][1], "save.pending")

    def test_bot_confirmed_save_survives_a_later_removal_without_catalog_spans(self):
        now = self.now - timedelta(seconds=3)
        self.write(
            "discord-bot",
            [
                dict(self.bot[-1], event_name="save.confirmed", ts=iso(now)),
                dict(
                    self.bot[-1],
                    event_name="save.unavailable",
                    ts=iso(now + timedelta(seconds=1)),
                ),
                dict(
                    self.bot[-1],
                    event_name="link.disabled",
                    ts=iso(now + timedelta(seconds=1)),
                ),
            ],
        )
        row, signal = self.state()
        self.assertEqual(
            row[:5],
            (
                "unconfirmed",
                "save.confirmed",
                "accepted",
                "link.disabled",
                "pdf.posted",
            ),
        )
        self.assertEqual(signal, "unknown")

    def test_unrelated_calls_and_disputed_spans_do_not_prove_a_save(self):
        catalog = "documentation-system"
        disputed = self.end(catalog, "catalog.advance", "confirmed")
        self.write(
            catalog,
            [
                self.end(catalog, "catalog.advance", "confirmed", traffic="member"),
                self.end(catalog, "catalog.advance", "confirmed", trace_id="c" * 32),
                self.end(
                    catalog,
                    "catalog.advance",
                    "confirmed",
                    trace_id="b" * 32,
                    link_trace_id=self.trace,
                    link_span_id="f" * 16,
                ),
                self.end(catalog, "catalog.writer_create", "success"),
                self.end(catalog, "catalog.advance", "failed"),
                disputed,
                dict(disputed, result="failed", event_id=uuid4().hex),
            ],
        )
        ambiguous, signal = self.state()
        self.assertEqual(
            (ambiguous[0], ambiguous[1], signal),
            ("unconfirmed", "save.pending", "unknown"),
        )
        self.write(
            catalog,
            [
                self.end(
                    catalog,
                    "catalog.advance",
                    "confirmed",
                    trace_id="a" * 32,
                    link_trace_id=self.trace,
                    link_span_id=self.bot[0]["span_id"],
                )
            ],
        )
        recovered, _ = self.state()
        self.assertEqual(
            (recovered[0], recovered[1], recovered[3]),
            ("unconfirmed", "save.confirmed", "link.pending"),
        )

    def test_tree_uses_all_retained_terminals_for_displayed_spans(self):
        service = "documentation-system"
        operation = "catalog.writer_create"
        early = iso(self.now - timedelta(minutes=8))
        late = iso(self.now - timedelta(minutes=2))
        duration = self.end(service, operation, "success", ts=early, elapsed_ms=321)
        outcome = self.end(service, operation, "success", ts=early, elapsed_ms=123)
        open_call = self.end(
            service, operation, "started", ts=early, event_name="start", elapsed_ms=0
        )
        delayed = dict(open_call, span_id=uuid4().hex[:16], event_id=uuid4().hex)
        self.write(service, [duration, outcome, open_call, delayed])
        middle = iso(self.now - timedelta(minutes=5))
        self.write(
            service,
            [
                self.end(service, "catalog.writer_search", "success", ts=middle)
                for _ in range(500)
            ],
        )
        build(self.raw, self.snapshot, "local", self.now)
        params = {"traffic": "synthetic", "end": iso(self.now)}

        def page(view, **filters):
            with (
                closing(readonly(self.raw, "local")) as raw,
                closing(readonly(self.snapshot, "local")) as snap,
            ):
                return report_page(
                    snap,
                    raw,
                    "local",
                    view,
                    params | filters,
                    "developer",
                    self.now,
                    300,
                )

        def tree():
            html = page("attempt/" + self.trace)
            self.assertIn("first 500 observations", html)
            return html.split("<h2>Call tree</h2>")[1]

        def cell(span, elapsed):
            return f"<td>{span['span_id']}</td><td>Root</td><td>{elapsed}</td>"

        initial = tree()
        self.assertIn(cell(duration, "321 ms"), initial)
        self.assertIn(cell(delayed, "—"), initial)
        self.write(
            service,
            [
                dict(duration, ts=late, elapsed_ms=789, event_id=uuid4().hex),
                dict(outcome, ts=late, result="failed", event_id=uuid4().hex),
                dict(
                    delayed,
                    ts=late,
                    event_name="end",
                    result="success",
                    parent_span_id=self.bot[0]["span_id"],
                    elapsed_ms=456,
                    event_id=uuid4().hex,
                ),
            ],
        )

        # The raw investigation leads the component snapshot. Its visible spans
        # already incorporate the new end and the two disputes beyond the limit.
        def assert_timings():
            current = tree()
            for call in (duration, outcome, open_call):
                self.assertIn(cell(call, "—"), current)
            self.assertIn(
                f"<td>{delayed['span_id']}</td><td>Disputed parent or linked span</td><td>456 ms</td>",
                current,
            )

        assert_timings()
        build(self.raw, self.snapshot, "local", self.now)
        assert_timings()
        component = page("component", service=service, operation=operation)
        self.assertIn(
            "4 observed calls · Median 456 ms · p95 — · 1 timed samples", component
        )

    def test_investigation_reports_overflow_at_the_linked_trace_limit(self):
        service = "documentation-system"
        calls = [
            self.end(
                service,
                "catalog.writer_search",
                "success",
                trace_id=f"{i + 1000:032x}",
                span_id=f"{i + 1000:016x}",
                link_trace_id=self.trace,
                link_span_id=self.bot[0]["span_id"],
            )
            for i in range(101)
        ]
        self.write(service, calls[:100])
        build(self.raw, self.snapshot, "local", self.now)

        def investigation():
            with (
                closing(readonly(self.raw, "local")) as raw,
                closing(readonly(self.snapshot, "local")) as snap,
            ):
                return report_page(
                    snap,
                    raw,
                    "local",
                    "attempt/" + self.trace,
                    {"traffic": "synthetic", "end": iso(self.now)},
                    "developer",
                    self.now,
                    300,
                )

        notice = "Timeline limited to the recording and 100 linked traces."
        page = investigation()
        self.assertNotIn(notice, page)
        self.assertEqual(page.count("catalog.writer_search</a>"), 100)
        # A new linked trace arrives while the published snapshot stays fixed.
        self.write(service, calls[100:])
        page = investigation()
        self.assertIn(notice, page)
        self.assertNotIn("first 500 observations", page)
        self.assertEqual(sum(f"<td>{c['span_id']}</td>" in page for c in calls), 100)

    def test_tree_only_links_to_spans_in_its_component_view(self):
        service = "documentation-system"
        earlier = iso(self.now - timedelta(minutes=8))
        later = iso(self.now - timedelta(minutes=2))
        self.write(
            service,
            [
                self.end(service, "catalog.advance", "confirmed", ts=earlier),
                self.end(service, "catalog.writer_create", "success", ts=later),
                self.end(
                    service,
                    "catalog.writer_search",
                    "success",
                    ts=earlier,
                    traffic="background",
                    trace_id="e" * 32,
                    link_trace_id=self.trace,
                    link_span_id=self.bot[0]["span_id"],
                ),
            ],
        )
        build(self.raw, self.snapshot, "local", self.now)
        # The previous snapshot has no entry for this new receipt yet.
        self.write(
            service, [self.end(service, "catalog.writer_share", "success", ts=earlier)]
        )
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snapshot, "local")) as snap,
        ):
            q = {"traffic": "synthetic", "end": iso(self.now - timedelta(minutes=4))}
            detail = report_page(
                snap,
                raw,
                "local",
                "attempt/" + self.trace,
                q,
                "developer",
                self.now,
                300,
            )
            tree = detail.split("<h2>Call tree</h2>")[1]
            self.assertIn("operation=catalog.advance", tree)
            for op in (
                "catalog.writer_create",
                "catalog.writer_search",
                "catalog.writer_share",
            ):
                self.assertIn(op, tree)
                self.assertNotIn("operation=" + op, tree)
            self.assertNotIn("operation=recording", tree)
            page = report_page(
                snap,
                raw,
                "local",
                "component",
                dict(q, service=service, operation="catalog.advance"),
                "developer",
                self.now,
                300,
            )
            self.assertIn("1 observed calls", page)
