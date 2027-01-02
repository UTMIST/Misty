import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  Client,
  Collection,
  MessageFlags,
  PermissionFlagsBits,
  PermissionsBitField,
  TextChannel,
} from 'discord.js';
import {
  makeMeetingLinkPoster,
  makeMeetingPosters,
  meetingRequestTransport,
} from '../src/adapters/discord/meetingPosts.js';
import { createMeetingDelivery, traceMeetingDelivery } from '../src/meeting/meetingDelivery.js';
import { createMeetingSurface } from '../src/meeting/meetingSurface.js';
import { createStopTracer, isRecordingEvent } from '../src/meeting/stopTrace.js';
import { runRecordAction } from '../src/adapters/discord/recording.js';
import { createRecordingProjection } from '../src/meeting/recordingProjection.js';
import { meetingRecordNotice } from '../src/messages/meeting.js';

function setup(overrides = {}) {
  const record = {
    meeting_id: '22300000-0000-4000-8000-000000000001',
    guild_id: '1',
    text_channel_id: '2',
    requester_discord_id: '4',
    google_document_id: 'google-id',
    doc_url: 'https://docs.google.com/document/d/google-id/edit',
    title: 'Team **sync** @everyone <@99>',
    started_at: '2026-10-22T18:00:00Z',
    audience_team_ids: ['team'],
    persistence_status: 'saved',
    delivery_status: 'pending',
    summary: 'PRIVATE SUMMARY',
    decisions: ['PRIVATE DECISION'],
    transcript: 'PRIVATE TRANSCRIPT',
    ...overrides,
  };
  const messages = new Map();
  const sends = [];
  const edits = [];
  const member = { id: 'bot' };
  const permissions = new PermissionsBitField([
    PermissionFlagsBits.ViewChannel,
    PermissionFlagsBits.ReadMessageHistory,
  ]);
  const channel = {
    id: '2',
    guildId: '1',
    guild: {
      members: {
        fetchMe: async (options) => {
          assert.deepEqual(options, { force: true });
          return member;
        },
      },
    },
    permissionsFor: (resolvedMember) => {
      assert.equal(resolvedMember, member);
      return permissions;
    },
    isTextBased: () => true,
    messages: {
      fetch: async (options) => {
        if (options.message) {
          if (messages.has(options.message)) return messages.get(options.message);
          throw Object.assign(new Error('unknown message'), { code: 10008 });
        }
        return { find: (predicate) => [...messages.values()].find(predicate) };
      },
    },
    send: async (payload) => {
      sends.push(payload);
      const message = {
        id: String(100 + sends.length),
        author: { id: 'bot' },
        content: payload.content,
        edit: async (updated) => {
          edits.push(updated);
          message.content = updated.content;
          return message;
        },
      };
      messages.set(message.id, message);
      return message;
    },
  };
  const destinations = [];
  const client = {
    user: { id: 'bot' },
    channels: {
      fetch: async (id, options) => {
        destinations.push({ id, options });
        return channel;
      },
    },
  };
  return { record, client, channel, messages, sends, edits, destinations, permissions };
}

test('the private start receipt and recovered post share the UTC capture reference', async () => {
  const f = setup({ started_at: '2026-10-23T01:59:59.999+02:00' });
  const rows = [];
  const tracer = () =>
    createStopTracer({
      config: {
        RECORDING_TRACE_ENABLED: 'true',
        TELEMETRY_ENV: 'staging',
        TELEMETRY_TRAFFIC: 'synthetic',
        OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: 'http://localhost:4318/v1/logs',
      },
      write: (line) => rows.push(JSON.parse(line)),
    });
  const meetingSurface = createMeetingSurface({
    genId: () => f.record.meeting_id,
    now: () => Date.parse(f.record.started_at),
    meetingClient: { openStream: () => ({}) },
    makeRecorder: () => ({ start: async () => {} }),
    beginTrace: tracer(),
  });
  const reply = await runRecordAction(
    {
      subcommand: 'start',
      guildId: '1',
      textChannel: f.channel,
      voiceChannel: { id: '3' },
      allowPublicReply: true,
    },
    { meetingSurface },
    { auth: 'public' },
  );
  const capture = rows.find((row) => row.event_name === 'capture.started');
  assert.equal(capture.ts, '2026-10-22T23:59:59.999Z');
  const reference = '2026-10-22-' + capture.trace_id.slice(-16);
  assert.ok(reply.ephemeral && reply.content.includes(reference));
  assert.ok(!reply.content.includes(capture.trace_id));
  assert.ok(!reply.publicContent.includes(reference));

  // The original session and tracer are gone. A lost receipt forces a second history scan.
  const records = {
    get: async () => f.record,
    list: async (status) =>
      status === 'pending' ? [{ ...f.record, delivery_traffic: 'synthetic' }] : [],
    update: async () => null,
  };
  for (let attempt = 0; attempt < 2; attempt++) {
    await createMeetingDelivery({
      records,
      post: makeMeetingLinkPoster(f.client),
      beginTrace: tracer(),
    }).poll();
  }
  assert.equal(f.sends.length, 1);
  assert.equal(f.edits.length, 0);
  assert.ok(f.sends[0].content.includes(reference));
  assert.ok(f.sends[0].content.endsWith(`Meeting ID: \`${f.record.meeting_id}\``));
  assert.ok(rows.every(isRecordingEvent));
  assert.ok(!JSON.stringify(rows).includes(f.record.meeting_id));
});

test('untrusted empty history cannot authorize a send in a channel or thread', async () => {
  for (const thread of [false, true]) {
    for (const missing of [
      PermissionFlagsBits.ReadMessageHistory,
      PermissionFlagsBits.ViewChannel,
      null,
    ]) {
      const f = setup();
      f.channel.isThread = () => thread;
      if (missing === null) f.channel.permissionsFor = () => null;
      else f.permissions.remove(missing);
      // Model Discord's successful [] response rather than a 50013 exception.
      // This must never be interpreted as proof that no notification exists.
      let historyReads = 0;
      f.channel.messages.fetch = async () => {
        historyReads++;
        return new Map();
      };
      await assert.rejects(() => makeMeetingLinkPoster(f.client)(f.record), /history access/);
      assert.equal(historyReads, 0);
      assert.equal(f.sends.length, 0);
      assert.equal(f.edits.length, 0);
    }
  }
});

test('lost receipt plus restart with denied history fails delivery, then recovers the original message', async () => {
  const f = setup();
  let catalogDown = true;
  const records = {
    get: async () => ({ ...f.record }),
    list: async (status) => (f.record.delivery_status === status ? [f.record] : []),
    update: async (_id, status, messageId) => {
      if (catalogDown) throw new Error('lost receipt');
      f.record.delivery_status = status;
      f.record.discord_message_id = messageId;
      return { ...f.record };
    },
  };
  await createMeetingDelivery({ records, post: makeMeetingLinkPoster(f.client) }).deliver(
    f.record.meeting_id,
  );
  assert.equal(f.sends.length, 1);
  assert.equal(f.record.discord_message_id, undefined);

  catalogDown = false;
  f.permissions.remove(PermissionFlagsBits.ReadMessageHistory);
  const fetchHistory = f.channel.messages.fetch;
  f.channel.messages.fetch = async (options) =>
    f.permissions.has(PermissionFlagsBits.ReadMessageHistory) ? fetchHistory(options) : new Map();
  // A fresh service has no remembered receipt; the fake sender intentionally
  // ignores nonce deduplication to model retry after Discord's nonce expires.
  const restarted = createMeetingDelivery({ records, post: makeMeetingLinkPoster(f.client) });
  await restarted.poll();
  assert.equal(f.record.delivery_status, 'failed');
  assert.equal(f.record.persistence_status, 'saved');
  assert.equal(f.sends.length, 1);
  assert.equal(f.edits.length, 0);

  f.permissions.add(PermissionFlagsBits.ReadMessageHistory);
  await restarted.poll();
  assert.equal(f.record.delivery_status, 'posted');
  assert.equal(f.record.discord_message_id, '101');
  assert.equal(f.sends.length, 1);
  assert.equal(f.edits.length, 0); // The original message still matches the saved record.
});

test('Discord startup wiring forwards the fresh send receipt to the delivery trace', async () => {
  const f = setup();
  const worker = createMeetingDelivery({
    records: { get: async () => f.record, update: async () => f.record },
    post: makeMeetingPosters(f.client).postMeetingLink,
  });
  const marks = [];
  await worker.deliver(f.record.meeting_id, { mark: (name) => marks.push(name) });
  assert.deepEqual(marks, ['link.send_acknowledged', 'link.acknowledged']);
});

test('restart recovers a notice buried behind a full channel history page', async () => {
  const f = setup();
  const post = makeMeetingLinkPoster(f.client);
  const original = await post(f.record);
  const newer = new Collection();
  for (let id = 201; id >= 102; id--) {
    newer.set(String(id), {
      id: String(id),
      author: { id: 'member' },
      createdTimestamp: Date.parse(f.record.started_at) + id,
    });
  }
  f.channel.messages.fetch = async ({ before }) => {
    if (!before) return newer;
    assert.equal(before, '102');
    return new Collection(f.messages);
  };
  const records = {
    list: async (status) => (status === 'pending' ? [f.record] : []),
    get: async () => f.record,
    update: async (_id, status, id) =>
      Object.assign(f.record, { delivery_status: status, discord_message_id: id }),
  };
  await createMeetingDelivery({ records, post }).poll();
  assert.equal(f.sends.length, 1);
  assert.equal(f.record.discord_message_id, original);
});

test('receipt recovery rechecks the catalog after the bot loses channel access', async () => {
  for (const removed of [false, true]) {
    const f = setup();
    const writes = [];
    const marks = [];
    const records = {
      get: async () => ({ ...f.record }),
      list: async () => [],
      update: async (_id, status, messageId) => {
        writes.push([status, messageId]);
        if (writes.length === 1) throw new Error('catalog unavailable before commit');
        Object.assign(f.record, { delivery_status: status, discord_message_id: messageId });
        return { ...f.record };
      },
    };
    const trace = { mark: (event) => marks.push(event) };
    const delivery = createMeetingDelivery({
      records,
      post: makeMeetingLinkPoster(f.client),
      beginTrace: () => trace,
    });
    assert.equal((await delivery.deliver(f.record.meeting_id, trace)).status, 'receipt_pending');
    f.permissions.remove(PermissionFlagsBits.ViewChannel);
    if (removed) {
      Object.assign(f.record, { persistence_status: 'removed', delivery_status: 'disabled' });
    }
    await delivery.poll();
    assert.deepEqual(writes, Array(removed ? 1 : 2).fill(['posted', '101']));
    assert.deepEqual(marks, [
      'link.send_acknowledged',
      'link.acknowledged',
      ...(removed ? ['save.unavailable', 'link.disabled'] : ['save.confirmed', 'link.posted']),
    ]);
    assert.equal(f.sends.length, 1);
    assert.equal(f.edits.length, 0);
    assert.equal(f.destinations.length, 1);
    assert.equal(delivery.hasPendingWork(), false);
  }
});

test('losing the response to a committed receipt keeps the Discord post across a restart', async () => {
  const f = setup();
  const updates = [];
  const records = {
    get: async () => ({ ...f.record }),
    list: async (status) => (f.record.delivery_status === status ? [f.record] : []),
    update: async (_id, status, messageId) => {
      updates.push(status);
      f.record.delivery_status = status;
      f.record.discord_message_id = messageId;
      if (status === 'posted') throw new Error('response lost after durable update');
      return { ...f.record };
    },
  };
  const post = makeMeetingLinkPoster(f.client);
  const delivery = createMeetingDelivery({ records, post });
  const result = await delivery.deliver(f.record.meeting_id);
  assert.deepEqual(updates, ['posted']);
  assert.equal(f.record.delivery_status, 'posted');
  assert.equal(meetingRecordNotice({ status: 'saved' }, f.record.meeting_id, result), null);
  assert.equal(delivery.hasPendingWork(), true);
  await delivery.poll();
  assert.equal(delivery.hasPendingWork(), false);
  await createMeetingDelivery({ records, post }).poll();
  assert.equal(f.sends.length, 1);
  assert.equal(f.edits.length, 0);
  assert.equal(f.record.discord_message_id, '101');
});

test('saved link identifies title/time/requester without leaking content or granting access', async () => {
  const f = setup();
  await makeMeetingLinkPoster(f.client)(f.record);
  assert.deepEqual(f.destinations, [{ id: '2', options: { force: true } }]);
  const payload = f.sends[0];
  assert.match(payload.content, /<@4>/);
  assert.match(payload.content, /Team \\\*\\\*sync\\\*\\\*/);
  assert.match(payload.content, /<t:1792692000:f>/);
  assert.match(payload.content, /minutes and the full transcript/);
  assert.ok(payload.content.includes(f.record.doc_url));
  assert.match(payload.content, /own Drive access/);
  assert.doesNotMatch(payload.content, /Support reference/);
  assert.doesNotMatch(payload.content, /PRIVATE/);
  assert.deepEqual(payload.allowedMentions, { parse: [], users: ['4'] });
  assert.equal(payload.flags, MessageFlags.SuppressEmbeds);
  assert.equal(payload.enforceNonce, true);
  assert.equal(payload.nonce.length, 25);
});

test('known receipt edits the original message without pinging the requester again', async () => {
  const f = setup();
  const post = makeMeetingLinkPoster(f.client);
  const id = await post(f.record);
  await post({ ...f.record, discord_message_id: id, title: 'Corrected title' });
  assert.equal(f.sends.length, 1);
  assert.equal(f.edits.length, 1);
  assert.deepEqual(f.edits[0].allowedMentions, { parse: [], users: [] });
});

test('an ambiguous Discord write stays eligible until history confirms its receipt', async () => {
  const f = setup();
  const writes = [];
  const records = {
    get: async () => ({ ...f.record }),
    list: async (status) => (status === f.record.delivery_status ? [f.record] : []),
    update: async (_id, status, messageId) => {
      writes.push(status);
      return Object.assign(f.record, { delivery_status: status, discord_message_id: messageId });
    },
  };
  const projection = createRecordingProjection();
  let time = 0;
  const trace = {
    mark: (event_name) =>
      projection.observe({
        event_name,
        span_id: '1234567890123456',
        ts: new Date(time++).toISOString(),
      }),
  };
  trace.mark('record.saved_requested');
  trace.mark('capture.started');
  const makeWorker = () =>
    createMeetingDelivery({
      records,
      post: makeMeetingLinkPoster(f.client),
      beginTrace: () => trace,
    });
  const send = f.channel.send;
  f.channel.send = async () => {
    throw Object.assign(new Error('denied'), { status: 403 });
  };
  const worker = makeWorker();
  const denied = await worker.deliver(f.record.meeting_id, trace);
  traceMeetingDelivery(trace, denied);
  assert.equal(f.messages.size, 0);
  assert.equal(projection.report().outcome, 'observed_error');
  assert.match(
    meetingRecordNotice(f.record, f.record.meeting_id, denied),
    /could not be delivered/,
  );

  f.channel.send = async (payload) => {
    await send(payload);
    throw new Error('response lost after Discord accepted');
  };
  const uncertain = await worker.deliver(f.record.meeting_id, trace);
  traceMeetingDelivery(trace, uncertain);
  assert.equal(f.messages.size, 1);
  assert.deepEqual(writes, ['failed', 'pending']);
  assert.equal(projection.report().link, 'link.uncertain');
  assert.equal(projection.report().outcome, 'unconfirmed');
  assert.match(meetingRecordNotice(f.record, f.record.meeting_id, uncertain), /unconfirmed/);
  assert.equal(worker.hasPendingWork(), true);

  const restarted = makeWorker();
  await restarted.poll();
  assert.equal(f.record.discord_message_id, '101');
  assert.equal(f.messages.size, 1);
  assert.equal(f.edits.length, 0);
  assert.equal(f.record.delivery_status, 'posted');
  assert.equal(projection.report().link, 'link.posted');
  trace.mark('link.uncertain');
  assert.equal(projection.report().link, 'link.posted');
});

test('a timeout or server error can leave a fresh send unconfirmed without a catalog write', async () => {
  for (const status of [408, 503]) {
    const f = setup();
    const writes = [];
    f.channel.send = async () => {
      throw Object.assign(new Error('ambiguous'), { status });
    };
    const worker = createMeetingDelivery({
      records: { get: async () => f.record, update: async (...args) => writes.push(args) },
      post: makeMeetingLinkPoster(f.client),
    });
    assert.equal((await worker.deliver(f.record.meeting_id)).status, 'uncertain');
    assert.equal(worker.hasPendingWork(), true);
    assert.deepEqual(writes, []);
    assert.equal(f.record.delivery_status, 'pending');
  }
});

test('history confirms a canonical link even when its notice metadata still needs a retry', async () => {
  const f = setup();
  const post = makeMeetingLinkPoster(f.client);
  const id = await post(f.record);
  f.record.title = 'Updated title';
  const original = f.messages.get(id);
  original.edit = async () => {
    throw Object.assign(new Error('denied'), { status: 403 });
  };
  const marks = [];
  const trace = { mark: (name) => marks.push(name) };
  const worker = createMeetingDelivery({
    records: {
      get: async () => ({ ...f.record }),
      list: async () => [],
      update: async (_id, status, messageId) =>
        Object.assign(f.record, {
          delivery_status: status,
          discord_message_id: messageId,
        }),
    },
    post,
    beginTrace: () => trace,
  });
  const result = await worker.deliver(f.record.meeting_id, trace);
  traceMeetingDelivery(trace, result);
  assert.deepEqual(marks, ['link.acknowledged', 'save.confirmed']);
  assert.equal(meetingRecordNotice(f.record, f.record.meeting_id, result), null);
  assert.equal(worker.hasPendingWork(), true);
  assert.equal(f.record.discord_message_id, id);
  original.edit = async (payload) => {
    original.content = payload.content;
    return original;
  };
  await worker.poll();
  assert.match(original.content, /Updated title/);
  assert.equal(f.record.delivery_status, 'posted');
  assert.equal(f.record.discord_message_id, id);
  assert.equal(f.messages.size, 1);

  original.content = original.content.replace(f.record.doc_url, 'https://example.invalid');
  original.edit = async () => {
    throw Object.assign(new Error('denied'), { status: 403 });
  };
  await assert.rejects(() => post(f.record), /denied/);
});

test('deleted notification can be replaced, but a forbidden fetch never becomes another send', async () => {
  const f = setup({ discord_message_id: 'deleted' });
  await makeMeetingLinkPoster(f.client)(f.record);
  assert.equal(f.sends.length, 1);
  f.channel.messages.fetch = async () => {
    throw Object.assign(new Error('forbidden'), { code: 50013 });
  };
  await assert.rejects(() => makeMeetingLinkPoster(f.client)(f.record));
  assert.equal(f.sends.length, 1);
});

test('private thread is fetched by exact ID; parent/wrong guild/unavailable channels fail closed', async () => {
  const f = setup();
  f.channel.parentId = 'broader-parent';
  f.channel.isThread = () => true;
  await makeMeetingLinkPoster(f.client)(f.record);
  for (const changes of [{ id: 'broader-parent' }, { guildId: 'other' }, { messages: null }]) {
    const other = setup();
    Object.assign(other.channel, changes);
    await assert.rejects(() => makeMeetingLinkPoster(other.client)(other.record));
    assert.equal(other.sends.length, 0);
  }
});

test('unsafe URL and incomplete/removed/disabled records never send', async () => {
  for (const overrides of [
    { doc_url: 'https://attacker.test' },
    { doc_url: 'https://docs.google.com/document/d/another/edit' },
    { persistence_status: 'shared' },
    { delivery_status: 'disabled' },
    { removed_at: 'now' },
  ]) {
    const f = setup(overrides);
    await assert.rejects(() => makeMeetingLinkPoster(f.client)(f.record));
    assert.equal(f.destinations.length, 0);
    assert.equal(f.sends.length, 0);
  }
});

test('admin-only and missing requester/title/time use explicit safe fallbacks', async () => {
  const f = setup({
    audience_team_ids: [],
    requester_discord_id: null,
    title: null,
    started_at: null,
  });
  await makeMeetingLinkPoster(f.client)(f.record);
  assert.match(f.sends[0].content, /admin-only/);
  assert.match(f.sends[0].content, /\*\*Meeting\*\*/);
  assert.doesNotMatch(f.sends[0].content, /<@|<t:/);
});

test('the SDK leaves an accepted link unconfirmed until history confirms the message', async () => {
  const f = setup();
  let sends = 0;
  const makeRequest = async (_url, request) => {
    sends++;
    if (sends > 1) return Response.json({ code: 50013 }, { status: 403 });
    const payload = JSON.parse(request.body);
    assert.equal(payload.enforce_nonce, true);
    f.messages.set('101', { id: '101', author: f.client.user, content: payload.content });
    throw Object.assign(new Error('lost acknowledgement'), { code: 'ECONNRESET' });
  };
  const sdk = new Client({
    intents: [],
    rest: { makeRequest: meetingRequestTransport(makeRequest) },
  });
  sdk.rest.setToken('offline-test');
  try {
    const channel = new TextChannel(null, { id: f.channel.id, type: 0 }, sdk);
    f.channel.send = channel.send.bind(channel);
    const post = makeMeetingLinkPoster(f.client);
    assert.equal(await post(f.record), null);
    assert.equal(await post(f.record), '101');
    assert.equal(sends, 1);
  } finally {
    await sdk.destroy();
  }
});

for (const operation of ['send', 'edit']) {
  test(`a partial Discord ${operation} receipt leaves the link eligible for history recovery`, async () => {
    const f = setup();
    const post = makeMeetingLinkPoster(f.client);
    const send = f.channel.send;
    if (operation === 'edit') {
      const message = await send({ content: `Old notice\nMeeting ID: \`${f.record.meeting_id}\`` });
      f.record.discord_message_id = message.id;
      message.edit = async (payload) => {
        message.content = payload.content;
        return { id: message.id };
      };
    } else {
      f.channel.send = async (payload) => ({ id: (await send(payload)).id });
    }
    const writes = [];
    const worker = createMeetingDelivery({
      records: {
        get: async () => f.record,
        update: async (_id, status, id) => {
          writes.push([status, id]);
          return f.record;
        },
      },
      post,
    });
    assert.equal((await worker.deliver(f.record.meeting_id)).status, 'uncertain');
    assert.deepEqual(writes, []);
    assert.equal((await worker.deliver(f.record.meeting_id)).status, 'posted');
    assert.deepEqual(writes, [['posted', '101']]);
    assert.equal(f.sends.length, 1);
  });
}
