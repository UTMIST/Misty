import { test } from 'node:test';
import assert from 'node:assert/strict';
import { commands } from '../src/commands/index.js';
import { createDirectoryClient } from '../src/clients/directoryClient.js';
import { dispatch } from '../src/router.js';

test('only a linked active superuser can grant and revoke recruitment access', async () => {
  const changes = [];
  const intent = {
    commandName: 'recruitment-access',
    discordUserId: 'operator',
    options: { user: { id: 'target' }, department: 'research' },
  };
  const client = createDirectoryClient({
    baseUrl: 'https://directory.example.test',
    apiKey: 'tt_demo',
    fetchImpl: async (url, init) => {
      assert.equal(new URL(url).pathname, '/recruitment-access/assignments');
      assert.equal(init.method, 'PATCH');
      changes.push(JSON.parse(init.body));
      return Response.json({ changed: true });
    },
  });
  let accessLevel = 'admin';
  let active = true;
  const appContext = {
    directory: {
      ...client,
      getPersonByDiscordId: async (id) =>
        id === 'operator'
          ? { id: 'operator-uuid', access_level: accessLevel, active }
          : { id: 'target-uuid', active: true },
    },
  };
  const run = (subcommand) => dispatch({ ...intent, subcommand }, { commands, appContext });
  await run('grant');
  accessLevel = 'superuser';
  active = false;
  await run('revoke');
  assert.deepEqual(changes, []);
  active = true;
  assert.equal((await run('grant')).ephemeral, true);
  assert.equal((await run('revoke')).ephemeral, true);
  assert.deepEqual(
    changes,
    [true, false].map((grant) => ({
      requester_id: 'operator-uuid',
      person_id: 'target-uuid',
      department_id: 'research',
      grant,
    })),
  );
});
