import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createMeetingRecordClient } from '../src/clients/meetingRecordClient.js';
import { createMeetingDelivery } from '../src/meeting/meetingDelivery.js';
import { DocUnavailable } from '../src/clients/docClient.js';

test('meeting record transport only reads references and PATCHes delivery with service auth', async () => {
  const calls = [];
  const client = createMeetingRecordClient({
    baseUrl: 'http://docs',
    apiKey: 'test-key',
    fetchImpl: async (url, options) => {
      calls.push({ url, options });
      return {
        ok: true,
        status: 200,
        json: async () =>
          url.includes('?')
            ? []
            : options.method === 'PATCH'
              ? {
                  meeting_id: 'id',
                  persistence_status: 'saved',
                  delivery_status: 'posted',
                  discord_message_id: '123',
                }
              : {
                  meeting_id: 'id/with space',
                  persistence_status: 'saved',
                  delivery_status: 'pending',
                },
      };
    },
  });
  await client.get('id/with space');
  await client.list('failed');
  await client.update('id', 'posted', '123');
  assert.equal(calls[0].url, 'http://docs/meeting-records/id%2Fwith%20space');
  assert.equal(
    calls[1].url,
    'http://docs/meeting-records?persistence_status=saved&delivery_status=failed',
  );
  assert.equal(calls[2].options.method, 'PATCH');
  assert.deepEqual(JSON.parse(calls[2].options.body), {
    status: 'posted',
    discord_message_id: '123',
  });
  for (const { options } of calls) {
    assert.equal(options.headers['X-API-Key'], 'test-key');
    assert.ok(options.signal instanceof AbortSignal);
  }
});

test('missing reference is null; network/auth/malformed responses normalize to DocUnavailable', async () => {
  const make = (fetchImpl) =>
    createMeetingRecordClient({ baseUrl: 'http://docs', apiKey: 'k', fetchImpl });
  assert.equal(await make(async () => ({ status: 404 })).get('id'), null);
  for (const fetchImpl of [
    async () => {
      throw new Error('network');
    },
    async () => ({ ok: false, status: 403 }),
    async () => ({
      ok: true,
      status: 200,
      json: async () => {
        throw new Error('bad json');
      },
    }),
  ]) {
    await assert.rejects(() => make(fetchImpl).get('id'), DocUnavailable);
  }
  await assert.rejects(
    () => make(async () => ({ ok: true, status: 200, json: async () => ({}) })).list('pending'),
    DocUnavailable,
  );
});

test('record lookup closes unused and timed-out response streams', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const cancelled = [];
  let stream;
  let reading;
  const bodyStarted = new Promise((resolve) => {
    reading = resolve;
  });
  const client = createMeetingRecordClient({
    baseUrl: 'http://docs',
    apiKey: 'fixture',
    fetchImpl: async (url) => {
      const missing = url.endsWith('/missing');
      return new Response(
        new ReadableStream({
          start(controller) {
            stream = controller;
          },
          pull() {
            if (!missing) reading();
          },
          cancel() {
            cancelled.push(missing ? 'missing' : 'slow');
          },
        }),
        { status: missing ? 404 : 200 },
      );
    },
  });
  assert.equal(await client.get('missing'), null);
  assert.deepEqual(cancelled, ['missing']);
  const pending = client.get('slow');
  const rejected = assert.rejects(pending, /timed out/);
  await bodyStarted;
  t.mock.timers.tick(10_000);
  await new Promise(setImmediate);
  if (!cancelled.includes('slow')) stream.close();
  await rejected;
  assert.deepEqual(cancelled, ['missing', 'slow']);
});

for (const [operation, request] of [
  ['get', (client) => client.get('id')],
  ['list', (client) => client.list('pending')],
  ['update', (client) => client.update('id', 'posted', '123')],
]) {
  test(`${operation} shares one deadline across headers and body, then allows retry`, async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const signals = [];
    const result =
      operation === 'list'
        ? []
        : {
            meeting_id: 'id',
            persistence_status: 'saved',
            delivery_status: 'posted',
            discord_message_id: '123',
          };
    let bodyStarted;
    const readingBody = new Promise((resolve) => (bodyStarted = resolve));
    let finishBody;
    t.after(() => finishBody?.(result));
    const client = createMeetingRecordClient({
      baseUrl: 'http://docs',
      apiKey: 'k',
      fetchImpl: async (_url, { signal }) => {
        signals.push(signal);
        if (signals.length > 1) return { ok: true, status: 200, json: async () => result };
        // Headers consume part of the request budget before the body stalls.
        t.mock.timers.tick(6_000);
        return {
          ok: true,
          status: 200,
          json: () =>
            new Promise((resolve, reject) => {
              finishBody = resolve;
              signal.addEventListener('abort', () => reject(new Error('body aborted')), {
                once: true,
              });
              bodyStarted();
            }),
        };
      },
    });
    const pending = request(client);
    await readingBody;
    t.mock.timers.tick(3_999);
    assert.equal(signals[0].aborted, false);
    t.mock.timers.tick(1);
    assert.equal(signals[0].reason.name, 'TimeoutError');
    await assert.rejects(pending, DocUnavailable);

    assert.deepEqual(await request(client), result);
    t.mock.timers.tick(10_000);
    assert.equal(signals[1].aborted, false, 'completed requests release their deadline');
  });
}

test('an unconfirmed catalog receipt retries the PATCH without posting to Discord again', async () => {
  const pending = { meeting_id: 'm', persistence_status: 'saved', delivery_status: 'pending' };
  const posted = { ...pending, delivery_status: 'posted', discord_message_id: '123' };
  for (const reply of [
    {},
    pending,
    { ...posted, meeting_id: 'other' },
    { ...posted, discord_message_id: '456' },
  ]) {
    let updates = 0;
    let sends = 0;
    const records = createMeetingRecordClient({
      baseUrl: 'http://docs',
      apiKey: 'fixture',
      fetchImpl: async (_url, init) => {
        const body = init.method === 'PATCH' ? (++updates === 1 ? reply : posted) : pending;
        return { ok: true, json: async () => body };
      },
    });
    const worker = createMeetingDelivery({
      records,
      post: async () => {
        sends++;
        return '123';
      },
    });
    assert.equal((await worker.deliver('m')).status, 'receipt_pending');
    assert.equal(worker.hasPendingWork(), true);
    assert.equal((await worker.deliver('m')).status, 'posted');
    assert.equal(worker.hasPendingWork(), false);
    assert.deepEqual([sends, updates], [1, 2]);
  }
});

test('an incomplete successful catalog lookup leaves recovery eligible', async () => {
  for (const reply of [
    { meeting_id: 'm' },
    { meeting_id: 'm', persistence_status: 'handoff_pending', delivery_status: 'pending' },
    null,
    { meeting_id: 'm', persistence_status: 'saved', delivery_status: 'posted' },
  ]) {
    const records = createMeetingRecordClient({
      baseUrl: 'http://docs',
      apiKey: 'fixture',
      fetchImpl: async () => ({ ok: true, json: async () => reply }),
    });
    const worker = createMeetingDelivery({
      records,
      post: async () => assert.fail('unexpected send'),
    });
    assert.equal((await worker.deliver('m')).status, 'lookup_failed');
    assert.equal(worker.hasPendingWork(), true);
  }
});
