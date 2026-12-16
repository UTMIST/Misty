import { test } from 'node:test';
import assert from 'node:assert/strict';
import { commands } from '../src/commands/index.js';
import { createAppContext } from '../src/context.js';
import { createHelperRequest } from '../src/adapters/discord/mentions.js';
import { combineHelperActions } from '../src/helperActions.js';

const department = '25d94f10-ea0e-47f9-b34e-1e66d0b1d477';
const user = '123456789012345678';

function fixture(
  level = 'admin',
  content = 'Grant <@!' + user + '> access to Engineering and Projects ' + department,
) {
  const ctx = createAppContext({ helperToolsEnabled: true });
  const state = {
    caller: { id: 'manager', active: true, access_level: level },
    target: { id: 'recipient', display_name: 'Sam', active: true },
    team: { id: 'team1', slug: 'engineering', label: 'Engineering', active: true },
    roles: ['engineering-page', 'events'],
    departments: [{ department_id: department, team_slug: 'engineering' }],
  };
  const writes = [];
  const write = (command) => async (args) => {
    writes.push({ command, ...args });
    return 'CHANGED';
  };
  ctx.directory = {
    async getPersonByDiscordId(id) {
      return id === '100' ? state.caller : id === user ? state.target : null;
    },
    async getTeamBySlug(slug) {
      return state.team.slug === slug ? state.team : null;
    },
    async listManageableCmsRoles({ requesterId }) {
      assert.equal(requesterId, 'manager');
      return state.roles;
    },
    async listCmsRoleOptions({ requesterId }) {
      assert.equal(requesterId, 'manager');
      return state.roles;
    },
    async listManageableRecruitmentRoles({ requesterId }) {
      assert.equal(requesterId, 'manager');
      return state.departments;
    },
    changeCmsAccess: write('cms-access'),
    changeRecruitmentAccess: write('recruitment-access'),
    assignCmsRoleOwner: write('cms-assign-team'),
    assignRecruitmentOwner: write('recruitment-assign-team'),
  };
  const principal = { person: { ...state.caller } };
  const request = createHelperRequest(
    { content, author: { id: '100' }, channel: { id: '300' } },
    ctx,
    '200',
  );
  const run = (name, input) => {
    const handler = ctx.toolRegistry.handlers.get(name);
    assert.equal(typeof handler, 'function', name + ' missing from the helper');
    return handler(input, { request, principal });
  };
  return { run, ctx, state, writes, request, principal };
}

test('both access tools are terminal and fit the LLM catalog with all existing tools', () => {
  const { ctx } = fixture();
  for (const name of ['cms_access', 'recruitment_access']) {
    assert.ok(ctx.toolRegistry.terminalTools.has(name), name);
    const schema = ctx.toolRegistry.definitions.find((d) => d.name === name).input_schema;
    assert.equal(schema.additionalProperties, false);
    assert.deepEqual([...schema.properties.action.enum].sort(), ['assign_team', 'grant', 'revoke']);
  }
  assert.ok(ctx.toolRegistry.definitions.length <= 32);
});

test('grant and revoke resolve exact labels, bind the linked recipient and require a private confirmation', async () => {
  for (const grant of [true, false]) {
    for (const cms of [true, false]) {
      const { run, writes } = fixture();
      const input = {
        action: grant ? 'grant' : 'revoke',
        user,
        ...(cms ? { role: 'Projects' } : { department: 'Engineering' }),
      };
      const result = await run(cms ? 'cms_access' : 'recruitment_access', input);
      assert.deepEqual(result.content, { status: 'confirmation_required' });
      assert.deepEqual(writes, []);
      const { action } = result;
      assert.equal(action.confirm, true);
      assert.equal(action.publicRead, false);
      assert.match(action.summary, /Sam/);
      assert.ok(action.summary.includes(cms ? 'engineering-page' : department));
      if (!cms) assert.match(action.summary, /posting.*review/i);
      input.user = '999';
      input.action = 'assign_team';
      const receipt = await action.execute();
      assert.equal(receipt.ephemeral, true);
      assert.equal(receipt.publicReply, undefined);
      assert.deepEqual(writes, [
        {
          command: cms ? 'cms-access' : 'recruitment-access',
          requesterId: 'manager',
          personId: 'recipient',
          ...(cms ? { roleId: 'engineering-page' } : { departmentId: department }),
          grant,
        },
      ]);
    }
  }
});

test('only superusers can prepare owner changes and the exact team is bound until confirmation', async () => {
  for (const cms of [true, false]) {
    const name = cms ? 'cms_access' : 'recruitment_access';
    const input = {
      action: 'assign_team',
      team: 'engineering',
      ...(cms ? { role: 'Projects' } : { department }),
    };
    assert.equal((await fixture().run(name, input)).is_error, true);
    const { run, writes, state } = fixture('superuser');
    const { action } = await run(name, input);
    assert.ok(action.confirm && !action.publicRead);
    assert.match(action.summary, /Engineering/);
    assert.match(action.summary, /existing.*grant/i);
    assert.deepEqual(writes, []);
    state.team.id = 'replacement';
    await assert.rejects(action.execute());
    assert.deepEqual(writes, []);
    const fresh = await run(name, input);
    await fresh.action.execute();
    assert.deepEqual(writes, [
      {
        command: cms ? 'cms-assign-team' : 'recruitment-assign-team',
        requesterId: 'manager',
        ...(cms ? { roleId: 'engineering-page' } : { departmentId: department }),
        teamSlug: 'engineering',
      },
    ]);
  }
});

test('untrusted arguments, guessed targets and incomplete actions never become proposals', async () => {
  const { run, writes } = fixture('superuser');
  const args = { action: 'grant', user, role: 'events' };
  for (const input of [
    null,
    {},
    { ...args, user: '999' },
    { ...args, requesterId: 'attacker' },
    { ...args, team: 'eng' },
    { ...args, role: 'event' },
    { ...args, action: 'update' },
    { ...args, action: 'assign_team' },
    { ...args, user: { id: user } },
  ]) {
    assert.equal((await run('cms_access', input)).is_error, true);
  }
  assert.equal((await fixture('member').run('cms_access', args)).is_error, true);
  assert.equal((await fixture('admin', 'hello').run('cms_access', args)).is_error, true);
  assert.equal(
    (
      await fixture('superuser', 'assign Engineering').run('recruitment_access', {
        action: 'assign_team',
        department,
        team: 'engineering',
      })
    ).is_error,
    true,
  );
  assert.deepEqual(writes, []);
});

test('ambiguous departments need an explicit UUID and no candidate data enters model results', async () => {
  const { run, state } = fixture();
  state.departments.push({
    department_id: '36c555ca-a634-4fb1-8098-6a31046dbcc7',
    team_slug: 'engineering',
  });
  const input = { action: 'revoke', user, department: 'engineering' };
  const failed = await run('recruitment_access', input);
  assert.ok(failed.is_error);
  assert.match(failed.content.error, /UUID/);
  assert.ok(!JSON.stringify(failed.content).includes(department));
  assert.ok((await run('recruitment_access', { ...input, department })).action);
});

test('losing a team role, relinking the recipient or disabling tools blocks every pending write', async () => {
  for (const change of [
    (f) => {
      f.state.departments = [];
    },
    (f) => {
      f.state.roles = [];
    },
    (f) => {
      f.state.target.id = 'other';
    },
    (f) => {
      f.state.caller.access_level = 'member';
    },
    (f) => {
      f.ctx.helperToolsEnabled = false;
    },
  ]) {
    const f = fixture();
    const cms = await f.run('cms_access', { action: 'grant', user, role: 'events' });
    const jobs = await f.run('recruitment_access', {
      action: 'grant',
      user,
      department: 'engineering',
    });
    const batch = combineHelperActions([cms.action, jobs.action]);
    change(f);
    await assert.rejects(batch.execute());
    assert.deepEqual(f.writes, []);
  }
});

test('the LLM receives no preview or receipt and only the requester can claim both writes once', async () => {
  const f = fixture();
  let calls = 0;
  f.ctx.llmClient.chat = async ({ tools }) => {
    calls++;
    assert.ok(
      tools.some((t) => t.name === 'cms_access') &&
        tools.some((t) => t.name === 'recruitment_access'),
    );
    return {
      stop_reason: 'tool_use',
      usage: { output_tokens: 80 },
      content_blocks: [
        {
          type: 'tool_use',
          id: 'a',
          name: 'cms_access',
          input: { user, role: 'Projects', action: 'grant' },
        },
        {
          type: 'tool_use',
          id: 'b',
          name: 'recruitment_access',
          input: { user, department: 'engineering', action: 'grant' },
        },
      ],
    };
  };
  const result = await f.ctx.toolExecutor.run({
    request: f.request,
    principal: f.principal,
    messages: [{ role: 'user', content: 'Give the mentioned member both roles.' }],
  });
  const { action } = result;
  assert.equal(action.actions.length, 2);
  assert.equal(action.publicRead, false);
  assert.equal(action.confirm, true);
  assert.equal(action.userId, '100');
  const pending = f.ctx.helperActions;
  const token = pending.add(action);
  assert.equal(pending.take(token, 'other'), null);
  assert.deepEqual(f.writes, []);
  assert.equal(pending.presented(token, '100'), true);
  const receipt = await pending.take(token, '100').execute();
  assert.equal(pending.take(token, '100'), null);
  assert.equal(receipt.replies.length, 2);
  assert.ok(receipt.replies.every((r) => r.ephemeral && !r.publicReply));
  assert.equal(f.writes.length, 2);
  assert.equal(calls, 1);
});

test('a second operation on the same grant and a partial role match cannot authorize changes', async () => {
  const f = fixture();
  const grant = await f.run('cms_access', { action: 'grant', role: 'Projects', user });
  const revoke = await f.run('cms_access', { action: 'revoke', role: 'engineering-page', user });
  assert.throws(() => combineHelperActions([grant.action, revoke.action]), /Duplicate/);
  assert.equal(
    (await f.run('recruitment_access', { action: 'grant', department: 'eng', user })).is_error,
    true,
  );
  assert.deepEqual(f.writes, []);
});

test('expired actions, changed owners and directory outages fail closed', async () => {
  for (const change of [
    (f, action) => action.setExpiresAt(Date.now() - 1),
    (f) => {
      f.state.departments[0].team_slug = 'other';
    },
    (f) => {
      f.ctx.directory.listManageableRecruitmentRoles = async () => {
        throw new Error('unavailable');
      };
    },
  ]) {
    const f = fixture();
    const { action } = await f.run('recruitment_access', { action: 'revoke', user, department });
    change(f, action);
    await assert.rejects(action.execute());
    assert.deepEqual(f.writes, []);
  }
});

test('private help offers chat examples only for access commands the caller can use', async () => {
  const detail = (command, level, sharedHelp = false) =>
    commands.get('help').handler({
      options: { command },
      principal: { person: { active: true, access_level: level } },
      ctx: { commands, sharedHelp },
    });
  for (const domain of ['cms', 'recruitment']) {
    for (const owner of [false, true]) {
      const command = domain + (owner ? '-assign-team' : '-access');
      const level = owner ? 'superuser' : 'admin';
      const permitted = await detail(command, level);
      assert.ok(permitted.ephemeral);
      assert.ok(permitted.embeds[0].fields.some((field) => field.value.includes('@Misty')));
      assert.equal((await detail(command, owner ? 'admin' : 'member')).embeds, undefined);
      assert.equal((await detail(command, level, true)).embeds, undefined);
    }
  }
});

test('one confirmed request can remove one recipient and add another to the same role', async () => {
  const second = '223456789012345678';
  for (const cms of [true, false]) {
    const label = cms ? 'Projects CMS' : 'engineering recruitment';
    const content = 'Remove <@' + user + '> from ' + label + ' and add <@' + second + '>';
    const f = fixture('admin', content);
    const lookup = f.ctx.directory.getPersonByDiscordId;
    f.ctx.directory.getPersonByDiscordId = async (id) =>
      id === second ? { id: 'new', display_name: 'Alex', active: true } : lookup(id);
    const role = cms ? { role: 'Projects' } : { department: 'engineering' };
    const name = cms ? 'cms_access' : 'recruitment_access';
    f.ctx.llmClient.chat = async () => ({
      stop_reason: 'tool_use',
      usage: { output_tokens: 80 },
      content_blocks: [
        { type: 'tool_use', id: 'a', name, input: { user, ...role, action: 'revoke' } },
        { type: 'tool_use', id: 'b', name, input: { user: second, ...role, action: 'grant' } },
      ],
    });
    const { action } = await f.ctx.toolExecutor.run({
      request: f.request,
      principal: f.principal,
      messages: [{ role: 'user', content }],
    });
    assert.ok(action.confirm && !action.publicRead);
    assert.match(action.summary, /Revoke.*Sam.*Grant.*Alex/s);
    assert.deepEqual(f.writes, []);
    await action.execute();
    assert.deepEqual(
      f.writes.map(({ personId, grant }) => [personId, grant]),
      [
        ['recipient', false],
        ['new', true],
      ],
    );
  }
});
