import assert from 'node:assert/strict';
import { test } from 'node:test';
import { interactionToIntent } from '../src/adapters/discord/interactions.js';
import { createDirectoryClient } from '../src/clients/directoryClient.js';
import { commands } from '../src/commands/index.js';
import { buildDiscordData } from '../src/registerCommands.js';
import { dispatch } from '../src/router.js';

const person = '51E54B8D-11cf-4015-b332-012345678901';

function intent(subcommand, { user = true, ...strings } = {}) {
  return interactionToIntent(
    {
      commandName: 'compute-access',
      user: { id: '101' },
      options: {
        getSubcommand: () => subcommand,
        getUser: () => (user ? { id: '202' } : null),
        getString: (name) => ({ reason: ' mining ', ...strings })[name] ?? null,
      },
    },
    commands.get('compute-access'),
  );
}

function fixture(level, response = () => Response.json({ changed: true })) {
  const requests = [];
  const directory = createDirectoryClient({
    baseUrl: 'http://directory',
    apiKey: 'test-key',
    async fetchImpl(url, options) {
      if (url.endsWith('/101'))
        return Response.json({ id: 'caller', active: true, access_level: level });
      if (url.endsWith('/202')) return Response.json({ id: 'target', active: true });
      requests.push({ url: new URL(url), options });
      return response();
    },
  });
  return { context: { commands, appContext: { directory } }, requests };
}

test('an admin or superuser bans and unbans as the attested caller', async () => {
  const [ban] = buildDiscordData(commands.get('compute-access')).options;
  assert.deepEqual(
    ban.options.map(({ name, required }) => [name, required]),
    [
      ['reason', true],
      ['user', false],
      ['person', false],
      ['length', false],
    ],
  );
  for (const level of ['member', 'admin', 'superuser']) {
    for (const [subcommand, strings, body] of [
      ['ban', {}, { person_id: 'target', banned: true, reason: 'mining' }],
      ['ban', { length: '7' }, { person_id: 'target', banned: true, reason: 'mining', days: 7 }],
      ['unban', {}, { person_id: 'target', banned: false }],
      ['unban', { user: false, person }, { person_id: person.toLowerCase(), banned: false }],
    ]) {
      const { context, requests } = fixture(level);
      const reply = await dispatch(intent(subcommand, strings), context);
      assert.equal(reply.ephemeral, true);
      assert.equal(requests.length, level === 'member' ? 0 : 1);
      if (!requests.length) continue;
      assert.match(reply.content, subcommand === 'ban' ? /ban recorded/ : /ban lifted/);
      const [{ url, options }] = requests;
      assert.equal(url.pathname, '/compute-access/bans');
      assert.equal(options.method, 'PATCH');
      assert.equal(new Headers(options.headers).get('X-On-Behalf-Of'), 'caller');
      assert.deepEqual(JSON.parse(options.body), body);
    }
  }
});

test('an unclear target or a refused change is never sent or retried', async () => {
  for (const options of [
    { person },
    { user: false },
    { user: false, person: 'msty-sam' },
    { reason: '  ' },
  ]) {
    const { context, requests } = fixture('admin');
    const reply = await dispatch(intent('ban', options), context);
    assert.match(reply.content, /either a Discord member or a Misty person ID/);
    assert.equal(requests.length, 0);
  }
  for (const [status, body, message] of [
    [401, {}, /directory key/],
    [403, { detail: 'missing scope: compute:write:delegated' }, /scope/],
    [403, { detail: 'cannot ban or unban this member' }, /takes a superuser/],
    [404, { detail: 'Not Found' }, /environment/],
    [404, { detail: 'member not found' }, /No Misty member/],
    [422, {}, /needs a reason/],
    [200, { changed: false }, /no compute ban in force/],
    [200, { changed: 'true' }, /could not confirm/],
    [503, {}, /could not confirm/],
  ]) {
    const { context, requests } = fixture('admin', () => Response.json(body, { status }));
    const reply = await dispatch(intent('unban'), context);
    assert.equal(reply.ephemeral, true);
    assert.match(reply.content, message);
    assert.equal(requests.length, 1);
  }
  const { context, requests } = fixture('admin');
  const directory = context.appContext.directory;
  context.appContext.directory = {
    ...directory,
    getPersonByDiscordId: (id) => (id === '202' ? null : directory.getPersonByDiscordId(id)),
  };
  assert.match((await dispatch(intent('ban'), context)).content, /no Misty link/);
  assert.equal(requests.length, 0);
});

test('status privately shows the ban in force without pinging anyone', async () => {
  for (const [body, message] of [
    [
      { active: true, banned: false, reason: null, expires_at: null },
      /^Not banned from compute\.$/,
    ],
    [
      { active: true, banned: true, reason: 'mining @everyone', expires_at: null },
      /^Banned from compute until lifted\. Reason: mining @\u200beveryone$/,
    ],
    [
      { active: false, banned: true, reason: 'mining', expires_at: '2027-01-02T03:04:05Z' },
      /inactive.*\nBanned from compute until 2027-01-02 03:04 UTC\. Reason: mining$/,
    ],
    [{ active: false, banned: false }, /inactive.*\nNo compute ban is in force\.$/],
    [{ active: true, banned: true }, /could not look up/],
    [{ active: true }, /could not look up/],
  ]) {
    const { context, requests } = fixture('admin', () => Response.json(body));
    const reply = await dispatch(intent('status', { user: false, person }), context);
    assert.equal(reply.ephemeral, true);
    assert.match(reply.content, message);
    assert.equal(requests[0].url.pathname, '/compute-access/people/' + person.toLowerCase());
    assert.equal(requests[0].options.method ?? 'GET', 'GET');
  }
  const member = fixture('member');
  await dispatch(intent('status'), member.context);
  assert.equal(member.requests.length, 0);
});
