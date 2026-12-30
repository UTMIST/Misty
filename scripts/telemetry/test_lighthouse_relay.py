"""Check the relay's two HTTP contracts without connecting to a real intake."""

from contextlib import redirect_stderr
from datetime import datetime, timezone
from http.client import HTTPConnection
from io import StringIO
import signal
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from pydantic import SecretStr

from lighthouse_relay import (
    MAX_ACK,
    MAX_INPUT,
    Relay,
    delivery_budget,
    destination,
    forward,
    listen,
)
from store import iso
from test_lighthouse import START, add

TOKEN = SecretStr("synthetic_test_credential")
URL = "https://sink.invalid/v1/logs"


class RelayTest(unittest.TestCase):
    def test_fixed_destination_and_no_live_mode(self):
        for url in (
            "http://sink.invalid/v1/logs",
            "https://sink.invalid/v1/traces",
            "https://user@sink.invalid/v1/logs",
            "https://sink.invalid/v1/logs?key=bad",
            "https://sink.invalid/v1/logs#fragment",
            "http://127.0.0.1.example.org/v1/logs",
        ):
            with self.assertRaises(ValueError):
                destination(url)
        with self.assertRaises(ValueError):
            Relay("production", URL, TOKEN, 0)
        for value in ("", "broken\r\nheader"):
            with self.assertRaises(ValueError):
                Relay("local", URL, SecretStr(value), 0)

    @unittest.skipUnless(hasattr(signal, "setitimer"), "POSIX relay deadline")
    @patch("lighthouse_relay.DELIVERY_SECONDS", 0.1)
    @patch("lighthouse_relay.HTTPSConnection")
    def test_slow_ack_cannot_hold_the_consumer_across_retries(self, connection):
        client = connection.return_value
        reply = client.getresponse.return_value
        reply.status = 200
        reply.length = 2

        def slow_read(limit):
            # Each fragment arrives inside the socket inactivity timeout.
            for _ in range(50):
                time.sleep(0.02)
            return b"{}"

        original = signal.getsignal(signal.SIGALRM)
        reply.read.side_effect = slow_read
        with delivery_budget():
            self.assertEqual(forward(destination(URL), TOKEN, b"{}", "local"), 503)
        self.assertEqual(signal.getsignal(signal.SIGALRM), original)
        client.close.assert_called_once()
        reply.read.side_effect = None
        reply.read.return_value = b"{}"
        with delivery_budget():
            self.assertEqual(forward(destination(URL), TOKEN, b"{}", "local"), 200)

    @patch("lighthouse_relay.HTTPSConnection")
    def test_retries_are_owned_by_collector_and_redirects_never_followed(
        self, connection
    ):
        client = connection.return_value
        response = client.getresponse.return_value
        for status, body, result in (
            (200, b"{}", 200),
            (200, b'{"partialSuccess":{"rejectedLogRecords":"0"}}', 200),
            (200, b'{"partialSuccess":{"rejectedLogRecords":1}}', 400),
            (200, b'{"partialSuccess":false}', 503),
            (200, b'{"partialSuccess":{"errorMessage":0}}', 503),
            (200, b'{"partialSuccess":false,"partialSuccess":{}}', 503),
            (200, b'{"error":"uncertain"}', 503),
            (200, b"not JSON", 503),
            (200, b" " * MAX_ACK + b"{}", 503),
            (307, b"", 400),
            (401, b"", 400),
            (403, b"", 400),
            (409, b"", 400),
            (422, b"", 400),
            (429, b"", 503),
            (503, b"", 503),
        ):
            with self.subTest(status=status, result=result):
                client.reset_mock()
                response.status = status
                response.length = len(body)
                response.read.return_value = body
                with redirect_stderr(StringIO()) as diagnostic:
                    self.assertEqual(
                        forward(destination(URL), TOKEN, b"{}", "local"), result
                    )
                if status != 200:
                    self.assertEqual(
                        diagnostic.getvalue(), f"Lighthouse intake status={status}\n"
                    )
                client.request.assert_called_once()
                headers = client.request.call_args.kwargs["headers"]
                self.assertEqual(headers["X-Lighthouse-Environment"], "local")
                client.close.assert_called_once()
        response.status = 200
        response.length = 3
        response.read.return_value = b"{}"
        self.assertEqual(forward(destination(URL), TOKEN, b"{}", "local"), 503)
        client.getresponse.side_effect = TimeoutError("private-canary")
        self.assertEqual(forward(destination(URL), TOKEN, b"{}", "local"), 503)

    @patch("lighthouse_relay.forward")
    def test_bad_input_and_ambiguous_delivery(self, send):
        batch = ExportLogsServiceRequest()
        row = dict(START, ts=iso(datetime.now(timezone.utc)))
        add(batch, row)
        add(batch, dict(row, traffic="member"))
        body = batch.SerializeToString()
        errors = StringIO()
        with redirect_stderr(errors), listen("local", URL, TOKEN) as endpoint:

            def submit(data, *, path="/v1/logs", extra=None):
                client = HTTPConnection("127.0.0.1", urlsplit(endpoint).port, timeout=3)
                try:
                    headers = {
                        "Content-Type": "application/x-protobuf",
                        **(extra or {}),
                    }
                    client.request("POST", path, data, headers)
                    response = client.getresponse()
                    return (
                        response.status,
                        response.read(),
                        response.getheader("Retry-After"),
                    )
                finally:
                    client.close()

            self.assertEqual(submit(body, path="/v1/traces")[0], 404)
            self.assertEqual(submit(b"malformed")[0], 400)
            self.assertEqual(submit(body, extra={"Content-Encoding": "gzip"})[0], 415)
            self.assertEqual(
                submit(body, extra={"Transfer-Encoding": "chunked"})[0], 411
            )
            self.assertEqual(
                submit(b"", extra={"Content-Length": str(MAX_INPUT + 1)})[0], 413
            )
            too_many = ExportLogsServiceRequest()
            too_many.resource_logs.extend([batch.resource_logs[0]] * 257)
            self.assertEqual(submit(too_many.SerializeToString())[0], 413)
            send.assert_not_called()
            send.side_effect = [503, 200]
            self.assertEqual(submit(body), (503, b"", "5"))
            status, data, _ = submit(
                body, extra={"X-Lighthouse-Environment": "production"}
            )
            self.assertEqual(status, 200)
            result = ExportLogsServiceResponse.FromString(data)
            self.assertEqual(result.partial_success.rejected_log_records, 1)
            first, retry = send.call_args_list
            self.assertEqual(first, retry)
            self.assertEqual(retry.args[3], "local")
            self.assertNotIn(b"member", retry.args[2])
        self.assertIn("filtered=1", errors.getvalue())
        self.assertNotIn(TOKEN.get_secret_value(), errors.getvalue())
        self.assertNotIn(row["trace_id"], errors.getvalue())
