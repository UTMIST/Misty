"""Process-owned OpenTelemetry SDKs for explicitly instrumented operations."""

import logging
import os
import time
from concurrent.futures import Future, TimeoutError
from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache
from threading import Lock, Thread
from uuid import uuid4

import psutil
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import Observation
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

# Catalog recovery retains a trace ID even when its original process is gone.
recovery_trace = ContextVar("misty_recovery_trace", default=None)


class RecordingIds(RandomIdGenerator):
    def generate_trace_id(self):
        return recovery_trace.get() or super().generate_trace_id()


def span_context(ids):
    return trace.SpanContext(
        int(ids[0], 16), int(ids[1], 16), True, trace.TraceFlags(trace.TraceFlags.SAMPLED)
    )


_lock = Lock()
_providers = []


@lru_cache
def _providers_for(service, environment, traces, logs, metrics):
    resource = Resource(
        {
            "service.name": service,
            "service.instance.id": str(uuid4()),
            "deployment.environment.name": environment,
        }
    )
    try:
        trace_processor = BatchSpanProcessor(OTLPSpanExporter()) if traces else None
        reader = PeriodicExportingMetricReader(OTLPMetricExporter()) if metrics else None
        log_processor = BatchLogRecordProcessor(OTLPLogExporter()) if logs else None
    except Exception:
        # Config parser errors can include header values. Emit only a fixed diagnostic.
        logging.getLogger(__name__).error("Invalid OTLP exporter configuration for %s", service)
        return None, None, None
    provider = TracerProvider(resource=resource, id_generator=RecordingIds(), sampler=ALWAYS_ON)
    logger = LoggerProvider(resource=resource)
    if trace_processor:
        provider.add_span_processor(trace_processor)
    if log_processor:
        logger.add_log_record_processor(log_processor)
    completions = None
    if reader:
        metrics_provider = MeterProvider(resource=resource, metric_readers=[reader])
        meter = metrics_provider.get_meter("misty")
        completions = meter.create_counter("misty.workflow.completions")
        meter.create_observable_counter(
            "process.cpu.time", unit="s", callbacks=[lambda _: [Observation(time.process_time())]]
        )
        process = psutil.Process()
        meter.create_observable_gauge(
            "process.memory.usage",
            unit="By",
            callbacks=[lambda _: [Observation(process.memory_info().rss)]],
        )
        _providers.append(metrics_provider)
    _providers.extend((provider, logger))
    return provider.get_tracer("misty"), logger.get_logger("misty"), completions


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


def start(service, operation, environment, parent, trace_id, link, start_time):
    tracer, _, _ = instruments(service, environment)
    if tracer is None:
        return trace.INVALID_SPAN
    ctx = Context()
    if parent:
        ctx = trace.set_span_in_context(trace.NonRecordingSpan(span_context(parent)), ctx)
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
        if completions and event["event_name"] == "end":
            completions.add(
                1,
                {
                    "operation": event["operation"],
                    "result": event["result"],
                    "traffic": event["traffic"],
                },
            )
        ids = span_context((event["trace_id"], event["span_id"]))
        attrs = {k: v for k, v in event.items() if k not in ("trace_id", "span_id", "measures")}
        attrs.update({f"misty.measure.{k}": v for k, v in event.get("measures", {}).items()})
        logger.emit(
            timestamp=int(datetime.fromisoformat(event["ts"]).timestamp() * 1000) * 1_000_000,
            body=event["event_name"],
            event_name=event["event_name"],
            attributes=attrs,
            context=trace.set_span_in_context(trace.NonRecordingSpan(ids), Context()),
        )


_flush_pending = None


def _flush_providers(providers, deadline, result):
    # Some SDK processors drain synchronously even when given timeout_millis.
    try:
        for provider in providers:
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0 or not provider.force_flush(remaining):
                result.set_result(False)
                return
        result.set_result(True)
    except Exception:
        result.set_result(False)


def flush(timeout=0.5):
    global _flush_pending
    deadline = time.monotonic() + timeout
    with _lock:
        if not _providers:
            return True
        if _flush_pending is None or _flush_pending.done():
            _flush_pending = Future()
            Thread(
                target=_flush_providers,
                args=(tuple(_providers), deadline, _flush_pending),
                name="misty-otel-flush",
                daemon=True,
            ).start()
        pending = _flush_pending
    try:
        return pending.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError:
        return False
