import { BatchLogRecordProcessor } from '@opentelemetry/sdk-logs';

/** Reserve SDK queue slots explicitly so overflow cannot silently drop a log. */
export function receiptBatch(
  exporter,
  { capacity = 2048, batchSize = 512, deadline = 25_000 } = {},
) {
  const counts = new Map();
  let queued = 0;
  let closed = false;
  const batch = new BatchLogRecordProcessor(
    {
      export(records, done) {
        // The SDK has dequeued these records. An in-flight export can stall
        // without occupying the queue slots that it just freed.
        queued -= records.length;
        let settled = false;
        // Settle before the SDK's 30 s processor timeout. A timed-out
        // processor can otherwise leave a full queue with no wakeup.
        const timer = setTimeout(() => finish({ code: 1 }), deadline);
        timer.unref();
        function finish(result) {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          for (const record of records) {
            const state = counts.get(record.attributes.traffic);
            state.pending--;
            if (result.code !== 0) state.unconfirmed++;
          }
          done(result);
        }
        try {
          exporter.export(records, finish);
        } catch {
          finish({ code: 1 });
        }
      },
      shutdown: () => exporter.shutdown(),
    },
    { maxQueueSize: capacity, maxExportBatchSize: Math.min(capacity, batchSize) },
  );

  return {
    onEmit(record) {
      const { traffic } = record.attributes;
      if (!['synthetic', 'member', 'background'].includes(traffic)) return;
      if (!counts.has(traffic)) {
        counts.set(traffic, { offered: 0, dropped: 0, reported: 0, pending: 0, unconfirmed: 0 });
      }
      const state = counts.get(traffic);
      state.offered++;
      if (closed || queued >= capacity) {
        state.dropped++;
        return;
      }
      record.setAttribute('dropped_before', state.dropped - state.reported);
      if (record.droppedAttributesCount) {
        state.dropped++;
        return;
      }
      // A full batch may hand off to the exporter synchronously.
      queued++;
      state.pending++;
      try {
        batch.onEmit(record);
        state.reported = state.dropped;
      } catch {
        queued--;
        state.pending--;
        state.dropped++;
      }
    },
    forceFlush: () => batch.forceFlush(),
    shutdown() {
      closed = true;
      return batch.shutdown();
    },
    observe(meter) {
      for (const name of ['offered', 'dropped', 'unconfirmed', 'pending']) {
        const metric = 'misty.receipt.' + name;
        const instrument =
          name === 'pending'
            ? meter.createObservableGauge(metric)
            : meter.createObservableCounter(metric);
        instrument.addCallback((result) => {
          for (const [traffic, values] of counts) result.observe(values[name], { traffic });
        });
      }
    },
  };
}
