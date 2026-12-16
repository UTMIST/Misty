import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  interactionToAutocompleteIntent,
  interactionToIntent,
} from '../src/adapters/discord/interactions.js';
import { createDirectoryClient } from '../src/clients/directoryClient.js';
import { commands } from '../src/commands/index.js';
import { buildDiscordData } from '../src/registerCommands.js';
import { dispatch, dispatchAutocomplete } from '../src/router.js';

const department = '0aea8c16-15b4-4304-84bd-bd7220e8cdd4';
const original = '51e54b8d-11cf-4015-b332-012345678901';
const owner = 'recruitment-assign-team';
const access = 'recruitment-access';

function intent(subcommand, id = department, recipient = original) {
  const commandName = subcommand ? access : owner;
  return interactionToIntent(
    {
      commandName,
      user: { id: '101' },
      options: {
        getSubcommand: () => subcommand,
        getUser: () => ({ id: '202' }),
        getString: (name) => ({ department: id, recipient, team: 'engineering' })[name] ?? null,
      },
    },
    commands.get(commandName),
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

test('only a superuser can assign a department owner and the caller is attested', async () => {
  assert.equal(buildDiscordData(commands.get(owner)).options[1].autocomplete, true);
  for (const level of ['member', 'admin', 'superuser']) {
    const { context, requests } = fixture(level);
    const reply = await dispatch(intent(), context);
    assert.equal(reply.ephemeral, true);
    assert.equal(requests.length, level === 'superuser' ? 1 : 0);
    if (!requests.length) continue;
    const [{ url, options }] = requests;
    assert.equal(options.method, 'PUT');
    assert.equal(url.pathname, '/recruitment-access/roles/' + department + '/owner');
    assert.equal(new Headers(options.headers).get('X-On-Behalf-Of'), 'caller');
    assert.deepEqual(JSON.parse(options.body), { team_slug: 'engineering' });
  }
});

test('a directory admin or superuser submits one role for posting and review', async () => {
  for (const level of ['member', 'admin', 'superuser']) {
    for (const subcommand of ['grant', 'revoke']) {
      const { context, requests } = fixture(level);
      const reply = await dispatch(intent(subcommand), context);
      assert.equal(reply.ephemeral, true);
      assert.equal(requests.length, level === 'member' ? 0 : 1);
      if (!requests.length) continue;
      assert.match(reply.content, /posting and review/);
      const [{ url, options }] = requests;
      assert.equal(url.pathname, '/recruitment-access/assignments');
      assert.equal(options.method, 'PATCH');
      assert.equal(new Headers(options.headers).get('X-On-Behalf-Of'), 'caller');
      assert.deepEqual(JSON.parse(options.body), {
        person_id: subcommand === 'grant' ? 'target' : original,
        department_id: department,
        grant: subcommand === 'grant',
      });
    }
  }
});

test('picker scopes autocomplete to the authenticated manager and operation', async () => {
  for (const subcommand of ['grant', 'revoke']) {
    const { context, requests } = fixture('admin', () =>
      Response.json([{ department_id: department, team_slug: 'engineering' }]),
    );
    const choices = await dispatchAutocomplete(
      {
        commandName: access,
        subcommand,
        focusedOption: 'department',
        typed: 'eng',
        discordUserId: '101',
      },
      context,
    );
    assert.deepEqual(choices, [{ name: 'engineering · ' + department, value: department }]);
    const [{ url, options }] = requests;
    assert.equal(url.pathname, '/recruitment-access/roles');
    assert.equal(new Headers(options.headers).get('X-On-Behalf-Of'), 'caller');
    assert.equal(url.searchParams.get('grant'), String(subcommand === 'grant'));
    assert.equal(url.searchParams.get('q'), 'eng');
  }
});

test('invalid department cannot be submitted and ambiguous writes are never retried', async () => {
  for (const [status, body, message] of [
    [401, {}, /directory key/],
    [403, { detail: 'missing scope: recruitment:write:delegated' }, /scope/],
    [403, { detail: 'cannot manage this department' }, /membership/],
    [404, { detail: 'Not Found' }, /environment/],
    [404, { detail: 'member or department missing or ineligible' }, /Misty member/],
    [200, { changed: 'true' }, /could not confirm/],
    [503, {}, /could not confirm/],
  ]) {
    const { context, requests } = fixture('admin', () => Response.json(body, { status }));
    await dispatch(intent('grant', '*'), context);
    assert.equal(requests.length, 0);
    const reply = await dispatch(intent('grant'), context);
    assert.equal(reply.ephemeral, true);
    assert.match(reply.content, message);
    assert.equal(requests.length, 1);
  }
});

test('unlinking or reassigning Discord cannot redirect a recruitment revocation', async () => {
  for (const linked of [null, { id: 'someone-else' }]) {
    const { context, requests } = fixture('admin');
    const directory = context.appContext.directory;
    context.appContext.directory = {
      ...directory,
      getPersonByDiscordId: (id) => (id === '202' ? linked : directory.getPersonByDiscordId(id)),
    };
    const reply = await dispatch(intent('revoke'), context);
    assert.match(reply.content, /revoked/);
    assert.deepEqual(JSON.parse(requests[0].options.body), {
      person_id: original,
      department_id: department,
      grant: false,
    });
    for (const invalid of [null, '202', 'Sam']) {
      await dispatch(intent('revoke', department, invalid), context);
    }
    assert.equal(requests.length, 1);
  }
});

test('the private list and revoke picker use only existing grants in the selected department', async () => {
  const { context, requests } = fixture('admin', () =>
    Response.json([{ person_id: original, display_name: 'Sam @everyone' }]),
  );
  const picker = (id) =>
    interactionToAutocompleteIntent({
      commandName: access,
      user: { id: '101' },
      options: {
        getSubcommand: () => 'revoke',
        getFocused: () => ({ name: 'recipient', value: 'Sam' }),
        data: [{ name: 'revoke', options: [{ name: 'department', value: id }] }],
      },
    });
  assert.deepEqual(await dispatchAutocomplete(picker('bad'), context), []);
  assert.equal(requests.length, 0);
  const choices = await dispatchAutocomplete(picker(department), context);
  assert.equal(choices[0].value, original);
  assert.ok(choices[0].name.includes(original));
  assert.equal(requests[0].url.searchParams.get('q'), 'Sam');
  const reply = await dispatch(intent('list'), context);
  assert.equal(reply.ephemeral, true);
  assert.ok(reply.content.includes(original));
  assert.doesNotMatch(reply.content, /@everyone/);
  assert.equal(requests.length, 2);
  for (const { url, options } of requests) {
    assert.equal(url.pathname, '/recruitment-access/roles/' + department + '/grants');
    assert.equal(new Headers(options.headers).get('X-On-Behalf-Of'), 'caller');
  }
  const member = fixture('member');
  assert.deepEqual(await dispatchAutocomplete(picker(department), member.context), []);
  await dispatch(intent('list'), member.context);
  assert.equal(member.requests.length, 0);
});
