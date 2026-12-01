"""Check historical collection coverage and observed recording outcomes."""

from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import collect
from alerts import evaluate
from dashboard import report_page
from project import build, prune_snapshot, readonly
from store import RETENTION, connect, iso

T0 = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
ENV = "12345678-abcd-abcd-abcd-000000000001"
BOT = "12345678-abcd-abcd-abcd-000000000002"
OTHER = "12345678-abcd-abcd-abcd-000000000003"
NO_OBSERVED_ATTEMPTS = "No recording attempts observed in the selected period."


def wire(name, when, *, drops=0, trace="e" * 32):
    record = dict(
        schema="misty.recording.v1",
        trace_id=trace,
        span_id="a" * 16,
        event_name=name,
        ts=iso(when),
        elapsed_ms=2,
        dropped_before=drops,
    )
    return {"timestamp": record["ts"], "message": json.dumps(record)}


class RecordingCoverage(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "events"
        self.snap = Path(tmp.name) / "snapshot"
        self.db = connect(self.raw, "local")
        self.addCleanup(self.db.close)

    def poll(
        self,
        end,
        rows,
        *,
        lower=None,
        source=BOT,
        traffic="member",
        rolling=False,
        overlap=0,
        service="discord-bot",
    ):
        args = Namespace(
            command="railway",
            service=service,
            environment="local",
            environment_id=ENV,
            service_id=source,
            traffic=traffic,
            until=None if rolling else iso(end),
            available_since=iso(lower) if lower else None,
            window_seconds=3600,
            overlap_seconds=overlap,
        )
        with patch.object(
            collect,
            "railway_rows",
            side_effect=rows if isinstance(rows, Exception) else None,
            return_value=rows,
        ):
            return collect.pull(self.db, args, end)

    def page(self, end, *, now=None, traffic="member", rebuild=True):
        now = now or end
        if rebuild:
            build(self.raw, self.snap, "local", now)
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snap, "local")) as snap,
        ):
            return report_page(
                snap,
                raw,
                "local",
                "overview",
                {"traffic": traffic, **({"end": iso(end)} if end else {}), "hours": 1},
                "lead",
                now,
                300,
            )

    def test_recording_completed_while_tracing_disabled_leaves_activity_unknown(self):
        # The recorder and PDF poster establish an independent count. stdout is
        # what the collector would receive from this recording with tracing off.
        run = subprocess.run(
            ["node", "--input-type=module"],
            cwd=Path(__file__).resolve().parents[2] / "discord-bot",
            input="""
                import assert from 'node:assert/strict';
                import {createMeetingSurface} from './src/meeting/meetingSurface.js';
                let starts = 0, pdfs = 0;
                const surface = createMeetingSurface({
                    meetingClient: {
                        openStream: () => ({endAudio() {}, close() {}}),
                        stop: async () => ({pdf_b64: 'cGRm'}),
                    },
                    makeRecorder: () => ({start: async () => starts++, stop: async () => {}}),
                    poster: async () => pdfs++,
                });
                const start = await surface.start({
                    guildId: '1', voiceChannel: {id: '2'}, textChannel: {id: '3'}, save: false,
                });
                const stop = await surface.stop('1');
                assert.deepEqual([start.status, stop.status, starts, pdfs], ['recording','stopped',1,1]);
            """,
            text=True,
            capture_output=True,
            check=True,
        )
        end = T0 + HOUR
        self.poll(
            end,
            [
                {"timestamp": iso(end), "message": line}
                for line in run.stdout.splitlines()
            ],
        )
        page = self.page(end)
        self.assertIn(NO_OBSERVED_ATTEMPTS, page)
        self.assertIn(
            "Total activity and the overall completion rate are unknown", page
        )
        self.assertIn("Completion among observed starts", page)
        self.assertNotIn("No activity in this period", page)
        self.assertNotIn("Selected period coverage is incomplete", page)

    def test_rolling_overview_uses_the_last_common_recent_checkpoint(self):
        # Both actual Railway poll paths stop five seconds behind their clock.
        # The scheduler can run the two feeds at different offsets each minute.
        self.poll(T0 + timedelta(minutes=30), [], rolling=True)
        for minute in range(2):
            now = T0 + HOUR + timedelta(minutes=minute)
            earlier = now - timedelta(seconds=10)
            self.poll(earlier, [], source=OTHER, rolling=True)
            self.poll(now, [], rolling=True)
            common = earlier - timedelta(seconds=5)
            page = self.page(None, now=now)
            self.assertIn(f'name="end" value="" placeholder="{iso(common)}"', page)
            self.assertIn(
                f'name="end" value="{iso(common)}"', self.page(common, now=now)
            )
            self.assertIn(NO_OBSERVED_ATTEMPTS, page)
            self.assertNotIn("Selected period coverage is incomplete", page)
            self.assertIn("Selected period coverage is incomplete", self.page(now))

        with self.assertRaises(collect.ReadFailure):
            self.poll(
                now, collect.ReadFailure("read_failed"), source=OTHER, rolling=True
            )
        failed = self.page(None, now=now)
        self.assertIn("Selected period coverage is incomplete", failed)
        self.poll(now, [], source=OTHER, rolling=True)
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(None, now=now))
        stale = self.page(None, now=now + timedelta(minutes=10), rebuild=False)
        self.assertIn("Selected period coverage is incomplete", stale)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, stale)

    def test_failed_poll_in_same_minute_withdraws_only_rolling_coverage(self):
        end = T0 + HOUR
        self.poll(end, [])
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end))
        now = end + timedelta(seconds=15)
        with self.assertRaises(collect.ReadFailure):
            self.poll(now, collect.ReadFailure("read_failed"))
        rolling = self.page(None, now=now, rebuild=False)
        self.assertIn("Selected period coverage is incomplete", rolling)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, rolling)
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end, now=now, rebuild=False))
        self.poll(now, [])
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(None, now=now))

    def test_component_rolling_empty_count_requires_current_source(self):
        end = T0 + HOUR
        now = end + timedelta(seconds=15)
        self.poll(end, [], service="meeting")
        build(self.raw, self.snap, "local", end)
        with self.assertRaises(collect.ReadFailure):
            self.poll(now, collect.ReadFailure("read_failed"), service="meeting")
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snap, "local")) as snap,
        ):
            for pinned in (False, True):
                params = {"service": "meeting", "operation": "meeting.finalize"}
                if pinned:
                    params["end"] = iso(end)
                page = report_page(
                    snap, raw, "local", "component", params, "lead", now, 300
                )
                selected = page.split("<h3>Selected period</h3>")[1].split(
                    "<h3>Previous"
                )[0]
                self.assertIn(
                    "0 observed calls"
                    if pinned
                    else "Unknown number of observed calls",
                    selected,
                )

    def test_invalid_rolling_window_checkpoint_is_a_storage_error(self):
        end = T0 + HOUR
        self.poll(end, [])
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(None, now=end))
        with closing(sqlite3.connect(self.snap)) as db:
            db.execute("update recording_windows set end='invalid'")
            db.commit()
        with self.assertRaises(sqlite3.DatabaseError):
            self.page(None, now=end, rebuild=False)

    def test_snapshot_generation_offset_uses_the_instant_for_coverage(self):
        end = T0 + HOUR
        self.poll(end, [])
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end))
        for generated, offset, covered in (
            (end, -5, True),
            (end - timedelta(seconds=1), 5, False),
        ):
            with self.subTest(offset=offset), closing(sqlite3.connect(self.snap)) as db:
                stamp = generated.astimezone(
                    timezone(timedelta(hours=offset))
                ).isoformat()
                db.execute("update meta set value=? where key='generated'", (stamp,))
                db.commit()
                page = self.page(end, rebuild=False)
                self.assertEqual(NO_OBSERVED_ATTEMPTS in page, covered)

    def test_periods_before_first_read_through_failure_gap_and_verified_recovery(self):
        first = T0 + HOUR
        second = first + HOUR
        self.poll(first, [])
        first_page = self.page(first)
        self.assertIn(NO_OBSERVED_ATTEMPTS, first_page)
        self.assertIn("Previous period coverage is incomplete", first_page)
        self.assertNotIn("Selected period coverage is incomplete", first_page)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(first, traffic="synthetic"))
        with self.assertRaises(collect.ReadFailure):
            self.poll(second, collect.ReadFailure("read_failed"))
        outage = self.page(second)
        self.assertIn("Selected period coverage is incomplete", outage)
        self.assertNotIn("Previous period coverage is incomplete", outage)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, outage)
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(first, now=second))
        repaired = self.poll(second, [], lower=first + timedelta(minutes=5))
        self.assertEqual(repaired["gaps"], 1)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(second))
        self.poll(second + HOUR, [])
        continuous = self.page(second + HOUR)
        self.assertIn(NO_OBSERVED_ATTEMPTS, continuous)
        self.assertIn("Previous period coverage is incomplete", continuous)

    def test_overlapping_poll_invalidates_empty_snapshot_before_rebuild(self):
        end = T0 + HOUR
        self.poll(end, [])
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end))
        later = end + timedelta(seconds=1)
        outside = wire("record.pdf_requested", later)
        self.poll(later, [outside], overlap=5)
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end, now=later, rebuild=False))
        self.poll(later, [outside], overlap=5)
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end, now=later, rebuild=False))
        late = end - timedelta(seconds=1)
        self.poll(
            end + timedelta(seconds=1), [wire("record.pdf_requested", late)], overlap=5
        )
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(end, rebuild=False))
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(end))

    def test_receipt_after_window_changes_an_earlier_started_attempt(self):
        end = T0 + HOUR
        self.poll(end, [wire("capture.started", T0 + timedelta(minutes=5))])
        self.assertNotIn("Selected period coverage is incomplete", self.page(end))
        later = end + timedelta(seconds=1)
        self.poll(later, [wire("capture.voice_lost", later, trace="f" * 32)])
        self.assertNotIn(
            "Selected period coverage is incomplete",
            self.page(end, now=later, rebuild=False),
        )
        after = later + timedelta(seconds=1)
        self.poll(after, [wire("capture.voice_lost", after)])
        stale = self.page(end, now=after, rebuild=False)
        self.assertIn("Selected period coverage is incomplete", stale)
        with (
            closing(readonly(self.raw, "local")) as raw,
            closing(readonly(self.snap, "local")) as snap,
        ):
            self.assertEqual(
                evaluate(raw, snap, "member", after, 60, 1, 2, 180)["recording"][0],
                "unknown",
            )
        refreshed = self.page(end, now=after)
        self.assertNotIn("Selected period coverage is incomplete", refreshed)
        self.assertIn("<td>interrupted</td>", refreshed)

    def test_overlapping_rejection_blocks_recovery_before_rebuild(self):
        end = T0 + HOUR
        self.poll(end, [wire("capture.started", T0 + timedelta(minutes=5))])
        build(self.raw, self.snap, "local", end)

        def condition():
            with (
                closing(readonly(self.raw, "local")) as raw,
                closing(readonly(self.snap, "local")) as snap,
            ):
                return evaluate(
                    raw, snap, "member", end + timedelta(seconds=2), 60, 1, 2, 180
                )["recording"][0]

        self.assertEqual(condition(), "healthy")
        self.poll(
            end + timedelta(seconds=1),
            [wire("bad", end - timedelta(seconds=1))],
            overlap=5,
        )
        self.assertEqual(condition(), "unknown")

    def test_read_partial_or_outside_snapshot_cannot_certify_empty(self):
        end = T0 + HOUR
        self.poll(end, [])
        build(self.raw, self.snap, "local", end)
        with self.assertRaises(collect.ReadFailure):
            self.poll(end, collect.ReadFailure("saturated"), source=OTHER)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(end, rebuild=False))
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(end))
        self.poll(end, [], source=OTHER)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(end, rebuild=False))
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end))
        after = end + HOUR
        rejected = wire("arbitrary-unrecognized-event", end + timedelta(seconds=5))
        self.poll(after, [rejected])
        self.poll(after, [], source=OTHER)
        self.assertNotIn(NO_OBSERVED_ATTEMPTS, self.page(after))
        later = after + HOUR
        self.poll(
            later, [wire("record.pdf_requested", after + timedelta(minutes=2), drops=2)]
        )
        self.poll(later, [], source=OTHER)
        page = self.page(later)
        self.assertIn("Selected period coverage is incomplete", page)
        self.assertIn("Historical gaps", page)
        # Both raw and snapshot aging trim the first interval at the cutoff.
        at = T0 + RETENTION + timedelta(minutes=5)
        collect.prune(self.db, at)
        prune_snapshot(self.snap, "local", at)
        with closing(readonly(self.snap, "local")) as snapshot:
            self.assertEqual(
                snapshot.execute("select min(start) from recording_windows").fetchone()[
                    0
                ],
                iso(T0 + timedelta(minutes=5)),
            )

    def test_every_accepted_timestamp_representation_reaches_the_overview(self):
        end = T0 + HOUR
        at = T0 + timedelta(minutes=1)
        rows = []
        stamps = (
            iso(at),
            "2026-11-20T12:01:00.000+00",
            "2026-11-20T07:01:00.000-05",
            "20261120T120100.000+0000",
            "2026-11-20 1201+00:00",
            "20261120 12:01:00,000000123+00:00",
            "2026-W47-5T12:01:00.00+00:00",
            "2026-11-20 12:01:31.125+00:00:31.125",
        )
        for i, stamp in enumerate(stamps, start=1):
            for mark in ("record.pdf_requested", "capture.start_denied"):
                row = wire(mark, at, trace=f"{i:032x}")
                row["timestamp"] = stamp
                row["message"] = json.dumps(dict(json.loads(row["message"]), ts=stamp))
                rows.append(row)
        counts = self.poll(end, rows)
        self.assertEqual(counts["added"], len(rows))
        self.assertEqual(
            self.db.execute("select distinct ts, received_at from events").fetchall(),
            [(iso(at), iso(at))],
        )
        page = self.page(end)
        self.assertIn(
            f"<td>Selected</td><td>PDF only</td><td>{len(stamps)}</td><td>0</td>", page
        )

    def test_denial_is_observed_separately_from_started_and_completion(self):
        end = T0 + HOUR
        rows = [
            wire("record.pdf_requested", T0 + timedelta(minutes=1)),
            wire("capture.start_denied", T0 + timedelta(minutes=1, seconds=1)),
        ]
        self.assertEqual(self.poll(end, rows)["added"], 2)
        page = self.page(end)
        self.assertIn("<th>Denied before capture</th>", page)
        self.assertIn(
            "<td>Selected</td><td>PDF only</td><td>1</td><td>0</td><td>0</td><td>0</td><td>—</td>",
            page,
        )

    def test_lost_or_disputed_requested_output_keeps_observed_admissions(self):
        end = T0 + HOUR
        at = T0 + timedelta(minutes=4)
        rows = [
            wire("capture.started", at, trace="1" * 32),
            wire("capture.start_denied", at, trace="2" * 32),
            wire("capture.start_failed", at, trace="3" * 32),
        ]
        for mark in (
            "record.pdf_requested",
            "record.saved_requested",
            "capture.started",
        ):
            rows.append(wire(mark, at, trace="4" * 32))
        for mark in ("record.pdf_requested", "capture.started"):
            rows.append(wire(mark, at, trace="5" * 32))
        self.assertEqual(self.poll(end, rows)["added"], len(rows))
        page = self.page(end)
        self.assertIn(
            "<td>Selected</td><td>Unknown output</td><td>1</td><td>2</td><td>—</td><td>—</td><td>—</td>",
            page,
        )
        self.assertIn("<td>Selected</td><td>PDF only</td><td>0</td><td>1</td>", page)
        self.assertIn(
            "<td>Selected</td><td>Saved Doc, link and PDF</td><td>0</td><td>0</td>",
            page,
        )
        self.assertIn("<td>observed_error</td><td>1</td>", page)
        self.assertNotIn("<td>Previous</td><td>Unknown output</td>", page)

    def test_interior_sequence_gap_withdraws_coverage_until_live_receipt_and_projection(
        self,
    ):
        end = T0 + HOUR
        at = end - timedelta(seconds=3)

        def row(seq, traffic):
            ts = iso(at + timedelta(milliseconds=seq))
            payload = dict(
                schema="misty.telemetry.v1",
                service="discord-bot",
                operation="command",
                event_name="end",
                result="success",
                environment="local",
                deployment="unknown",
                traffic=traffic,
                process_id="a" * 16,
                process_started_at=iso(T0),
                ts=ts,
                elapsed_ms=2,
                dropped_before=0,
                sequence=seq,
                trace_id=f"{seq:032x}",
                span_id=f"{seq:016x}",
                event_id=f"{seq:032x}",
            )
            return {"timestamp": ts, "message": json.dumps(payload)}

        first, middle, last = [
            row(i, t) for i, t in [(1, "member"), (2, "synthetic"), (3, "member")]
        ]
        self.poll(end, [first])
        for i, service in enumerate(
            ("meeting", "documentation-system", "connectors"), 4
        ):
            self.poll(
                end, [], service=service, source=f"12345678-abcd-abcd-abcd-{i:012}"
            )
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end))

        def condition(now=end):
            with (
                closing(readonly(self.raw, "local")) as raw,
                closing(readonly(self.snap, "local")) as snap,
            ):
                return evaluate(raw, snap, "member", now, 60, 1, 1, 180)["collection"][
                    0
                ]

        self.poll(end, [last], overlap=5)
        self.assertEqual(condition(), "breach")
        self.assertIn(
            "Selected period coverage is incomplete", self.page(end, rebuild=False)
        )
        self.assertIn("Selected period coverage is incomplete", self.page(end))
        self.assertEqual(
            self.db.execute("select low,high from sequence_gaps").fetchall(), [(2, 2)]
        )

        # A file can supply a missing event, but cannot certify what the live
        # physical source returned. Its later live duplicate closes the hole.
        source_file = self.raw.with_suffix(".jsonl")
        source_file.write_text(json.dumps(middle) + "\n")
        collect.pull(
            self.db,
            Namespace(
                command="import",
                service="discord-bot",
                environment="local",
                traffic="synthetic",
                until=iso(end),
                available_since=None,
                input=source_file,
            ),
            end,
        )
        self.assertEqual(condition(), "breach")
        # A later clean poll restores current collection health, while the
        # earlier historical period stays partial. Re-reading the gap's bounds
        # without its missing receipt cannot certify that interval.
        later = end + timedelta(seconds=1)
        self.poll(later, [])
        self.assertEqual(condition(later), "healthy")
        self.assertIn(
            "Selected period coverage is incomplete", self.page(end, now=later)
        )
        self.poll(later, [first, last], overlap=5)
        self.assertEqual(condition(later), "breach")
        self.assertEqual(self.poll(later, [middle], overlap=5)["duplicate"], 1)
        self.assertEqual(condition(later), "healthy")
        self.assertIn(
            "Selected period coverage is incomplete", self.page(end, rebuild=False)
        )
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end))
        self.assertEqual(
            self.db.execute("select count(*) from sequence_gaps").fetchone()[0], 0
        )

    def test_collection_recovery_requires_a_clean_checkpoint_on_every_live_feed(self):
        end = T0 + HOUR
        feeds = [
            ("discord-bot", BOT),
            ("meeting", OTHER),
            ("documentation-system", ENV),
            ("connectors", "12345678-abcd-abcd-abcd-000000000004"),
            ("documentation-system", "12345678-abcd-abcd-abcd-000000000005"),
        ]
        bad_row = {"timestamp": iso(end), "message": '{"schema":"misty.telemetry.v1"}'}
        for service, source in feeds:
            counts = self.poll(end, [bad_row], service=service, source=source)
            self.assertEqual(counts["rejected"], 1)

        def condition(now):
            build(self.raw, self.snap, "local", now)
            with (
                closing(readonly(self.raw, "local")) as raw,
                closing(readonly(self.snap, "local")) as snap,
            ):
                return evaluate(raw, snap, "member", now, 60, 1, 1, 180)["collection"][
                    0
                ]

        self.assertEqual(condition(end), "breach")
        later = end + timedelta(minutes=1)
        for service, source in feeds[:-1]:
            self.poll(later, [], service=service, source=source)
        self.assertEqual(condition(later), "breach")
        service, source = feeds[-1]
        self.poll(later, [], service=service, source=source)
        self.assertEqual(condition(later), "healthy")

    def test_sibling_outage_still_allows_a_proven_breach_but_cannot_clear_one(self):
        end = T0 + HOUR
        batch = [
            wire(name, T0 + timedelta(minutes=5, seconds=i))
            for i, name in enumerate(
                ("record.pdf_requested", "capture.started", "capture.voice_lost")
            )
        ]
        self.poll(end, batch)
        self.poll(end, [], source=OTHER)
        for index, service in enumerate(
            ("meeting", "documentation-system", "connectors"), 4
        ):
            self.poll(
                end, [], service=service, source=f"12345678-abcd-abcd-abcd-{index:012}"
            )
        build(self.raw, self.snap, "local", end)

        def check(threshold):
            with (
                closing(readonly(self.raw, "local")) as raw,
                closing(readonly(self.snap, "local")) as snap,
            ):
                state = evaluate(
                    raw,
                    snap,
                    "member",
                    end + timedelta(seconds=15),
                    60,
                    1,
                    threshold,
                    180,
                )
                return state["collection"][0], state["recording"][0]

        self.assertIn("<td>0.0%</td>", self.page(end))
        self.assertEqual(check(2), ("healthy", "healthy"))
        with self.assertRaises(collect.ReadFailure):
            self.poll(end, collect.ReadFailure("read_failed"), source=OTHER)
        self.assertEqual(check(2), ("breach", "unknown"))
        self.assertEqual(check(1), ("breach", "breach"))
        self.poll(end, [], source=OTHER)
        self.assertEqual(check(2), ("healthy", "healthy"))

    def test_explicit_synthetic_marks_on_member_feed_qualify_only_certified_windows(
        self,
    ):
        end = T0 + HOUR
        row = wire("record.pdf_requested", T0 + timedelta(minutes=1))
        record = json.loads(row["message"])
        record["traffic"] = "synthetic"
        row["message"] = json.dumps(record)
        self.assertEqual(self.poll(end, [row])["added"], 1)
        self.poll(end + HOUR, [])
        self.assertIn(NO_OBSERVED_ATTEMPTS, self.page(end + HOUR, traffic="synthetic"))
        with self.assertRaises(collect.ReadFailure):
            self.poll(end + HOUR, collect.ReadFailure("read_failed"), source=OTHER)
        self.assertNotIn(
            NO_OBSERVED_ATTEMPTS, self.page(end + HOUR, traffic="synthetic")
        )
