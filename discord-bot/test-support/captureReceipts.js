import { trace } from '@opentelemetry/api';
import { instruments } from '../src/otel.js';

// Let subprocess fixtures inspect the exact attributes handed to the logs SDK.
instruments(process.env).logger.getLogger('misty').emit = (record) => {
  const ctx = trace.getSpanContext(record.context);
  console.log(JSON.stringify({ ...record.attributes, trace_id: ctx.traceId, span_id: ctx.spanId }));
};
