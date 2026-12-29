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
