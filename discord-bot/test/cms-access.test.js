import assert from 'node:assert/strict';
import { test } from 'node:test';
import { interactionToIntent } from '../src/adapters/discord/interactions.js';
import { createDirectoryClient } from '../src/clients/directoryClient.js';
import { commands } from '../src/commands/index.js';
import { buildDiscordData } from '../src/registerCommands.js';
import { dispatch, dispatchAutocomplete } from '../src/router.js';

function intent(subcommand) {
  return interactionToIntent(
    {
      commandName: 'cms-access',
      user: { id: '101' },
      options: {
        getSubcommand: () => subcommand,
        getUser: () => ({ id: '202' }),
        getString: () => 'engineering-page',
      },
    },
    commands.get('cms-access'),
  );
}

test('grant and revoke attest the admin caller and target and reply privately', async () => {
  for (const grant of [true, false]) {
    const requests = [];
    const directory = createDirectoryClient({
      baseUrl: 'http://directory',
      apiKey: 'test-key',
      async fetchImpl(url, options) {
        requests.push([new URL(url).pathname, options]);
        if (url.endsWith('/101'))
          return Response.json({ id: 'admin-uuid', active: true, access_level: 'admin' });
        if (url.endsWith('/202')) return Response.json({ id: 'editor-uuid', active: true });
        return Response.json({ changed: true });
      },
    });
    const reply = await dispatch(intent(grant ? 'grant' : 'revoke'), {
      commands,
      appContext: { directory },
    });
    assert.deepEqual(reply, {
      content: `CMS role ${grant ? 'granted' : 'revoked'}.`,
      ephemeral: true,
    });
    assert.deepEqual(
      requests.map(([path]) => path),
      [
        '/people/by-identifier/discord/101',
        '/people/by-identifier/discord/202',
        '/cms-access/assignments',
      ],
    );
    const [, write] = requests[2];
    assert.equal(write.method, 'PATCH');
    assert.deepEqual(JSON.parse(write.body), {
      requester_id: 'admin-uuid',
      person_id: 'editor-uuid',
      role_id: 'engineering-page',
      grant,
    });
  }
});

test('the router rejects an unlinked caller before target lookup or write', async () => {
  const directory = {
    async getPersonByDiscordId(id) {
      assert.equal(id, '101');
      return null;
    },
  };
  const reply = await dispatch(intent('grant'), { commands, appContext: { directory } });
  assert.match(reply.content, /link/i);
  assert.equal(reply.ephemeral, true);
});

test('the router rejects a regular member before target lookup or write', async () => {
  const directory = {
    async getPersonByDiscordId(id) {
      assert.equal(id, '101');
      return { id: 'member', active: true, access_level: 'member' };
    },
  };
  const reply = await dispatch(intent('grant'), { commands, appContext: { directory } });
  assert.match(reply.content, /permission/i);
  assert.equal(reply.ephemeral, true);
});

test('both subcommands offer a dropdown with role IDs manageable by the admin caller', async () => {
  const command = buildDiscordData(commands.get('cms-access'));
  for (const { name, options } of command.options) {
    assert.equal(options.find((option) => option.name === 'role').autocomplete, true);
    const directory = createDirectoryClient({
      baseUrl: 'http://directory',
      apiKey: 'test-key',
      async fetchImpl(rawUrl) {
        const url = new URL(rawUrl);
        if (url.pathname.endsWith('/101'))
          return Response.json({ id: 'operator', active: true, access_level: 'admin' });
        assert.equal(url.pathname, '/cms-access/roles');
        assert.equal(url.searchParams.get('requester_id'), 'operator');
        assert.equal(url.searchParams.get('q'), 'eng');
        assert.equal(url.searchParams.get('grant'), String(name === 'grant'));
        return Response.json(['engineering-page']);
      },
    });
    const choices = await dispatchAutocomplete(
      {
        commandName: 'cms-access',
        subcommand: name,
        focusedOption: 'role',
        typed: 'eng',
        discordUserId: '101',
      },
      { commands, appContext: { directory } },
    );
    assert.deepEqual(choices, [{ name: 'engineering-page', value: 'engineering-page' }]);
  }
});

test('a refused bot scope and a refused human requester get distinct messages', async () => {
  for (const [detail, message] of [
    ['missing scope: cms:write', /bot needs the `cms:write` directory permission/],
    ['requester cannot manage this CMS role', /Only active Misty admins and superusers/],
  ]) {
    const directory = createDirectoryClient({
      baseUrl: 'http://directory',
      apiKey: 'test-key',
      async fetchImpl(url) {
        if (url.endsWith('/101')) {
          return Response.json({ id: 'operator', active: true, access_level: 'superuser' });
        }
        if (url.endsWith('/202')) return Response.json({ id: 'editor', active: true });
        return Response.json({ detail }, { status: 403 });
      },
    });
    const reply = await dispatch(intent('grant'), { commands, appContext: { directory } });
    assert.match(reply.content, message);
    assert.equal(reply.ephemeral, true);
  }
});
