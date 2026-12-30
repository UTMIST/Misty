"""Replay real synthetic SDK logs through the Lighthouse relay on loopback."""

import argparse
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import urlsplit

from pydantic import SecretStr

from import_otlp import replay
from lighthouse_relay import listen
from otlp_fixture import receive
from store import CONTRACT, connect

ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENT = "a" * 40
BOT = """
import { createStopTracer } from './src/meeting/stopTrace.js';
import { traceMeetingDelivery } from './src/meeting/meetingDelivery.js';
import { flushTelemetry } from './src/otel.js';
const id = '00000000-abcd-4def-b000-000000000001';
const started = new Date().setUTCHours(0, 0, 0, 0) - 1000;
const recording = createStopTracer()(id);
recording.mark('capture.started', started);
recording.mark('capture.voice_lost');
recording.mark('capture.drained');
recording.child().mark('stop.drain_disconnected');
const recovery = createStopTracer()(id);
recovery.mark('link.send_acknowledged');
traceMeetingDelivery(recovery, {status: 'posted'});
await flushTelemetry();
console.log(recovery.supportRef(started));
"""
GATEWAY = """
from platform_auth import telemetry
with telemetry.span("login.start", service="gateway") as call:
    call.outcome("accepted")
assert telemetry.flush(5)
"""

# Only contract names and sanitized bodies cross the project boundary.
# Leave delivery pending instead of contacting Core.
LIGHTHOUSE = """
import hashlib, json, sys, time, tempfile
from http.client import HTTPConnection
sys.path[:0] = ["intake", "."]
from server import Handler, Intake, Server
from ledger import Ledger
from events import envelope, timeline_eligible
from store import lines
from rollups.metric import iso, timestamp
from rollups.worker import Worker, state_db

for name in sys.argv[1:]:
    assert timeline_eligible({"producer": "misty", "event_name": name}), name
assert timeline_eligible({"producer": "misty", "event_name": "admitted", "dropped_before": 1})

class Fixture(Intake):
    def __init__(self):
        self.registry = {hashlib.sha256(b"fixture").hexdigest():
                         {"producer": "misty", "environment": "staging"}}
        self.ledger = Ledger(":memory:")
    def pressure(self): return "ok"
    def admit(self, identity, count): pass
    def deliver(self, logs): self.ledger.reserve(logs)

with Server(("127.0.0.1", 0), Handler) as server:
    server.intake = Fixture()
    for body in sys.stdin.buffer:
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("POST", "/v1/logs", body, {"Content-Type": "application/json",
                                               "X-Lighthouse-Environment": "staging",
                                               "Authorization": "Bearer fixture"})
        server.handle_request()
        status = conn.getresponse().status
        assert status == 200, f"Lighthouse intake returned HTTP {status}"
        conn.close()
    ledger = server.intake.ledger
    for tier in ("raw", "timeline"):
        pending = [(ns, json.loads(data)) for _, ns, data in ledger.pending(tier)]
        assert len(pending) == 9
        assert len(lines(envelope(pending), tier).splitlines()) == len(pending)
    rows = [dict(data, time=iso(ns)) for ns, data in pending]
    assert all((r["producer"], r["environment"], r["traffic"]) ==
               ("misty", "staging", "synthetic") for r in rows)
    assert any(r["event_name"] == "link.send_acknowledged" for r in rows)
    start, = (r for r in rows if r["event_name"] == "capture.started")

class LocalStore:
    def __init__(self): self.totals = []
    def timeline(self, begin, end, scope):
        assert scope == "producer='misty' AND environment='staging' AND traffic='synthetic'"
        return [r for r in rows if begin <= timestamp(r["time"]) < end]
    def read_hours(self, *args): return []
    def write(self, tier, points):
        assert tier == "hourly"
        self.totals.extend(p.fields for p in points if p.tags["kind"] == "total" and p.fields["observed"])

store = LocalStore()
with tempfile.TemporaryDirectory() as folder, state_db(folder, "staging") as state:
    Worker(store, state, "staging", "synthetic").tick(time.time_ns(), since=timestamp(start["time"]))
total, = store.totals
assert (total["observed"], total["affected"], total["unknown_outcome"]) == (1, 1, 0)
assert total["coverage_complete"] is False
"""


def capture():
    with receive() as (endpoint, _, _, batches, _):
        env = {
            "PATH": os.environ["PATH"],
            "TELEMETRY_ENV": "staging",
            "TELEMETRY_ENABLED": "true",
            "TELEMETRY_TRAFFIC": "synthetic",
            "RECORDING_TRACE_ENABLED": "true",
            "RAILWAY_DEPLOYMENT_ID": DEPLOYMENT,
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": endpoint + "/v1/logs",
        }
        reference = subprocess.check_output(
            ["node", "--input-type=module", "-e", BOT],
            env=env,
            cwd=ROOT / "discord-bot",
            text=True,
            timeout=15,
        ).strip()
        subprocess.run(
            [sys.executable, "-c", GATEWAY],
            env=env,
            cwd=ROOT / "packages/auth",
            check=True,
            timeout=15,
        )
    return reference, batches


def start_collector(stack, binary, relay, folder):
    primary, receipts, *_ = stack.enter_context(receive())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    address = f"127.0.0.1:{port}"
    process = subprocess.Popen(
        [
            binary,
            "--config",
            ROOT / "observability/collector.yaml",
            "--config",
            ROOT / "observability/lighthouse.yaml",
            f"--set=exporters.otlp_http/lighthouse.endpoint={relay}",
            # Permit a second, Lighthouse-side Collector on the same test host.
            "--set=service.telemetry.metrics.level=none",
        ],
        env={
            "PATH": os.environ["PATH"],
            "MISTY_OTLP_LISTEN": address,
            "MISTY_OTLP_ARCHIVE": folder,
            "OTEL_EXPORTER_OTLP_ENDPOINT": primary,
        },
    )
    stack.callback(process.wait, 10)
    stack.callback(process.terminate)
    for _ in range(200):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return "http://" + address, receipts
        except OSError:
            if process.poll() is not None:
                break
            time.sleep(0.025)
    raise RuntimeError("Collector did not start")


def verify(collector, lighthouse):
    reference, batches = capture()
    token = SecretStr(secrets.token_urlsafe())
    bodies, records, failures = [], [], []

    class Sink(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.path == "/v1/logs"
            assert self.headers.get_content_type() == "application/json"
            assert self.headers.get("Content-Encoding", "identity") == "identity"
            assert "Transfer-Encoding" not in self.headers
            assert self.headers.get_all("X-Lighthouse-Environment") == ["staging"]
            assert self.headers.get_all("Authorization") == [
                "Bearer " + token.get_secret_value()
            ]
            (size,) = self.headers.get_all("Content-Length")
            assert 0 < int(size) <= 512 * 1024
            body = self.rfile.read(int(size))
            logs = json.loads(body)["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
            assert 0 < len(logs) <= 256
            if collector and not failures:
                failures.append(body)
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            bodies.append(body)
            records.extend(logs)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

    with TemporaryDirectory() as folder, HTTPServer(("127.0.0.1", 0), Sink) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        with ExitStack() as stack:
            stack.callback(server.shutdown)
            url = f"http://127.0.0.1:{server.server_port}/v1/logs"
            endpoint = stack.enter_context(listen("staging", url, token))
            if collector:
                endpoint, primary = start_collector(stack, collector, endpoint, folder)
            for batch in batches * 2:
                with closing(
                    HTTPConnection("127.0.0.1", urlsplit(endpoint).port, timeout=8)
                ) as client:
                    client.request(
                        "POST",
                        "/v1/logs",
                        batch.SerializeToString(),
                        {"Content-Type": "application/x-protobuf"},
                    )
                    status = client.getresponse().status
                    assert status == 200, f"Collector or relay returned HTTP {status}"
            deadline = time.monotonic() + 16
            while len(records) < 18 and time.monotonic() < deadline:
                time.sleep(0.05)
        if collector:
            assert failures and failures[0] in bodies, "Missing retry after HTTP 503"
            original = [
                log
                for batch in batches * 2
                for group in batch.resource_logs
                for scope in group.scope_logs
                for log in scope.log_records
            ]
            assert Counter(log.SerializeToString() for log in primary) == Counter(
                log.SerializeToString() for log in original
            )
            archive = Path(folder) / "receipts.jsonl"
            with closing(connect(Path(folder) / "raw.sqlite", "staging")) as db:
                counts = replay(db, archive, "staging", datetime.now(timezone.utc))
                assert counts == {"added": 9, "duplicate": 9}

    retries = Counter(json.dumps(r, sort_keys=True) for r in records)
    assert len(retries) == 9 and set(retries.values()) == {2}, (
        f"Expected two deliveries of nine events, got {len(records)} records "
        f"and {len(retries)} distinct observations"
    )
    events = {}
    for raw in retries:
        log = json.loads(raw)
        attrs = {a["key"]: a["value"].get("stringValue") for a in log["attributes"]}
        assert attrs["traffic"] == "synthetic" and attrs["deployment"] == DEPLOYMENT
        events[attrs["event_name"]] = (attrs, log["traceId"])
    assert len({attrs["event_id"] for attrs, _ in events.values()}) == 9
    start, trace = events["capture.started"]
    assert start["support_ref"] == reference
    for name in (
        "capture.voice_lost",
        "capture.drained",
        "stop.drain_disconnected",
        "link.send_acknowledged",
        "save.confirmed",
        "link.posted",
    ):
        assert events[name][1] == trace
    end, login = events["end"]
    assert end["component"] == "gateway" and end["operation"] == "login.start"
    assert end["outcome"] == "accepted" and login == events["start"][1] != trace
    if lighthouse:
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                LIGHTHOUSE,
                *CONTRACT["recording_events"],
            ],
            cwd=lighthouse,
            env={},
            input=b"\n".join(bodies),
            check=True,
            timeout=15,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collector", type=Path, help="Local otelcol-contrib binary")
    parser.add_argument("--lighthouse", type=Path, help="Trusted Lighthouse checkout")
    args = parser.parse_args()
    verify(args.collector, args.lighthouse)
    print("Verified synthetic recording and gateway receipts through the local relay.")
