import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { test } from 'node:test';
import { trace } from '@opentelemetry/api';
import { flushTelemetry, instruments, logExportConfigured, logTimeout } from '../src/otel.js';
import { createTelemetry, traceHeaders } from '../src/telemetry.js';

const config = {
  TELEMETRY_ENABLED: 'true',
  TELEMETRY_ENV: 'local',
  TELEMETRY_TRAFFIC: 'synthetic',
};

test('malformed OTLP settings and cross-origin header inheritance fail before export', async () => {
  const base = {
    ...config,
    OTEL_EXPORTER_OTLP_ENDPOINT: 'https://receiver.invalid',
    OTEL_EXPORTER_OTLP_HEADERS: 'Authorization=Bearer%20private-canary',
  };
  for (const override of [
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'bad endpoint' },
    { OTEL_EXPORTER_OTLP_ENDPOINT: 'http:receiver.invalid' },
    { OTEL_EXPORTER_OTLP_METRICS_ENDPOINT: 'file:///private-canary' },
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://private-canary@receiver.invalid/logs' },
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://receiver.invalid:0/logs' },
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://receiver.invalid/logs?token=private-canary' },
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://receiver.invalid/logs#private-canary' },
    {
      OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://other.invalid/logs',
      OTEL_EXPORTER_OTLP_LOGS_HEADERS: 'X-Tag=ok',
    },
    { OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: 'https://receiver.invalid:444/traces' },
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'http://receiver.invalid/logs' },
    { OTEL_EXPORTER_OTLP_HEADERS: 'Bearer private-canary' },
    { OTEL_EXPORTER_OTLP_LOGS_HEADERS: 'Authorization=private-canary%0Ainvalid' },
    { OTEL_EXPORTER_OTLP_METRICS_HEADERS: 'Auth%0D=private-canary' },
    { OTEL_EXPORTER_OTLP_TRACES_HEADERS: 'Authorization=private-canary;invalid' },
    { OTEL_EXPORTER_OTLP_HEADERS: 'Authorization=private-canary%xy' },
    { OTEL_EXPORTER_OTLP_HEADERS: 'Authorization=private-canary,Empty=' },
  ]) {
    const source = { ...base, ...override };
    assert.equal(logExportConfigured(source), false);
    assert.throws(() => instruments(source), { message: 'Invalid OTLP exporter configuration' });
    assert.equal(await createTelemetry({ config: source }).withSpan('command', () => 7), 7);
  }
});

test('OTLP accepts path prefixes, equivalent origins and independent per-signal headers', () => {
  assert.equal(logExportConfigured(config), false);
  assert.ok(
    logExportConfigured({
      OTEL_EXPORTER_OTLP_ENDPOINT: 'https://RECEIVER.invalid:443/base/',
      OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://receiver.invalid/custom/logs',
      OTEL_EXPORTER_OTLP_HEADERS: 'Authorization=Bearer%20abc%3D,X-Tag=ok',
    }),
  );
  assert.ok(
    logExportConfigured({
      OTEL_EXPORTER_OTLP_TRACES_ENDPOINT: 'http://[::1]:4318/v1/traces',
      OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://other.invalid/logs',
      OTEL_EXPORTER_OTLP_LOGS_HEADERS: 'Authorization=Bearer abc==',
    }),
  );
});

test('recording resources and workflow receipts share the validated deployment', async () => {
  for (const value of ['a'.repeat(40), 'private-canary']) {
    const source = { ...config, RAILWAY_DEPLOYMENT_ID: value };
    const expected = value.length === 40 ? value : 'unknown';
    const span = instruments(source).tracer.startSpan('command');
    assert.equal(span.resource.attributes['deployment.id'], expected);
    assert.equal(span.resource.attributes['service.version'], undefined);
    span.end();
    const rows = [];
    await createTelemetry({
      config: source,
      write: (line) => rows.push(JSON.parse(line)),
    }).withSpan('command', async () => {});
    assert.deepEqual(
      rows.map((row) => row.deployment),
      [expected, expected],
    );
  }
});

test('log exporter deadline leaves room for the batch processor', () => {
  assert.equal(logTimeout({}), 10_000);
  assert.equal(logTimeout({ OTEL_EXPORTER_OTLP_TIMEOUT: '40000' }), 20_000);
  assert.equal(logTimeout({ OTEL_EXPORTER_OTLP_LOGS_TIMEOUT: '60000' }), 20_000);
  assert.equal(logTimeout({ OTEL_EXPORTER_OTLP_LOGS_TIMEOUT: '-1' }), 10_000);
  assert.equal(
    logTimeout({ OTEL_EXPORTER_OTLP_TIMEOUT: '10000', OTEL_EXPORTER_OTLP_LOGS_TIMEOUT: '500' }),
    500,
  );
});

test('invalid trace queue sizes cannot strand commands or spin on empty batches', () => {
  // Isolate the SDK in case a regression blocks the event loop during flush.
  execFileSync(
    process.execPath,
    [
      '--input-type=module',
      '-e',
      `
      import assert from 'node:assert/strict';
      import { instruments } from './src/otel.js';
      import { withSpan } from './src/telemetry.js';
      for (const [capacity, batch] of [[2, 0], [2, -1], [2, 0.5], [0.5, 1], [0, 1], [2, 1], [1, 2]]) {
        process.env.OTEL_BSP_MAX_QUEUE_SIZE = String(capacity);
        process.env.OTEL_BSP_MAX_EXPORT_BATCH_SIZE = String(batch);
        process.env.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT =
          'http://fixture.invalid/' + capacity + '/' + batch;
        const sdk = instruments(process.env);
        const exported = [];
        sdk.traceExporter.export = (spans, done) => {
          if (!spans.length) {
            console.error('Empty span batch', { capacity, batch });
            process.exit(2);
          }
          exported.push(spans.length);
          done({ code: 0 });
        };
        assert.equal(await withSpan('command', () => 7), 7);
        assert.deepEqual(exported, batch === 1 || capacity === 1 ? [1] : []);
        await sdk.provider.forceFlush();
        assert.deepEqual(exported, [1]);
      }
      `,
    ],
    {
      cwd: new URL('..', import.meta.url),
      env: { TELEMETRY_ENABLED: 'true', TELEMETRY_ENV: 'local', OTEL_TRACES_SAMPLER: 'always_on' },
      timeout: 5000,
    },
  );
});

test('shutdown waits for a log export in flight even if another provider fails', async (t) => {
  const sdk = instruments({
    ...config,
    OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'http://127.0.0.1:1/v1/logs',
  });
  t.mock.method(sdk.provider, 'forceFlush', () => {
    throw new Error('span flush failed');
  });
  let finish;
  const pending = new Promise((resolve) => {
    finish = resolve;
  });
  const inFlight = t.mock.method(sdk.logExporter, 'forceFlush', () => pending);
  let settled = false;
  const flush = flushTelemetry().then(() => {
    settled = true;
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(inFlight.mock.callCount(), 1);
  assert.equal(settled, false);
  finish();
  await flush;
  assert.equal(settled, true);
});

test('commands keep independent parents across asynchronous fanout and retries', async () => {
  const rows = [];
  const { withSpan } = createTelemetry({
    config,
    write(line, done) {
      rows.push(JSON.parse(line));
      done();
    },
  });
  async function command() {
    return withSpan('command', async (root) => {
      const dependency = () =>
        withSpan('http.client', async (child) => {
          await new Promise((done) => setImmediate(done));
          assert.equal(traceHeaders().traceparent, child.traceparent);
          return child.spanId;
        });
      const ids = await Promise.all([dependency(), dependency()]);
      ids.push(await dependency());
      assert.equal(new Set(ids).size, 3);
      return root.traceId;
    });
  }
  const traces = await Promise.all([command(), command()]);
  assert.equal(new Set(traces).size, 2);
  for (const trace of traces) {
    const family = rows.filter((r) => r.trace_id === trace && r.event_name === 'end');
    const root = family.find((r) => r.operation === 'command');
    assert.equal(family.filter((r) => r.parent_span_id === root.span_id).length, 3);
  }
  assert.deepEqual(traceHeaders(), {});
});

test('a failing telemetry sink preserves the command result', async () => {
  const { withSpan } = createTelemetry({
    config,
    write() {
      throw Error('offline');
    },
  });
  assert.equal(await withSpan('command', async () => 7), 7);
});

test('unsampled trace flags reach children, logs and exemplars even when metrics fail', async (t) => {
  const previous = process.env.OTEL_TRACES_SAMPLER;
  t.after(() => {
    if (previous === undefined) delete process.env.OTEL_TRACES_SAMPLER;
    else process.env.OTEL_TRACES_SAMPLER = previous;
  });
  process.env.OTEL_TRACES_SAMPLER = 'always_off';
  const source = { ...config, RAILWAY_DEPLOYMENT_ID: 'c'.repeat(40) };
  const sdk = instruments(source);
  const logs = [];
  const metrics = [];
  t.mock.method(sdk.logger.getLogger('misty'), 'emit', (row) =>
    logs.push([row.eventName, trace.getSpanContext(row.context)]),
  );
  sdk.completions = {
    add(_n, _attrs, ctx) {
      metrics.push(trace.getSpanContext(ctx).spanId);
      throw new Error('counter failed');
    },
  };
  const { withSpan } = createTelemetry({ config: source });
  await withSpan('command', async (root) => {
    assert.ok(root.traceparent.endsWith('-00'));
    assert.equal(trace.getActiveSpan().isRecording(), false);
    await withSpan('http.client', async (child) => {
      assert.equal(child.traceId, root.traceId);
      assert.ok(traceHeaders().traceparent.endsWith('-00'));
    });
  });
  assert.equal(logs.length, 4);
  assert.ok(logs.every(([, ctx]) => ctx.traceFlags === 0));
  assert.deepEqual(
    logs.filter(([event]) => event === 'end').map(([, ctx]) => ctx.spanId),
    metrics,
  );
});

test('native span failures preserve the application result and independent receipts', async (t) => {
  const rows = [];
  const { withSpan } = createTelemetry({ config, write: (line) => rows.push(JSON.parse(line)) });
  const sdk = instruments(config);
  const broken = () => {
    throw new Error('diagnostic SDK failed');
  };
  const start = sdk.tracer.startSpan.bind(sdk.tracer);
  t.mock.method(sdk.tracer, 'startSpan', (...args) => {
    const span = start(...args);
    span.addEvent = broken;
    span.end = broken;
    return span;
  });
  assert.equal(
    await withSpan('answer', (call) => {
      call.mark('admitted');
      return 7;
    }),
    7,
  );
  assert.deepEqual(
    rows.map((row) => row.event_name),
    ['start', 'admitted', 'end'],
  );
  await assert.rejects(
    withSpan('answer', async () => {
      throw new Error('original');
    }),
    /original/,
  );
});

test('tool spans preserve the timeout from a document read', async () => {
  const rows = [];
  const { withSpan } = createTelemetry({
    config,
    write(line, done) {
      rows.push(JSON.parse(line));
      done();
    },
  });
  const deadline = new DOMException('deadline', 'TimeoutError');
  await assert.rejects(
    withSpan('answer.tools', () => {
      throw deadline;
    }),
    (error) => error === deadline,
  );
  assert.equal(rows.at(-1).result, 'timeout');
});
