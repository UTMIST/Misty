import { createHash, randomBytes } from 'node:crypto';
import { emitReceipt } from '../otel.js';
import { traceHeaders } from '../telemetry.js';

import { events, trafficClasses } from './recordingEvent.js';
export { isRecordingEvent } from './recordingEvent.js';

export function createStopTracer({ write } = {}) {
  return function begin(meetingId, recoveredTraffic) {
    // Recovery may run on a different bot source. Only the catalog-provided
    // bounded class, trusted command context or configured source class is used.
    const origin = trafficClasses.has(recoveredTraffic)
      ? recoveredTraffic
      : (traceHeaders()['x-misty-traffic'] ?? process.env.TELEMETRY_TRAFFIC ?? 'member');
    const traffic = trafficClasses.has(origin) ? origin : undefined;
    // The bot mints a random UUID v4 per meeting. The catalog retains that UUID
    // across restarts. Derive a stable trace for recovery without emitting the ID.
    const recoverable =
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(meetingId ?? '');
    const traceId = recoverable
      ? createHash('sha256')
          .update('misty.recording.v1/' + meetingId)
          .digest('hex')
          .slice(0, 32)
      : randomBytes(16).toString('hex');
    function span(parentId) {
      const spanId = randomBytes(8).toString('hex');
      const start = performance.now();
      return {
        traceparent: `00-${traceId}-${spanId}-01`,
        traffic,
        child: () => span(spanId),
        mark(event) {
          if (!events.has(event)) return;
          emitReceipt(
            {
              dropped_before: 0,
              schema: 'misty.recording.v1',
              ...(traffic && { traffic }),
              trace_id: traceId,
              span_id: spanId,
              ...(parentId && { parent_span_id: parentId }),
              event_name: event,
              ts: new Date().toISOString(),
              elapsed_ms: Math.round(performance.now() - start),
            },
            process.env,
            write,
          );
        },
      };
    }
    return span();
  };
}
