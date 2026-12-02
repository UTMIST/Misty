"""Offline reader and writer acceptance. No Railway network traffic."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPResponse
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import collect
from store import SHARED, connect, iso

NOW = datetime(2026, 1, 12, 12, tzinfo=timezone.utc)
TS = iso(NOW - timedelta(seconds=30))
SOURCE = "12345678-abcd-abcd-abcd-000000000001"
ENV = "87654321-abcd-abcd-abcd-000000000002"


def railway_response(body, *, status=200, framing=None):
    # Exercise urllib's actual bounded-read and chunk decoding behavior offline.
    header = framing if framing is not None else f"Content-Length: {len(body)}"
    wire = io.BytesIO(f"HTTP/1.1 {status} Result\r\n{header}\r\n\r\n".encode() + body)

    class Socket:
        def makefile(self, mode):
            return wire

    response = HTTPResponse(Socket())
    response.begin()
    return response


def event(**changes):
    return dict(
        dict(
            schema=SHARED,
            trace_id="1" * 32,
            span_id="2" * 16,
            event_id="3" * 32,
            process_id="4" * 16,
            operation="meeting.finalize",
            service="meeting",
            traffic="synthetic",
            environment="local",
            deployment="unknown",
            ts=TS,
            elapsed_ms=10,
            event_name="end",
            result="success",
            dropped_before=2,
        ),
        **changes,
    )


def outer(p):
    return dict(timestamp=TS, message=json.dumps(p))


def http_response(body, framing=b"", *, status=b"200 OK"):
    wire = b"HTTP/1.1 " + status + b"\r\n" + framing + b"\r\n" + body
    response = HTTPResponse(SimpleNamespace(makefile=lambda _: io.BytesIO(wire)))
    response.begin()
    return response


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.file = self.path / "input"
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.args = collect.argparse.Namespace(
            command="import",
            environment="local",
            service="meeting",
            traffic="synthetic",
            until=iso(NOW),
            available_since=None,
            input=self.file,
            environment_id=ENV,
            service_id=SOURCE,
            window_seconds=60,
            overlap_seconds=5,
        )

    def write(self, *rows):
        self.file.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def read(self, when=NOW):
        return collect.pull(self.db, self.args, when)

    def test_file_replay_honours_the_exact_inclusive_receipt_cutoff(self):
        end = NOW - timedelta(microseconds=600)
        self.args.until = end.isoformat()
        self.write(
            *[
                {
                    "timestamp": (end + timedelta(microseconds=delta)).isoformat(),
                    "message": json.dumps(event(event_id=mark * 32, span_id=mark * 16)),
                }
                for delta, mark in [(-1, "a"), (0, "b"), (1, "c")]
            ]
        )
        self.assertEqual(self.read().get("added", 0), 2)
        self.assertEqual(self.read().get("duplicate", 0), 2)
        self.assertCountEqual(
            [r[0] for r in self.db.execute("select event_id from events")],
            ["a" * 32, "b" * 32],
        )

    def test_replay_collision_privacy_and_bad_event(self):
        good = event()
        self.write(
            outer(good),
            outer(good),
            outer(event(result="failed")),
            outer(event(event_id="c" * 32)),
            outer(event(key_name="private-canary")),
            outer(event(service="connectors")),
            outer(event(environment="production")),
            outer({"path": "/private-canary"}),
            outer(event(ts="private-canary")),
            outer(event(operation=[])),
            outer(event(measures={"secret": 1})),
            outer(event(schema="misty.v2")),
        )
        counts = self.read()
        self.assertEqual(
            (
                counts["added"],
                counts["duplicate"],
                counts["rejected"],
                counts["ignored"],
            ),
            (1, 1, 9, 1),
        )
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.assertEqual(self.read()["drops"], 0)
        self.assertEqual(
            self.db.execute("select count,total_ms from summaries").fetchall(),
            [(1, 10)],
        )
        self.assertEqual(self.db.execute("select drops from sources").fetchone(), (2,))
        self.assertNotIn("private-canary", " ".join(self.db.iterdump()))
        with self.assertRaises(ValueError):
            connect(self.path / "data.sqlite", "production")

    def test_reopened_store_retains_equal_time_terminals_with_disputed_parents(self):
        first = event(parent_span_id="a" * 16)
        self.write(outer(first))
        self.read()
        # Reopen a store with the index shipped before parent edges were retained.
        self.db.execute("drop index span_end_observation")
        self.db.execute("""create unique index span_end_observation on events(
            trace_id,span_id,ts,result,elapsed_ms,coalesce(json_extract(payload,'$.measures'),'{}'),
            coalesce(link_trace_id,''),coalesce(link_span_id,'')) where event_name='end'""")
        self.db.commit()
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        second = dict(first, event_id="b" * 32, parent_span_id="c" * 16)
        self.write(outer(first), outer(second), outer(second))
        counts = self.read()
        self.assertEqual((counts["added"], counts["duplicate"]), (1, 2))
        self.assertEqual(
            self.db.execute("select count from summaries").fetchall(), [(1,)]
        )

    def test_damaged_or_ambiguous_json_never_certifies_a_clean_poll(self):
        self.args.command = "railway"
        clean = json.dumps(event(dropped_before=0))
        messages = [
            clean[:-1],
            clean.replace('"traffic":', '"traffic":"member","traffic":'),
            "{ordinary non-telemetry log",
        ]
        with patch.object(
            collect,
            "railway_rows",
            return_value=[
                *({"timestamp": TS, "message": m} for m in messages),
                {"timestamp": TS, "message": event()},
                {"timestamp": TS, "attributes": {"schema": SHARED}},
                {"timestamp": TS, "attributes": {"key": "schema", "value": SHARED}},
            ],
        ):
            counts = self.read()
        self.assertEqual(
            [counts.get(k, 0) for k in ("added", "rejected", "ignored")], [0, 5, 1]
        )
        self.assertEqual(
            self.db.execute("select max(partial) from source_windows").fetchone()[0], 1
        )

    def test_message_and_structured_fields_must_agree_before_certifying_a_read(self):
        self.args.command = "railway"

        def row(mark, fields):
            payload = event(event_id=mark * 32, span_id=mark * 16, dropped_before=0)
            return dict(
                outer(payload),
                attributes=[
                    {
                        "key": key,
                        "value": value if isinstance(value, str) else json.dumps(value),
                    }
                    for key, value in fields.items()
                ],
            )

        clean = event(event_id="a" * 32, span_id="a" * 16, dropped_before=0)
        rows = [
            row("a", clean),
            row("b", {"schema": SHARED, "traffic": "synthetic"}),
            row("c", {"schema": SHARED, "traffic": "member"}),
            row("d", {"schema": SHARED, "dropped_before": False}),
            row("e", {"schema": SHARED, "elapsed_ms": "invalid"}),
        ]
        with patch.object(collect, "railway_rows", return_value=rows):
            result = self.read()
        self.assertEqual((result.get("added", 0), result.get("rejected", 0)), (2, 3))
        self.assertEqual(
            self.db.execute("select partial from source_windows").fetchall(), [(1,)]
        )
        self.assertCountEqual(
            [r[0] for r in self.db.execute("select event_id from events")],
            ["a" * 32, "b" * 32],
        )

    def test_replay_is_idempotent_with_named_sqlite_rows(self):
        self.db.row_factory = sqlite3.Row
        self.write(outer(event()))
        self.assertEqual(self.read()["added"], 1)
        counts = self.read()
        self.assertEqual(
            [counts.get(k, 0) for k in ("duplicate", "rejected", "drops")], [1, 0, 0]
        )

    def test_partial_railway_log_row_does_not_advance_coverage(self):
        self.args.command = "railway"
        row = {
            "timestamp": iso(NOW),
            "message": "",
            "attributes": [],
            "tags": {"serviceId": SOURCE, "environmentId": ENV},
        }
        with (
            patch.dict("os.environ", RAILWAY_VIEWER_TOKEN="test"),
            patch.object(collect, "build_opener") as opener,
        ):
            def respond(logs):
                opener.return_value.open.return_value = railway_response(
                    json.dumps({"data": {"environmentLogs": logs}}).encode()
                )

            respond([])
            first = self.read()["checkpoint"]
            later = NOW + timedelta(seconds=2)
            self.args.until = iso(later)
            for incomplete in (
                {k: v for k, v in row.items() if k != "message"},
                {k: v for k, v in row.items() if k != "attributes"},
                dict(row, attributes=[{"value": "misty.span.v1"}]),
            ):
                respond([incomplete])
                with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
                    self.read(later)
                self.assertEqual(
                    self.db.execute("select checkpoint,last_error from sources").fetchone(),
                    (first, "read_failed"),
                )
            respond([row])
            self.assertEqual(self.read(later)["checkpoint"], iso(later))


    def test_incomplete_http_reads_preserve_coverage_until_a_complete_retry(self):
        self.args.command = "railway"
        row = dict(
            timestamp=iso(NOW),
            message=json.dumps(event(dropped_before=0)),
            attributes=[],
            tags=dict(serviceId=SOURCE, environmentId=ENV),
        )
        page = json.dumps({"data": {"environmentLogs": [row]}}).encode()
        initial = NOW - timedelta(seconds=20)
        self.args.until = iso(initial)
        with (
            patch.dict("os.environ", RAILWAY_VIEWER_TOKEN="fixture"),
            patch.object(collect, "build_opener") as opener,
        ):
            transport = opener.return_value.open
            transport.return_value = railway_response(
                b'{"data":{"environmentLogs":[]}}'
            )
            self.read(initial)
            self.args.until = iso(NOW)
            for response in (
                railway_response(page, framing=f"Content-Length: {len(page) + 7}"),
                railway_response(
                    f"{len(page) + 7:x}\r\n".encode() + page,
                    framing="Transfer-Encoding: chunked",
                ),
                railway_response(page, status=206),
            ):
                with self.subTest(headers=response.headers, status=response.status):
                    transport.return_value = response
                    with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
                        self.read()
                    self.assertEqual(
                        self.db.execute("select count(*) from events").fetchone()[0], 0
                    )
                    self.assertEqual(
                        self.db.execute(
                            "select checkpoint,last_error from sources"
                        ).fetchone(),
                        (iso(initial), "read_failed"),
                    )
                    self.assertEqual(
                        self.db.execute(
                            "select max(end) from source_windows"
                        ).fetchone()[0],
                        iso(initial),
                    )
            transport.return_value = railway_response(page)
            self.assertEqual(self.read()["added"], 1)
            self.assertEqual(
                self.db.execute("select count from summaries").fetchall(), [(1,)]
            )
            self.assertEqual(
                self.db.execute("select checkpoint,last_error from sources").fetchone(),
                (iso(NOW), None),
            )

            # Both common successful framings must also consume the page.
            chunked = f"{len(page):x}\r\n".encode() + page + b"\r\n0\r\n\r\n"
            for valid in (
                railway_response(chunked, framing="Transfer-Encoding: chunked"),
                railway_response(page, framing="Connection: close"),
            ):
                transport.return_value = valid
                self.assertEqual(self.read()["duplicate"], 1)
                self.assertEqual(
                    self.db.execute("select count from summaries").fetchall(), [(1,)]
                )

    def test_ambiguous_transport_window_keeps_last_checkpoint(self):
        good = json.dumps(outer(event()))
        repeated = good.replace('"timestamp":', '"timestamp":"unknown","timestamp":')
        self.file.write_text(good + "\n" + repeated + "\n")
        with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
            self.read()
        self.assertIsNone(
            self.db.execute("select checkpoint from sources").fetchone()[0]
        )
        self.assertEqual(
            self.db.execute("select count(*) from summaries").fetchone()[0], 0
        )

        self.args.command = "railway"
        with (
            patch.dict("os.environ", RAILWAY_VIEWER_TOKEN="test"),
            patch.object(collect, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = railway_response(
                b'{"data":{"environmentLogs":[null],"environmentLogs":[]}}'
            )
            with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
                self.read()
        self.assertIsNone(
            self.db.execute(
                "select checkpoint from sources where source_id=?", (SOURCE,)
            ).fetchone()[0]
        )

    def test_truncated_railway_http_body_preserves_last_checkpoint(self):
        self.args.command = "railway"
        body = b'{"data":{"environmentLogs":[]}}'
        with (
            patch.dict("os.environ", RAILWAY_VIEWER_TOKEN="test"),
            patch.object(collect, "build_opener") as opener,
        ):
            transport = opener.return_value.open
            transport.return_value = http_response(body)
            first = self.read()
            later = NOW + timedelta(seconds=30)
            self.args.until = iso(later)
            for response in (
                http_response(
                    body, b"Content-Range: bytes 0-30/100\r\n", status=b"206 Partial Content"
                ),
                http_response(body, b"Content-Length: 100\r\n"),
                http_response(b"5\r\nab", b"Transfer-Encoding: chunked\r\n"),
            ):
                transport.return_value = response
                with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
                    self.read(later)
                self.assertEqual(
                    self.db.execute(
                        "select checkpoint,last_error from sources"
                    ).fetchone(),
                    (first["checkpoint"], "read_failed"),
                )
            transport.return_value = http_response(body)
            self.assertEqual(self.read(later)["checkpoint"], iso(later))

    def test_failed_window_rolls_back_receipts_and_last_good_summary(self):
        self.write(outer(event()))
        self.read()
        initial = self.db.execute(
            "select checkpoint, last_success from sources"
        ).fetchone()
        self.write(outer(event(trace_id="f" * 32, event_id="d" * 32)), {})
        with self.assertRaises(collect.ReadFailure):
            self.read(NOW + timedelta(minutes=2))
        self.assertEqual(
            self.db.execute(
                "select checkpoint,last_success,last_error from sources"
            ).fetchone(),
            initial + ("read_failed",),
        )
        self.assertEqual(
            self.db.execute("select count from summaries").fetchone(), (1,)
        )

    def test_status_still_lists_feeds_when_one_has_an_invalid_checkpoint(self):
        self.args.command = "railway"
        with patch.object(collect, "railway_rows", return_value=[]):
            self.read()
        self.db.execute("update sources set last_success='invalid'")
        states = {row["service"]: row for row in collect.status(self.db, NOW)}
        self.assertEqual(states["meeting"]["state"], "read_failed")
        self.assertIsNone(states["meeting"]["age_seconds"])
        self.assertEqual(states["gateway"]["state"], "unknown")

    def test_status_uses_exact_age_and_tolerates_only_small_future_skew(self):
        self.args.command = "railway"
        with patch.object(collect, "railway_rows", return_value=[]):
            self.read()
        for offset, state in [
            (-60.001, "stale"),
            (-60, "fresh"),
            (180, "fresh"),
            (180.001, "stale"),
        ]:
            with self.subTest(offset=offset):
                rows = collect.status(self.db, NOW + timedelta(seconds=offset))
                source = next(row for row in rows if row["service"] == "meeting")
                self.assertEqual(source["state"], state)

    def test_empty_fresh_source_and_expired_gap(self):
        self.args.command = "railway"
        with patch.object(collect, "railway_rows", return_value=[]):
            self.read()
        self.assertEqual(
            self.db.execute(
                "select last_success,last_error,drops from sources"
            ).fetchone(),
            (iso(NOW), None, 0),
        )
        self.args.until = None
        self.args.available_since = iso(NOW + timedelta(minutes=2))
        with patch.object(collect, "railway_rows", return_value=[]) as query:
            result = self.read(NOW + timedelta(minutes=5))
        self.assertEqual(result["gaps"], 1)
        self.assertEqual(iso(query.call_args.args[1]), self.args.available_since)
        self.assertEqual(
            self.db.execute("select gaps,last_error from sources").fetchone(),
            (1, "window_expired"),
        )
        self.assertFalse(self.db.execute("select * from summaries").fetchall())

    def test_railway_tags_attributes_saturation_and_credentials(self):
        self.args.command = "railway"
        p = event(
            sequence=3, process_started_at=TS, measures={"drop_empty_ws_frame": 2}
        )
        row = dict(
            timestamp=TS,
            message="",
            tags=dict(environmentId=ENV, serviceId=SOURCE),
            attributes=[
                dict(key=k, value=v if isinstance(v, str) else json.dumps(v))
                for k, v in p.items()
            ],
        )

        def run(rows):
            with (
                patch.dict("os.environ", RAILWAY_VIEWER_TOKEN="canary-viewer"),
                patch.object(collect, "build_opener") as op,
            ):
                response = railway_response(
                    json.dumps({"data": {"environmentLogs": rows}}).encode()
                )
                self.addCleanup(response.close)
                op.return_value.open.return_value = response
                value = self.read()
                req = op.return_value.open.call_args.args[0]
                self.assertEqual(
                    req.get_header("Authorization"), "Bearer canary-viewer"
                )
                self.assertNotIn(b"canary", req.data)
                self.assertEqual(
                    json.loads(req.data)["variables"]["filter"], "@service:" + SOURCE
                )
                return value

        self.assertEqual(run([row])["added"], 1)
        with self.assertRaisesRegex(collect.ReadFailure, "saturated"):
            run([row] * collect.LIMIT)
        with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
            run([{**row, "tags": {"serviceId": "wrong", "environmentId": ENV}}])
        self.args.environment_id = SOURCE
        with self.assertRaises(ValueError):
            run([])
        self.assertEqual(
            self.db.execute("select count from summaries").fetchone(), (1,)
        )

    def test_attribute_decode_error_marks_a_poll_partial(self):
        self.args.command = "railway"

        def attributes(record):
            return [
                {"key": k, "value": v if isinstance(v, str) else json.dumps(v)}
                for k, v in record.items()
            ]

        good = attributes(event(dropped_before=0))
        malformed = attributes(event(dropped_before=0, elapsed_ms="not numeric"))
        rows = [
            {"timestamp": TS, "message": "{truncated", "attributes": good},
            {"timestamp": TS, "attributes": malformed},
            {"timestamp": TS, "attributes": good + [good[0]]},
            {"timestamp": TS, "message": "ordinary application output"},
        ]
        with patch.object(collect, "railway_rows", return_value=rows):
            result = self.read()
        self.assertEqual(
            [result.get(k, 0) for k in ("added", "rejected", "ignored")], [1, 2, 1]
        )
        self.assertEqual(
            self.db.execute("select partial from source_windows").fetchall(), [(1,)]
        )
        self.assertNotIn("not numeric", " ".join(self.db.iterdump()))

    def test_a_stalled_feed_does_not_block_a_sibling_commit(self):
        self.args.command = "railway"
        sibling = collect.argparse.Namespace(**vars(self.args))
        sibling.service_id = SOURCE[:-1] + "3"
        with closing(connect(self.path / "data.sqlite", "local")) as second:
            second.execute("pragma busy_timeout=30")

            def read_page(args, start, end):
                if args.service_id == self.args.service_id:
                    collect.pull(second, sibling, NOW)
                return []

            with patch.object(collect, "railway_rows", side_effect=read_page):
                self.read()
        self.assertEqual(
            self.db.execute(
                "select count(*) from sources where checkpoint=?", (iso(NOW),)
            ).fetchone(),
            (2,),
        )

    def test_older_inflight_read_cannot_rewind_a_newer_checkpoint_or_error(self):
        self.args.command = "railway"
        self.args.overlap_seconds = 0
        other = collect.argparse.Namespace(**vars(self.args))
        other.until = iso(NOW + timedelta(seconds=30))
        other.window_seconds = 120
        with closing(connect(self.path / "data.sqlite", "local")) as second:
            second.execute("pragma busy_timeout=30")

            def finish_newer_then_older(args, start, end):
                if args is other:
                    return []
                collect.pull(second, other, NOW + timedelta(seconds=30))
                # Following the newer success, a failed third read must stay visible.
                with patch.object(
                    collect,
                    "railway_rows",
                    side_effect=collect.ReadFailure("saturated"),
                ):
                    with self.assertRaises(collect.ReadFailure):
                        collect.pull(second, other, NOW + timedelta(seconds=31))
                return [outer(event(dropped_before=0))]

            with patch.object(
                collect, "railway_rows", side_effect=finish_newer_then_older
            ):
                late = self.read()
        self.assertEqual(late["added"], 1)
        self.assertEqual(late["checkpoint"], other.until)
        row = self.db.execute(
            "select checkpoint,last_success,last_error from sources"
        ).fetchone()
        self.assertEqual(row, (other.until, other.until, "saturated"))

    def test_late_poll_respects_another_writers_prune(self):
        self.args.command = "railway"
        floor = NOW - collect.RETENTION
        self.args.until = iso(floor + timedelta(seconds=20))
        later = NOW + timedelta(seconds=10)
        retained = later - collect.RETENTION
        with closing(connect(self.path / "data.sqlite", "local")) as other:

            def delayed_read(args, start, end):
                collect.prune(other, later)
                result = []
                for mark, seq, received, producer in (
                    ("1", 1, floor, floor),
                    ("2", 2, retained, floor),
                    ("3", 3, retained, retained),
                ):
                    result.append(
                        dict(
                            timestamp=iso(received),
                            message=json.dumps(
                                event(
                                    sequence=seq,
                                    ts=iso(producer),
                                    dropped_before=int(seq == 2),
                                    span_id=mark * 16,
                                    event_id=mark * 32,
                                )
                            ),
                        )
                    )
                return result

            with patch.object(collect, "railway_rows", side_effect=delayed_read):
                result = self.read()
            self.assertEqual((result["expired"], result["added"]), (2, 1))
            self.assertNotIn("rejected", result)
            self.assertEqual(
                other.execute("select ts from events").fetchall(), [(iso(retained),)]
            )
            self.assertEqual(
                other.execute("select count from summaries").fetchall(), [(1,)]
            )
            self.assertEqual(
                other.execute(
                    "select low,high,low_at,high_at from sequence_bounds"
                ).fetchall(),
                [(2, 3, iso(retained), iso(retained))],
            )
            self.assertEqual(
                other.execute("select start,partial from source_windows").fetchall(),
                [(iso(retained), 1)],
            )

        # Starting another import under an older clock must not move the floor back.
        self.args.command = "import"
        self.write(
            dict(timestamp=iso(retained), message=json.dumps(event(ts=iso(floor))))
        )
        self.assertEqual(self.read()["expired"], 1)

    def test_file_replay_does_not_reinsert_an_expired_millisecond_key(self):
        cutoff = NOW - collect.RETENTION + timedelta(microseconds=1)
        self.write(
            outer(event(ts=cutoff.isoformat())),
            outer(event(event_id="5" * 32, ts=iso(cutoff + timedelta(milliseconds=1)))),
        )
        counts = self.read(NOW + timedelta(microseconds=1))
        self.assertEqual((counts.get("expired", 0), counts["added"]), (1, 1))

    def test_superseded_read_failure_leaves_newer_success_current(self):
        self.args.command = "railway"
        with closing(connect(self.path / "data.sqlite", "local")) as second:
            # Both pollers started at the same time, so timestamps alone do
            # not tell us whether the failed read has already been covered.
            def fail_after_success(args, start, end):
                with patch.object(collect, "railway_rows", return_value=[]):
                    collect.pull(second, self.args, NOW)
                raise collect.ReadFailure("read_failed")

            with patch.object(collect, "railway_rows", side_effect=fail_after_success):
                with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
                    self.read()
            self.assertEqual(
                second.execute("select checkpoint,last_error from sources").fetchone(),
                (iso(NOW), None),
            )

    def test_shorter_concurrent_success_keeps_uncovered_read_failure_visible(self):
        self.args.command = "railway"
        shorter = collect.argparse.Namespace(**vars(self.args))
        shorter.window_seconds = 30
        with closing(connect(self.path / "data.sqlite", "local")) as second:

            def fail_after_shorter_read(args, start, end):
                with patch.object(collect, "railway_rows", return_value=[]):
                    partial = collect.pull(second, shorter, NOW + timedelta(seconds=1))
                self.assertEqual(
                    partial["checkpoint"], iso(NOW - timedelta(seconds=30))
                )
                raise collect.ReadFailure("saturated")

            with patch.object(
                collect, "railway_rows", side_effect=fail_after_shorter_read
            ):
                with self.assertRaisesRegex(collect.ReadFailure, "saturated"):
                    self.read()
            self.assertEqual(
                second.execute("select checkpoint,last_error from sources").fetchone(),
                (iso(NOW - timedelta(seconds=30)), "saturated"),
            )
            with patch.object(collect, "railway_rows", return_value=[]):
                self.read(NOW + timedelta(seconds=1))
            self.assertEqual(
                second.execute("select checkpoint,last_error from sources").fetchone(),
                (iso(NOW), None),
            )

    def test_shorter_success_finishing_after_concurrent_failure_preserves_error(self):
        self.args.command = "railway"
        self.args.until = iso(NOW - timedelta(seconds=30))
        longer = collect.argparse.Namespace(**vars(self.args))
        longer.until = iso(NOW)
        longer.window_seconds = 120
        with closing(connect(self.path / "data.sqlite", "local")) as second:

            def finish_longer_failure_first(args, start, end):
                with patch.object(
                    collect,
                    "railway_rows",
                    side_effect=collect.ReadFailure("saturated"),
                ):
                    with self.assertRaisesRegex(collect.ReadFailure, "saturated"):
                        collect.pull(second, longer, NOW)
                return []

            with patch.object(
                collect, "railway_rows", side_effect=finish_longer_failure_first
            ):
                self.read()
            self.assertEqual(
                second.execute("select checkpoint,last_error from sources").fetchone(),
                (self.args.until, "saturated"),
            )
            with patch.object(collect, "railway_rows", return_value=[]):
                collect.pull(second, longer, NOW)
            self.assertEqual(
                second.execute("select checkpoint,last_error from sources").fetchone(),
                (longer.until, None),
            )

    def test_older_longer_success_covers_a_newer_failed_page(self):
        self.args.command = "railway"
        shorter = collect.argparse.Namespace(**vars(self.args))
        shorter.window_seconds = 30
        later = NOW + timedelta(seconds=1)
        with closing(connect(self.path / "data.sqlite", "local")) as second:

            def complete_after_shorter_failure(args, start, end):
                with (
                    patch.object(
                        collect,
                        "railway_rows",
                        side_effect=collect.ReadFailure("read_failed"),
                    ),
                    self.assertRaises(collect.ReadFailure),
                ):
                    collect.pull(second, shorter, later)
                return []

            with patch.object(
                collect, "railway_rows", side_effect=complete_after_shorter_failure
            ):
                self.read()
        self.assertEqual(
            self.db.execute(
                "select checkpoint, observed_at, last_error, last_failed_end from sources"
            ).fetchone(),
            (iso(NOW), iso(later), None, None),
        )

    def test_smaller_failed_retry_preserves_the_outstanding_endpoint(self):
        self.args.command = "railway"
        with patch.object(
            collect, "railway_rows", side_effect=collect.ReadFailure("saturated")
        ):
            with self.assertRaises(collect.ReadFailure):
                self.read()
        self.args.window_seconds = 30
        with patch.object(
            collect, "railway_rows", side_effect=collect.ReadFailure("read_failed")
        ):
            with self.assertRaises(collect.ReadFailure):
                self.read(NOW + timedelta(seconds=1))
        with patch.object(collect, "railway_rows", return_value=[]):
            self.read(NOW + timedelta(seconds=2))
            row = self.db.execute(
                "select checkpoint,last_error,last_failed_end,observed_at from sources"
            ).fetchone()
            self.assertEqual(
                row,
                (
                    iso(NOW - timedelta(seconds=30)),
                    "read_failed",
                    iso(NOW),
                    iso(NOW + timedelta(seconds=2)),
                ),
            )
            self.read(NOW + timedelta(seconds=3))
        self.assertEqual(
            self.db.execute(
                "select checkpoint,last_error,last_failed_end from sources"
            ).fetchone(),
            (iso(NOW), None, None),
        )

    def test_first_failed_page_can_be_replayed_after_restart_with_smaller_windows(self):
        self.args.command = "railway"
        self.args.overlap_seconds = 0
        self.args.until = iso(NOW)
        with patch.object(
            collect, "railway_rows", side_effect=collect.ReadFailure("saturated")
        ) as first:
            with self.assertRaises(collect.ReadFailure):
                self.read()
        start = first.call_args.args[1]
        self.assertEqual(
            self.db.execute("select checkpoint from sources").fetchone(), (None,)
        )
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        # Simulate a restart two minutes later. A newer target end and a
        # reduced page size must still cover the beginning of the failed page.
        self.args.until = None
        self.args.window_seconds = 30
        row = outer(event())
        row["timestamp"] = iso(start)
        with patch.object(collect, "railway_rows", return_value=[row]) as retry:
            result = self.read(NOW + timedelta(minutes=2))
        self.assertEqual(
            retry.call_args.args[1:], (start, start + timedelta(seconds=30))
        )
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["checkpoint"], iso(start + timedelta(seconds=30)))

        # A smaller retry covers only half the failed page.
        self.assertEqual(
            self.db.execute(
                "select last_error,last_failed_end from sources"
            ).fetchone(),
            ("saturated", iso(NOW)),
        )
        with patch.object(collect, "railway_rows", return_value=[]):
            self.read(NOW + timedelta(minutes=3))
        self.assertEqual(
            self.db.execute("select checkpoint,last_error from sources").fetchone(),
            (iso(NOW), None),
        )

    def test_three_physical_feeds_do_not_share_anchors_errors_or_cursors(self):
        api, discovery, refresh = (SOURCE[:-1] + n for n in ("1", "2", "3"))
        self.args.command = "railway"
        self.args.service = "documentation-system"
        self.args.overlap_seconds = 0
        starts = {}

        def poll(source, minute, rows):
            self.args.service_id = source
            self.args.until = iso(NOW + timedelta(minutes=minute))

            def receive(args, start, end):
                starts[source] = (iso(start), iso(end))
                if isinstance(rows, Exception):
                    raise rows
                return rows

            with patch.object(collect, "railway_rows", side_effect=receive):
                return self.read(NOW + timedelta(minutes=minute))

        def row(code, operation):
            return outer(
                event(
                    service=self.args.service,
                    operation=operation,
                    trace_id=code * 32,
                    event_id=code * 32,
                    dropped_before=0,
                )
            )

        api_row = row("a", "http.request")
        discovery_row = row("b", "catalog.discovery")
        refresh_row = row("c", "catalog.refresh")
        self.assertEqual(poll(api, 0, [api_row])["added"], 1)
        with self.assertRaises(collect.ReadFailure):
            poll(discovery, 0, collect.ReadFailure("saturated"))
        self.assertEqual(poll(refresh, 0, [refresh_row])["added"], 1)
        anchor = starts[discovery]
        self.assertEqual(
            poll(api, 1, [])["checkpoint"], iso(NOW + timedelta(minutes=1))
        )
        # A successful file import cannot clear the failed live source or move its window.
        self.write(discovery_row)
        self.args.command = "import"
        self.read(NOW + timedelta(minutes=1))
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.assertEqual(
            self.db.execute(
                "select checkpoint,last_success,last_error from sources where source_id=?",
                (discovery,),
            ).fetchone(),
            (None, None, "saturated"),
        )
        self.args.command = "railway"
        self.assertEqual(poll(discovery, 2, [discovery_row])["duplicate"], 1)
        self.assertEqual(starts[discovery], anchor)
        self.assertEqual(
            poll(refresh, 2, [])["checkpoint"], iso(NOW + timedelta(minutes=1))
        )
        states = {
            r["source_id"]: r
            for r in collect.status(self.db, NOW + timedelta(minutes=2))
            if r["service"] == "documentation-system"
        }
        self.assertEqual(set(states), {"", api, discovery, refresh})
        self.assertEqual(states[discovery]["checkpoint"], iso(NOW))
        self.assertEqual(
            self.db.execute("select sum(count) from summaries").fetchone()[0], 3
        )
        self.args.service = "meeting"
        with self.assertRaisesRegex(ValueError, "binding mismatch"):
            poll(api, 3, [])

    def test_live_recording_source_keeps_its_legacy_traffic_class(self):
        self.args.command = "railway"
        self.args.service = "discord-bot"
        with patch.object(collect, "railway_rows", return_value=[]):
            self.read()
            self.args.traffic = "member"
            with self.assertRaisesRegex(ValueError, "source binding mismatch"):
                self.read()
        self.assertEqual(
            self.db.execute("select legacy_traffic from sources").fetchone(),
            ("synthetic",),
        )

    def test_live_replay_checks_the_effective_class_of_imported_recordings(self):
        self.args.service = "discord-bot"
        sample = dict(
            schema="misty.recording.v1",
            trace_id="a" * 32,
            span_id="b" * 16,
            ts=TS,
            event_name="capture.started",
            elapsed_ms=0,
            dropped_before=0,
        )
        rows = [outer(sample), outer(dict(sample, trace_id="c" * 32, traffic="member"))]
        self.write(*rows)
        self.assertEqual(self.read()["added"], 2)

        self.args.command = "railway"
        self.args.traffic = "member"
        with patch.object(collect, "railway_rows", return_value=rows):
            counts = self.read()
        self.assertEqual(
            (counts.get("duplicate", 0), counts.get("rejected", 0)), (1, 1)
        )
        self.assertEqual(
            self.db.execute("select partial from source_windows").fetchall(), [(1,)]
        )
        self.assertEqual(
            self.db.execute(
                "select traffic,count(*) from events group by traffic order by traffic"
            ).fetchall(),
            [("member", 1), ("synthetic", 1)],
        )

    def test_only_valid_live_explicit_classes_qualify_their_physical_source(self):
        self.args.command = "railway"
        self.args.service = "discord-bot"
        self.args.traffic = "member"
        sample = dict(
            schema="misty.recording.v1",
            trace_id="a" * 32,
            span_id="b" * 16,
            ts=TS,
            event_name="capture.started",
            elapsed_ms=0,
            dropped_before=0,
        )
        with patch.object(
            collect,
            "railway_rows",
            return_value=[
                outer(sample),
                outer(dict(sample, traffic="synthetic")),
                outer(dict(sample, traffic="invalid")),
            ],
        ):
            self.assertEqual(self.read()["added"], 2)
        self.assertEqual(
            self.db.execute(
                "select source_id,traffic from recording_source_classes"
            ).fetchall(),
            [(SOURCE, "synthetic")],
        )
        collect.prune(self.db, NOW + timedelta(days=30))
        self.assertFalse(
            self.db.execute("select * from recording_source_classes").fetchall()
        )

    def test_existing_feed_resumes_after_failed_window_schema_upgrade(self):
        self.args.command = "railway"
        with patch.object(collect, "railway_rows", return_value=[]):
            self.read()
        with self.db:
            self.db.execute("alter table sources drop column last_failed_end")
            self.db.execute("update sources set last_error='saturated'")
        with closing(connect(self.path / "data.sqlite", "local")) as upgraded:
            self.assertEqual(
                upgraded.execute(
                    "select checkpoint,last_error,last_failed_end from sources"
                ).fetchone(),
                (iso(NOW), "saturated", None),
            )
            self.args.until = iso(NOW + timedelta(seconds=15))
            with patch.object(collect, "railway_rows", return_value=[]):
                collect.pull(upgraded, self.args, NOW + timedelta(seconds=15))
            self.assertEqual(
                upgraded.execute(
                    "select checkpoint,last_error from sources"
                ).fetchone(),
                (self.args.until, None),
            )

    def test_migrate_single_source_keeps_bound_cursor_failure_and_first_unread_window(
        self,
    ):
        self.db.close()
        with closing(sqlite3.connect(self.path / "data.sqlite")) as db, db:
            db.executescript("""drop table sources; create table sources(service text primary key,
                checkpoint text,observed_at text,last_success text,last_error text,gaps integer default 0,
                rejected integer default 0,drops integer default 0);""")
            db.executemany(
                "insert into meta values(?,?)",
                [
                    ("railway_environment", ENV),
                    ("railway_service/meeting", SOURCE),
                    ("railway_start/meeting", TS),
                    ("railway_service/llm", SOURCE[:-1] + "4"),
                    ("railway_start/llm", TS),
                ],
            )
            db.execute(
                "insert into sources values(?,?,?,?,?,?,?,?)",
                ("meeting", TS, TS, TS, "read_failed", 2, 3, 4),
            )
            db.execute(
                "insert into sources(service,last_success) values('gateway',?)", (TS,)
            )
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.assertEqual(
            self.db.execute(
                "select checkpoint,first_start,last_error,gaps,rejected,drops from sources where source_id=?",
                (SOURCE,),
            ).fetchone(),
            (TS, TS, "read_failed", 2, 3, 4),
        )
        self.assertEqual(
            self.db.execute(
                "select source_id,last_success from sources where service='gateway'"
            ).fetchone(),
            ("", TS),
        )
        self.assertEqual(
            self.db.execute(
                "select checkpoint,first_start from sources where service='llm'"
            ).fetchone(),
            (None, TS),
        )
        self.assertEqual(
            self.db.execute("select count(*) from source_windows").fetchone(), (0,)
        )
        self.args.command = "railway"
        self.args.overlap_seconds = 0
        with patch.object(collect, "railway_rows", return_value=[]) as logs:
            self.read()
        self.assertEqual(iso(logs.call_args.args[1]), TS)

    def test_upgrade_does_not_certify_reads_that_never_checked_sequences(self):
        from health import _period_coverage
        from health_projection import materialize

        self.args.command = "railway"
        self.args.until = TS
        row = outer(event(dropped_before=0))
        with patch.object(collect, "railway_rows", return_value=[row]):
            self.assertEqual(self.read()["added"], 1)
        first = self.db.execute("select start from source_windows").fetchone()[0]
        self.db.execute(
            "insert into source_windows values(?,?,1,?,?)",
            ("meeting", SOURCE, first, first),
        )
        # Published collectors stored successful read windows before they tracked sequences.
        self.db.executescript("""
            drop view sequence_gap_windows;
            drop table sequence_gaps;
            drop table sequence_bounds;
        """)
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)

        def coverage(left, right):
            with closing(sqlite3.connect(":memory:")) as view:
                materialize(self.db, view, first)
                return _period_coverage(
                    view, {("meeting", SOURCE)}, left, right, self.db
                )

        self.assertEqual(
            self.db.execute("select partial,start,end from source_windows").fetchall(),
            [(1, first, first)],
        )
        self.assertNotEqual(coverage(iso(NOW - timedelta(seconds=60)), TS), "Complete")
        self.assertEqual(
            self.db.execute("select checkpoint from sources").fetchone()[0], TS
        )
        self.args.until = iso(NOW)
        with patch.object(collect, "railway_rows", return_value=[row]):
            self.assertEqual(self.read()["duplicate"], 1)
        self.assertEqual(
            self.db.execute("select count from summaries").fetchall(), [(1,)]
        )
        self.assertEqual(coverage(TS, iso(NOW)), "Complete")
        self.assertNotEqual(coverage(first, iso(NOW)), "Complete")

    def test_sequences_survive_restart_and_separate_physical_process_streams(self):
        args = collect.argparse.Namespace(**vars(self.args))
        args.command = "railway"
        stamp = iso(NOW)

        def add(n, *, source=SOURCE, boot=TS, process="4" * 16, copy=0):
            args.service_id = source
            id_number = n + copy * 100
            data = event(
                sequence=n,
                process_started_at=boot,
                process_id=process,
                ts=stamp,
                trace_id=f"{id_number:032x}",
                span_id=f"{id_number:016x}",
                event_id=f"{id_number:032x}",
                dropped_before=0,
            )
            with patch.object(
                collect,
                "railway_rows",
                return_value=[dict(timestamp=stamp, message=json.dumps(data))],
            ):
                return collect.pull(self.db, args, NOW)

        add(8)
        add(2)
        add(5)
        add(2)
        self.assertEqual(
            self.db.execute(
                "select low,high from sequence_gaps order by low"
            ).fetchall(),
            [(3, 4), (6, 7)],
        )
        # Independent processes, boots, and physical feeds cannot fill a gap.
        add(3, process="5" * 16, copy=1)
        add(4, boot=stamp, copy=2)
        add(6, source=ENV, copy=3)
        self.assertEqual(
            self.db.execute("select count(*) from sequence_gaps").fetchone()[0], 2
        )
        with closing(connect(self.path / "data.sqlite", "local")) as reopened:
            self.assertEqual(
                reopened.execute(
                    "select low,high from sequence_gaps order by low"
                ).fetchall(),
                [(3, 4), (6, 7)],
            )
        add(3)
        add(7)
        self.assertEqual(
            self.db.execute(
                "select low,high from sequence_gaps order by low"
            ).fetchall(),
            [(4, 4), (6, 6)],
        )
        collect.prune(self.db, NOW + collect.RETENTION + timedelta(seconds=1))
        self.assertEqual(
            self.db.execute("select count(*) from sequence_gaps").fetchone()[0], 0
        )
        self.assertEqual(
            self.db.execute("select count(*) from sequence_bounds").fetchone()[0], 0
        )

    def test_partial_concurrent_success_cannot_hide_unread_tail(self):
        self.args.command = "railway"
        self.args.window_seconds = 120
        earlier = NOW - timedelta(seconds=30)
        shorter = collect.argparse.Namespace(
            **{**vars(self.args), "until": iso(earlier)}
        )
        with closing(connect(self.path / "data.sqlite", "local")) as second:

            def fail_after_partial_success(args, start, end):
                with patch.object(collect, "railway_rows", return_value=[]):
                    collect.pull(second, shorter, earlier)
                raise collect.ReadFailure("saturated")

            with patch.object(
                collect, "railway_rows", side_effect=fail_after_partial_success
            ):
                with self.assertRaisesRegex(collect.ReadFailure, "saturated"):
                    self.read()

        self.assertEqual(
            self.db.execute(
                "select checkpoint,last_success,last_error from sources"
            ).fetchone(),
            (iso(earlier), iso(earlier), "saturated"),
        )
        with patch.object(collect, "railway_rows", return_value=[]) as retry:
            self.read()
        self.assertEqual(
            retry.call_args.args[1:], (earlier - timedelta(seconds=5), NOW)
        )
        self.assertEqual(
            self.db.execute("select checkpoint,last_error from sources").fetchone(),
            (iso(NOW), None),
        )


    def test_retention_and_private_mode(self):
        self.write(outer(event()))
        self.read()
        self.assertEqual((self.path / "data.sqlite").stat().st_mode & 0o777, 0o600)
        # A newly received replay of an expired event must not reset its lifetime.
        later = NOW + timedelta(days=30)
        self.args.until = iso(later)
        self.write({"timestamp": iso(later), "message": json.dumps(event())})
        self.assertEqual(self.read(later)["rejected"], 1)
        self.assertFalse(self.db.execute("select * from events").fetchall())
        collect.prune(self.db, NOW + timedelta(days=31))
        self.assertFalse(self.db.execute("select * from events").fetchall())
        self.assertFalse(self.db.execute("select * from summaries").fetchall())
        (self.path / "public").touch(mode=0o644)
        with self.assertRaises(ValueError):
            connect(self.path / "public", "local")

    def test_known_recording_trees_replay_drops_and_incomplete_spans(self):
        from recording_fixture import examples, FIXTURE

        anchor = NOW - timedelta(minutes=5)
        records = list(examples(anchor))
        for service in ("discord-bot", "meeting", "documentation-system"):
            self.args.service = service
            self.write(*(row for source, row in records if source == service))
            stats = self.read()
            self.assertEqual(stats.get("rejected", 0), 0)
        self.assertTrue(
            collect.validate(
                json.loads(FIXTURE["example_transport"]["message"]), "meeting", "local"
            )
        )
        for n, case in enumerate(FIXTURE["cases"], 1):
            trace = f"{n:032x}"
            ends = self.db.execute(
                "select count(*) from events where trace_id=? and event_name='end'",
                (trace,),
            ).fetchone()[0]
            starts = self.db.execute(
                "select count(*) from events where trace_id=? and event_name='start'",
                (trace,),
            ).fetchone()[0]
            self.assertEqual(ends, case["expected"]["ends"])
            self.assertEqual(starts - ends, case["expected"]["unfinished"])
            for span in case["spans"]:
                row = self.db.execute(
                    "select operation,parent_span_id,link_span_id,result from events where trace_id=? and span_id=? order by event_name limit 1",
                    (trace, f"{span['id']:016x}"),
                ).fetchone()
                self.assertEqual(
                    row,
                    (
                        span["op"],
                        f"{span['parent']:016x}" if "parent" in span else None,
                        f"{span['link']:016x}" if "link" in span else None,
                        span["end"] or "started",
                    ),
                )
        self.assertEqual(
            self.db.execute("select sum(count) from summaries").fetchone(), (9,)
        )

        def states(time):
            return {s["service"]: s["state"] for s in collect.status(self.db, time)}

        self.assertEqual(states(NOW)["meeting"], "fresh")
        self.assertEqual(states(NOW + timedelta(minutes=4))["meeting"], "stale")
        self.assertEqual(states(NOW)["gateway"], "unknown")

    def test_status_checks_exact_checkpoint_age_and_clock_skew(self):
        with self.db:
            self.db.execute(
                "insert into sources(service,source_id,last_success) values(?,?,?)",
                ("meeting", SOURCE, iso(NOW)),
            )
        for offset, expected in (
            (-60.001, "stale"),
            (-60, "fresh"),
            (0, "fresh"),
            (180, "fresh"),
            (180.001, "stale"),
        ):
            with self.subTest(offset=offset):
                rows = collect.status(self.db, NOW + timedelta(seconds=offset))
                row = next(row for row in rows if row.get("source_id") == SOURCE)
                self.assertEqual(row["state"], expected)

    def test_stdout_to_cli_to_summary(self):
        # This invocation uses the real asynchronous Node emitter and two fresh reader processes.
        repo = Path(__file__).resolve().parents[2]
        from os import environ

        env = {
            **environ,
            "TELEMETRY_ENABLED": "true",
            "TELEMETRY_ENV": "local",
            "TELEMETRY_TRAFFIC": "synthetic",
        }
        producer = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                "import {withSpan} from './src/telemetry.js';await withSpan('command',()=>withSpan('http.client',()=>7));",
            ],
            cwd=repo / "discord-bot",
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        rows = [json.loads(line) for line in producer.stdout.splitlines()]
        self.assertEqual(len(rows), 4)
        self.write(
            *[dict(timestamp=p["ts"], message=json.dumps(p)) for p in reversed(rows)]
        )
        cli = [sys.executable, str(repo / "scripts/telemetry/collect.py")]
        flags = ["--db", str(self.path / "cli.sqlite"), "--environment", "local"]
        argv = cli + [
            "import",
            *flags,
            "--service",
            "discord-bot",
            "--traffic",
            "synthetic",
            "--until",
            iso(datetime.now(timezone.utc)),
            "--input",
            str(self.file),
        ]
        self.assertEqual(json.loads(subprocess.check_output(argv))["added"], 4)
        # Railway GraphQL exposes all structured attribute values as strings,
        # including modern producers' sequence numbers. Both shapes must deduplicate.
        self.write(
            *[
                {
                    "timestamp": p["ts"],
                    "message": "",
                    "attributes": [
                        {"key": k, "value": v if isinstance(v, str) else json.dumps(v)}
                        for k, v in p.items()
                    ],
                }
                for p in rows
            ]
        )
        self.assertEqual(json.loads(subprocess.check_output(argv))["duplicate"], 4)
        summaries = subprocess.check_output(cli + ["summary", *flags]).decode()
        self.assertEqual(
            [json.loads(s)["count"] for s in summaries.splitlines()], [1, 1]
        )
        self.assertNotIn(rows[0]["trace_id"], summaries)
        with closing(sqlite3.connect(self.path / "cli.sqlite")) as db:
            self.assertEqual(
                db.execute("select count(distinct trace_id) from events").fetchone(),
                (1,),
            )
            self.assertEqual(
                db.execute(
                    "select parent_span_id from events where operation='http.client' limit 1"
                ).fetchone(),
                (rows[0]["span_id"],),
            )


if __name__ == "__main__":
    unittest.main()
