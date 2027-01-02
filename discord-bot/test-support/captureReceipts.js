import { LoggerProvider } from '@opentelemetry/sdk-logs';
import { instruments } from '../src/otel.js';
import { receiptBatch } from '../src/receiptBatch.js';

// Archive readers consume the admitted receipt, including the processor's
// dropped_before count. Capture at export so the real processor runs.
const capture = receiptBatch({
  export(records, done) {
    for (const { attributes, spanContext } of records) {
      const { traceId, spanId } = spanContext;
      console.log(JSON.stringify({ ...attributes, trace_id: traceId, span_id: spanId }));
    }
    done({ code: 0 });
  },
  async shutdown() {},
});
const logger = new LoggerProvider({ processors: [capture] });
instruments(process.env).logger = logger;
process.once('beforeExit', () => logger.shutdown());
