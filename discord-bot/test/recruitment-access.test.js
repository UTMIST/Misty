import assert from 'node:assert/strict';
import { test } from 'node:test';
import { interactionToIntent } from '../src/adapters/discord/interactions.js';
import { createDirectoryClient } from '../src/clients/directoryClient.js';
import { commands } from '../src/commands/index.js';
import { dispatch } from '../src/router.js';

test('only superusers can change one department grant on behalf of their own Misty identity', async () => {
  const department = '0aea8c16-15b4-4304-84bd-bd7220e8cdd4';
  for (const level of ['admin', 'superuser']) {
    for (const subcommand of ['grant', 'revoke']) {
      const commandName = 'recruitment-access';
      assert.ok(commands.has(commandName));
      const intent = interactionToIntent(
        {
          commandName,
          user: { id: '101' },
          options: {
            getSubcommand: () => subcommand,
            getUser: () => ({ id: '202' }),
            getString: (name) => (name === 'department' ? department : 'review'),
          },
        },
        commands.get(commandName),
      );
      const writes = [];
      const directory = createDirectoryClient({
        baseUrl: 'http://directory',
        apiKey: 'test-key',
        async fetchImpl(url, options) {
          if (url.endsWith('/101'))
            return Response.json({ id: 'caller', active: true, access_level: level });
          if (url.endsWith('/202')) return Response.json({ id: 'target', active: true });
          assert.equal(new URL(url).pathname, '/recruitment-access/assignments');
          assert.equal(options.method, 'PATCH');
          assert.equal(new Headers(options.headers).get('X-On-Behalf-Of'), 'caller');
          writes.push(JSON.parse(options.body));
          return Response.json({ changed: true });
        },
      });
      const reply = await dispatch(intent, { commands, appContext: { directory } });
      assert.equal(reply.ephemeral, true);
      assert.deepEqual(
        writes,
        level === 'superuser'
          ? [
              {
                person_id: 'target',
                department_id: department,
                permission: 'review',
                grant: subcommand === 'grant',
              },
            ]
          : [],
      );
    }
  }
});
