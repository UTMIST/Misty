import assert from 'node:assert/strict';
import { test } from 'node:test';
import { interactionToIntent } from '../src/adapters/discord/interactions.js';
import { createDirectoryClient } from '../src/clients/directoryClient.js';
import { commands } from '../src/commands/index.js';
import { dispatch } from '../src/router.js';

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

test('grant and revoke attest the linked caller and target and reply privately', async () => {
  for (const grant of [true, false]) {
    const requests = [];
    const directory = createDirectoryClient({
      baseUrl: 'http://directory',
      apiKey: 'test-key',
      async fetchImpl(url, options) {
        requests.push([new URL(url).pathname, options]);
        if (url.endsWith('/101'))
          return Response.json({ id: 'vp-uuid', active: true, access_level: 'member' });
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
      requester_id: 'vp-uuid',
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
