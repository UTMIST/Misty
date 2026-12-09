import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSubtitles } from '../src/meeting/subtitles.js';
import { createMeetingSurface } from '../src/meeting/meetingSurface.js';
import { makeSubtitleAdapter } from '../src/adapters/discord/subtitles.js';

const settle = async () => {
  for (let i = 0; i < 30; i++) await Promise.resolve();
};

function clock() {
  let now = 0;
  let next = 0;
  const timers = new Map();
  return {
    setTimer(fn, ms) {
      const id = ++next;
      timers.set(id, { fn, at: now + ms });
      return id;
    },
    clearTimer(id) {
      timers.delete(id);
    },
    async advance(ms) {
      now += ms;
      for (const [id, t] of [...timers]) {
        if (t.at <= now) {
          timers.delete(id);
          t.fn();
        }
      }
      await settle();
    },
    size: () => timers.size,
    now: () => now,
  };
}

function harness(overrides = {}) {
  const timer = clock();
  const sent = [];
  const archived = [];
  const notices = [];
  const timings = [];
  const thread = { id: 'thread-1' };
  const adapter = {
    createThread: async () => thread,
    send: async (target, content) => sent.push({ target, content }),
    archive: async (target) => archived.push(target),
    ...overrides,
  };
  const captions = createSubtitles({
    sessionId: 's1',
    channel: {},
    adapter,
    notify: async (notice) => notices.push(notice),
    monotonic: timer.now,
    logLatency: (record) => timings.push(record),
    ...timer,
  });
  const emit = (sequence, text, start_ms = 0) =>
    captions.event({
      type: 'subtitles.chunk',
      session_id: 's1',
      sequence,
      speaker_id: 'u1',
      display_name: 'Alice',
      start_ms,
      text,
    });
  const ready = async () => {
    captions.activate();
    captions.event({ type: 'session.ready', session_id: 's1', subtitle_events: true });
    await settle();
  };
  const complete = (last_sequence) =>
    captions.event({
      type: 'subtitles.complete',
      session_id: 's1',
      last_sequence,
      status: 'complete',
    });
  return { ...timer, captions, sent, archived, notices, timings, thread, emit, ready, complete };
}

test('first chunk sends immediately; later chunks batch and sort before archiving', async () => {
  const f = harness();
  await f.ready();
  f.emit(1, 'first speech', 0);
  await settle();
  assert.equal(f.sent.length, 1);
  assert.match(f.sent[0].content, /first speech/);
  f.emit(2, 'later speech', 12000);
  await f.advance(1000);
  f.emit(3, 'earlier speech', 10000);
  await f.advance(999);
  assert.equal(f.sent.length, 1);
  await f.advance(1);
  assert.match(f.sent[1].content, /earlier speech[\s\S]*later speech/);
  f.emit(4, 'tail', 13000);
  f.complete(4);
  await f.captions.finish();
  assert.match(f.sent.at(-2).content, /tail/);
  assert.match(f.sent.at(-1).content, /ended/i);
  assert.deepEqual(f.archived, [f.thread]);
  assert.equal(f.size(), 0);
  f.captions.connectionLost(); // normal socket close after successful finalization
  await settle();
  assert.equal(f.notices.length, 0);
});

test('early first chunk sends when setup finishes while other queued chunks retain batching', async () => {
  let release;
  const f = harness({
    createThread: () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  });
  f.captions.activate();
  f.emit(1, 'first finalized speech', 12000);
  f.emit(2, 'earlier speech finalized later', 10000);
  f.captions.event({ type: 'session.ready', session_id: 's1', subtitle_events: true });
  await settle();
  assert.equal(f.sent.length, 0);
  release(f.thread);
  await settle();
  assert.equal(f.sent.length, 1);
  assert.match(f.sent[0].content, /first finalized speech/);
  assert.doesNotMatch(f.sent[0].content, /earlier speech finalized later/);
  await f.advance(1999);
  assert.equal(f.sent.length, 1);
  await f.advance(1);
  assert.equal(f.sent.length, 2);
  assert.match(f.sent[1].content, /earlier speech finalized later/);
  f.complete(2);
  await f.captions.finish();
});

// TEMP_SUBTITLE_LATENCY: remove this diagnostic test with the measurement stubs.
test('temporary timing logs measure receipt through successful delivery without caption content', async () => {
  let release;
  const f = harness({
    send: () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  });
  await f.ready();
  await f.advance(1000);
  f.emit(1, 'private caption content');
  await settle();
  assert.equal(
    f.timings.some((e) => e.event === 'first_chunk_sent'),
    false,
  );
  await f.advance(250);
  assert.equal(typeof release, 'function');
  release();
  await settle();
  const delivered = f.timings.filter((e) => e.event === 'first_chunk_sent');
  assert.equal(delivered.length, 1);
  assert.equal(delivered[0].session_id, 's1');
  assert.equal(delivered[0].elapsed_ms, 1250);
  assert.equal(delivered[0].received_to_send_ms, 250);
  assert.equal(delivered[0].discord_send_ms, 250);
  assert.doesNotMatch(JSON.stringify(f.timings), /private caption content/);
  f.captions.cancel();
});

test('duplicates and other sessions are ignored; sequence gaps mark subtitles incomplete', async () => {
  const f = harness();
  await f.ready();
  f.emit(1, 'once');
  f.emit(1, 'duplicate');
  f.captions.event({ type: 'subtitles.chunk', session_id: 'other', sequence: 2, text: 'leak' });
  f.emit(3, 'gap');
  await f.captions.finish();
  const content = f.sent.map((e) => e.content).join('\n');
  assert.match(content, /once/);
  assert.doesNotMatch(content, /duplicate|leak|gap/);
  assert.match(content, /incomplete/i);
  assert.equal(f.notices.length, 1);
});

test('incomplete completion, missing tail and socket loss each notify exactly once', async () => {
  for (const reason of ['provider', 'missing-tail', 'socket-loss']) {
    const f = harness();
    await f.ready();
    if (reason === 'socket-loss') {
      f.captions.connectionLost();
      f.captions.connectionLost();
    } else {
      f.captions.event({
        type: 'subtitles.complete',
        session_id: 's1',
        last_sequence: reason === 'missing-tail' ? 1 : 0,
        status: reason === 'provider' ? 'incomplete' : 'complete',
      });
    }
    await f.captions.finish();
    assert.equal(f.notices.length, 1, reason);
    assert.match(f.sent.at(-1).content, /incomplete/);
    assert.deepEqual(f.archived, [f.thread]);
  }
});

test('oversized Unicode chunks fit Discord messages without splitting surrogate pairs', async () => {
  const f = harness();
  await f.ready();
  f.emit(1, '😀'.repeat(2100) + ' @everyone **hello**');
  f.complete(1);
  await f.captions.finish();
  assert.ok(f.sent.length >= 4);
  for (const { content } of f.sent) {
    assert.ok(content.length <= 2000);
    assert.ok(content.isWellFormed());
  }
  assert.match(f.sent.map((e) => e.content).join(''), /\\\*\\\*hello\\\*\\\*/);
});

test('thread setup failure and unsupported service each notify only once', async () => {
  const f = harness({
    createThread: async () => {
      throw new Error('missing permission');
    },
  });
  await f.ready();
  f.emit(1, 'ignored');
  await f.captions.finish();
  assert.equal(f.notices.length, 1);
  assert.equal(f.sent.length, 0);
  const oldService = harness();
  oldService.captions.activate();
  await oldService.advance(5000);
  await oldService.captions.finish();
  assert.equal(oldService.notices.length, 1);
  assert.equal(oldService.archived.length, 0);
});

test('queue overflow disables captions while a slow Discord send is pending', async () => {
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const f = harness({ send: async () => gate });
  await f.ready();
  f.emit(1, 'first');
  await f.advance(2000);
  f.emit(2, 'x'.repeat(256 * 1024));
  await settle();
  assert.equal(f.notices.length, 1);
  release();
  await f.captions.finish();
  assert.deepEqual(f.archived, [f.thread]);
});

test('a stalled Discord request cannot extend finish beyond its thirty-second deadline', async () => {
  const f = harness({ send: async () => new Promise(() => {}) });
  await f.ready();
  f.emit(1, 'received');
  await f.advance(2000);
  let finished = false;
  f.captions.finish().then(() => {
    finished = true;
  });
  await settle();
  await f.advance(30000);
  assert.equal(finished, true);
});

test('transport loss after terminal completion preserves the successful Discord drain', async () => {
  const f = harness();
  await f.ready();
  f.emit(1, 'last words');
  f.complete(1);
  await f.captions.connectionLost();
  assert.equal(f.sent.at(-1).content, 'Subtitles ended.');
  assert.equal(f.notices.length, 0);
  assert.deepEqual(f.archived, [f.thread]);
});

test('a failed report closes subtitle history immediately without waiting for completion', async () => {
  const timer = clock();
  const archived = [];
  const surface = createMeetingSurface({
    ...timer,
    subtitleAdapter: {
      createThread: async () => 'thread',
      send: async () => {},
      archive: async (thread) => archived.push(thread),
    },
    meetingClient: {
      openStream(sessionId, opts) {
        queueMicrotask(() =>
          opts.onEvent({ type: 'session.ready', session_id: sessionId, subtitle_events: true }),
        );
        return { endAudio() {}, close() {} };
      },
      stop: async () => {
        throw new Error('report unavailable');
      },
    },
    makeRecorder: () => ({ async start() {}, async stop() {} }),
    poster: async () => {},
  });
  await surface.start({ guildId: 'g1', voiceChannel: { id: 'v1' }, save: false, textChannel: {} });
  let result;
  surface.stop('g1').then((value) => {
    result = value;
  });
  await settle();
  assert.deepEqual(archived, ['thread']);
  assert.equal(result?.status, 'error');
});

test('Discord adapter creates a sibling thread and suppresses mentions on every send', async () => {
  const messages = [];
  const edits = [];
  const order = [];
  let options;
  let archives = 0;
  const thread = {
    send: async (payload) => messages.push(payload),
    setArchived: async () => {
      order.push('archive');
      archives++;
    },
  };
  const parent = {
    send: async (payload) => {
      messages.push(payload);
      return {
        edit: async (payload) => {
          order.push('edit');
          edits.push(payload);
        },
        startThread: async (opts) => {
          options = opts;
          return thread;
        },
      };
    },
  };
  const launchThread = {
    isThread: () => true,
    parent,
    setArchived: () => {
      throw new Error('must not archive launch thread');
    },
  };
  const adapter = makeSubtitleAdapter();
  const result = await adapter.createThread({
    channel: launchThread,
    name: 'Planning',
    startedAt: 0,
  });
  assert.equal(result, thread);
  assert.match(options.name, /Subtitles.*Planning/);
  await adapter.send(result, '@everyone hello');
  await adapter.archive(result);
  assert.equal(archives, 1);
  assert.deepEqual(order, ['archive', 'edit']);
  assert.match(edits[0].content, /live subtitles.*archived/i);
  assert.deepEqual(edits[0].allowedMentions, { parse: [] });
  assert.ok(messages.every((m) => m.allowedMentions.parse.length === 0));
});

test('archiving one subtitle thread updates only its own starter', async () => {
  const edits = [];
  const adapter = makeSubtitleAdapter();
  let id = 0;
  const channel = {
    async send() {
      const ownId = ++id;
      return {
        async startThread() {
          return { id: ownId, async setArchived() {} };
        },
        async edit(payload) {
          edits.push([ownId, payload.content]);
        },
      };
    },
  };
  const first = await adapter.createThread({ channel, startedAt: 0 });
  const second = await adapter.createThread({ channel, startedAt: 0 });
  await adapter.archive(first);
  assert.deepEqual(
    edits.map(([starterId]) => starterId),
    [1],
  );
  await adapter.archive(second);
  assert.deepEqual(
    edits.map(([starterId]) => starterId),
    [1, 2],
  );
});

test('failed thread archive does not label its starter archived', async () => {
  let edited = false;
  const adapter = makeSubtitleAdapter();
  const thread = await adapter.createThread({
    channel: {
      async send() {
        return {
          async startThread() {
            return {
              async setArchived() {
                throw new Error('missing permission');
              },
            };
          },
          async edit() {
            edited = true;
          },
        };
      },
    },
    startedAt: 0,
  });
  await assert.rejects(() => adapter.archive(thread), /missing permission/);
  assert.equal(edited, false);
});

test('recording status exposes a subtitle link only after setup and until subtitles stop', async () => {
  let options;
  let release;
  const setup = new Promise((resolve) => {
    release = resolve;
  });
  const surface = createMeetingSurface({
    ...clock(),
    genId: () => 's1',
    subtitleAdapter: {
      createThread: () => setup,
      async send() {},
      async archive() {},
    },
    meetingClient: {
      openStream(sessionId, opts) {
        options = opts;
        queueMicrotask(() => opts.onEvent({ type: 'session.ready', session_id: sessionId }));
        return { close() {}, endAudio() {} };
      },
      async stop() {
        return { pdf_b64: 'fake' };
      },
    },
    makeRecorder: () => ({ async start() {}, async stop() {} }),
    async poster() {},
  });
  await surface.start({ guildId: 'g1', voiceChannel: { id: 'v1' }, save: false, textChannel: {} });
  assert.equal(surface.status('g1').subtitleThreadId, null);
  release({ id: 'sub1' });
  await settle();
  assert.equal(surface.status('g1').subtitleThreadId, 'sub1');
  options.onEvent({ type: 'subtitles.error', session_id: 's1', code: 'queue_overflow' });
  assert.equal(surface.status('g1').status, 'recording');
  assert.equal(surface.status('g1').subtitleThreadId, null);
  await surface.stop('g1');
});

test('different servers and successive sessions keep tail captions and archives isolated', async () => {
  const sockets = new Map();
  const sent = [];
  const archived = [];
  let id = 0;
  const surface = createMeetingSurface({
    genId: () => `s${++id}`,
    subtitleAdapter: {
      createThread: async ({ channel }) => channel,
      send: async (channel, text) => sent.push([channel, text]),
      archive: async (channel) => archived.push(channel),
    },
    meetingClient: {
      openStream(sessionId, opts) {
        sockets.set(sessionId, opts);
        queueMicrotask(() =>
          opts.onEvent({ type: 'session.ready', session_id: sessionId, subtitle_events: true }),
        );
        return { close() {}, endAudio() {} };
      },
      async stop(sessionId) {
        // Start a new session while the old session has left the server map.
        if (sessionId === 's1')
          await surface.start({
            guildId: 'g1',
            voiceChannel: { id: 'v1' },
            save: false,
            textChannel: 'next',
          });
        sockets.get(sessionId).onEvent({
          type: 'subtitles.chunk',
          session_id: sessionId,
          sequence: 1,
          speaker_id: 'u1',
          display_name: 'Alice',
          start_ms: 0,
          text: sessionId,
        });
        sockets.get(sessionId).onEvent({
          type: 'subtitles.complete',
          session_id: sessionId,
          last_sequence: 1,
          status: 'complete',
        });
        return { pdf_b64: 'fake' };
      },
    },
    makeRecorder: () => ({ async start() {}, async stop() {} }),
    poster: async () => {},
  });
  await surface.start({
    guildId: 'g1',
    voiceChannel: { id: 'v1' },
    save: false,
    textChannel: 'first',
  });
  await surface.start({
    guildId: 'g2',
    voiceChannel: { id: 'v2' },
    save: false,
    textChannel: 'other',
  });
  await surface.stop('g1');
  await surface.stop('g2');
  await surface.stop('g1');
  assert.deepEqual(archived, ['first', 'other', 'next']);
  assert.ok(sent.some(([channel, text]) => channel === 'first' && text.includes('s1')));
  assert.ok(sent.some(([channel, text]) => channel === 'other' && text.includes('s2')));
  assert.ok(sent.some(([channel, text]) => channel === 'next' && text.includes('s3')));
});

test('subtitles:false skips subscription and thread creation while still posting the PDF', async () => {
  let options;
  let posted = false;
  const surface = createMeetingSurface({
    subtitleAdapter: {
      createThread: () => {
        throw new Error('must not create thread');
      },
    },
    meetingClient: {
      openStream(_id, opts) {
        options = opts;
        return { close() {}, endAudio() {} };
      },
      async stop() {
        return { pdf_b64: 'pdf' };
      },
    },
    makeRecorder: () => ({ async start() {}, async stop() {} }),
    poster: async () => {
      posted = true;
      return { status: 'posted' };
    },
  });
  await surface.start({ guildId: 'g1', voiceChannel: { id: 'v1' }, save: false, subtitles: false });
  assert.equal(options.subtitles, false);
  assert.equal(surface.status('g1').subtitleThreadId, undefined);
  assert.deepEqual(await surface.stop('g1'), { status: 'stopped' });
  assert.equal(posted, true);
});
