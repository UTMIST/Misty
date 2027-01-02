import { test } from 'node:test';
import assert from 'node:assert/strict';
import { INVALID_SPAN_CONTEXT, trace } from '@opentelemetry/api';
import { createStopTracer, isRecordingEvent } from '../src/meeting/stopTrace.js';
import { createMeetingClient } from '../src/meeting/meetingClient.js';
import { instruments } from '../src/otel.js';

test('invalid or unrelated SDK contexts cannot break recording and stop receipts', async (t) => {
  const config = {
    RECORDING_TRACE_ENABLED: 'true',
    TELEMETRY_ENABLED: 'true',
    TELEMETRY_ENV: 'staging',
    TELEMETRY_TRAFFIC: 'synthetic',
  };
  const rows = [];
  const begin = createStopTracer({ config, write: (line) => rows.push(JSON.parse(line)) });
  const meetingId = '00000000-abcd-4def-b000-000000000001';
  const wrong = { traceId: 'f'.repeat(32), spanId: 'e'.repeat(16), traceFlags: 1 };
  let context = INVALID_SPAN_CONTEXT;
  t.mock.method(instruments(config).tracer, 'startSpan', () => trace.wrapSpanContext(context));
  let parent;
  const client = createMeetingClient({
    baseUrl: 'http://meeting',
    fetchImpl: async (_url, options) => {
      parent = options.headers.traceparent;
      return { ok: true, json: async () => ({ audio_drain: 'confirmed' }) };
    },
  });
  const root = begin(meetingId);
  root.mark('capture.started');
  context = wrong;
  await client.stop(meetingId, {}, root);
  root.end();
  assert.equal(rows.length, 4);
  assert.ok(rows.every(isRecordingEvent));
  const [start, stop] = rows;
  assert.notEqual(stop.span_id, wrong.spanId);
  assert.equal(stop.parent_span_id, start.span_id);
  assert.equal(parent, `00-${start.trace_id}-${stop.span_id}-00`);

  // A valid unsampled span still supplies a usable identity.
  context = { ...wrong, traceId: start.trace_id, traceFlags: 0 };
  const recovery = begin(meetingId, 'synthetic');
  assert.equal(recovery.traceparent, `00-${start.trace_id}-${context.spanId}-00`);
  recovery.end();
});

test('only synthetic pilot recordings with configured log export offer support references', () => {
  const config = {
    RECORDING_TRACE_ENABLED: 'true',
    TELEMETRY_ENV: 'local',
    TELEMETRY_TRAFFIC: 'synthetic',
    OTEL_EXPORTER_OTLP_ENDPOINT: 'http://localhost:4318',
  };
  const meetingId = '00000000-abcd-4def-b000-000000000001';
  const startedAt = Date.parse('2026-10-22T18:00:00Z');
  const begin = createStopTracer({ config });
  assert.match(begin(meetingId).supportRef(startedAt), /^2026-10-22-[a-f0-9]{16}$/);
  assert.equal(begin('legacy-id').supportRef(startedAt), undefined);
  assert.equal(begin(meetingId).supportRef(NaN), undefined);
  // A synthetic worker can recover non-pilot records from the same catalog.
  assert.equal(begin(meetingId, 'member').supportRef(startedAt), undefined);
  assert.equal(begin(meetingId, 'background').supportRef(startedAt), undefined);
  for (const override of [
    { RECORDING_TRACE_ENABLED: 'false' },
    { OTEL_SDK_DISABLED: 'TRUE' },
    { TELEMETRY_ENV: 'production' },
    { TELEMETRY_ENV: 'invalid' },
    { TELEMETRY_TRAFFIC: 'member' },
    { TELEMETRY_TRAFFIC: 'background' },
    { TELEMETRY_TRAFFIC: 'invalid' },
    { OTEL_EXPORTER_OTLP_ENDPOINT: '' },
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'invalid' },
    { OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'file:///invalid' },
    { OTEL_EXPORTER_OTLP_LOGS_HEADERS: 'Authorization=bad%0Avalue' },
    {
      OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'https://other.invalid/v1/logs',
      OTEL_EXPORTER_OTLP_HEADERS: 'Authorization=Bearer%20fixture',
    },
  ]) {
    const trace = createStopTracer({ config: { ...config, ...override } })(meetingId);
    assert.equal(trace.supportRef(startedAt), undefined);
  }
});

test('unknown marks never enter the export pipeline', () => {
  const records = [];
  const span = createStopTracer({ write: (line) => records.push(JSON.parse(line)) })();
  span.mark('private-canary');
  span.mark('stop.request');
  assert.deepEqual(
    records.map((r) => r.event_name),
    ['stop.request'],
  );
});

test('SDK disablement suppresses recording propagation without blocking stop', async () => {
  const beginTrace = createStopTracer({
    config: {
      OTEL_SDK_DISABLED: 'true',
      TELEMETRY_ENABLED: 'true',
      TELEMETRY_ENV: 'local',
      TELEMETRY_TRAFFIC: 'synthetic',
      RECORDING_TRACE_ENABLED: 'true',
    },
  });
  let headers;
  const client = createMeetingClient({
    baseUrl: 'http://meeting',
    beginTrace,
    fetchImpl: async (_url, options) => {
      headers = options.headers;
      return { ok: true, json: async () => ({ audio_drain: 'confirmed' }) };
    },
  });
  const id = '00000000-abcd-4def-b000-000000000001';
  const response = await client.stop(id, {}, beginTrace(id));
  assert.equal(response.audio_drain, 'confirmed');
  assert.ok(!('traceparent' in headers));
  assert.ok(!('x-misty-traffic' in headers));
});

test('overlapping stops generate distinct internal parents and omit request content', async () => {
  const records = [];
  const headers = [];
  const beginTrace = createStopTracer({
    write(line, done) {
      records.push(JSON.parse(line));
      done();
    },
  });
  const client = createMeetingClient({
    baseUrl: 'http://meeting',
    apiKey: 'private-key',
    beginTrace,
    fetchImpl: async (_url, opts) => {
      headers.push(opts.headers.traceparent);
      assert.equal(opts.redirect, 'error');
      return { ok: true, json: async () => ({ pdf_b64: 'private-pdf' }) };
    },
  });
  await Promise.all([client.stop('private-a'), client.stop('private-b')]);
  assert.equal(new Set(headers).size, 2);
  for (const h of headers) {
    const [, trace, span] = h.split('-');
    assert.deepEqual(
      records.filter((r) => r.trace_id === trace && r.span_id === span).map((r) => r.event_name),
      ['stop.request', 'stop.drain_unknown', 'stop.response'],
    );
  }
  assert.ok(!JSON.stringify(records).includes('private'));
});

test('stop preserves server drain evidence on the response span and leaves unknown input unconfirmed', async () => {
  for (const [value, event] of [
    ['confirmed', 'stop.drain_confirmed'],
    ['timed_out', 'stop.drain_timed_out'],
    ['disconnected', 'stop.drain_disconnected'],
    ['private-invalid-value', 'stop.drain_unknown'],
    [null, 'stop.drain_unknown'],
  ]) {
    const rows = [];
    const beginTrace = createStopTracer({
      write(line, done) {
        rows.push(JSON.parse(line));
        done();
      },
    });
    const client = createMeetingClient({
      baseUrl: 'http://meeting',
      beginTrace,
      fetchImpl: async () => ({ ok: true, json: async () => ({ audio_drain: value }) }),
    });
    await client.stop('s');
    assert.deepEqual(
      rows.map((r) => r.event_name),
      ['stop.request', event, 'stop.response'],
    );
    assert.equal(new Set(rows.map((r) => r.span_id)).size, 1);
    assert.ok(!JSON.stringify(rows).includes('private-invalid-value'));
  }
});

test('a null stop response records a failed finalization', async () => {
  const marks = [];
  const client = createMeetingClient({
    baseUrl: 'http://meeting',
    beginTrace: () => ({ mark: (name) => marks.push(name) }),
    fetchImpl: async () => ({ ok: true, json: async () => null }),
  });
  await assert.rejects(client.stop('s'), /malformed meeting service response/);
  assert.deepEqual(marks, ['stop.request', 'stop.error']);
});

test('a broken trace sink leaves stop and its returned report usable', async () => {
  const report = { audio_drain: 'confirmed', pdf_b64: 'fake' };
  const client = createMeetingClient({
    baseUrl: 'http://meeting',
    beginTrace: createStopTracer({
      write() {
        throw new Error('closed');
      },
    }),
    fetchImpl: async () => ({ ok: true, json: async () => report }),
  });
  assert.equal(await client.stop('s'), report);
});
