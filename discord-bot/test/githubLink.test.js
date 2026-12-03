import { buildServer } from '../src/web/server.js';
import assert from 'node:assert/strict';
import test from 'node:test';
import command from '../src/commands/github.js';
import { createGithubLinkClient } from '../src/clients/githubLinkClient.js';

const principal = { person: { id: 'person-id', active: true } };

test('GitHub command binds the trusted requester and always replies privately', async () => {
  let args;
  const result = await command.handler({
    options: { action: 'connect', person_id: 'attacker' },
    principal,
    discordUserId: '123',
    ctx: {
      githubLinks: {
        async request(...values) {
          args = values;
          return { authorize_url: 'https://github.com/login/oauth/authorize?state=secret' };
        },
      },
    },
  });
  assert.deepEqual(args, ['start', 'person-id', '123']);
  assert.equal(result.ephemeral, true);
  assert.equal(command.auth, 'linked');
});

test('link client rejects a redirected credential-bearing or non-GitHub URL', async () => {
  for (const url of [
    'https://evil.example/link',
    'https://user:secret@github.com/login/oauth/authorize',
  ]) {
    const client = createGithubLinkClient({
      baseUrl: 'https://connector.example',
      apiKey: 'key',
      fetchImpl: async () => ({ ok: true, json: async () => ({ authorize_url: url }) }),
    });
    await assert.rejects(client.request('start', 'person-id', '123'));
  }
});

for (const action of ['start', 'confirm', 'status', 'unlink']) {
  test(`${action} shares its 20-second deadline across headers and body`, async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const signals = [];
    let bodyStarted;
    const readingBody = new Promise((resolve) => (bodyStarted = resolve));
    let stream;
    let cancelled = false;
    t.after(() => {
      if (!cancelled) stream?.close();
    });
    const result =
      action === 'start'
        ? { authorize_url: 'https://github.com/login/oauth/authorize?state=fake' }
        : { status: 'unlinked' };
    const client = createGithubLinkClient({
      baseUrl: 'https://connector.example',
      apiKey: 'fake',
      fetchImpl: async (_url, { signal }) => {
        signals.push(signal);
        if (signals.length > 1) return Response.json(result);
        t.mock.timers.tick(6_000);
        return new Response(
          new ReadableStream({
            start(controller) {
              stream = controller;
              controller.enqueue(new TextEncoder().encode('{"status":'));
            },
            pull() {
              bodyStarted();
            },
            cancel() {
              cancelled = true;
            },
          }),
        );
      },
    });
    const pending = client.request(action, 'person-id', '123', 'fake');
    const rejected = assert.rejects(pending, /GitHub linking unavailable/);
    await readingBody;
    await new Promise(setImmediate);
    t.mock.timers.tick(13_999);
    assert.equal(signals[0].aborted, false);
    t.mock.timers.tick(1);
    assert.equal(signals[0].aborted, true);
    assert.equal(signals[0].reason.name, 'TimeoutError');
    await rejected;
    await new Promise(setImmediate);
    assert.equal(cancelled, true, 'timeout cancels the stalled response body');

    assert.deepEqual(await client.request(action, 'person-id', '123', 'fake'), result);
    t.mock.timers.tick(20_000);
    assert.equal(signals[1].aborted, false, 'completed requests release their deadline');
  });
}

test('failed linking responses cancel their unused body', async () => {
  let cancelled = false;
  const client = createGithubLinkClient({
    baseUrl: 'https://connector.example',
    apiKey: 'fake',
    fetchImpl: async () =>
      new Response(
        new ReadableStream({
          cancel() {
            cancelled = true;
          },
        }),
        { status: 503 },
      ),
  });
  await assert.rejects(client.request('status', 'person-id', '123'), /GitHub linking unavailable/);
  assert.equal(cancelled, true);
});

test('linking requests reject HTTP redirects with or without tracing', async () => {
  const oldEnabled = process.env.TELEMETRY_ENABLED;
  const oldEnv = process.env.TELEMETRY_ENV;
  try {
    process.env.TELEMETRY_ENV = 'local';
    for (const enabled of ['false', 'true']) {
      process.env.TELEMETRY_ENABLED = enabled;
      const client = createGithubLinkClient({
        baseUrl: 'https://connector.example',
        apiKey: 'fake',
        fetchImpl: async (_url, options) => {
          assert.equal(options.redirect, 'error');
          assert.equal(Boolean(options.headers.traceparent), enabled === 'true');
          return {
            ok: true,
            json: async () => ({
              status: 'unlinked',
              authorize_url: 'https://github.com/login/oauth/authorize',
            }),
          };
        },
      });
      for (const action of ['start', 'confirm', 'status', 'unlink']) {
        await client.request(action, 'person-id', '123', 'fake');
      }
    }
  } finally {
    if (oldEnabled === undefined) delete process.env.TELEMETRY_ENABLED;
    else process.env.TELEMETRY_ENABLED = oldEnabled;
    if (oldEnv === undefined) delete process.env.TELEMETRY_ENV;
    else process.env.TELEMETRY_ENV = oldEnv;
  }
});

test('disabled and failed linking do not expose provider errors', async () => {
  assert.equal((await command.handler({ options: {}, principal, ctx: {} })).ephemeral, true);
  const result = await command.handler({
    options: { action: 'status' },
    principal,
    discordUserId: '123',
    ctx: {
      githubLinks: {
        request() {
          throw new Error('SECRET');
        },
      },
    },
  });
  assert.equal(result.ephemeral, true);
  assert.ok(!result.content.includes('SECRET'));
});

test('web personas only reach the fake, including after reset', async () => {
  let calls = 0;
  const realLinks = {
    request() {
      calls += 1;
      throw new Error('must not call real connector');
    },
  };
  const appContext = {
    githubLinks: realLinks,
    directory: {
      async getPersonByDiscordId() {
        return { id: 'person-id', active: true, access_level: 'member' };
      },
    },
  };
  const server = await buildServer({
    commands: new Map([['github', command]]),
    appContext,
    onReset: async () => {
      appContext.githubLinks = realLinks;
    },
  });
  try {
    for (const action of ['connect', 'confirm', 'status', 'unlink']) {
      const response = await server.inject({
        method: 'POST',
        url: '/api/commands/github/run',
        payload: { actingAs: '123', options: { action, code: 'preview' } },
      });
      assert.equal(response.statusCode, 200);
      assert.match(response.json().content, /Playground simulation/);
      assert.equal(response.json().ephemeral, true);
    }
    await server.inject({ method: 'POST', url: '/api/reset' });
    const response = await server.inject({
      method: 'POST',
      url: '/api/commands/github/run',
      payload: { actingAs: '456', options: { action: 'connect' } },
    });
    assert.match(response.json().content, /Playground simulation/);
    assert.equal(calls, 0);
  } finally {
    await server.close();
  }
});

test('Discord unlink explains remote revocation uncertainty privately', async () => {
  const result = await command.handler({
    options: { action: 'unlink' },
    principal,
    discordUserId: '123',
    ctx: {
      githubLinks: {
        async request() {
          return { status: 'unlinked', remote_revocation: 'pending' };
        },
      },
    },
  });
  assert.match(result.content, /revoke Misty in your GitHub settings/);
  assert.match(result.content, /If you already removed Misty there, you have completed this step/);
  assert.equal(result.ephemeral, true);
});
