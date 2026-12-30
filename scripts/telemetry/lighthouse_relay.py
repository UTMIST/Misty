"""Loopback-only bridge for a private Collector's synthetic Lighthouse log copy."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import signal
import sys
from threading import Thread, current_thread, main_thread
from urllib.parse import urlsplit

from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from pydantic import SecretStr

from collect import ReadFailure, transport_object
from lighthouse import MAX_RECORDS, project

MAX_INPUT = 1024 * 1024
MAX_ACK = 4096
DELIVERY_SECONDS = 18  # Leave time for the Collector's 20-second HTTP deadline.
ENVIRONMENTS = ("local", "staging")


def destination(url):
    target = urlsplit(url)
    if (
        not target.hostname
        or target.username is not None
        or target.path != "/v1/logs"
        or target.query
        or target.fragment
        or target.port == 0
        or any(c.isspace() for c in url)
        or not (
            target.scheme == "https"
            or (target.scheme == "http" and target.hostname in ("127.0.0.1", "::1"))
        )
    ):
        raise ValueError("expected an HTTPS /v1/logs endpoint or local loopback")
    return target


@contextmanager
def delivery_budget():
    # The standalone POSIX relay has one main-thread consumer. A socket timeout
    # alone resets after each byte of a slow acknowledgement. Use one timer
    # across every outbound body for the incoming batch. The threaded test
    # fixture cannot install process signal handlers.
    if current_thread() is not main_thread() or not hasattr(signal, "setitimer"):
        yield
        return

    def expired(signum, frame):
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, DELIVERY_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def forward(target, token: SecretStr, body, environment):
    # A fixed origin and path. Never follow redirects, use proxy variables, or
    # pass through inbound headers. http.client supplies one exact Content-Length.
    connection = HTTPSConnection if target.scheme == "https" else HTTPConnection
    client = connection(target.hostname, target.port, timeout=DELIVERY_SECONDS)
    try:
        client.request(
            "POST",
            "/v1/logs",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token.get_secret_value(),
                "X-Lighthouse-Environment": environment,
            },
        )
        reply = client.getresponse()
        if reply.status != 200:
            print(f"Lighthouse intake status={reply.status}", file=sys.stderr)
        if reply.status in (429, 502, 503, 504):
            return 503
        if reply.status != 200:
            # Redirects, bad credentials and ID conflicts are permanent failures.
            return 400
        size = reply.length
        data = reply.read(MAX_ACK + 1)
        if len(data) > MAX_ACK or (size is not None and len(data) != size):
            return 503
        ack = json.loads(data, object_pairs_hook=transport_object)
        if not isinstance(ack, dict) or ack.keys() - {"partialSuccess"}:
            return 503
        partial = ack.get("partialSuccess", {})
        if (
            not isinstance(partial, dict)
            or partial.keys() - {"rejectedLogRecords", "errorMessage"}
            or not isinstance(partial.get("errorMessage", ""), str)
        ):
            return 503
        rejected = partial.get("rejectedLogRecords", 0)
        if type(rejected) not in (str, int) or not re.fullmatch(
            "[0-9]+", str(rejected)
        ):
            return 503
        if int(rejected):
            return 400
        return 200
    except (OSError, HTTPException, ValueError, RecursionError, ReadFailure):
        # Ambiguous delivery. The Collector retries the same scoped event IDs.
        return 503
    finally:
        client.close()


class Relay(HTTPServer):
    def __init__(self, environment, url, token: SecretStr, port):
        if environment not in ENVIRONMENTS:
            raise ValueError("expected local or staging")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", token.get_secret_value()):
            raise ValueError("invalid producer credential")
        self.environment = environment
        self.target = destination(url)
        self.token = token
        # The Collector owns the bounded queue and retry budget. One consumer
        # limits concurrent intake calls and avoids an extra in-memory queue.
        super().__init__(("127.0.0.1", port), Handler)

    def handle_error(self, request, client_address):
        # Parser exceptions can include input strings. Never echo them.
        print("Lighthouse relay request failed", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, format, *args):
        pass

    def reply(self, status, filtered=0):
        if status != 200 or filtered:
            print(
                f"Lighthouse relay status={status} filtered={filtered}", file=sys.stderr
            )
        result = ExportLogsServiceResponse()
        if filtered:
            result.partial_success.rejected_log_records = filtered
            result.partial_success.error_message = (
                "Filtered by synthetic receipt policy"
            )
        body = result.SerializeToString()
        self.send_response(status)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", str(len(body)))
        if status == 503:
            self.send_header("Retry-After", "5")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/v1/logs":
            return self.reply(404)
        if (
            self.headers.get_content_type() != "application/x-protobuf"
            or self.headers.get("Content-Encoding", "identity") != "identity"
        ):
            return self.reply(415)
        sizes = self.headers.get_all("Content-Length", [])
        if (
            "Transfer-Encoding" in self.headers
            or len(sizes) != 1
            or not re.fullmatch("[0-9]{1,10}", sizes[0])
        ):
            return self.reply(411)
        length = int(sizes[0])
        if length > MAX_INPUT:
            return self.reply(413)
        payload = self.rfile.read(length)
        if len(payload) != length:
            return self.reply(400)
        try:
            batch = ExportLogsServiceRequest.FromString(payload)
        except DecodeError:
            return self.reply(400)
        count = sum(
            len(scope.log_records)
            for resource in batch.resource_logs
            for scope in resource.scope_logs
        )
        if count > MAX_RECORDS:
            return self.reply(413)
        bodies, filtered = project(
            batch, self.server.environment, datetime.now(timezone.utc)
        )
        status = 200
        try:
            with delivery_budget():
                for body in bodies:
                    status = forward(
                        self.server.target,
                        self.server.token,
                        body,
                        self.server.environment,
                    )
                    if status != 200:
                        break
        except TimeoutError:
            status = 503
        self.reply(status, filtered if status == 200 else 0)


@contextmanager
def listen(environment, url, token, port=0):
    """Run an ephemeral loopback relay for integration checks."""
    with Relay(environment, url, token, port) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True, choices=ENVIRONMENTS)
    parser.add_argument("--url", required=True)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--port", type=int, default=4320)
    args = parser.parse_args()
    try:
        token = SecretStr(args.token_file.read_text(encoding="ascii").strip())
        with Relay(args.environment, args.url, token, args.port) as relay:
            relay.serve_forever()
    except (ValueError, OSError, OverflowError):
        parser.exit(
            1, "Check Lighthouse destination, producer token file and loopback port.\n"
        )
