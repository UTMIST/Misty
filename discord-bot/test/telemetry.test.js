import assert from 'node:assert/strict';
import { test } from 'node:test';
import { flushTelemetry, instruments } from '../src/otel.js';
import { createTelemetry, traceHeaders } from '../src/telemetry.js';

const config = {
  TELEMETRY_ENABLED: 'true',
  TELEMETRY_ENV: 'local',
  TELEMETRY_TRAFFIC: 'synthetic',
};

test('recording resources and workflow receipts share the validated deployment', async () => {
  for (const value of ['a'.repeat(40), 'private-canary']) {
    const source = { ...config, RAILWAY_DEPLOYMENT_ID: value };
    const expected = value.length === 40 ? value : 'unknown';
    const span = instruments(source).tracer.startSpan('command');
    assert.equal(span.resource.attributes['service.version'], expected);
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
