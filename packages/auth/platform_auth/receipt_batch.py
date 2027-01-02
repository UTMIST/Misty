"""Count receipt loss at the public SDK processor and exporter boundaries."""

import os
import sys
from collections import Counter
from threading import Lock

from opentelemetry.metrics import Observation
from opentelemetry.sdk.logs.export import (
    BatchLogRecordProcessor,
    LogRecordExporter,
    LogRecordExportResult,
)


def _size(variable, default):
    try:
        size = int(os.getenv(variable, ""))
    except ValueError:
        return default
    return size if 0 < size <= sys.maxsize else default


class _CountedExporter(LogRecordExporter):
    def __init__(self, exporter):
        self.exporter = exporter
        self.lock = Lock()
        self.queued = 0
        self.counts = {}

    def export(self, batch):
        # The SDK has removed this batch from the queue. Release admission
        # slots before any network work, even if this export stalls.
        with self.lock:
            self.queued -= len(batch)
        result = None
        try:
            result = self.exporter.export(batch)
            return result
        finally:
            with self.lock:
                for row in batch:
                    counts = self.counts[row.log_record.attributes["traffic"]]
                    counts["pending"] -= 1
                    if result != LogRecordExportResult.SUCCESS:
                        counts["unconfirmed"] += 1

    def shutdown(self, timeout_millis=30_000, **kwargs):
        self.exporter.shutdown(timeout_millis=timeout_millis, **kwargs)

    def force_flush(self, timeout_millis=30_000):
        return self.exporter.force_flush(timeout_millis)


class ReceiptBatch(BatchLogRecordProcessor):
    """Reserve a queue slot before the SDK can silently evict a previous log."""

    def __init__(self, exporter):
        self.capacity = _size("OTEL_BLRP_MAX_QUEUE_SIZE", 2048)
        self.accounting = _CountedExporter(exporter)
        self.closed = False
        super().__init__(
            self.accounting,
            max_queue_size=self.capacity,
            max_export_batch_size=min(self.capacity, _size("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", 512)),
        )

    def on_emit(self, record):
        attrs = record.log_record.attributes
        traffic = (attrs or {}).get("traffic")
        if traffic not in ("synthetic", "member", "background"):
            return
        ledger = self.accounting
        with ledger.lock:
            counts = ledger.counts.setdefault(traffic, Counter())
            counts["offered"] += 1
            if self.closed or ledger.queued >= self.capacity:
                counts["dropped"] += 1
                return
            # The carry belongs to this traffic class. It remains part of the
            # same immutable receipt on every retry of the underlying batch.
            attrs["dropped_before"] = counts["dropped"] - counts["reported"]
            if record.dropped_attributes:
                counts["dropped"] += 1
                return
            try:
                super().on_emit(record)
            except Exception:
                counts["dropped"] += 1
                return
            ledger.queued += 1
            counts["pending"] += 1
            counts["reported"] = counts["dropped"]

    def shutdown(self, timeout_millis=30_000, **kwargs):
        with self.accounting.lock:
            self.closed = True
        super().shutdown(timeout_millis=timeout_millis, **kwargs)

    def observe(self, meter):
        def sample(name):
            with self.accounting.lock:
                return [
                    Observation(values[name], {"traffic": traffic})
                    for traffic, values in self.accounting.counts.items()
                ]

        for name in ("offered", "dropped", "unconfirmed", "pending"):
            register = (
                meter.create_observable_gauge
                if name == "pending"
                else meter.create_observable_counter
            )
            register(
                f"misty.receipt.{name}",
                callbacks=[lambda _, key=name: sample(key)],
            )
