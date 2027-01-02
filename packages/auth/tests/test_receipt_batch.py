from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, LogRecordExportResult
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from platform_auth.receipt_batch import ReceiptBatch


@pytest.mark.parametrize(
    "capacity,batch",
    [("", ""), ("oops", "1"), ("-1", "0"), ("2", "oops"), ("2", "5000"), ("9" * 30, "1")],
)
def test_bad_log_sizes_do_not_disable_receipts(monkeypatch, capacity, batch):
    monkeypatch.setenv("OTEL_BLRP_MAX_QUEUE_SIZE", capacity)
    monkeypatch.setenv("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", batch)
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider(shutdown_on_exit=False)
    try:
        provider.add_log_record_processor(ReceiptBatch(exporter))
        provider.get_logger("misty").emit(attributes={"traffic": "synthetic"})
        assert provider.force_flush()
        assert len(exporter.get_finished_logs()) == 1
    finally:
        provider.shutdown()


def test_attribute_overflow_while_adding_loss_count_is_itself_a_drop(monkeypatch):
    monkeypatch.setenv("OTEL_LOGRECORD_ATTRIBUTE_COUNT_LIMIT", "2")
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider(shutdown_on_exit=False)
    try:
        provider.add_log_record_processor(ReceiptBatch(exporter))
        logger = provider.get_logger("misty")
        logger.emit(attributes={"traffic": "synthetic", "full": 1})
        logger.emit(attributes={"traffic": "synthetic"})
        assert provider.force_flush()
        [carrier] = exporter.get_finished_logs()
        assert carrier.log_record.attributes["dropped_before"] == 1
    finally:
        provider.shutdown()


def test_overload_carries_only_confirmed_local_loss_to_the_same_traffic(monkeypatch):
    monkeypatch.setenv("OTEL_BLRP_MAX_QUEUE_SIZE", "2")
    monkeypatch.setenv("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", "1")
    entered, release = Event(), Event()
    rows = []

    class Exporter:
        def export(self, batch):
            [row] = batch
            attrs = dict(row.log_record.attributes)
            rows.append(attrs)
            if attrs["event_id"] == "blocked":
                entered.set()
                assert release.wait(5)
            if attrs["event_id"] == "lost-ack":
                return LogRecordExportResult.FAILURE
            return LogRecordExportResult.SUCCESS

        def shutdown(self, **kwargs):
            pass

    provider = LoggerProvider(shutdown_on_exit=False)
    processor = ReceiptBatch(Exporter())
    provider.add_log_record_processor(processor)
    logger = provider.get_logger("misty")
    reader = InMemoryMetricReader()
    metrics = MeterProvider(metric_readers=[reader], shutdown_on_exit=False)
    processor.observe(metrics.get_meter("misty"))

    def snapshot(traffic):
        return {
            metric.name: point.value
            for resource in reader.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
            if point.attributes == {"traffic": traffic}
        }

    def emit(event_id, traffic="synthetic"):
        logger.emit(attributes={"event_id": event_id, "traffic": traffic, "dropped_before": 0})

    try:
        emit("blocked")
        assert entered.wait(1)
        # Two more fit while one is in flight. The next offers cannot evict them.
        emit("queued-1")
        emit("queued-2")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(emit, range(20)))
        emit("missing", "member")
        assert snapshot("synthetic") == {
            "misty.receipt.offered": 23,
            "misty.receipt.dropped": 20,
            "misty.receipt.pending": 3,
            "misty.receipt.unconfirmed": 0,
        }
        release.set()
        assert provider.force_flush()
        emit("clean", "background")
        emit("lost-ack")
        assert provider.force_flush()
        emit("next")
        emit("other-class", "member")
        assert provider.force_flush()
        assert [(r["event_id"], r["dropped_before"]) for r in rows] == [
            ("blocked", 0),
            ("queued-1", 0),
            ("queued-2", 0),
            ("clean", 0),
            ("lost-ack", 20),
            ("next", 0),
            ("other-class", 1),
        ]
        assert snapshot("synthetic") == {
            "misty.receipt.offered": 25,
            "misty.receipt.dropped": 20,
            "misty.receipt.pending": 0,
            "misty.receipt.unconfirmed": 1,
        }
    finally:
        release.set()
        provider.shutdown()
        metrics.shutdown()


def test_shutdown_deadline_does_not_claim_a_result_for_pending_receipts(monkeypatch):
    monkeypatch.setenv("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", "1")
    entered, release, finished = Event(), Event(), Event()

    class Exporter:
        def export(self, batch):
            entered.set()
            release.wait(5)
            finished.set()
            return LogRecordExportResult.SUCCESS

        def shutdown(self, **kwargs):
            pass

    provider = LoggerProvider(shutdown_on_exit=False)
    processor = ReceiptBatch(Exporter())
    provider.add_log_record_processor(processor)
    try:
        provider.get_logger("misty").emit(attributes={"traffic": "member"})
        assert entered.wait(1)
        provider.shutdown(timeout_millis=10)
        counts = processor.accounting.counts["member"]
        assert counts["pending"] == 1
        assert counts["dropped"] == counts["unconfirmed"] == 0
    finally:
        release.set()
    assert finished.wait(1)
