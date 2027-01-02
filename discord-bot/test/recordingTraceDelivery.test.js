import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { test } from 'node:test';
import { instruments } from '../src/otel.js';
import { createTelemetry } from '../src/telemetry.js';
import { createMeetingRecordClient } from '../src/clients/meetingRecordClient.js';
import { createMeetingClient } from '../src/meeting/meetingClient.js';
import { createMeetingDelivery, traceMeetingDelivery } from '../src/meeting/meetingDelivery.js';
import { createMeetingSurface } from '../src/meeting/meetingSurface.js';
import { createStopTracer, isRecordingEvent } from '../src/meeting/stopTrace.js';

test('a synthetic recording preserves its class and trace through detached stop, failed acknowledgement and restarted delivery', async (t) => {
  // Shared HTTP spans run on a member-default bot. Only this originating
  // trusted command context is synthetic; none is active during stop or poll.
  const config = {
    TELEMETRY_ENABLED: 'true',
    TELEMETRY_ENV: 'local',
    TELEMETRY_TRAFFIC: 'member',
    RECORDING_TRACE_ENABLED: 'true',
  };
  const prior = Object.fromEntries(Object.keys(config).map((key) => [key, process.env[key]]));
  Object.assign(process.env, config);
  t.after(() => {
    for (const [key, value] of Object.entries(prior)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
  const rows = [];
  const native = [];
  const { tracer } = instruments(process.env);
  const startSpan = tracer.startSpan.bind(tracer);
  t.mock.method(tracer, 'startSpan', (...args) => {
    const span = startSpan(...args);
    native.push(span);
    return span;
  });
  const write = (line, done) => {
    rows.push(JSON.parse(line));
    done();
  };
  const command = createTelemetry({ config: { ...config, TELEMETRY_TRAFFIC: 'synthetic' }, write });
  const beginTrace = createStopTracer({ write });
  const id = '00000000-abcd-4def-b000-000000000001';
  const record = { meeting_id: id, persistence_status: 'saved', delivery_status: 'pending' };
  const wire = [];
  let failFirstAck = true;
  const response = (data, status = 200) => ({ ok: status === 200, status, json: async () => data });
  async function vendor(url, options) {
    const path = new URL(url).pathname;
    if (path === '/meeting-records') {
      assert.equal(new URL(url).searchParams.get('include_delivery_traffic'), 'true');
      return response(
        new URL(url).searchParams.get('delivery_status') === record.delivery_status
          ? [{ ...record, delivery_traffic: 'synthetic' }]
          : [],
      );
    }
    assert.equal(options.redirect, 'error');
    assert.equal(options.headers['X-API-Key'], path.endsWith('/stop') ? 'private-m' : 'private-c');
    wire.push({
      path,
      parent: options.headers.traceparent,
      traffic: options.headers['x-misty-traffic'],
    });
    if (path.endsWith('/stop'))
      return response({ record: { status: 'saved' }, audio_drain: 'confirmed' });
    if (options.method === 'PATCH') {
      const body = JSON.parse(options.body);
      if (body.status === 'posted' && failFirstAck) {
        failFirstAck = false;
        return response({}, 503);
      }
      record.delivery_status = body.status;
      record.discord_message_id = body.discord_message_id;
    }
    return response({ ...record });
  }
  const records = createMeetingRecordClient({
    baseUrl: 'http://private-catalog',
    apiKey: 'private-c',
    fetchImpl: vendor,
  });
  const meeting = createMeetingClient({
    baseUrl: 'http://private-meeting',
    apiKey: 'private-m',
    fetchImpl: vendor,
    beginTrace,
  });
  const post = async () => 'private-discord-receipt';
  const immediate = createMeetingDelivery({ records, post, beginTrace });
  const surface = createMeetingSurface({
    genId: () => id,
    beginTrace,
    deliverRecord: immediate.deliver,
    poster: async () => ({ status: 'posted' }),
    meetingClient: { ...meeting, openStream: () => ({ endAudio() {}, close() {} }) },
    makeRecorder: () => ({ start: async () => {}, stop: async () => {} }),
  });
  const started = await command.withSpan('command', () =>
    surface.start({
      guildId: 'private-guild',
      voiceChannel: { id: 'private-voice' },
      textChannel: { id: 'private-channel' },
      requesterId: 'private-requester',
      name: 'private-title',
      save: true,
    }),
  );
  assert.equal(started.status, 'recording');
  assert.equal((await surface.stop('private-guild')).status, 'stopped');
  assert.equal(record.delivery_status, 'pending');
  // Fresh tracer and empty in-memory retry maps. The saved listing supplies only
  // its bounded origin class. Every per-record call reconstructs the stable trace.
  const restarted = createMeetingDelivery({
    records,
    post,
    beginTrace: createStopTracer({ write }),
  });
  await restarted.poll();
  assert.equal(record.delivery_status, 'posted');
  const marks = rows.filter((r) => r.schema === 'misty.recording.v1');
  assert.ok(marks.some((r) => r.event_name === 'link.acknowledged'));
  assert.ok(!marks.some((r) => r.event_name === 'link.failed'));
  assert.ok(marks.some((r) => r.event_name === 'link.posted'));
  assert.ok(marks.every((r) => isRecordingEvent(r) && r.traffic === 'synthetic'));
  const [root] = marks;
  assert.ok(marks.every((r) => r.trace_id === root.trace_id));
  assert.deepEqual(
    wire.map((r) => r.path),
    [
      `/meetings/${id}/stop`,
      `/meeting-records/${id}`,
      `/meeting-records/${id}/delivery`,
      `/meeting-records/${id}`,
      `/meeting-records/${id}/delivery`,
    ],
  );
  assert.ok(
    wire.every((r) => r.traffic === 'synthetic' && r.parent.split('-')[1] === root.trace_id),
  );
  assert.equal(new Set(wire.map((r) => r.parent)).size, wire.length);
  assert.ok(!JSON.stringify(marks).includes('private-'));
  assert.ok(!JSON.stringify(marks).includes(id));
  // A diagnostic backend can now resolve the real parent of /stop, and
  // recovery can reuse the trace ID without fabricating a parent span.
  const recording = native.find((span) => span.name === 'recording');
  const stop = native.find((span) => span.name === 'recording.stop');
  const retry = native.find((span) => span.name === 'recording.delivery');
  assert.equal(recording.spanContext().traceId, root.trace_id);
  assert.equal(recording.spanContext().spanId, root.span_id);
  assert.equal(recording.links[0].context.traceId, native[0].spanContext().traceId);
  assert.equal(stop.parentSpanContext.spanId, root.span_id);
  assert.equal(stop.spanContext().spanId, wire[0].parent.split('-')[2]);
  assert.equal(retry.parentSpanContext, undefined);
  assert.equal(retry.spanContext().traceId, root.trace_id);
  assert.ok(native.every((span) => span.ended));
  assert.ok(recording.events.some((event) => event.name === 'capture.started'));
  assert.ok(retry.events.some((event) => event.name === 'link.posted'));
  const member = beginTrace('member-fixture');
  traceMeetingDelivery(member, { status: 'posted' });
  member.end();
  assert.equal(rows.at(-1).traffic, 'member');
});

test('existing recording marks without a class remain valid; arbitrary classes are excluded', () => {
  const events = [];
  const tr = createStopTracer({
    write(line, done) {
      events.push(JSON.parse(line));
      done();
    },
  });
  tr('fixture', 'not-a-class').mark('capture.started');
  const [{ traffic, ...old }] = events;
  assert.equal(traffic, 'member');
  assert.equal(isRecordingEvent(old), true);
  assert.equal(isRecordingEvent({ ...old, traffic: 'private-member-id' }), false);
});

test('failed starts and lost stop responses close their native recording spans', async (t) => {
  const config = {
    TELEMETRY_ENV: 'local',
    TELEMETRY_ENABLED: 'true',
    RECORDING_TRACE_ENABLED: 'true',
  };
  const { tracer } = instruments(config);
  const startSpan = tracer.startSpan.bind(tracer);
  const spans = [];
  t.mock.method(tracer, 'startSpan', (...args) => {
    const span = startSpan(...args);
    spans.push(span);
    return span;
  });
  const beginTrace = createStopTracer({ config });
  const meeting = createMeetingClient({
    baseUrl: 'http://private-meeting',
    apiKey: 'private-key',
    beginTrace,
    fetchImpl: async () => ({ ok: false, status: 503 }),
  });
  const surface = createMeetingSurface({
    beginTrace,
    meetingClient: { ...meeting, openStream: () => ({ endAudio() {}, close() {} }) },
    makeRecorder: () => ({ start: async () => {}, stop: async () => {} }),
  });
  surface.noteStartRejected();
  await createMeetingSurface({ beginTrace }).start({});
  const request = {
    guildId: '1',
    voiceChannel: { id: '2' },
    textChannel: { id: '3' },
    save: false,
  };
  assert.equal((await surface.start(request)).status, 'recording');
  assert.equal((await surface.stop('1')).status, 'error');
  assert.deepEqual(
    spans.map((span) => span.name),
    ['recording', 'recording', 'recording', 'recording.stop'],
  );
  assert.ok(spans.every((span) => span.ended));
  assert.ok(spans.at(-1).events.some(({ name }) => name === 'stop.error'));
});

test('mixed recovery isolates unknown origins even on a synthetic worker', async () => {
  const rows = [];
  const beginTrace = createStopTracer({
    config: {
      RECORDING_TRACE_ENABLED: 'true',
      TELEMETRY_ENV: 'staging',
      TELEMETRY_TRAFFIC: 'synthetic',
      OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'http://localhost:4318/v1/logs',
    },
    write: (line) => rows.push(JSON.parse(line)),
  });
  const retry = randomUUID();
  const lateRetry = randomUUID();
  const memberRetry = randomUUID();
  const active = randomUUID();
  const listed = [
    { meeting_id: randomUUID(), delivery_traffic: 'synthetic' },
    { meeting_id: randomUUID() },
    { meeting_id: memberRetry, delivery_traffic: 'member' },
    { meeting_id: randomUUID(), delivery_traffic: 'invalid' },
    { meeting_id: retry },
    { meeting_id: active },
    { meeting_id: lateRetry },
  ];
  const started_at = '2026-10-22T23:59:59.999Z';
  const refs = new Map();
  let saved = false;
  const delivery = createMeetingDelivery({
    beginTrace,
    records: {
      async list(status) {
        if (status !== 'pending') return [];
        // Immediate lookups can finish after the poll starts but before the
        // catalog replies. Only a valid catalog class overrides a local retry.
        for (const id of [lateRetry, memberRetry]) {
          await delivery.deliver(id, beginTrace(id));
        }
        saved = true;
        return listed;
      },
      get: async (meeting_id) => ({
        meeting_id,
        started_at,
        persistence_status: saved || meeting_id === active ? 'saved' : 'pending',
        delivery_status: 'pending',
      }),
      update: async () => true,
    },
    post: async (record, _onAck, ref) => {
      refs.set(record.meeting_id, ref);
      if (record.meeting_id === active) await new Promise(setImmediate);
      return 'receipt';
    },
  });
  // A classless list can still recover a known in-process attempt.
  const original = beginTrace(retry);
  assert.equal(original.traffic, 'synthetic');
  await delivery.deliver(retry, original);
  // A poll that joins an immediate send must leave its active member trace intact.
  const member = beginTrace(active, 'member');
  const send = delivery
    .deliver(active, member)
    .then((result) => traceMeetingDelivery(member, result));
  await Promise.all([send, delivery.poll()]);
  assert.equal(refs.size, listed.length);
  const expected = [
    'synthetic',
    'background',
    'member',
    'background',
    'synthetic',
    'member',
    'synthetic',
  ];
  for (const [i, { meeting_id }] of listed.entries()) {
    const traceId = beginTrace(meeting_id).traceparent.split('-')[1];
    const marks = rows.filter((row) => row.trace_id === traceId);
    assert.equal(marks.filter((row) => row.event_name === 'link.posted').length, 1);
    assert.deepEqual([...new Set(marks.map((row) => row.traffic))], [expected[i]]);
    assert.equal(
      refs.get(meeting_id),
      expected[i] === 'synthetic' ? '2026-10-22-' + traceId.slice(-16) : undefined,
    );
  }
});

test('recording-only tracing keeps the private parent; classless recovery is background', async (t) => {
  const keys = ['TELEMETRY_ENABLED', 'TELEMETRY_TRAFFIC'];
  const prior = keys.map((key) => process.env[key]);
  t.after(() =>
    keys.forEach((key, i) => {
      if (prior[i] === undefined) delete process.env[key];
      else process.env[key] = prior[i];
    }),
  );
  process.env.TELEMETRY_ENABLED = 'false';
  process.env.TELEMETRY_TRAFFIC = 'member';
  const id = '00000000-abcd-4def-b000-000000000002';
  const begin = createStopTracer({
    write(_line, done) {
      done();
    },
  });
  const original = begin(id, 'synthetic');
  const headers = [];
  const options = [];
  const records = createMeetingRecordClient({
    baseUrl: 'http://catalog',
    apiKey: 'fixture-key',
    fetchImpl: async (url, init) => {
      const list = new URL(url).searchParams.has('delivery_status');
      if (list) options.push(new URL(url).searchParams.has('include_delivery_traffic'));
      else headers.push(init.headers);
      return {
        ok: true,
        status: 200,
        json: async () =>
          list
            ? [{ meeting_id: id }]
            : {
                meeting_id: id,
                persistence_status: 'saved',
                delivery_status: 'posted',
                discord_message_id: '123',
              },
      };
    },
  });
  await records.get(id, original);
  assert.equal(headers[0].traceparent, original.traceparent);
  assert.equal(headers[0]['x-misty-traffic'], 'synthetic');
  await createMeetingDelivery({
    records,
    beginTrace: begin,
    post: async () => {
      throw Error('unexpected external call');
    },
  }).poll();
  assert.deepEqual(options, [true, true]);
  assert.equal(headers[1].traceparent.split('-')[1], original.traceparent.split('-')[1]);
  assert.equal(headers[1]['x-misty-traffic'], 'background');
  await createMeetingDelivery({
    records,
    post: async () => {
      throw Error('unexpected external call');
    },
  }).poll();
  assert.deepEqual(options, [true, true, false, false]);
  assert.equal(headers[2].traceparent, undefined);
  assert.equal(headers[2]['x-misty-traffic'], undefined);
});
