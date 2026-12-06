"""Exercise the bot's OTLP signals and archive replay against a loopback backend."""

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from import_otlp import replay
from otlp_fixture import collector_json, receive
from project import build
from store import connect

ROOT = Path(__file__).resolve().parents[2]
PRODUCER = """
import { trace } from '@opentelemetry/api';
import { withSpan } from './src/telemetry.js';
import { flushTelemetry } from './src/otel.js';
import { createStopTracer } from './src/meeting/stopTrace.js';
import assert from 'node:assert/strict';
await withSpan('answer', async call => {
  assert.equal(trace.getActiveSpan().spanContext().spanId, call.spanId);
  call.mark('admitted');
  call.mark('private-canary');
  await withSpan('answer.delivery', async child => child.outcome('partial'));
  call.outcome('partial');
});
const id='00000000-abcd-4def-b000-000000000001';
createStopTracer()(id).mark('capture.started');
createStopTracer()(id).mark('link.uncertain');
await flushTelemetry();
"""


def verify(folder, collector=None):
    with ExitStack() as stack:
        endpoint, logs, spans, batches, metrics = stack.enter_context(receive())
        archive = folder / "receipts.jsonl"
        env = {
            "PATH": os.environ["PATH"],
            "TELEMETRY_ENV": "local",
            "TELEMETRY_ENABLED": "true",
        }
        if collector:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            listen = f"127.0.0.1:{port}"
            relay = subprocess.Popen(
                [collector, "--config", ROOT / "observability/collector.yaml"],
                env={
                    **env,
                    "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
                    "MISTY_OTLP_LISTEN": listen,
                    "MISTY_OTLP_ARCHIVE": str(folder),
                },
            )
            stack.callback(relay.wait, 10)
            stack.callback(relay.terminate)
            for _ in range(200):
                try:
                    with socket.create_connection(("127.0.0.1", port), 0.1):
                        break
                except OSError:
                    if relay.poll() is not None:
                        raise RuntimeError("Collector exited before readiness")
                    time.sleep(0.025)
            endpoint = "http://" + listen
        result = subprocess.run(
            ["node", "--input-type=module", "-e", PRODUCER],
            cwd=ROOT / "discord-bot",
            env={**env, "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint},
            capture_output=True,
            check=True,
            timeout=20,
        )
        assert not result.stdout
        subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                "import {createStopTracer} from './src/meeting/stopTrace.js';"
                "import {flushTelemetry} from './src/otel.js';"
                "createStopTracer()().mark('capture.started'); await flushTelemetry();",
            ],
            cwd=ROOT / "discord-bot",
            env={
                **env,
                "TELEMETRY_ENV": "misspelled",
                "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint,
            },
            check=True,
            timeout=20,
        )
    assert {m.name for m in metrics} >= {
        "process.cpu.time",
        "process.memory.usage",
        "misty.workflow.completions",
    }
    answer, delivery = sorted(spans, key=lambda s: s.name)
    assert answer.name == "answer" and delivery.name == "answer.delivery"
    assert (
        delivery.trace_id == answer.trace_id
        and delivery.parent_span_id == answer.span_id
    )
    recording = [
        log
        for log in logs
        if log.body.string_value in ("capture.started", "link.uncertain")
    ]
    assert len(recording) == 2 and recording[0].trace_id == recording[1].trace_id
    assert len(logs) == 7
    assert "private-canary" not in str(logs) + str(spans)
    if not collector:
        archive.write_text("".join(collector_json(batch) + "\n" for batch in batches))
    with connect(folder / "report.sqlite", "local") as db:
        now = datetime.now(timezone.utc)
        assert replay(db, archive, "local", now)["added"] == len(logs)
        assert replay(db, archive, "local", now)["duplicate"] == len(logs)
        assert db.execute("select count(*) from source_windows").fetchone() == (0,)
        snapshot = folder / "workflows.sqlite"
        build(folder / "report.sqlite", snapshot, "local", now)
        with sqlite3.connect(snapshot) as report:
            assert report.execute(
                "select result from health_runs where operation='answer'"
            ).fetchall() == [("partial",)]
            assert report.execute(
                "select count(*) from health_source_windows"
            ).fetchone() == (0,)
            assert report.execute("select started from attempts").fetchall() == [(1,)]
        # A Collector transform or damaged archive may disagree with the SDK
        # attributes. A conflicting recording receipt must not revise a cohort.
        corrupted = json.loads(collector_json(batches[0]))
        record = corrupted["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        record["eventName"] = "link.posted"
        archive.write_text(json.dumps(corrupted) + "\n")
        try:
            replay(db, archive, "local", now)
        except ValueError:
            pass
        else:
            raise AssertionError("conflicting native event name accepted")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--collector", help="Path to an installed otelcol-contrib binary"
    )
    opts = parser.parse_args()
    with TemporaryDirectory() as work:
        verify(Path(work), opts.collector)
    print(
        "Verified Node OTLP traces, recording and answer receipts, process metrics and replay."
    )
