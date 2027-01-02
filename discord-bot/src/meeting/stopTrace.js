import { createHash, randomBytes } from 'node:crypto';
import { isSpanContextValid, SpanStatusCode } from '@opentelemetry/api';
import { emitReceipt, logExportConfigured, startRecordingSpan } from '../otel.js';
import { traceHeaders } from '../telemetry.js';

import { events, trafficClasses } from './recordingEvent.js';
export { isRecordingEvent } from './recordingEvent.js';

const disabled = Object.freeze({ child: () => disabled, mark() {}, supportRef() {} });

function showPilotReference(config, traffic) {
  return (
    config.RECORDING_TRACE_ENABLED === 'true' &&
    config.OTEL_SDK_DISABLED?.toLowerCase() !== 'true' &&
    traffic === 'synthetic' &&
    ['local', 'staging'].includes(config.TELEMETRY_ENV) &&
    logExportConfigured(config)
  );
}

export function createStopTracer({ write, config = process.env } = {}) {
  return function begin(meetingId, recoveredTraffic) {
    if (config.OTEL_SDK_DISABLED?.toLowerCase() === 'true') return disabled;
    // Recovery may run on a different bot source. Only the catalog-provided
    // bounded class, trusted command context or configured source class is used.
    const origin = trafficClasses.has(recoveredTraffic)
      ? recoveredTraffic
      : (traceHeaders()['x-misty-traffic'] ?? config.TELEMETRY_TRAFFIC ?? 'member');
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
    function span(operation, parent) {
      let native;
      let ids;
      if (
        traffic &&
        config.TELEMETRY_ENABLED === 'true' &&
        config.RECORDING_TRACE_ENABLED === 'true' &&
        ['local', 'staging', 'production'].includes(config.TELEMETRY_ENV)
      ) {
        try {
          const candidate = startRecordingSpan(config, traceId, operation, traffic, parent);
          const ctx = candidate.spanContext();
          // Only pair an SDK span ID with the recording trace that owns it.
          if (isSpanContextValid(ctx) && ctx.traceId === traceId) {
            native = candidate;
            ids = ctx;
          } else {
            candidate.end();
          }
        } catch {
          // Keep the recording receipts usable even if diagnostics fail.
        }
      }
      const spanId = ids?.spanId ?? randomBytes(8).toString('hex');
      const traceFlags = ids?.traceFlags ?? 0;
      const start = performance.now();
      return {
        traceparent: `00-${traceId}-${spanId}-0${traceFlags & 1}`,
        traffic,
        child: () => span('recording.stop', { traceId, spanId, traceFlags }),
        end() {
          try {
            native?.end();
          } catch {
            // The SDK must not change the outcome of a recording.
          }
          native = undefined;
        },
        // Recovery uses the catalog's original capture time, even after a UTC day change.
        supportRef(startedAt) {
          if (!recoverable || !showPilotReference(config, traffic)) return;
          if (!Number.isFinite(startedAt)) return;
          const date = new Date(startedAt);
          if (!Number.isFinite(date.getTime())) return;
          return `${date.toISOString().slice(0, 10)}-${traceId.slice(-16)}`;
        },
        mark(event, at = Date.now()) {
          if (!events.has(event)) return;
          try {
            native?.addEvent(event, at);
            if (/(_lost|_failed|_error|\.error|\.failed)$/.test(event)) {
              native?.setStatus({ code: SpanStatusCode.ERROR });
            }
          } catch {
            // Always attempt the independent lifecycle log.
          }
          emitReceipt(
            {
              dropped_before: 0,
              schema: 'misty.recording.v1',
              ...(traffic && { traffic }),
              trace_id: traceId,
              span_id: spanId,
              ...(parent && { parent_span_id: parent.spanId }),
              event_name: event,
              ts: new Date(at).toISOString(),
              elapsed_ms: Math.round(performance.now() - start),
            },
            config,
            write,
            traceFlags,
          );
        },
      };
    }
    return span(recoveredTraffic === undefined ? 'recording' : 'recording.delivery');
  };
}
