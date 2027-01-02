"""Process-owned OpenTelemetry SDKs for explicitly instrumented operations."""

import logging
import os
import re
import time
from concurrent.futures import Future, wait
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache
from threading import Lock, Thread
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import psutil
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import Observation
from opentelemetry.sdk.logs import LoggerProvider, LogRecordLimits
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

from platform_auth.receipt_batch import ReceiptBatch

# Catalog recovery retains a trace ID even when its original process is gone.
recovery_trace = ContextVar("misty_recovery_trace", default=None)


class RecordingIds(RandomIdGenerator):
    def generate_trace_id(self):
        return recovery_trace.get() or super().generate_trace_id()


def span_context(ids, *, remote=True):
    return trace.SpanContext(int(ids[0], 16), int(ids[1], 16), remote, trace.TraceFlags(ids[2]))


def deployment():
    value = os.getenv("RAILWAY_DEPLOYMENT_ID", "")
    return (
        value
        if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{40}", value)
        else "unknown"
    )


_lock = Lock()
_providers = {}  # SDK provider -> latest flush attempt, if any
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def _check_headers(signal):
    # The SDK logs malformed entries verbatim. The HTTP client can also log
    # rejected values after percent decoding. Check both before creating exporters.
    headers = os.getenv(f"OTEL_EXPORTER_OTLP_{signal}_HEADERS") or os.getenv(
        "OTEL_EXPORTER_OTLP_HEADERS", ""
    )
    for entry in headers.split(","):
        if not entry.strip(" \t"):
            continue
        name, separator, value = entry.partition("=")
        name, value = name.strip(" \t"), value.strip(" \t")
        if (
            not separator
            or not unquote(value).strip()
            or re.search(r"%(?![0-9a-fA-F]{2})", entry)
            or not _HEADER_NAME.fullmatch(name)
            or not _HEADER_NAME.fullmatch(unquote(name))
            or any(c in value for c in '";\\')
            or not all(v.isascii() and v.isprintable() for v in (value, unquote(value)))
        ):
            raise ValueError("Invalid OTLP header")


def _origin(endpoint):
    url = urlsplit(endpoint)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or not re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]+)?", url.netloc)
        or url.port == 0
        or re.search(r"[^!-~]|[?#\\]|%(?![0-9a-fA-F]{2})", endpoint)
    ):
        raise ValueError("Invalid OTLP endpoint")
    return url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80)


def _check_exporters(traces, logs, metrics):
    base = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    origins = {_origin(base)} if base else set()
    for signal, endpoint in (("TRACES", traces), ("LOGS", logs), ("METRICS", metrics)):
        if endpoint:
            origins.add(_origin(endpoint))
            _check_headers(signal)
    # A signal-specific endpoint otherwise inherits the common credential.
    if len(origins) > 1 and os.getenv("OTEL_EXPORTER_OTLP_HEADERS"):
        raise ValueError("Use per-signal OTLP headers for distinct origins")


def _memory_usage(_):
    # Probe only at collection time. A failed sample can retry next interval
    # without tearing down the providers on the caller's startup path.
    try:
        rss = psutil.Process().memory_info().rss
    except Exception:
        return ()
    return (Observation(rss),)


def _span_batch_size():
    # The SDK rejects its default batch of 512 when only the queue was
    # configured smaller. Leave explicitly configured pairs to SDK validation.
    if os.getenv("OTEL_BSP_MAX_EXPORT_BATCH_SIZE"):
        return None
    try:
        capacity = int(os.getenv("OTEL_BSP_MAX_QUEUE_SIZE", ""))
    except ValueError:
        return None
    return capacity if 0 < capacity < 512 else None


@lru_cache
def _providers_for(service, environment, traces, logs, metrics):
    resource = Resource(
        {
            "service.name": service,
            "service.instance.id": str(uuid4()),
            "deployment.environment.name": environment,
            "deployment.id": deployment(),
        }
    )
    try:
        _check_exporters(traces, logs, metrics)
        with ExitStack() as setup:
            provider = TracerProvider(
                resource=resource,
                id_generator=RecordingIds(),
                shutdown_on_exit=False,
            )
            setup.callback(provider.shutdown)
            if traces:
                provider.add_span_processor(
                    BatchSpanProcessor(OTLPSpanExporter(), max_export_batch_size=_span_batch_size())
                )
            # The receipt contract bounds its fields and values. Keep the SDK's
            # default count so a lower ambient limit cannot remove traffic before
            # queue accounting or drop a child receipt with extra fields.
            logger = LoggerProvider(
                resource=resource,
                shutdown_on_exit=False,
                log_record_limits=LogRecordLimits(
                    max_log_record_attributes=128,
                    max_log_record_attribute_length=LogRecordLimits.UNSET,
                ),
            )
            setup.callback(logger.shutdown)
            if logs:
                receipts = ReceiptBatch(OTLPLogExporter())
                logger.add_log_record_processor(receipts)
            completions = None
            if metrics:
                reader = PeriodicExportingMetricReader(OTLPMetricExporter())
                try:
                    metrics_provider = MeterProvider(
                        resource=resource, metric_readers=[reader], shutdown_on_exit=False
                    )
                except Exception:
                    reader.shutdown()
                    raise
                setup.callback(metrics_provider.shutdown)
                meter = metrics_provider.get_meter("misty")
                if logs:
                    receipts.observe(meter)
                completions = meter.create_counter("misty.workflow.completions")
                meter.create_observable_counter(
                    "process.cpu.time",
                    unit="s",
                    callbacks=[lambda _: [Observation(time.process_time())]],
                )
                meter.create_observable_up_down_counter(
                    "process.memory.usage",
                    unit="By",
                    callbacks=[_memory_usage],
                )
            instruments = provider.get_tracer("misty"), logger.get_logger("misty"), completions
            if metrics:
                _providers[metrics_provider] = None
            if traces:
                _providers[provider] = None
            if logs:
                _providers[logger] = None
            setup.pop_all()
            return instruments
    except Exception:
        # Config parser errors can include header values. Emit only a fixed diagnostic.
        logging.getLogger(__name__).error("Invalid OTLP exporter configuration for %s", service)
        return None, None, None


def instruments(service, environment):
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    with _lock:
        return _providers_for(
            service,
            environment,
            os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or endpoint,
            os.getenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT") or endpoint,
            os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT") or endpoint,
        )


def start(service, operation, environment, parent, trace_id, link, start_time, remote):
    tracer, _, _ = instruments(service, environment)
    if tracer is None:
        return trace.INVALID_SPAN
    ctx = Context()
    if parent:
        ctx = trace.set_span_in_context(
            trace.NonRecordingSpan(span_context(parent, remote=remote)), ctx
        )
    token = recovery_trace.set(int(trace_id, 16) if trace_id else None)
    try:
        return tracer.start_span(
            operation,
            context=ctx,
            start_time=start_time,
            kind={"http.request": trace.SpanKind.SERVER, "http.client": trace.SpanKind.CLIENT}.get(
                operation, trace.SpanKind.INTERNAL
            ),
            links=[trace.Link(span_context(link))] if link else (),
        )
    finally:
        recovery_trace.reset(token)


class ReceiptLogger:
    def offer(self, event):
        _, logger, completions = instruments(event["service"], event["environment"])
        # Keep the measured span for exemplars and logs, without baggage or
        # any unrelated task context. Either signal may fail independently.
        ctx = trace.set_span_in_context(trace.get_current_span(), Context())
        if completions is not None and event["event_name"] == "end":
            try:
                completions.add(
                    1,
                    {
                        "operation": event["operation"],
                        "result": event["result"],
                        "traffic": event["traffic"],
                    },
                    context=ctx,
                )
            except Exception:
                pass
        attrs = {k: v for k, v in event.items() if k not in ("trace_id", "span_id", "measures")}
        attrs.update({f"misty.measure.{k}": v for k, v in event.get("measures", {}).items()})
        logger.emit(
            timestamp=int(datetime.fromisoformat(event["ts"]).timestamp() * 1000) * 1_000_000,
            body=event["event_name"],
            event_name=event["event_name"],
            attributes=attrs,
            context=ctx,
        )


def _flush_provider(provider, deadline, result):
    # Some SDK processors drain synchronously even when given timeout_millis.
    try:
        remaining = int((deadline - time.monotonic()) * 1000)
        result.set_result(remaining > 0 and provider.force_flush(remaining))
    except Exception:
        result.set_result(False)


def flush(timeout=0.5):
    """Share one shutdown budget across provider initialization and all signals."""
    deadline = time.monotonic() + timeout
    if not _lock.acquire(timeout=max(0, deadline - time.monotonic())):
        return False
    try:
        for provider, pending in _providers.items():
            if pending is None or pending.done():
                pending = _providers[provider] = Future()
                try:
                    Thread(
                        target=_flush_provider,
                        args=(provider, deadline, pending),
                        name="misty-otel-flush",
                        daemon=True,
                    ).start()
                except (RuntimeError, OSError):
                    # Shutdown may already forbid new threads. Preserve the
                    # application's exit and let a later flush retry this signal.
                    pending.set_result(False)
        attempts = tuple(_providers.values())
    finally:
        _lock.release()
    done, unfinished = wait(attempts, timeout=max(0, deadline - time.monotonic()))
    return not unfinished and all(attempt.result() for attempt in done)
