"""Loopback OTLP/protobuf receiver for cross-process integration tests."""

import gzip
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)


@contextmanager
def receive(*, hold_metric_ack=None, hold_all_acks=None):
    receipts = []
    spans = []
    batches = []
    metrics = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.headers.get("Transfer-Encoding") == "chunked":
                chunks = []
                while size := int(self.rfile.readline(), 16):
                    chunks.append(self.rfile.read(size))
                    assert self.rfile.readline() == b"\r\n"
                assert self.rfile.readline() == b"\r\n"
                data = b"".join(chunks)
            else:
                data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            if self.path == "/v1/logs":
                batch = ExportLogsServiceRequest.FromString(data)
                batches.append(batch)
                for resource in batch.resource_logs:
                    for scope in resource.scope_logs:
                        receipts.extend(scope.log_records)
            elif self.path == "/v1/metrics":
                from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
                    ExportMetricsServiceRequest,
                )

                for resource in ExportMetricsServiceRequest.FromString(
                    data
                ).resource_metrics:
                    for scope in resource.scope_metrics:
                        metrics.extend(scope.metrics)
                if hold_metric_ack is not None:
                    hold_metric_ack.wait(15)
            elif self.path == "/v1/traces":
                batch = ExportTraceServiceRequest.FromString(data)
                for resource in batch.resource_spans:
                    for scope in resource.scope_spans:
                        spans.extend(scope.spans)
            else:
                self.send_error(404)
                return
            if hold_all_acks is not None:
                hold_all_acks.wait(15)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield (
                f"http://127.0.0.1:{server.server_port}",
                receipts,
                spans,
                batches,
                metrics,
            )
        finally:
            if hold_metric_ack is not None:
                hold_metric_ack.set()
            if hold_all_acks is not None:
                hold_all_acks.set()
            server.shutdown()
            thread.join()


def verify_process_metrics(metrics):
    assert {m.name for m in metrics} >= {
        "process.cpu.time",
        "process.memory.usage",
        "misty.workflow.completions",
        "misty.receipt.offered",
        "misty.receipt.dropped",
        "misty.receipt.pending",
        "misty.receipt.unconfirmed",
    }
    for metric in metrics:
        if metric.name == "process.memory.usage":
            assert metric.unit == "By" and metric.HasField("sum")
            assert not metric.sum.is_monotonic and metric.sum.data_points
            assert all(p.as_int > 0 or p.as_double > 0 for p in metric.sum.data_points)


def collector_json(batch):
    import json

    from google.protobuf.json_format import MessageToDict

    data = MessageToDict(batch)
    for group, pb in zip(data["resourceLogs"], batch.resource_logs, strict=True):
        for scope, ps in zip(group["scopeLogs"], pb.scope_logs, strict=True):
            for item, record in zip(scope["logRecords"], ps.log_records, strict=True):
                item.update(traceId=record.trace_id.hex(), spanId=record.span_id.hex())
    return json.dumps(data)
