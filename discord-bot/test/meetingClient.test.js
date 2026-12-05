import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createMeetingClient, MeetingUnavailable } from '../src/meeting/meetingClient.js';

import { createMeetingSurface } from '../src/meeting/meetingSurface.js';

const BASE = 'http://meeting';
const WS_BASE = 'ws://meeting';
const KEY = 'botkey';

function fakeFetch(responses) {
  const calls = [];
  let i = 0;
  const fetchImpl = async (url, opts) => {
    calls.push({ url, opts });
    const r = responses[i++];
    if (r.throw) throw new Error('network down');
    return {
      status: r.status,
      ok: r.ok ?? (r.status >= 200 && r.status < 300),
      json: async () => {
        if (r.badJson) throw new Error('bad json');
        return r.body;
      },
    };
  };
  fetchImpl.calls = calls;
  return fetchImpl;
}

class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.sent = [];
    this.readyState = FakeWebSocket.CONNECTING;
    this.listeners = {};
    FakeWebSocket.instances.push(this);
  }
  addEventListener(event, cb) {
    (this.listeners[event] ||= []).push(cb);
  }
  on(event, cb) {
    (this.listeners[event] ||= []).push(cb);
  }
  send(data) {
    this.sent.push(data);
  }
  close() {
    this.readyState = FakeWebSocket.CLOSED;
    this.closed = true;
  }
  _open() {
    this.readyState = FakeWebSocket.OPEN;
    for (const cb of this.listeners.open || []) cb();
  }
  _error(err) {
    for (const cb of this.listeners.error || []) cb(err);
  }
  _close() {
    this.readyState = FakeWebSocket.CLOSED;
    for (const cb of this.listeners.close || []) cb();
  }
}
FakeWebSocket.CONNECTING = 0;
FakeWebSocket.OPEN = 1;
FakeWebSocket.CLOSING = 2;
FakeWebSocket.CLOSED = 3;
FakeWebSocket.instances = [];

test('subtitle subscription is authenticated first and validates session-scoped incoming events', () => {
  const events = [];
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  client.openStream('s1', { guildId: 'g1', subtitles: true, onEvent: (e) => events.push(e) });
  const ws = FakeWebSocket.instances.at(-1);
  ws._open();
  assert.deepEqual(JSON.parse(ws.sent[0]), {
    key: KEY,
    request_ready: true,
    subtitle_events: true,
  });
  const emit = (data) => {
    for (const cb of ws.listeners.message ?? []) cb({ data });
  };
  emit('{bad json');
  emit(JSON.stringify({ type: 'unknown', session_id: 's1' }));
  emit(JSON.stringify({ type: 'session.ready', session_id: 'other', subtitle_events: true }));
  emit(JSON.stringify({ type: 'subtitles.chunk', session_id: 's1', sequence: 1, text: 'bad' }));
  emit(JSON.stringify({ type: 'session.ready', session_id: 's1', subtitle_events: true }));
  emit(
    Buffer.from(
      JSON.stringify({
        type: 'subtitles.chunk',
        session_id: 's1',
        sequence: 1,
        speaker_id: 'u1',
        display_name: 'Alice',
        start_ms: 12000,
        text: 'hello',
      }),
    ),
  );
  assert.deepEqual(
    events.map((e) => e.type),
    ['session.ready', 'subtitles.chunk'],
  );
});

test('encodeFrame produces exact byte layout: len, speakerId utf8, 8-byte BE ts, opus payload', () => {
  const { encodeFrame } = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY });
  const frame = encodeFrame('u1', 500, Buffer.from([1, 2, 3]));
  assert.deepEqual(
    [...frame],
    [0x00, 0x02, 0x75, 0x31, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0xf4, 0x01, 0x02, 0x03],
  );
});

test('encodeFrame uses byte length (not char length) for multi-byte utf8 speaker ids', () => {
  const { encodeFrame } = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY });
  // '☺' (U+263A) is 1 char but 3 bytes in utf8
  const speakerId = '☺';
  const idBytes = Buffer.from(speakerId, 'utf8');
  assert.equal(idBytes.length, 3);
  const frame = encodeFrame(speakerId, 0, Buffer.alloc(0));
  assert.equal(frame.readUInt16BE(0), 3);
  assert.deepEqual(frame.subarray(2, 5), idBytes);
  assert.equal(frame.length, 2 + 3 + 8 + 0);
});

test('getTranscript GETs the transcript endpoint with X-API-Key and parses JSON', async () => {
  const fetchImpl = fakeFetch([
    { status: 200, body: { segments: [{ speaker: 'a', text: 'hi' }] } },
  ]);
  const client = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY, fetchImpl });
  const res = await client.getTranscript('sess-1');
  assert.deepEqual(res, { segments: [{ speaker: 'a', text: 'hi' }] });
  const call = fetchImpl.calls[0];
  assert.equal(call.url, `${BASE}/meetings/sess-1/transcript`);
  assert.equal(call.opts.headers['X-API-Key'], KEY);
});

test('getTranscript throws MeetingUnavailable on non-ok response', async () => {
  const fetchImpl = fakeFetch([{ status: 503, body: {} }]);
  const client = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY, fetchImpl });
  await assert.rejects(() => client.getTranscript('sess-1'), MeetingUnavailable);
});

test('getTranscript throws MeetingUnavailable when fetch throws', async () => {
  const fetchImpl = fakeFetch([{ throw: true }]);
  const client = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY, fetchImpl });
  await assert.rejects(() => client.getTranscript('sess-1'), MeetingUnavailable);
});

test('stop POSTs the stop endpoint with X-API-Key and returns parsed JSON', async () => {
  const body = { transcript: 't', minutes: 'm', pdf_b64: 'p' };
  const fetchImpl = fakeFetch([{ status: 200, body }]);
  const client = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY, fetchImpl });
  const res = await client.stop('sess-1');
  assert.deepEqual(res, body);
  const call = fetchImpl.calls[0];
  assert.equal(call.url, `${BASE}/meetings/sess-1/stop`);
  assert.equal(call.opts.method, 'POST');
  assert.equal(call.opts.redirect, 'error');
  assert.equal(call.opts.headers['X-API-Key'], KEY);
});

test('stop sends an optional caller title as JSON', async () => {
  const fetchImpl = fakeFetch([{ status: 200, body: {} }]);
  const client = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY, fetchImpl });
  await client.stop('sess-1', { title: 'Sponsorship Sync' });

  assert.equal(fetchImpl.calls[0].opts.body, JSON.stringify({ title: 'Sponsorship Sync' }));
  assert.equal(fetchImpl.calls[0].opts.headers['Content-Type'], 'application/json');
});

test('stop throws MeetingUnavailable on non-ok response and on transport error', async () => {
  const fetchImpl = fakeFetch([{ status: 500, body: {} }]);
  const client = createMeetingClient({ baseUrl: BASE, wsUrl: WS_BASE, apiKey: KEY, fetchImpl });
  await assert.rejects(() => client.stop('sess-1'), MeetingUnavailable);

  const fetchImpl2 = fakeFetch([{ throw: true }]);
  const client2 = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    fetchImpl: fetchImpl2,
  });
  await assert.rejects(() => client2.stop('sess-1'), MeetingUnavailable);
});

test('openStream connects to a URL with no key query param, only guild_id (URL-encoded)', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  client.openStream('sess-1', { guildId: 'g 1&x' });
  const ws = FakeWebSocket.instances.at(-1);
  assert.equal(ws.url, `${WS_BASE}/meetings/sess-1/stream?guild_id=${encodeURIComponent('g 1&x')}`);
  assert.doesNotMatch(ws.url, /key=/);
});

test('on open, the first frame sent is the {"key": ...} auth text frame', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  ws._open();
  assert.equal(ws.sent.length, 1);
  assert.equal(ws.sent[0], JSON.stringify({ key: KEY, request_ready: true }));
});

test('sendControl sends a JSON text frame with speaker_id and display_name, after the auth frame', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  ws._open();
  stream.sendControl({ speakerId: 'u1', displayName: 'Alice' });
  assert.equal(ws.sent.length, 2);
  assert.equal(ws.sent[0], JSON.stringify({ key: KEY, request_ready: true }));
  assert.equal(ws.sent[1], JSON.stringify({ speaker_id: 'u1', display_name: 'Alice' }));
});

test('sendFrame sends encodeFrame bytes as a binary frame, after the auth frame', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  ws._open();
  const opus = Buffer.from([9, 9, 9]);
  stream.sendFrame('u1', 500, opus);
  assert.equal(ws.sent.length, 2);
  assert.equal(ws.sent[0], JSON.stringify({ key: KEY, request_ready: true }));
  const expected = client.encodeFrame('u1', 500, opus);
  assert.deepEqual(Buffer.from(ws.sent[1]), expected);
});

test('sendFrame/sendControl before the socket is open are queued and flushed on open, after the auth frame', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  const opus = Buffer.from([1, 2]);
  stream.sendControl({ speakerId: 'u1', displayName: 'Alice' });
  stream.sendFrame('u1', 1, opus);
  assert.equal(ws.sent.length, 0); // not open yet, queued
  ws._open();
  assert.equal(ws.sent.length, 3);
  assert.equal(ws.sent[0], JSON.stringify({ key: KEY, request_ready: true }));
  assert.equal(ws.sent[1], JSON.stringify({ speaker_id: 'u1', display_name: 'Alice' }));
  assert.deepEqual(Buffer.from(ws.sent[2]), client.encodeFrame('u1', 1, opus));
});

test('close() closes the underlying socket', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  stream.close();
  assert.equal(ws.closed, true);
});

test('a WS "error" event does not throw out of openStream/sendFrame and invokes onError', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const onErrorCalls = [];
  const stream = client.openStream('sess-1', {
    guildId: 'g1',
    onError: (e) => onErrorCalls.push(e),
  });
  const ws = FakeWebSocket.instances.at(-1);

  const originalError = console.error;
  console.error = () => {};
  let threw = false;
  try {
    ws._error(new Error('ECONNREFUSED'));
  } catch {
    threw = true;
  } finally {
    console.error = originalError;
  }
  assert.equal(threw, false);
  assert.equal(onErrorCalls.length, 1);
  assert.equal(onErrorCalls[0].message, 'ECONNREFUSED');

  // dead after error: sendFrame/sendControl must no-op, not throw
  assert.doesNotThrow(() => stream.sendFrame('u1', 1, Buffer.from([1])));
  assert.doesNotThrow(() => stream.sendControl({ speakerId: 'u1', displayName: 'Alice' }));
  assert.equal(ws.sent.length, 0);
});

test('a WS "close" event marks the stream dead so subsequent sends are dropped, not queued', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);

  ws._close();
  assert.doesNotThrow(() => stream.sendFrame('u1', 1, Buffer.from([1])));
  assert.equal(ws.sent.length, 0);
});

test('openStream works without an onError callback (optional param)', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);

  const originalError = console.error;
  console.error = () => {};
  try {
    assert.doesNotThrow(() => ws._error(new Error('boom')));
  } finally {
    console.error = originalError;
  }
});

test('endAudio sends the end-of-audio control frame after the audio', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  ws._open();
  stream.sendFrame('u1', 0, Buffer.from([1, 2, 3]));
  stream.endAudio();

  // Ordering is the whole point: the signal must be the LAST thing on the wire,
  // so the server can treat it as proof all audio has arrived.
  assert.equal(ws.sent.at(-1), JSON.stringify({ end_of_audio: true }));
});

test('endAudio is queued like any other frame if the socket is not open yet', () => {
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
  });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  stream.endAudio();
  ws._open();

  assert.equal(ws.sent.at(-1), JSON.stringify({ end_of_audio: true }));
});

for (const failure of ['auth', 'queued audio', 'live audio']) {
  test(`a send failure during ${failure} stops the stream and reports the loss once`, () => {
    const client = createMeetingClient({
      baseUrl: BASE,
      apiKey: KEY,
      WebSocketImpl: FakeWebSocket,
    });
    const errors = [];
    const stream = client.openStream('sess-1', { guildId: 'g1', onError: (e) => errors.push(e) });
    const ws = FakeWebSocket.instances.at(-1);
    const originalSend = ws.send.bind(ws);
    const error = new Error('send failed');
    ws.send = (data) => {
      if (failure === 'auth' || Buffer.isBuffer(data)) throw error;
      originalSend(data);
    };
    if (failure === 'queued audio') stream.sendFrame('1', 0, Buffer.from([1]));
    ws._open();
    if (failure === 'live audio') stream.sendFrame('1', 0, Buffer.from([1]));
    assert.deepEqual(errors, [error]);
    ws._error(error);
    assert.deepEqual(errors, [error]);
    stream.sendControl({ speakerId: '1', displayName: 'Alice' });
    assert.throws(() => stream.endAudio());
    assert.equal(ws.sent.length, failure === 'auth' ? 0 : 1);
  });
}

test('endAudio reports a closing socket before the close event arrives', () => {
  const client = createMeetingClient({ baseUrl: BASE, apiKey: KEY, WebSocketImpl: FakeWebSocket });
  const stream = client.openStream('sess-1', { guildId: 'g1' });
  const ws = FakeWebSocket.instances.at(-1);
  ws._open();
  ws.readyState = FakeWebSocket.CLOSING;
  assert.throws(() => stream.endAudio());
  assert.equal(ws.sent.length, 1);
});

test('closing before open discards queued audio even if the open callback runs later', () => {
  const client = createMeetingClient({ baseUrl: BASE, apiKey: KEY, WebSocketImpl: FakeWebSocket });
  const closed = [];
  const stream = client.openStream('sess-1', {
    guildId: 'g1',
    onClose: (info) => closed.push(info),
  });
  const ws = FakeWebSocket.instances.at(-1);
  stream.sendFrame('1', 0, Buffer.from([1]));
  stream.close();
  ws._open();
  assert.deepEqual(ws.sent, []);
  ws._close();
  assert.deepEqual(closed, [{ code: 'unknown', reason: '(none)' }]);
});

test('a quick stop waits for session registration before finalizing queued audio', async () => {
  let registered = false;
  const stops = [];
  const posts = [];
  const client = createMeetingClient({
    baseUrl: BASE,
    wsUrl: WS_BASE,
    apiKey: KEY,
    WebSocketImpl: FakeWebSocket,
    fetchImpl: async () => {
      stops.push(registered);
      return Response.json(registered ? { pdf_b64: 'cGRm' } : { detail: 'unknown session' }, {
        status: registered ? 200 : 404,
      });
    },
  });
  const surface = createMeetingSurface({
    meetingClient: client,
    makeRecorder: ({ sink }) => ({
      start: async () => sink.sendFrame('1', 0, Buffer.from('speech')),
      stop: async () => {},
    }),
    poster: async (result) => posts.push(result),
  });
  await surface.start({
    guildId: '1',
    textChannel: { id: '2' },
    voiceChannel: { id: '3' },
    save: false,
  });
  const stopping = surface.stop('1');
  await new Promise(setImmediate);
  const ws = FakeWebSocket.instances.at(-1);
  ws._open();
  await new Promise(setImmediate);
  assert.deepEqual(stops, []);
  assert.equal(JSON.parse(ws.sent[0]).request_ready, true);
  assert.ok(Buffer.isBuffer(ws.sent[1]));
  assert.deepEqual(JSON.parse(ws.sent[2]), { end_of_audio: true });
  registered = true;
  for (const receive of ws.listeners.message) receive({ data: 'session_ready' });
  assert.equal((await stopping).status, 'stopped');
  assert.deepEqual(stops, [true]);
  assert.equal(posts.length, 1);
});

test('stop proceeds on a legacy open stream and releases the wait on socket loss', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const client = createMeetingClient({ baseUrl: BASE, apiKey: KEY, WebSocketImpl: FakeWebSocket });
  const legacy = client.openStream('legacy', { guildId: '1' });
  FakeWebSocket.instances.at(-1)._open();
  const waiting = legacy.endAudio();
  t.mock.timers.tick(5000);
  await waiting;
  const lost = client.openStream('lost', { guildId: '1' });
  const interrupted = lost.endAudio();
  FakeWebSocket.instances.at(-1)._close();
  await assert.rejects(interrupted, MeetingUnavailable);
});
