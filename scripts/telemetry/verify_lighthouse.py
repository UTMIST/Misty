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


def verify(collector, lighthouse, native=None):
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
            if not failures:
                failures.append(body)
                # A proxy can return an error page larger than an OTLP ACK.
                page = b"<html>" + b" " * 4096 + b"</html>"
                self.send_response(408)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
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
            # Without a Collector, act as the upstream retrying client so CI
            # exercises timeout translation with actual SDK payloads.
            attempts = batches * 2 if collector else [batches[0], *batches, *batches]
            for index, batch in enumerate(attempts):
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
                    expected = 503 if not collector and index == 0 else 200
                    assert status == expected, (status, expected)
            deadline = time.monotonic() + 16
            while len(records) < 18 and time.monotonic() < deadline:
                time.sleep(0.05)
        assert failures and failures[0] in bodies, "Missing retry after intake HTTP 408"
        if collector:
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
        fixture = lighthouse.resolve() / "pilot" / "misty_ingest.py"
        payload = b"\n".join(bodies)
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                fixture,
                *CONTRACT["recording_events"],
            ],
            cwd=lighthouse,
            env={},
            input=payload,
            check=True,
            timeout=15,
        )
        if native:
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    fixture.with_name("misty_native.py"),
                    *(path.resolve(strict=True) for path in native),
                ],
                cwd=lighthouse,
                env={},
                input=payload,
                check=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collector", type=Path, help="Local otelcol-contrib binary")
    parser.add_argument("--lighthouse", type=Path, help="Trusted Lighthouse checkout")
    parser.add_argument(
        "--native",
        type=Path,
        nargs=2,
        metavar=("LIGHTHOUSE_COLLECTOR", "INFLUXDB3"),
        help="Also replay through these trusted local binaries on loopback",
    )
    args = parser.parse_args()
    if args.native and not (args.lighthouse and args.collector):
        parser.error("--native requires --lighthouse and --collector")
    if args.lighthouse:
        pilots = ["misty_ingest.py"]
        if args.native:
            pilots.append("misty_native.py")
        for name in pilots:
            if not (args.lighthouse / "pilot" / name).is_file():
                parser.error(
                    f"--lighthouse requires a checkout containing pilot/{name}"
                )
    verify(args.collector, args.lighthouse, args.native)
    print("Verified synthetic recording and gateway receipts through the local relay.")
