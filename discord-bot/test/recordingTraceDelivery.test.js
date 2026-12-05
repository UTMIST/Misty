import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createTelemetry } from '../src/telemetry.js';
import { createMeetingRecordClient } from '../src/clients/meetingRecordClient.js';
import { createMeetingClient } from '../src/meeting/meetingClient.js';
import { createMeetingDelivery, traceMeetingDelivery } from '../src/meeting/meetingDelivery.js';
import { createMeetingSurface } from '../src/meeting/meetingSurface.js';
import { createStopTracer, isRecordingEvent } from '../src/meeting/stopTrace.js';

test('a synthetic recording preserves its class and trace through detached stop, failed acknowledgement and restarted delivery', async (t) => {
  // Shared HTTP spans run on a member-default bot. Only this originating
  // trusted command context is synthetic; none is active during stop or poll.
  const config = { TELEMETRY_ENABLED: 'true', TELEMETRY_ENV: 'local', TELEMETRY_TRAFFIC: 'member' };
  const prior = Object.fromEntries(Object.keys(config).map((key) => [key, process.env[key]]));
  Object.assign(process.env, config);
  t.after(() => {
    for (const [key, value] of Object.entries(prior)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
  const rows = [];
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
  const member = beginTrace('member-fixture');
  traceMeetingDelivery(member, { status: 'posted' });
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

test('recording-only tracing keeps the private parent; classless recovery falls back to its source', async (t) => {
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
  assert.equal(headers[1]['x-misty-traffic'], 'member');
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
