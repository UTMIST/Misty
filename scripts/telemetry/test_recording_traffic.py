"""A mixed Discord source preserves the origin class on new recording marks."""

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import collect
from argparse import Namespace
from store import connect, iso


class RecordingTrafficTest(unittest.TestCase):
    def test_explicit_class_legacy_fallback_rejection_and_replay(self):
        now = datetime.now(timezone.utc)
        ts = iso(now)
        base = {
            "schema": "misty.recording.v1",
            "trace_id": "ab" * 16,
            "span_id": "cd" * 8,
            "event_name": "capture.started",
            "ts": ts,
            "elapsed_ms": 0,
            "dropped_before": 0,
        }
        marks = [
            base,
            {**base, "traffic": "synthetic", "span_id": "ef" * 8},
            {**base, "traffic": "private-invalid-origin"},
        ]
        with (
            TemporaryDirectory() as folder,
            closing(connect(Path(folder) / "store.sqlite", "local")) as db,
        ):
            wire = Path(folder) / "wire.jsonl"
            wire.write_text(
                "".join(
                    json.dumps({"timestamp": ts, "message": json.dumps(mark)}) + "\n"
                    for mark in marks
                )
            )
            args = Namespace(
                command="import",
                db=None,
                environment="local",
                service="discord-bot",
                traffic="member",
                until=ts,
                available_since=None,
                input=wire,
            )
            first = collect.pull(db, args, now)
            self.assertEqual((first["added"], first["rejected"]), (2, 1))
            replay = collect.pull(db, args, now)
            self.assertEqual((replay["duplicate"], replay["rejected"]), (2, 1))
            self.assertEqual(
                list(db.execute("SELECT traffic FROM events ORDER BY span_id")),
                [("member",), ("synthetic",)],
            )
            self.assertNotIn("private-invalid-origin", "\n".join(db.iterdump()))
