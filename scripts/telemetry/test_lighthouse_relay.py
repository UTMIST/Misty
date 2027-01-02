"""Check the relay's two HTTP contracts without connecting to a real intake."""

from contextlib import redirect_stderr
from datetime import datetime, timezone
from email.message import Message
from http.client import HTTPConnection, HTTPResponse
from io import BytesIO, StringIO
import signal
import socket
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from google.rpc import code_pb2
from google.rpc.status_pb2 import Status
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from pydantic import SecretStr

from lighthouse_relay import (
    MAX_ACK,
    MAX_INPUT,
    Delivery,
    DeliveryExpired,
    Relay,
    acknowledgement,
    delivery_budget,
    destination,
    forward,
    listen,
)
from store import iso
from test_lighthouse import START, add

TOKEN = SecretStr("synthetic_test_credential")
URL = "https://sink.invalid/v1/logs"
BODY = b'{"resourceLogs":[{"scopeLogs":[{"logRecords":[{}]}]}]}'


def set_headers(reply, media="application/json", **headers):
    reply.headers = Message()
    reply.headers["Content-Type"] = media
    for key, value in headers.items():
        reply.headers[key] = value
    reply.getheader.side_effect = reply.headers.get


class RelayTest(unittest.TestCase):
    def test_acknowledgement_requires_unambiguous_transfer_encoding(self):
        # http.client will accept unrecognized encodings as close-delimited.
        # Exercise the headers as parsed from the wire, including duplicates.
        chunked = b"2\r\n{}\r\n0\r\n\r\n"
        for encodings, body, status in (
            ([], b"{}", 200),
            (["Chunked"], chunked, 200),
            (["unknown"], b"{}", 503),
            (["identity", "chunked"], b"{}", 503),
            (["chunked", "chunked"], chunked, 503),
            (["gzip, chunked"], b"{}", 503),
        ):
            with self.subTest(encodings=encodings):
                wire = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                for value in encodings:
                    wire += f"Transfer-Encoding: {value}\r\n".encode()
                sock = Mock(spec=socket.socket)
                sock.makefile.return_value = BytesIO(wire + b"\r\n" + body)
                with HTTPResponse(sock) as reply:
                    reply.begin()
                    self.assertEqual(acknowledgement(reply, BODY), Delivery(status))

    def test_fixed_destination_and_no_live_mode(self):
        for url in (
            "http://sink.invalid/v1/logs",
            "https://sink.invalid/v1/traces",
            "https://user@sink.invalid/v1/logs",
            "https://sink.invalid/v1/logs?key=bad",
            "https://sink.invalid/v1/logs#fragment",
            "https://sink.invalid:/v1/logs",
            "https://sink.invalid/v1/logs?",
            "https://sink.invalid\x00/v1/logs",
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
    @patch("socket.getaddrinfo")
    @patch("socket.socket")
    def test_deadline_cannot_be_retried_as_an_address_failure(self, sock, resolve):
        resolve.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))
            for port in (41, 42)
        ]
        sock.return_value.connect.side_effect = lambda addr: time.sleep(0.5)
        with self.assertRaises(DeliveryExpired), delivery_budget():
            socket.create_connection(("offline.invalid", 1))
        sock.return_value.connect.assert_called_once()

    @unittest.skipUnless(hasattr(signal, "setitimer"), "POSIX relay deadline")
    @patch("lighthouse_relay.DELIVERY_SECONDS", 0.1)
    @patch("lighthouse_relay.HTTPSConnection")
    def test_slow_ack_cannot_hold_the_consumer_across_retries(self, connection):
        client = connection.return_value
        reply = client.getresponse.return_value
        reply.status = 200
        reply.length = 2
        set_headers(reply)

        def slow_read(limit):
            # Each fragment arrives inside the socket inactivity timeout.
            for _ in range(50):
                time.sleep(0.02)
            return b"{}"

        original = signal.getsignal(signal.SIGALRM)
        reply.read.side_effect = slow_read
        with self.assertRaises(DeliveryExpired), delivery_budget():
            forward(destination(URL), TOKEN, BODY, "local")
        self.assertEqual(signal.getsignal(signal.SIGALRM), original)
        client.close.assert_called_once()
        reply.read.side_effect = None
        reply.read.return_value = b"{}"
        with delivery_budget():
            self.assertEqual(
                forward(destination(URL), TOKEN, BODY, "local"), Delivery(200)
            )

    @patch("lighthouse_relay.HTTPSConnection")
    def test_retries_are_owned_by_collector_and_redirects_never_followed(
        self, connection
    ):
        client = connection.return_value
        response = client.getresponse.return_value
        set_headers(response)
        for status, body, result in (
            (200, b"{}", 200),
            (200, b'{"partialSuccess":{"rejectedLogRecords":"0"}}', 200),
            (200, b'{"partialSuccess":{"rejectedLogRecords":2}}', 503),
            (200, b'{"partialSuccess":{"rejectedLogRecords":0.5}}', 503),
            (200, b'{"partialSuccess":{"rejectedLogRecords":false}}', 503),
            (200, b'{"partialSuccess":false}', 503),
            (200, b'{"partialSuccess":{"errorMessage":0}}', 503),
            (200, b'{"partialSuccess":false,"partialSuccess":{}}', 503),
            (200, b'{"error":"uncertain"}', 503),
            (200, b"not JSON", 503),
            (200, b" " * (MAX_ACK - 2) + b"{}", 200),
            (200, b" " * (MAX_ACK - 1) + b"{}", 400),
            (307, b"", 400),
            (401, b"", 400),
            (403, b"", 400),
            (408, b"", 503),
            (409, b"", 400),
            (413, b"", 413),
            (422, b"", 400),
            (429, b"", 429),
            (500, b"", 400),
            (502, b"", 502),
            (503, b"", 503),
            (504, b"", 504),
        ):
            with self.subTest(status=status, result=result):
                client.reset_mock()
                response.status = status
                response.length = len(body)
                response.read.return_value = body
                with redirect_stderr(StringIO()) as diagnostic:
                    self.assertEqual(
                        forward(destination(URL), TOKEN, BODY, "local"),
                        Delivery(result),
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
        response.length = None
        response.read.return_value = b" " * (MAX_ACK - 1) + b"{}"
        self.assertEqual(forward(destination(URL), TOKEN, BODY, "local"), Delivery(400))
        response.read.assert_called_once_with(MAX_ACK + 1)
        response.length = 3
        response.read.return_value = b"{}"
        self.assertEqual(forward(destination(URL), TOKEN, BODY, "local"), Delivery(503))
        client.getresponse.side_effect = TimeoutError("private-canary")
        self.assertEqual(forward(destination(URL), TOKEN, BODY, "local"), Delivery(503))

    @patch("lighthouse_relay.HTTPSConnection")
    def test_proxy_error_page_size_cannot_override_retry_status(self, connection):
        response = connection.return_value.getresponse.return_value
        for status, expected in (
            (408, 503),
            (429, 429),
            (502, 502),
            (503, 503),
            (504, 504),
        ):
            response.status = status
            for length in (None, MAX_ACK, MAX_ACK + 1):
                with self.subTest(status=status, length=length):
                    response.length = length
                    headers = {"Retry-After": "17"}
                    if length is not None:
                        headers["Content-Length"] = str(length)
                    set_headers(response, "text/html", **headers)
                    with redirect_stderr(StringIO()):
                        result = forward(destination(URL), TOKEN, BODY, "staging")
                    self.assertEqual(result, Delivery(expected, retry_after="17"))
        response.read.assert_not_called()

    @patch("lighthouse_relay.HTTPSConnection")
    def test_retry_hints_partial_success_and_ack_media(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 429
        response.length = 0
        for hint, expected in (("17", "17"), ("1, 2", None), ("canary", None)):
            set_headers(response, **{"Retry-After": hint})
            with redirect_stderr(StringIO()):
                self.assertEqual(
                    forward(destination(URL), TOKEN, BODY, "staging"),
                    Delivery(429, retry_after=expected),
                )
        response.status = 200
        response.read.return_value = b'{"partialSuccess":{"rejectedLogRecords":1}}'
        response.length = len(response.read.return_value)
        for media, encoding in (
            ("text/html", "identity"),
            ("application/json", "gzip"),
        ):
            set_headers(response, media, **{"Content-Encoding": encoding})
            self.assertEqual(
                forward(destination(URL), TOKEN, BODY, "staging"), Delivery(503)
            )
        set_headers(response, "application/json; charset=utf-8")
        self.assertEqual(
            forward(destination(URL), TOKEN, BODY, "staging"), Delivery(200, 1)
        )
        for key, value in (
            ("Content-Length", str(response.length)),
            ("Transfer-Encoding", "chunked"),
            ("Content-Type", "application/json"),
        ):
            set_headers(response, **{"Content-Length": str(response.length)})
            response.headers[key] = value
            self.assertEqual(
                forward(destination(URL), TOKEN, BODY, "staging"), Delivery(503)
            )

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
                    self.assertEqual(
                        response.getheader("Content-Type"), "application/x-protobuf"
                    )
                    data = response.read()
                    if response.status != 200:
                        self.assertTrue(Status.FromString(data).message)
                    return (
                        response.status,
                        data,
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
            send.side_effect = [Delivery(429, retry_after="17"), Delivery(200)]
            status, data, retry_after = submit(body)
            self.assertEqual((status, retry_after), (429, "17"))
            self.assertEqual(Status.FromString(data).code, code_pb2.RESOURCE_EXHAUSTED)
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
            send.side_effect = [DeliveryExpired(), Delivery(200, 1)]
            status, data, retry_after = submit(body)
            self.assertEqual((status, retry_after), (503, None))
            self.assertEqual(Status.FromString(data).code, code_pb2.UNAVAILABLE)
            status, data, _ = submit(body)
            self.assertEqual(status, 200)
            result = ExportLogsServiceResponse.FromString(data)
            self.assertEqual(result.partial_success.rejected_log_records, 2)
        self.assertIn("filtered=1", errors.getvalue())
        self.assertNotIn(TOKEN.get_secret_value(), errors.getvalue())
        self.assertNotIn(row["trace_id"], errors.getvalue())
