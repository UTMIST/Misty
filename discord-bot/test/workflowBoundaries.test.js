import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { mock, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { handleDirectMessage, handleMention } from '../src/adapters/discord/mentions.js';
import {
  createVerificationClient,
  VerificationUnavailable,
  RateLimited,
} from '../src/clients/verificationClient.js';
import { createMeetingRecordClient } from '../src/clients/meetingRecordClient.js';
import { createDocClient, DocUnavailable } from '../src/clients/docClient.js';
import { createDirectoryClient, DirectoryUnavailable } from '../src/clients/directoryClient.js';
import { createLlmClient } from '../src/clients/llmClient.js';
import { createHelperActions, combineHelperActions } from '../src/helperActions.js';
import { prepareHelperReply } from '../src/helperFlow.js';
import { createHelperService } from '../src/services/helperService.js';
import { traceHeaders } from '../src/telemetry.js';
import { OUTCOME } from '../src/toolExecutor.js';

async function actionDelivery() {
  const sent = [];
  const action = { userId: '2', check: async () => {} };
  const message = {
    id: '1',
    author: { id: action.userId },
    content: 'fixture',
    channel: {
      messages: { fetch: async () => [message] },
      sendTyping: async () => {},
      send: async (part) => sent.push(part),
    },
  };
  const helperActions = createHelperActions();
  const ctx = {
    helperActions,
    directory: { getPersonByDiscordId: async () => ({ id: '3', active: true }) },
    helperRequestLimiter: { tryConsume: () => ({ allowed: true }) },
    helperToolsEnabled: true,
    helperService: { prepare: async () => ({ messages: [{ role: 'user', content: 'fixture' }] }) },
    toolExecutor: { run: async () => ({ outcome: OUTCOME.ACTION, action }) },
  };
  await handleDirectMessage(message, { appContext: ctx, botId: 'bot' });
  assert.ok(sent[0].components.length);
  for (let i = 1; i < 8; i++) helperActions.add(action);
  await handleDirectMessage(message, { appContext: ctx, botId: 'bot' });
  assert.match(sent[1].content, /Too many pending actions/);
  const privateReplies = [];
  message.author.createDM = async () => ({
    send: async (part) => privateReplies.push(part.content),
  });
  ctx.helperActions = createHelperActions();
  const batch = combineHelperActions([
    {
      ...action,
      execute: async () => {
        throw Error('fixture failure');
      },
    },
    { ...action, execute: async () => assert.fail('unattempted action executed') },
  ]);
  ctx.toolExecutor.run = async () => ({ outcome: OUTCOME.ACTION, action: batch });
  await handleDirectMessage(message, { appContext: ctx, botId: 'bot' });
  assert.ok(privateReplies.some((text) => text.includes('Action 1 could not be completed')));

  for (const name of ['AbortError', 'TimeoutError', null]) {
    const read = {
      ...action,
      execute: async () => {
        if (name) throw new DOMException('read interrupted', name);
        return { content: 'read completed' };
      },
    };
    for (const proposal of [read, combineHelperActions([read, read])]) {
      ctx.toolExecutor.run = async () => ({ outcome: OUTCOME.ACTION, action: proposal });
      await handleDirectMessage(message, { appContext: ctx, botId: 'bot' });
    }
  }
  assert.ok(privateReplies.includes('read completed'));
}

async function historyOutcomes() {
  const ctx = {
    directory: { getPersonByDiscordId: async () => ({ id: '3', active: true }) },
    helperRequestLimiter: { tryConsume: () => ({ allowed: true }) },
    helperService: { answer: async () => ({ content: 'completed' }) },
  };
  for (const handler of [handleDirectMessage, handleMention]) {
    for (const errorName of ['TimeoutError', 'AbortError', null]) {
      const replies = [];
      const message = {
        id: '1',
        author: { id: '2' },
        content: '<@bot> question',
        reply: async (part) => replies.push(part),
        channel: {
          isThread: () => true,
          messages: {
            fetch: async () => {
              if (errorName) throw new DOMException('history unavailable', errorName);
              return [message];
            },
          },
          sendTyping: async () => {},
          send: async (part) => replies.push(part),
        },
      };
      await handler(message, { appContext: ctx, botId: 'bot' });
      assert.equal(replies.length, 1);
      if (!errorName) assert.equal(replies[0], 'completed');
    }
  }
}

async function helperReadBodies() {
  const bodies = ['{"results":', '{"results":null}', '{"results":[]}', '{', '{"id":"3"}'];
  const options = {
    baseUrl: 'http://fixture.invalid',
    apiKey: 'fixture',
    fetchImpl: async () => new Response(bodies.shift()),
  };
  const docs = createDocClient(options);
  const directory = createDirectoryClient(options);
  const search = { onBehalfOf: '3', query: 'fixture' };
  await assert.rejects(docs.searchDocs(search), DocUnavailable);
  await assert.rejects(docs.searchDocs(search), DocUnavailable);
  assert.deepEqual(await docs.searchDocs(search), []);
  await assert.rejects(directory.getPersonByDiscordId('2'), DirectoryUnavailable);
  assert.deepEqual(await directory.getPersonByDiscordId('2'), { id: '3' });

  let reading;
  const started = new Promise((resolve) => (reading = resolve));
  const ctl = new AbortController();
  const client = createDocClient({
    ...options,
    fetchImpl: async () =>
      new Response(
        new ReadableStream({
          pull(controller) {
            controller.enqueue(new TextEncoder().encode('{"results":'));
            reading();
            return new Promise((_, reject) => {
              ctl.signal.addEventListener('abort', () => reject(ctl.signal.reason), { once: true });
            });
          },
        }),
      ),
  });
  const interrupted = client.searchDocs(search, { signal: ctl.signal });
  await started;
  ctl.abort();
  await assert.rejects(interrupted, DocUnavailable);
  bodies.push('{"results":[]}');
  assert.deepEqual(await docs.searchDocs(search), []);
}

async function modelCalls() {
  let calls = 0;
  let preparationContext;
  const directory = {
    listTeams: async () => {
      preparationContext = traceHeaders().traceparent;
      return [];
    },
    listMemberships: async () => [],
  };
  const llmClient = {
    chat: async () => {
      calls++;
      assert.ok(traceHeaders().traceparent);
      return { content: 'ok' };
    },
  };
  const ctx = { helperService: createHelperService({ directory, llmClient }) };
  const person = { person: { id: '1', display_name: 'test' } };
  const reply = await prepareHelperReply(
    ctx,
    [{ role: 'user', text: 'question', authorId: '1' }],
    person,
    { kind: 'person' },
  );
  assert.equal(reply.content, 'ok');
  await prepareHelperReply(ctx, [], person, { kind: 'person' });
  assert.equal(calls, 1);
  assert.equal(preparationContext, undefined, 'model timing began during directory preparation');
}

async function recordBody() {
  mock.timers.enable({ apis: ['setTimeout'] });
  let reading;
  const bodyStarted = new Promise((resolve) => {
    reading = resolve;
  });
  const client = createMeetingRecordClient({
    baseUrl: 'http://fixture.invalid',
    apiKey: 'fixture',
    fetchImpl: async (_url, { signal }) => ({
      ok: true,
      status: 200,
      json: () =>
        new Promise((_resolve, reject) => {
          signal.addEventListener('abort', () => reject(signal.reason), { once: true });
          reading();
        }),
    }),
  });
  try {
    const result = client.get('fixture');
    await bodyStarted;
    mock.timers.tick(10000);
    await assert.rejects(result, /timed out/);
  } finally {
    mock.timers.reset();
  }
}

async function stalledSocket() {
  let requestClosed;
  const closed = new Promise((resolve) => {
    requestClosed = resolve;
  });
  const retryRecord = {
    meeting_id: 'retry',
    persistence_status: 'saved',
    delivery_status: 'pending',
  };
  const server = createServer((req, res) => {
    if (req.url.endsWith('/retry')) return res.end(JSON.stringify(retryRecord));
    res.once('close', requestClosed);
    res.write('{"ready":');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const client = createMeetingRecordClient({
    baseUrl: 'http://127.0.0.1:' + server.address().port,
    apiKey: 'fixture',
    timeoutMs: 300,
    fetchImpl: (url, options) => fetch(url, { ...options, signal: undefined }),
  });
  try {
    await assert.rejects(client.get('stall'), /timed out/);
    await closed;
    assert.deepEqual(await client.get('retry'), retryRecord);
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

async function unreadErrors() {
  const closed = [];
  const server = createServer((req, res) => {
    closed.push(once(res, 'close'));
    res.writeHead(req.url.endsWith('/missing') ? 404 : 503);
    res.write('unfinished');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const client = createMeetingRecordClient({
    baseUrl: 'http://127.0.0.1:' + server.address().port,
    apiKey: 'fixture',
  });
  try {
    assert.equal(await client.get('missing'), null);
    await assert.rejects(client.get('unavailable'), /unavailable/);
    await Promise.all(closed);
    assert.equal(closed.length, 2);
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

async function verificationBodies() {
  let count = 0;
  const closed = [];
  const server = createServer((req, res) => {
    count++;
    if (count === 3) return res.end('{"verified":true}');
    res.writeHead(count === 1 ? 200 : 429);
    closed.push(once(res, 'close'));
    res.write('{');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const client = createVerificationClient({
    baseUrl: 'http://127.0.0.1:' + server.address().port,
    apiKey: 'fixture',
    timeoutMs: 250,
  });
  try {
    await assert.rejects(
      client.confirmCode({ subject: 'fixture', code: 'fixture' }),
      VerificationUnavailable,
    );
    await assert.rejects(
      client.requestCode({ subject: 'fixture', email: 'fixture@example.org' }),
      RateLimited,
    );
    assert.deepEqual(await client.confirmCode({ subject: 'fixture', code: 'fixture' }), {
      verified: true,
    });
    assert.equal(count, 3);
    await Promise.all(closed);
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

async function modelSocket() {
  let calls = 0;
  const cancel = new AbortController();
  const closed = [];
  const server = createServer((_req, res) => {
    calls++;
    if (calls === 3) return res.end('{"content":"recovered"}');
    closed.push(once(res, 'close'));
    res.write('{"content":');
    if (calls === 2) setTimeout(() => cancel.abort(), 40);
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const llm = createLlmClient({
    baseUrl: 'http://127.0.0.1:' + server.address().port,
    apiKey: 'fixture',
    timeoutMs: 300,
    fetchImpl: (url, opts) => fetch(url, { ...opts, signal: undefined }),
  });
  const helper = createHelperService({
    directory: {},
    llmClient: {
      chat: (opts) => llm.chat({ ...opts, signal: calls === 1 ? cancel.signal : undefined }),
    },
  });
  const request = {
    turns: [{ role: 'user', text: 'fixture' }],
    principal: { person: { display_name: 'fixture' } },
  };
  try {
    await assert.rejects(helper.answer(request), (err) => err.kind === 'timeout');
    await assert.rejects(helper.answer(request), (err) => err.kind === 'cancelled');
    assert.equal((await helper.answer(request)).content, 'recovered');
    await Promise.all(closed);
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

const scenarios = {
  helperReadBodies,
  historyOutcomes,
  modelSocket,
  actionDelivery,
  modelCalls,
  recordBody,
  stalledSocket,
  unreadErrors,
  verificationBodies,
};
if (process.argv[2] in scenarios) {
  await scenarios[process.argv[2]]();
} else {
  for (const [scenario, operation, expected] of [
    [
      'helperReadBodies',
      'http.client',
      ['failed', 'failed', 'success', 'failed', 'success', 'cancelled', 'success'],
    ],
    ['historyOutcomes', 'answer', ['timeout', 'cancelled', 'full', 'timeout', 'cancelled', 'full']],
    [
      'actionDelivery',
      'answer.delivery',
      [
        'action',
        'failed',
        'failed',
        'cancelled',
        'cancelled',
        'timeout',
        'timeout',
        'action',
        'action',
      ],
    ],
    ['modelCalls', 'answer.model', ['success']],
    ['modelSocket', 'answer.model', ['timeout', 'cancelled', 'success']],
    ['recordBody', 'http.client', ['timeout']],
    ['stalledSocket', 'http.client', ['timeout', 'success']],
    ['unreadErrors', 'http.client', ['failed', 'failed']],
    ['verificationBodies', 'http.client', ['timeout', 'timeout', 'success']],
  ]) {
    test(scenario, () => {
      const run = spawnSync(
        process.execPath,
        [
          '--import',
          new URL('../test-support/captureReceipts.js', import.meta.url).href,
          fileURLToPath(import.meta.url),
          scenario,
        ],
        {
          env: {
            ...process.env,
            TELEMETRY_ENV: 'local',
            TELEMETRY_ENABLED: 'true',
            TELEMETRY_TRAFFIC: 'synthetic',
          },
          encoding: 'utf8',
          timeout: 5000,
        },
      );
      assert.equal(run.status, 0, run.error?.message ?? run.stderr);
      const events = run.stdout
        .trim()
        .split('\n')
        .map((line) => JSON.parse(line));
      const ends = (op) =>
        events.filter((e) => e.operation === op && e.event_name === 'end').map((e) => e.result);
      assert.deepEqual(ends(operation), expected);
      if (scenario === 'actionDelivery') assert.deepEqual(ends('answer'), expected);
    });
  }
}
