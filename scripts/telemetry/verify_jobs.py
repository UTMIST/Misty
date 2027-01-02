"""Verify catalog CLI exit and final observations with all OTLP replies withheld."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from otlp_fixture import receive

ROOT = Path(__file__).resolve().parents[2]


def verify(module, args, operation):
    gate = Event()
    with TemporaryDirectory() as cwd, receive(hold_all_acks=gate) as sink:
        url, logs, spans, _, metrics = sink
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": os.pathsep.join(
                str(ROOT / p)
                for p in ("services/documentation-system", "packages/auth")
            ),
            "TELEMETRY_ENABLED": "true",
            "TELEMETRY_ENV": "local",
            "TELEMETRY_SERVICE": "documentation-system",
            "OTEL_EXPORTER_OTLP_ENDPOINT": url,
            "OTEL_METRIC_EXPORT_INTERVAL": "60000",
            "DISCOVERY_ENABLED": "true",
            # Backfill reads a fixture endpoint that rejects its GET. Refresh
            # and discovery fail their normal checks for required configuration.
            "DOCS_BASE_URL": url,
        }
        if module == "backfill":
            env["DOCS_API_KEY"] = "fixture"
        with subprocess.Popen(
            [sys.executable, "-m", "src." + module, *args],
            env=env,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while (
                    not metrics
                    and process.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                assert metrics, f"{module} did not reach its final metrics export"
                # Include interpreter teardown. A provider-owned atexit hook
                # can block after the application flush has already returned.
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    raise AssertionError(
                        f"{module} stalled after its final metrics reached the receiver"
                    ) from None
            finally:
                gate.set()
                if process.poll() is None:
                    process.kill()
            assert process.returncode == 2, process.communicate()
        ended = {log.span_id for log in logs if log.body.string_value == "end"}
        ids = {span.span_id for span in spans if span.name == operation}
        assert ids and ids <= ended
        return {
            "job": module,
            "exit_code": process.returncode,
            "correlated_spans": len(ids),
        }


if __name__ == "__main__":
    print(
        json.dumps(
            [
                verify("source_refresh", [], "catalog.refresh"),
                verify("discovery", ["--require-monitor"], "catalog.discovery"),
                verify("backfill", ["--dry-run"], "http.client"),
            ],
            indent=2,
        )
    )
