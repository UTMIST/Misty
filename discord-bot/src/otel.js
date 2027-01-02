import { randomUUID } from 'node:crypto';
import { AsyncLocalStorageContextManager } from '@opentelemetry/context-async-hooks';
import { MeterProvider, PeriodicExportingMetricReader } from '@opentelemetry/sdk-metrics';
import { OTLPMetricExporter } from '@opentelemetry/exporter-metrics-otlp-proto';
import { createContextKey, context, ROOT_CONTEXT, trace, SpanKind } from '@opentelemetry/api';
import { OTLPLogExporter } from '@opentelemetry/exporter-logs-otlp-proto';
import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-proto';
import { resourceFromAttributes } from '@opentelemetry/resources';
import { LoggerProvider } from '@opentelemetry/sdk-logs';
import { receiptBatch } from './receiptBatch.js';
import {
  BasicTracerProvider,
  BatchSpanProcessor,
  RandomIdGenerator,
} from '@opentelemetry/sdk-trace-base';

const providers = new Map();
const callKey = createContextKey('misty.workflow');
const recordingKey = createContextKey('misty.recording');
let contextReady = false;

function ensureContextManager() {
  if (contextReady) return;
  const manager = new AsyncLocalStorageContextManager();
  if (context.setGlobalContextManager(manager)) manager.enable();
  contextReady = true;
}

// Use the same recording identity across a restart. Ordinary operations
// always use the SDK generator. Only synchronous root creation sees the key.
const random = new RandomIdGenerator();
const recordingIds = {
  generateTraceId: () => context.active().getValue(recordingKey) ?? random.generateTraceId(),
  generateSpanId: () => random.generateSpanId(),
};

export const currentCall = () => context.active().getValue(callKey);
export function runInCall(call, run, native) {
  ensureContextManager();
  const ctx = native ? trace.setSpan(context.active(), native) : parentContext(call);
  return context.with(ctx.setValue(callKey, call), run);
}

export function parentContext(parent) {
  return parent
    ? trace.setSpanContext(ROOT_CONTEXT, {
        traceId: parent.traceId,
        spanId: parent.spanId,
        traceFlags: parent.traceFlags,
      })
    : ROOT_CONTEXT;
}

export function startRecordingSpan(config, traceId, name, traffic, parent) {
  const { tracer } = instruments(config);
  const command = name === 'recording' && currentCall();
  const options = {
    kind: name === 'recording.stop' ? SpanKind.CLIENT : SpanKind.INTERNAL,
    attributes: { 'misty.traffic': traffic },
    links: command ? [{ context: trace.getSpanContext(parentContext(command)) }] : [],
  };
  if (parent) return tracer.startSpan(name, options, parentContext(parent));
  return context.with(ROOT_CONTEXT.setValue(recordingKey, traceId), () =>
    tracer.startSpan(name, options, ROOT_CONTEXT),
  );
}

export function deployment(config) {
  const id = config.RAILWAY_DEPLOYMENT_ID ?? '';
  return /^(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{40})$/.test(id) ? id : 'unknown';
}

const headerName = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/;

function parseHeaders(raw = '') {
  const headers = Object.create(null);
  for (const entry of raw.split(',')) {
    if (/[^\t -~]/.test(entry)) throw new Error();
    if (!entry.trim()) continue;
    const split = entry.indexOf('=');
    const name = entry.slice(0, split).trim();
    const value = entry.slice(split + 1).trim();
    const decoded = decodeURIComponent(value);
    if (
      split < 1 ||
      !headerName.test(name) ||
      !headerName.test(decodeURIComponent(name)) ||
      /[";\\\t]/.test(value) ||
      !decoded.trim() ||
      /[^ -~]/.test(decoded)
    )
      throw new Error();
    headers[decodeURIComponent(name)] = decoded;
  }
  return headers;
}

function exporterOptions(config) {
  // The SDK silently falls back to the common URL or localhost on a bad override
  // and merges environment headers even when a programmatic URL is supplied.
  const origins = new Set();
  function checkUrl(value) {
    const url = new URL(value);
    if (
      !/^https?:\/\/[^/?#@%\\]+(?:\/|$)/i.test(value) ||
      /[^!-~]|[?#\\]|%(?![0-9a-fA-F]{2})/.test(value) ||
      url.port === '0' ||
      value.split('/')[2].endsWith(':')
    )
      throw new Error();
    origins.add(url.origin);
  }
  try {
    const base = config.OTEL_EXPORTER_OTLP_ENDPOINT;
    if (base) checkUrl(base);
    const options = {};
    for (const signal of ['LOGS', 'TRACES', 'METRICS']) {
      const prefix = 'OTEL_EXPORTER_OTLP_' + signal;
      const override = config[prefix + '_ENDPOINT'];
      if (!override && !base) continue;
      if (override) checkUrl(override);
      if (
        config !== process.env &&
        (process.env.OTEL_EXPORTER_OTLP_HEADERS || process.env[prefix + '_HEADERS'])
      )
        throw new Error();
      options[signal] = {
        url: override || base.replace(/\/$/, '') + '/v1/' + signal.toLowerCase(),
        headers: {
          ...parseHeaders(config.OTEL_EXPORTER_OTLP_HEADERS),
          ...parseHeaders(config[prefix + '_HEADERS']),
        },
      };
    }
    if (origins.size > 1 && config.OTEL_EXPORTER_OTLP_HEADERS) throw new Error();
    return options;
  } catch {
    throw new Error('Invalid OTLP exporter configuration');
  }
}

export function logExportConfigured(config) {
  try {
    return Boolean(exporterOptions(config).LOGS);
  } catch {
    return false;
  }
}

// Leave time for the receipt processor to account for a missing callback
// before the SDK stops waiting for the batch.
export function logTimeout(config) {
  for (const raw of [config.OTEL_EXPORTER_OTLP_LOGS_TIMEOUT, config.OTEL_EXPORTER_OTLP_TIMEOUT]) {
    const timeout = Number(raw);
    if (Number.isFinite(timeout) && timeout > 0) return Math.min(timeout, 20_000);
  }
  return 10_000;
}

function traceBatch(exporter, config) {
  // The SDK accepts fractional and nonpositive sizes. A batch that removes
  // zero spans can loop on empty exports and block the shutdown timer.
  const size = (raw, fallback) => {
    const n = Number(raw);
    return Number.isSafeInteger(n) && n > 0 ? n : fallback;
  };
  const maxQueueSize = size(config.OTEL_BSP_MAX_QUEUE_SIZE, 2048);
  return new BatchSpanProcessor(exporter, {
    maxQueueSize,
    maxExportBatchSize: Math.min(maxQueueSize, size(config.OTEL_BSP_MAX_EXPORT_BATCH_SIZE, 512)),
  });
}

export function instruments(config) {
  ensureContextManager();
  const env = config.TELEMETRY_ENV;
  const { LOGS: logs, TRACES: traces, METRICS: metrics } = exporterOptions(config);
  const version = deployment(config);
  const key = JSON.stringify([env, logs?.url, traces?.url, metrics?.url, version]);
  if (!providers.has(key)) {
    const resource = resourceFromAttributes({
      'service.name': 'discord-bot',
      'deployment.id': version,
      'service.instance.id': randomUUID(),
      'deployment.environment.name': env,
    });
    const traceExporter = traces ? new OTLPTraceExporter(traces) : undefined;
    const logExporter = logs
      ? new OTLPLogExporter({ ...logs, timeoutMillis: logTimeout(config) })
      : undefined;
    const metricExporter = metrics ? new OTLPMetricExporter(metrics) : undefined;
    const provider = new BasicTracerProvider({
      resource,
      idGenerator: recordingIds,
      spanProcessors: traceExporter ? [traceBatch(traceExporter, config)] : [],
    });
    const receipts = logExporter && receiptBatch(logExporter);
    const logger = new LoggerProvider({
      resource,
      processors: receipts ? [receipts] : [],
    });
    let meterProvider;
    let completions;
    if (metricExporter) {
      meterProvider = new MeterProvider({
        resource,
        readers: [new PeriodicExportingMetricReader({ exporter: metricExporter })],
      });
      const meter = meterProvider.getMeter('misty');
      receipts?.observe(meter);
      completions = meter.createCounter('misty.workflow.completions');
      meter.createObservableCounter('process.cpu.time', { unit: 's' }).addCallback((result) => {
        const { user, system } = process.cpuUsage();
        result.observe((user + system) / 1e6);
      });
      meter
        .createObservableUpDownCounter('process.memory.usage', { unit: 'By' })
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

export function emitReceipt(record, config, write, traceFlags) {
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
    // The processor sets this once, when it can confirm queue admission.
    delete attributes.dropped_before;
    for (const [name, value] of Object.entries(measures ?? {}))
      attributes['misty.measure.' + name] = value;
    const sdk = instruments(config);
    const ctx = parentContext({ traceId, spanId, traceFlags });
    if (record.event_name === 'end') {
      const { operation, result, traffic } = record;
      try {
        sdk.completions?.add(1, { operation, result, traffic }, ctx);
      } catch {
        // A failed metric must not suppress a terminal receipt.
      }
    }
    sdk.logger.getLogger('misty').emit({
      timestamp: new Date(record.ts),
      eventName: record.event_name,
      body: record.event_name,
      attributes,
      context: ctx,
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
