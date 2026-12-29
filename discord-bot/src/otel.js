import { randomUUID } from 'node:crypto';
import { AsyncLocalStorageContextManager } from '@opentelemetry/context-async-hooks';
import { MeterProvider, PeriodicExportingMetricReader } from '@opentelemetry/sdk-metrics';
import { OTLPMetricExporter } from '@opentelemetry/exporter-metrics-otlp-proto';
import { createContextKey, context, ROOT_CONTEXT, trace, TraceFlags } from '@opentelemetry/api';
import { OTLPLogExporter } from '@opentelemetry/exporter-logs-otlp-proto';
import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-proto';
import { resourceFromAttributes } from '@opentelemetry/resources';
import { LoggerProvider, BatchLogRecordProcessor } from '@opentelemetry/sdk-logs';
import {
  BasicTracerProvider,
  BatchSpanProcessor,
  AlwaysOnSampler,
} from '@opentelemetry/sdk-trace-base';

const providers = new Map();
const callKey = createContextKey('misty.workflow');
context.setGlobalContextManager(new AsyncLocalStorageContextManager().enable());

export const currentCall = () => context.active().getValue(callKey);
export function runInCall(call, run, native) {
  const ctx = native ? trace.setSpan(context.active(), native) : parentContext(call);
  return context.with(ctx.setValue(callKey, call), run);
}

export function parentContext(parent) {
  return parent
    ? trace.setSpanContext(ROOT_CONTEXT, {
        traceId: parent.traceId,
        spanId: parent.spanId,
        traceFlags: TraceFlags.SAMPLED,
      })
    : ROOT_CONTEXT;
}

export function deployment(config) {
  const id = config.RAILWAY_DEPLOYMENT_ID ?? '';
  return /^(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{40})$/.test(id) ? id : 'unknown';
}

export function instruments(config) {
  const env = config.TELEMETRY_ENV;
  const endpoint = config.OTEL_EXPORTER_OTLP_ENDPOINT;
  const logs = config.OTEL_EXPORTER_OTLP_LOGS_ENDPOINT || endpoint;
  const traces = config.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT || endpoint;
  const metrics = config.OTEL_EXPORTER_OTLP_METRICS_ENDPOINT || endpoint;
  const version = deployment(config);
  const key = JSON.stringify([env, logs, traces, metrics, version]);
  if (!providers.has(key)) {
    const resource = resourceFromAttributes({
      'service.name': 'discord-bot',
      'service.version': version,
      'service.instance.id': randomUUID(),
      'deployment.environment.name': env,
    });
    const traceExporter = traces ? new OTLPTraceExporter() : undefined;
    const logExporter = logs ? new OTLPLogExporter() : undefined;
    const metricExporter = metrics ? new OTLPMetricExporter() : undefined;
    const provider = new BasicTracerProvider({
      resource,
      sampler: new AlwaysOnSampler(),
      spanProcessors: traceExporter ? [new BatchSpanProcessor(traceExporter)] : [],
    });
    const logger = new LoggerProvider({
      resource,
      processors: logExporter ? [new BatchLogRecordProcessor(logExporter)] : [],
    });
    let meterProvider;
    let completions;
    if (metricExporter) {
      meterProvider = new MeterProvider({
        resource,
        readers: [new PeriodicExportingMetricReader({ exporter: metricExporter })],
      });
      const meter = meterProvider.getMeter('misty');
      completions = meter.createCounter('misty.workflow.completions');
      meter.createObservableCounter('process.cpu.time', { unit: 's' }).addCallback((result) => {
        const { user, system } = process.cpuUsage();
        result.observe((user + system) / 1e6);
      });
      meter
        .createObservableGauge('process.memory.usage', { unit: 'By' })
        .addCallback((result) => result.observe(process.memoryUsage.rss()));
    }
    providers.set(key, {
      provider,
      logger,
      meterProvider,
      traceExporter,
      logExporter,
      metricExporter,
      completions,
      tracer: provider.getTracer('misty'),
    });
  }
  return providers.get(key);
}

export function emitReceipt(record, config, write) {
  try {
    if (config.OTEL_SDK_DISABLED?.toLowerCase() === 'true') return;
    if (write) {
      write(JSON.stringify(record) + '\n', () => {});
      return;
    }
    if (
      !['local', 'staging', 'production'].includes(config.TELEMETRY_ENV) ||
      !['member', 'synthetic', 'background'].includes(record.traffic)
    )
      return;
    const { trace_id: traceId, span_id: spanId, measures, ...attributes } = record;
    for (const [name, value] of Object.entries(measures ?? {}))
      attributes['misty.measure.' + name] = value;
    const sdk = instruments(config);
    if (record.event_name === 'end') {
      const { operation, result, traffic } = record;
      sdk.completions?.add(1, { operation, result, traffic });
    }
    sdk.logger.getLogger('misty').emit({
      timestamp: new Date(record.ts),
      eventName: record.event_name,
      body: record.event_name,
      attributes,
      context: parentContext({ traceId, spanId }),
    });
  } catch {
    // Observability must never change the outcome of a Discord action.
  }
}

async function flushSignal(provider, exporter) {
  try {
    await provider?.forceFlush();
  } finally {
    // A batch already handed to the exporter can outlive the SDK processor's flush.
    await exporter?.forceFlush();
  }
}

export async function flushTelemetry() {
  // A failed signal must not end the other signals' shared shutdown grace period.
  await Promise.allSettled(
    [...providers.values()].flatMap((sdk) => [
      flushSignal(sdk.provider, sdk.traceExporter),
      flushSignal(sdk.logger, sdk.logExporter),
      flushSignal(sdk.meterProvider, sdk.metricExporter),
    ]),
  );
}
