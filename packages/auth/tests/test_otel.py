import pytest
from opentelemetry import trace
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


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("OTEL_EXPORTER_OTLP_HEADERS", "Bearer private-canary"),
        ("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=Bearer%20private-canary%0Atest"),
        ("OTEL_EXPORTER_OTLP_METRICS_HEADERS", "X-Tag=ok,Authorization=private-canary;bad"),
        ("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "Auth%0D=private-canary"),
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
    result = otel._providers_for.__wrapped__("gateway", "local", True, True, True)
    assert result == (None, None, None)
    assert "Invalid OTLP exporter configuration for gateway" in caplog.text
    assert "private-canary" not in caplog.text


def test_valid_headers_follow_signal_override_and_common_fallback(monkeypatch):
    from platform_auth import otel

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer%20abc%3D,X-Tag=ok")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "")
    otel._check_headers("LOGS")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "malformed")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "Authorization=Bearer abc==")
    otel._check_headers("LOGS")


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
