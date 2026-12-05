import { SpanKind, SpanStatusCode } from '@opentelemetry/api';
import { randomBytes } from 'node:crypto';
import { emitReceipt, instruments, parentContext, currentCall, runInCall } from './otel.js';
import { createRequire } from 'node:module';

const contract = createRequire(import.meta.url)('./telemetryContract.json');
const noop = Object.freeze({ traceparent: null, outcome() {}, mark() {}, measure() {} });
const hex = (n) => randomBytes(n).toString('hex');

export function failureOutcome(error) {
  if (error?.kind === 'timeout' || error?.name === 'TimeoutError') return 'timeout';
  if (error?.kind === 'cancelled' || error?.name === 'AbortError') return 'cancelled';
  return 'failed';
}

export function createTelemetry({ config = process.env, write } = {}) {
  const processId = hex(8);

  async function withSpan(operation, run) {
    const parent = currentCall();
    const traffic = parent?.traffic ?? config.TELEMETRY_TRAFFIC ?? 'member';
    if (
      config.TELEMETRY_ENABLED !== 'true' ||
      config.OTEL_SDK_DISABLED?.toLowerCase() === 'true' ||
      !['local', 'staging', 'production'].includes(config.TELEMETRY_ENV) ||
      !['synthetic', 'member', 'background'].includes(traffic) ||
      ![...contract.operations['discord-bot'], ...contract.operations.common].includes(operation)
    )
      return run(noop);
    let native;
    try {
      native = instruments(config).tracer.startSpan(
        operation,
        { kind: operation === 'http.client' ? SpanKind.CLIENT : SpanKind.INTERNAL },
        parentContext(parent),
      );
    } catch {
      return run(noop);
    }
    const { traceId, spanId } = native.spanContext();
    const started = performance.now();
    let result = 'success';
    const measures = {};
    const dep = config.RAILWAY_DEPLOYMENT_ID ?? '';
    const base = {
      schema: 'misty.telemetry.v1',
      trace_id: traceId,
      span_id: spanId,
      ...(parent && { parent_span_id: parent.spanId }),
      service: 'discord-bot',
      operation,
      environment: config.TELEMETRY_ENV,
      traffic,
      process_id: processId,
      deployment: /^(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{40})$/.test(dep)
        ? dep
        : 'unknown',
    };
    function emit(name, state) {
      emitReceipt(
        {
          ...base,
          dropped_before: 0,
          event_id: hex(16),
          event_name: name,
          result: state,
          ts: new Date().toISOString(),
          elapsed_ms: Math.round(performance.now() - started),
          ...(name === 'end' && Object.keys(measures).length && { measures: { ...measures } }),
        },
        config,
        write,
      );
    }
    const call = {
      traceId,
      spanId,
      traffic,
      traceparent: `00-${traceId}-${spanId}-01`,
      outcome(value) {
        if (contract.result.includes(value)) result = value;
      },
      mark(name) {
        if (contract.marks[operation]?.includes(name)) {
          native.addEvent(name);
          emit(name, 'success');
        }
      },
      measure(name, value) {
        if (
          contract.measures[operation]?.includes(name) &&
          Number.isSafeInteger(value) &&
          value >= 0
        )
          measures[name] = value;
      },
    };
    emit('start', 'started');
    try {
      return await runInCall(call, () => run(call), native);
    } catch (error) {
      if (result === 'success') result = failureOutcome(error);
      throw error;
    } finally {
      native.setAttributes({ 'misty.result': result, 'misty.traffic': traffic });
      for (const [name, value] of Object.entries(measures))
        native.setAttribute('misty.measure.' + name, value);
      if (['failed', 'timeout'].includes(result)) native.setStatus({ code: SpanStatusCode.ERROR });
      native.end();
      emit('end', result);
    }
  }
  return { withSpan };
}

export const { withSpan } = createTelemetry();
// Bind a locally minted recording parent for one authenticated internal call.
// Timers and recovery workers do not run inside the original Discord command.
export function withRecordingContext(recording, run) {
  const parsed = /^00-([a-f0-9]{32})-([a-f0-9]{16})-01$/.exec(recording?.traceparent);
  if (!parsed || !['member', 'background', 'synthetic'].includes(recording.traffic)) return run();
  return runInCall(
    {
      traceId: parsed[1],
      spanId: parsed[2],
      traceparent: recording.traceparent,
      traffic: recording.traffic,
    },
    () => run(traceHeaders()),
  );
}

export function traceHeaders() {
  const parent = currentCall();
  return parent ? { traceparent: parent.traceparent, 'x-misty-traffic': parent.traffic } : {};
}

export function observeModel(run) {
  return withSpan('answer.model', async (span) => {
    const response = await run();
    if (response?.stop_reason === 'tool_use') span.mark('tool_round');
    return response;
  });
}
