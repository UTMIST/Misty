import pytest
from functools import lru_cache
from types import SimpleNamespace
from unittest.mock import Mock
from starlette.datastructures import Headers
from opentelemetry import trace
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import MetricExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from platform_auth import telemetry as t


def test_provider_has_process_identity_and_active_span(monkeypatch):
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    with t.span("login.confirm", service="gateway") as call:
        native = trace.get_current_span()
        assert native.get_span_context().span_id == int(call.ids["span_id"], 16)
        assert native.resource.attributes["service.instance.id"]


def test_sdk_disabled_does_not_activate_a_workflow(monkeypatch):
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    with t.span("login.confirm", service="gateway"):
        assert t.trace_headers() == {}


@pytest.fixture
def receipt_sdk(monkeypatch):
    from platform_auth import otel

    logs, spans = InMemoryLogRecordExporter(), InMemorySpanExporter()
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "staging")
    monkeypatch.setenv("TELEMETRY_TRAFFIC", "synthetic")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    monkeypatch.delenv("OTEL_ATTRIBUTE_COUNT_LIMIT", raising=False)
    monkeypatch.delenv("OTEL_LOGRECORD_ATTRIBUTE_COUNT_LIMIT", raising=False)
    monkeypatch.delenv("OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT", raising=False)
    monkeypatch.delenv("OTEL_LOGRECORD_ATTRIBUTE_VALUE_LENGTH_LIMIT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://fixture.invalid/v1/traces")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "http://fixture.invalid/v1/logs")
    monkeypatch.setattr(otel, "_providers", {})
    monkeypatch.setattr(otel, "_providers_for", lru_cache(otel._providers_for.__wrapped__))
    monkeypatch.setattr(otel, "OTLPLogExporter", lambda: logs)
    monkeypatch.setattr(otel, "OTLPSpanExporter", lambda: spans)
    yield logs, spans
    for provider in otel._providers:
        provider.shutdown()


@pytest.mark.parametrize(
    "variable,limit",
    [
        ("OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT", "32"),
        ("OTEL_LOGRECORD_ATTRIBUTE_VALUE_LENGTH_LIMIT", "8"),
    ],
)
def test_short_sdk_limits_preserve_complete_receipts(monkeypatch, receipt_sdk, variable, limit):
    logs, _ = receipt_sdk
    monkeypatch.setenv(variable, limit)
    deployment = "12345678-abcd-4abc-abcd-000000000001"
    monkeypatch.setenv("RAILWAY_DEPLOYMENT_ID", deployment)
    route = max(t.CONTRACT["routes"], key=len)
    call = t.Span("team-tracking", "http.request", route=route)
    call._emit("end", "success")
    assert t.flush(2)
    start, end = logs.get_finished_logs()
    for row in (start, end):
        attrs = row.log_record.attributes
        assert attrs["deployment"] == deployment
        assert attrs["route"] == route
        assert attrs["traffic"] == "synthetic"
        assert attrs["schema"] == "misty.telemetry.v1"
        assert t.identity(attrs["event_id"], 32)
        assert row.log_record.trace_id == int(call.ids["trace_id"], 16)


@pytest.mark.parametrize(
    "variable", ["OTEL_ATTRIBUTE_COUNT_LIMIT", "OTEL_LOGRECORD_ATTRIBUTE_COUNT_LIMIT"]
)
@pytest.mark.parametrize("limit", ["0", "5", "13", "16"])
def test_low_sdk_counts_preserve_related_receipts(monkeypatch, receipt_sdk, variable, limit):
    logs, _ = receipt_sdk
    monkeypatch.setenv(variable, limit)
    with t.span("meeting.stop", service="meeting") as root:
        with t.span("meeting.finalize") as child:
            for name in t.CONTRACT["measures"]["meeting.finalize"]:
                child.measure(name, 1)

    assert t.flush(2)
    rows = [row.log_record for row in logs.get_finished_logs()]
    assert [row.event_name for row in rows] == ["start", "start", "end", "end"]
    for row, call in zip(rows, (root, child, child, root), strict=True):
        assert row.trace_id == int(root.ids["trace_id"], 16)
        assert row.span_id == int(call.ids["span_id"], 16)
        assert row.attributes.get("parent_span_id") == call.ids.get("parent_span_id")
        assert t.identity(row.attributes["event_id"], 32)
        assert row.attributes["traffic"] == "synthetic"
        assert row.attributes["dropped_before"] == 0
    for name in t.CONTRACT["measures"]["meeting.finalize"]:
        assert rows[2].attributes[f"misty.measure.{name}"] == 1


@pytest.mark.parametrize("capacity", ["1", "32", "511", "512"])
def test_small_trace_queue_still_exports_receipts(monkeypatch, receipt_sdk, capacity):
    logs, spans = receipt_sdk
    monkeypatch.setenv("OTEL_BSP_MAX_QUEUE_SIZE", capacity)
    monkeypatch.delenv("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", raising=False)
    with t.span("login.start", service="gateway") as call:
        assert call.traceparent
    assert t.flush(2)
    (span,) = spans.get_finished_spans()
    start, end = logs.get_finished_logs()
    assert start.log_record.span_id == end.log_record.span_id == span.context.span_id


@pytest.mark.parametrize("failure", ["process", "memory_info"])
def test_rss_probe_failure_is_local_to_one_collection(monkeypatch, receipt_sdk, failure):
    from platform_auth import otel

    logs, spans = receipt_sdk
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://fixture.invalid/v1/metrics")
    monkeypatch.setenv("OTEL_METRIC_EXPORT_INTERVAL", "60000")
    probe = Mock()
    failed_step = probe if failure == "process" else probe.return_value.memory_info
    failed_step.side_effect = PermissionError("RSS unavailable")
    monkeypatch.setattr(otel.psutil, "Process", probe)
    exports = []

    def capture(self, batch, **kwargs):
        exports.append(
            {
                metric.name
                for resource in batch.resource_metrics
                for scope in resource.scope_metrics
                for metric in scope.metrics
            }
        )
        return MetricExportResult.SUCCESS

    monkeypatch.setattr(otel.OTLPMetricExporter, "export", capture)
    with t.span("login.start", service="gateway") as call:
        # A failed probe during startup used to trigger a synchronous final export.
        assert not probe.called and not exports
        assert call.traceparent
    assert t.flush(2)
    assert probe.called
    assert "process.memory.usage" not in exports[-1]
    assert {"process.cpu.time", "misty.workflow.completions"} <= exports[-1]
    (span,) = spans.get_finished_spans()
    start, end = logs.get_finished_logs()
    assert start.log_record.span_id == end.log_record.span_id == span.context.span_id

    failed_step.side_effect = None
    probe.return_value.memory_info.return_value.rss = 1024
    assert t.flush(2)
    assert "process.memory.usage" in exports[-1]


@pytest.mark.parametrize("sampled", [False, True])
def test_authenticated_parent_sampling_and_signal_context(monkeypatch, sampled):
    from platform_auth import otel

    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setenv("TELEMETRY_TRUSTED_TRAFFIC_KEYS", "bot")
    monkeypatch.setenv("RAILWAY_DEPLOYMENT_ID", "a" * 40)
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "parentbased_always_on")
    tracer, logger, _ = otel._providers_for.__wrapped__("meeting", "local", None, None, None)
    events, counts = [], []

    def add(_, attributes, context):
        counts.append(trace.get_current_span(context).get_span_context())
        raise RuntimeError("unavailable metric")

    monkeypatch.setattr(logger, "emit", lambda **record: events.append(record))
    monkeypatch.setattr(otel, "instruments", lambda *_: (tracer, logger, SimpleNamespace(add=add)))
    flags = "01" if sampled else "00"
    parent = f"00-{'a' * 32}-{'b' * 16}-{flags}"
    request = SimpleNamespace(
        headers=Headers({"traceparent": parent, "x-misty-traffic": "synthetic"}),
        state=SimpleNamespace(auth_key=SimpleNamespace(name="bot", is_bootstrap=False)),
        scope={},
    )
    with t.request_span(request, "meeting.audit") as root:
        server = root.get()
        with t.span("meeting.finalize") as app:
            assert app.traceparent.endswith("-" + flags)
            assert t.trace_headers()["x-misty-traffic"] == "synthetic"
            assert app.native.is_recording() is sampled
            if sampled:
                assert server.native.parent.is_remote and not app.native.parent.is_remote
                assert app.native.resource.attributes["deployment.id"] == "a" * 40
                assert "service.version" not in app.native.resource.attributes
        server._emit("end", "success")
    assert [row["event_name"] for row in events] == ["start", "start", "end", "end"]
    assert counts == [app.native.get_span_context(), server.native.get_span_context()]
    for row, call in zip(events, (server, app, app, server), strict=True):
        ctx = trace.get_current_span(row["context"]).get_span_context()
        assert ctx == call.native.get_span_context()
        assert ctx.trace_flags.sampled is sampled


def test_failed_native_span_cannot_prevent_or_repeat_application_work(monkeypatch):
    from platform_auth import otel

    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")

    def broken(*args):
        raise RuntimeError("diagnostic SDK failed")

    monkeypatch.setattr(otel, "start", broken)
    with t.span("login.start", service="gateway"):
        assert t.trace_headers() == {}
    with pytest.raises(ValueError, match="original"):
        with t.span("login.confirm", service="gateway"):
            raise ValueError("original")


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("OTEL_EXPORTER_OTLP_HEADERS", "Bearer private-canary"),
        ("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=Bearer%20private-canary%0Atest"),
        ("OTEL_EXPORTER_OTLP_METRICS_HEADERS", "X-Tag=ok,Authorization=private-canary;bad"),
        ("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "Auth%0D=private-canary"),
        ("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=private-canary%xy"),
        ("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=private-canary,Empty="),
    ],
)
def test_invalid_headers_fail_before_sdk_can_log_credentials(monkeypatch, caplog, variable, value):
    from platform_auth import otel

    for signal in ("LOGS", "TRACES", "METRICS"):
        monkeypatch.delenv(f"OTEL_EXPORTER_OTLP_{signal}_HEADERS", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "X-Tag=ok")
    monkeypatch.setenv(variable, value)
    monkeypatch.setattr(otel, "OTLPSpanExporter", lambda: pytest.fail("started an exporter"))
    # Exercise each configuration without reusing a cached provider from a prior case.
    endpoint = "https://receiver.invalid"
    result = otel._providers_for.__wrapped__("gateway", "local", endpoint, endpoint, endpoint)
    assert result == (None, None, None)
    assert "Invalid OTLP exporter configuration for gateway" in caplog.text
    assert "private-canary" not in caplog.text


@pytest.mark.parametrize(
    "override",
    [
        "bad endpoint",
        "file:///private-canary",
        "https://private-canary@receiver.invalid/logs",
        "https://receiver.invalid:0/logs",
        "https://receiver.invalid:bad/logs",
        "https://receiver.invalid/logs?token=private-canary",
        "https://receiver.invalid/logs#private-canary",
        "https://other.invalid/v1/logs",
        "https://receiver.invalid:444/v1/logs",
        "http://receiver.invalid/v1/logs",
    ],
)
def test_invalid_or_cross_origin_export_fails_before_sdk(monkeypatch, caplog, override):
    from platform_auth import otel

    endpoint = "https://receiver.invalid"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20private-canary")
    monkeypatch.setattr(otel, "OTLPSpanExporter", lambda: pytest.fail("started an exporter"))
    result = otel._providers_for.__wrapped__("gateway", "local", endpoint, override, endpoint)
    assert result == (None, None, None)
    assert "Invalid OTLP exporter configuration for gateway" in caplog.text
    assert "private-canary" not in caplog.text


def test_custom_paths_and_explicit_per_signal_credentials(monkeypatch):
    from platform_auth import otel

    endpoint = "https://RECEIVER.invalid:443/base/"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20fixture")
    otel._check_exporters(endpoint, "https://receiver.invalid/custom/logs", endpoint)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=Bearer other==")
    otel._check_exporters("http://[::1]:4318/v1/traces", "https://other.invalid/logs", None)


def test_valid_headers_follow_signal_override_and_common_fallback(monkeypatch):
    from platform_auth import otel

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20abc%3D,X-Tag=ok")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "")
    otel._check_headers("LOGS")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "malformed")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=Bearer abc==")
    otel._check_headers("LOGS")


def test_flush_deadline_includes_provider_initialization(monkeypatch):
    from threading import Lock, Timer

    from platform_auth import otel

    # Another request may still be creating exporters under the registry lock.
    lock = Lock()
    monkeypatch.setattr(otel, "_lock", lock)
    monkeypatch.setattr(otel, "_providers", {})
    lock.acquire()
    watchdog = Timer(1, lock.release)
    watchdog.start()
    try:
        assert not t.flush(0.05)
        assert lock.locked()
    finally:
        watchdog.cancel()
        watchdog.join()


def test_flush_worker_start_failure_does_not_mask_job_exit(monkeypatch):
    from platform_auth import otel

    provider = Mock()
    monkeypatch.setattr(otel, "_providers", {provider: None})
    with monkeypatch.context() as patch:
        patch.setattr(otel, "Thread", Mock(side_effect=RuntimeError("no worker")))
        with pytest.raises(SystemExit) as exc, t.flush_on_exit():
            raise SystemExit(2)
        assert exc.value.code == 2
    assert t.flush()
    provider.force_flush.assert_called_once()


def test_flush_timeout_with_a_stalled_exporter(monkeypatch):
    from threading import Event

    from opentelemetry.sdk.trace.export import SpanExportResult
    from platform_auth import otel

    entered, release, finished = Event(), Event(), Event()

    def export(self, batch):
        entered.set()
        release.wait(1)
        finished.set()
        return SpanExportResult.SUCCESS

    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_ENV", "local")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://127.0.0.1:1/v1/traces")
    monkeypatch.setattr(otel.OTLPSpanExporter, "export", export)
    with t.span("login.confirm", service="gateway"):
        pass
    try:
        assert not t.flush(0.05)
        assert entered.wait(1) and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(1)


def test_deferred_http_start_keeps_original_otlp_time(monkeypatch):
    from platform_auth import otel
    from datetime import datetime, timezone

    monkeypatch.setenv("TELEMETRY_ENV", "local")
    _, logger, _ = otel.instruments("meeting", "local")
    records = []
    monkeypatch.setattr(logger, "emit", lambda **record: records.append(record))
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t.Span("meeting", "http.request", start_ts=stamp.isoformat())
    assert records[0]["timestamp"] == int(stamp.timestamp()) * 1_000_000_000
