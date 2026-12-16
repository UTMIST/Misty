import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DirectoryUnavailable } from '../src/clients/directoryClient.js';
import { commands } from '../src/commands/index.js';
import { createAppContext } from '../src/context.js';
import { createHelperRequest } from '../src/adapters/discord/mentions.js';
import { combineHelperActions, RecruitmentOwnershipConflict } from '../src/helperActions.js';
import { prepareHelperReply } from '../src/helperFlow.js';
import { dispatch } from '../src/router.js';

const department = '25d94f10-ea0e-47f9-b34e-1e66d0b1d477';
const user = '123456789012345678';
const recipient = '51e54b8d-11cf-4015-b332-012345678901';

function fixture(
  level = 'admin',
  content = 'Grant <@!' +
    user +
    '> access to Engineering and Projects ' +
    department +
    ' and revoke ' +
    recipient,
) {
  const ctx = createAppContext({ helperToolsEnabled: true });
  const state = {
    caller: { id: 'manager', active: true, access_level: level },
    target: { id: 'recipient', display_name: 'Sam', active: true },
    team: { id: 'team1', slug: 'engineering', label: 'Engineering', active: true },
    grants: [{ person_id: recipient, display_name: 'Original Sam' }],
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
    async listRecruitmentRecipients({ requesterId, departmentId, query }) {
      assert.equal(requesterId, 'manager');
      assert.equal(departmentId, department);
      return state.grants.filter(
        (g) => g.person_id.includes(query) || g.display_name.toLowerCase().includes(query),
      );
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
    assert.deepEqual(schema.required, ['action']);
    assert.equal(schema.properties.query.type, 'string');
    assert.deepEqual([...schema.properties.action.enum].sort(), [
      'assign_team',
      'grant',
      ...(name === 'recruitment_access' ? ['list'] : []),
      'revoke',
      'search',
    ]);
  }
  assert.ok(ctx.toolRegistry.definitions.length <= 32);
});

test('grant and revoke resolve exact labels, bind the selected recipient and require a private confirmation', async () => {
  for (const grant of [true, false]) {
    for (const cms of [true, false]) {
      const { run, writes } = fixture();
      const input = {
        action: grant ? 'grant' : 'revoke',
        ...(cms || grant ? { user } : { recipient }),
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
          personId: cms || grant ? 'recipient' : recipient,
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
  const input = { action: 'revoke', recipient, department: 'engineering' };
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

for (const [tool, input, method] of [
  ['cms_access', { action: 'grant', role: 'Projects', user }, 'changeCmsAccess'],
  ['cms_access', { action: 'revoke', role: 'Projects', user }, 'changeCmsAccess'],
  [
    'cms_access',
    { action: 'assign_team', role: 'Projects', team: 'engineering' },
    'assignCmsRoleOwner',
  ],
  ['recruitment_access', { action: 'grant', department, user }, 'changeRecruitmentAccess'],
  ['recruitment_access', { action: 'revoke', department, recipient }, 'changeRecruitmentAccess'],
  [
    'recruitment_access',
    { action: 'assign_team', department, team: 'engineering' },
    'assignRecruitmentOwner',
  ],
]) {
  test(`uncertain ${tool} ${input.action} stops the batch and keeps the slash warning`, async () => {
    const f = fixture('superuser');
    const write = f.ctx.directory[method];
    f.ctx.directory[method] = async (args) => {
      await write(args);
      throw new DirectoryUnavailable('response lost');
    };
    const first = await f.run(tool, input);
    const cms = tool === 'cms_access';
    const next = cms
      ? await f.run('recruitment_access', { action: 'grant', department, user })
      : await f.run('cms_access', { action: 'grant', role: 'events', user });
    const { replies } = await combineHelperActions([first.action, next.action]).execute();
    assert.equal(f.writes.length, 1);
    assert.equal(replies.length, 1);
    assert.equal(replies[0].safeFailure, true);
    assert.match(replies[0].content, /remaining actions were not run.*check the current state/i);
    assert.doesNotMatch(replies[0].content, /response lost/);

    const owner = input.action === 'assign_team';
    const options = cms ? { [owner ? 'collection' : 'role']: 'engineering-page' } : { department };
    if (owner) options.team = input.team;
    else if (input.recipient) options.recipient = recipient;
    else options.user = { id: user };
    const slash = await dispatch(
      {
        commandName: (cms ? 'cms' : 'recruitment') + (owner ? '-assign-team' : '-access'),
        subcommand: owner ? null : input.action,
        discordUserId: '100',
        options,
      },
      { commands, appContext: f.ctx },
    );
    assert.equal(slash.ephemeral, true);
    assert.match(slash.content, /could not confirm.*check.*before retrying/i);
    assert.equal(f.writes.length, 2);
  });
}

test('a definite website rejection does not stop an independent write', async () => {
  const f = fixture();
  f.ctx.directory.changeCmsAccess = async () => 'FORBIDDEN';
  const first = await f.run('cms_access', { action: 'grant', role: 'events', user });
  const next = await f.run('recruitment_access', { action: 'grant', user, department });
  const { replies } = await combineHelperActions([first.action, next.action]).execute();
  assert.match(replies[0].content, /refused/i);
  assert.deepEqual(
    f.writes.map((write) => write.command),
    ['recruitment-access'],
  );
});

function recruitmentReply(f, inputs) {
  f.ctx.llmClient.chat = async () => ({
    stop_reason: 'tool_use',
    usage: { output_tokens: 80 },
    content_blocks: inputs.map((input, i) => ({
      type: 'tool_use',
      id: String(i),
      name: 'recruitment_access',
      input,
    })),
  });
  return prepareHelperReply(
    f.ctx,
    [{ role: 'user', text: 'Transfer the department and update access.' }],
    f.principal,
    { kind: 'person' },
    f.request,
  );
}

test('a department transfer and grant or revoke require separate requests in either order', async () => {
  for (const change of [
    { action: 'grant', department: 'engineering', user },
    { action: 'revoke', department, recipient },
  ]) {
    const transfer = {
      action: 'assign_team',
      department: department.toUpperCase(),
      team: 'design',
    };
    for (const inputs of [
      [transfer, change],
      [change, transfer],
    ]) {
      const f = fixture('superuser');
      f.state.team = { id: 'team2', slug: 'design', label: 'Design', active: true };
      const result = await recruitmentReply(f, inputs);
      assert.equal(result.action, undefined);
      assert.match(result.content, /separate requests/i);
      assert.match(result.content, /nothing was changed/i);
      assert.ok(!result.content.includes(department));
      assert.deepEqual(f.writes, []);
    }
  }
});

test('a transfer that makes a team name ambiguous requires an explicit department UUID', async () => {
  const other = '36c555ca-a634-4fb1-8098-6a31046dbcc7';
  const f = fixture(
    'superuser',
    `Transfer ${other} to engineering. For ${department}, grant <@${user}> and revoke ${recipient}.`,
  );
  f.state.departments.push({ department_id: other, team_slug: 'operations' });
  const assign = f.ctx.directory.assignRecruitmentOwner;
  f.ctx.directory.assignRecruitmentOwner = async (args) => {
    const row = f.state.departments.find((d) => d.department_id === args.departmentId);
    row.team_slug = args.teamSlug;
    return assign(args);
  };
  const { action: transfer } = await f.run('recruitment_access', {
    action: 'assign_team',
    department: other,
    team: 'engineering',
  });
  for (const change of [
    { action: 'grant', user },
    { action: 'revoke', recipient },
  ]) {
    const { action } = await f.run('recruitment_access', { ...change, department: 'Engineering' });
    assert.throws(() => combineHelperActions([transfer, action]), RecruitmentOwnershipConflict);
    assert.throws(() => combineHelperActions([action, transfer]), RecruitmentOwnershipConflict);
  }
  assert.deepEqual(f.writes, []);
  const grant = await f.run('recruitment_access', { action: 'grant', department, user });
  const { replies } = await combineHelperActions([transfer, grant.action]).execute();
  assert.deepEqual(
    f.writes.map((write) => write.departmentId),
    [other, department],
  );
  for (const reply of replies) await reply.check();
});

function recruitmentPage(count) {
  const first = '36c555ca-a634-4fb1-8098-6a31046dbcc7';
  const second = '46c555ca-a634-4fb1-8098-6a31046dbcc7';
  const f = fixture('superuser', `${first} ${second} ${department} <@${user}> ${recipient}`);
  f.state.team.slug = 'data_engineering';
  const roles = f.state.departments;
  for (let i = 1; i < count; i++) {
    roles.push({
      department_id: 'aaaaaaaa-bbbb-4ccc-8ddd-' + String(i).padStart(12, '0'),
      team_slug: 'engineering_' + i,
    });
  }
  roles.push({ department_id: first, team_slug: 'design' });
  f.ctx.directory.listManageableRecruitmentRoles = async ({ query }) =>
    roles
      .filter((r) => r.team_slug.includes(query) || r.department_id.includes(query))
      .slice(0, 25);
  const assign = f.ctx.directory.assignRecruitmentOwner;
  f.ctx.directory.assignRecruitmentOwner = async (args) => {
    roles.find((r) => r.department_id === args.departmentId).team_slug = args.teamSlug;
    return assign(args);
  };
  const transfer = { action: 'assign_team', department: first, team: f.state.team.slug };
  const grant = { action: 'grant', department: 'Engineering', user };
  const prepare = async (input) => (await f.run('recruitment_access', input)).action;
  return { ...f, transfer, grant, prepare, roles, second };
}

test('a transfer filling the 25th substring match requires a UUID before confirmation', async () => {
  const f = recruitmentPage(24);
  const revoke = { action: 'revoke', department: 'engineering', recipient };
  for (const change of [f.grant, revoke]) {
    for (const inputs of [
      [f.transfer, change],
      [change, f.transfer],
    ]) {
      const result = await recruitmentReply(f, inputs);
      assert.equal(result.action, undefined);
      assert.match(result.content, /department UUID/i);
      assert.match(result.content, /nothing was changed/i);
    }
  }
  assert.deepEqual(f.writes, []);
  const batch = combineHelperActions([
    await f.prepare(f.transfer),
    await f.prepare({ ...f.grant, department }),
  ]);
  const { replies } = await batch.execute();
  assert.equal(f.writes.length, 2);
  for (const reply of replies) await reply.check();
});

test('count distinct matches across transfers and recheck before any write', async () => {
  const f = recruitmentPage(23);
  const first = await f.prepare(f.transfer);
  const grant = await f.prepare(f.grant);
  const second = await f.prepare({ ...f.transfer, department: f.second });
  assert.throws(() => combineHelperActions([first, grant, second]), RecruitmentOwnershipConflict);
  const batch = combineHelperActions([first, grant]);
  await batch.check();
  f.roles.push({ department_id: f.second, team_slug: 'engineering_extra' });
  await assert.rejects(batch.execute(), RecruitmentOwnershipConflict);
  assert.deepEqual(f.writes, []);
});

test('a transfer below the limit or already in the search keeps both receipts valid', async () => {
  for (const alreadyMatched of [false, true]) {
    const f = recruitmentPage(23);
    if (alreadyMatched) f.roles.at(-1).team_slug = 'web_engineering';
    const batch = combineHelperActions([await f.prepare(f.transfer), await f.prepare(f.grant)]);
    const { replies } = await batch.execute();
    assert.equal(f.writes.length, 2);
    for (const reply of replies) await reply.check();
  }
});

test('a transfer can be combined with an access change in a different department', async () => {
  const f = fixture('superuser');
  const other = '36c555ca-a634-4fb1-8098-6a31046dbcc7';
  f.state.departments[0].team_slug = 'operations';
  f.state.departments.push({ department_id: other, team_slug: 'design' });
  const transfer = await f.run('recruitment_access', {
    action: 'assign_team',
    department,
    team: 'engineering',
  });
  const grant = await f.run('recruitment_access', { action: 'grant', department: 'design', user });
  const batch = combineHelperActions([transfer.action, grant.action]);
  assert.equal(batch.confirm, true);
  await batch.execute();
  assert.deepEqual(
    f.writes.map((write) => write.departmentId),
    [department, other],
  );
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
    const { action } = await f.run('recruitment_access', {
      action: 'revoke',
      recipient,
      department,
    });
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
    const content =
      'Remove ' +
      (cms ? '<@' + user + '>' : recipient) +
      ' from ' +
      label +
      ' and add <@' +
      second +
      '>';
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
        {
          type: 'tool_use',
          id: 'a',
          name,
          input: { ...(cms ? { user } : { recipient }), ...role, action: 'revoke' },
        },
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
        [cms ? 'recipient' : recipient, false],
        ['new', true],
      ],
    );
  }
});

test('a linked member can search team labels and slugs privately in a server', async () => {
  const f = fixture('member');
  f.ctx.directory.listTeams = async ({ activeOnly }) => {
    assert.equal(activeOnly, true);
    return [
      { label: 'Applied AI', slug: 'engineering', active: true },
      { label: 'Engineering @everyone', slug: 'eng2', active: true },
      { label: 'Marketing', slug: 'mkt', active: true },
    ];
  };
  const request = { ...f.request, discordGuildId: '300', checkSurface: async () => {} };
  const result = await f.ctx.toolRegistry.handlers.get('team_list')(
    { query: 'Eng' },
    { request, principal: f.principal },
  );
  assert.deepEqual(result.content, { status: 'private_result' });
  assert.equal(result.action.confirm, false);
  assert.equal(result.action.publicRead, false);
  const reply = await result.action.execute();
  assert.ok(reply.ephemeral && !reply.publicReply);
  assert.match(reply.content, /Applied AI.*engineering/);
  assert.match(reply.content, /Engineering.*eng2/);
  assert.doesNotMatch(reply.content, /Marketing|@everyone/);
  assert.deepEqual(f.writes, []);
});

test('CMS search matches labels and IDs, lists manageable roles, and withholds stale results', async () => {
  const f = fixture();
  f.ctx.directory.listCmsRoleOptions = async () => assert.fail('cannot browse owner options');
  for (const query of [' PrOj ', 'engineering-p']) {
    const result = await f.run('cms_access', { action: 'search', query });
    assert.deepEqual(result.content, { status: 'private_result' });
    assert.ok(!result.action.confirm && !result.action.publicRead);
    const reply = await result.action.execute();
    assert.ok(reply.ephemeral && !reply.publicReply);
    assert.match(reply.content, /Projects.*engineering-page/);
    assert.doesNotMatch(reply.content, /Events/);
  }
  const all = await f.run('cms_access', { action: 'search' });
  assert.match((await all.action.execute()).content, /Events/);
  f.state.roles = ['engineering-page'];
  await assert.rejects(all.action.check());
  const none = await f.run('cms_access', { action: 'search', query: 'events' });
  assert.match((await none.action.execute()).content, /no match/i);
  assert.deepEqual(f.writes, []);
});

test('recruitment search distinguishes multiple IDs for a team and supports UUID fragments', async () => {
  const f = fixture();
  const second = '36c555ca-a634-4fb1-8098-6a31046dbcc7';
  f.state.departments.push({ department_id: second, team_slug: 'engineering' });
  const queries = [];
  f.ctx.directory.listManageableRecruitmentRoles = async ({ requesterId, query }) => {
    assert.equal(requesterId, 'manager');
    queries.push(query);
    return f.state.departments.filter(
      (r) => r.department_id.includes(query) || r.team_slug.includes(query),
    );
  };
  const result = await f.run('recruitment_access', { action: 'search', query: 'ENG' });
  assert.deepEqual(result.content, { status: 'private_result' });
  assert.ok(!result.action.confirm && !result.action.publicRead);
  const reply = await result.action.execute();
  assert.ok(reply.ephemeral && !reply.publicReply);
  assert.ok(reply.content.includes(department) && reply.content.includes(second));
  assert.match(reply.content, /engineering/);
  const id = await f.run('recruitment_access', { action: 'search', query: '36C555' });
  const match = await id.action.execute();
  assert.ok(match.content.includes(second) && !match.content.includes(department));
  assert.ok(queries.includes('eng') && queries.includes('36c555'));
  assert.deepEqual(f.writes, []);
});

test('website search rejects unauthorized callers, injected options and lost permission', async () => {
  for (const name of ['cms_access', 'recruitment_access']) {
    const search = { action: 'search', query: 'eng' };
    assert.equal((await fixture('member').run(name, search)).is_error, true);
    const f = fixture();
    for (const extra of [
      { user },
      { requesterId: 'other' },
      { team: 'engineering' },
      { role: 'events' },
      { department },
      { query: {} },
      { query: 'x'.repeat(65) },
    ]) {
      assert.equal((await f.run(name, { ...search, ...extra })).is_error, true);
    }
    const prepared = await f.run(name, search);
    f.state.caller.access_level = 'member';
    await assert.rejects(prepared.action.execute());
    assert.deepEqual(f.writes, []);
  }
});

test('a simulated helper search sends three private results only to the requester', async () => {
  const f = fixture();
  f.ctx.directory.listTeams = async () => [f.state.team];
  let calls = 0;
  f.ctx.llmClient.chat = async ({ tools }) => {
    calls++;
    assert.ok(tools.find((t) => t.name === 'team_list').input_schema.properties.query);
    return {
      stop_reason: 'tool_use',
      usage: { output_tokens: 100 },
      content_blocks: [
        { type: 'tool_use', id: 'a', name: 'team_list', input: { query: 'eng' } },
        {
          type: 'tool_use',
          id: 'b',
          name: 'cms_access',
          input: { action: 'search', query: 'proj' },
        },
        { type: 'tool_use', id: 'c', name: 'recruitment_access', input: { action: 'search' } },
      ],
    };
  };
  const { action } = await f.ctx.toolExecutor.run({
    request: { ...f.request, discordGuildId: '300', checkSurface: async () => {} },
    principal: f.principal,
    messages: [
      { role: 'user', content: 'Find the teams, collections and departments I can manage.' },
    ],
  });
  assert.ok(!action.confirm && !action.publicRead);
  const token = f.ctx.helperActions.add(action);
  assert.equal(f.ctx.helperActions.take(token, 'other'), null);
  const result = await f.ctx.helperActions.take(token, '100').execute();
  assert.equal(result.replies.length, 3);
  assert.ok(result.replies.every((reply) => reply.ephemeral && !reply.publicReply));
  assert.match(result.replies[0].content, /Engineering/);
  assert.match(result.replies[1].content, /Projects/);
  assert.ok(result.replies[2].content.includes(department));
  assert.equal(calls, 1);
  assert.deepEqual(f.writes, []);
});

test('team search prioritizes exact matches, caps results and tolerates directory reordering', async () => {
  const f = fixture('member');
  const teams = Array.from({ length: 30 }, (_, i) => ({
    slug: 'eng' + i,
    label: 'Engineering team ' + i,
    active: true,
  }));
  teams.push({ slug: 'eng', label: 'Exact choice', active: true });
  f.ctx.directory.listTeams = async () => teams;
  const { action } = await f.run('team_list', { query: 'Eng' });
  const { content } = await action.execute();
  const lines = content.split('\n').filter((line) => line.startsWith('•'));
  assert.equal(lines.length, 25);
  assert.match(lines[0], /Exact choice/);
  assert.match(content, /narrow/i);
  teams.reverse();
  await action.check();
  f.ctx.directory.listTeams = async () => {
    throw new Error('provider unavailable');
  };
  await assert.rejects(action.check());
});

test('a read-only query cannot be smuggled into a grant or owner change', async () => {
  const f = fixture('superuser');
  for (const [name, target] of [
    ['cms_access', { role: 'Projects' }],
    ['recruitment_access', { department }],
  ]) {
    for (const args of [
      { action: 'grant', user },
      { action: 'assign_team', team: 'engineering' },
    ]) {
      assert.ok((await f.run(name, { ...target, ...args, query: 'eng' })).is_error);
    }
  }
  assert.deepEqual(f.writes, []);
});

test('private searches suggest nearby team and collection spellings without correcting IDs', async () => {
  const f = fixture();
  f.ctx.directory.listTeams = async () => [f.state.team];
  f.ctx.directory.listManageableRecruitmentRoles = async ({ requesterId, query }) => {
    assert.equal(requesterId, 'manager');
    return f.state.departments.filter(
      (r) => r.team_slug.includes(query) || r.department_id.includes(query),
    );
  };
  for (const [name, input, expected] of [
    ['team_list', { query: 'engnieering' }, /Engineering/],
    ['cms_access', { action: 'search', query: 'Proejcts' }, /Projects/],
    ['recruitment_access', { action: 'search', query: 'enginering' }, /engineering/],
  ]) {
    const result = await f.run(name, input);
    assert.deepEqual(result.content, { status: 'private_result' });
    const reply = await result.action.execute();
    assert.match(reply.content, /did you mean/i);
    assert.match(reply.content, expected);
  }
  const wrongId = department.slice(0, -1) + '8';
  const { action } = await f.run('recruitment_access', { action: 'search', query: wrongId });
  assert.match((await action.execute()).content, /no matches/i);
  assert.deepEqual(f.writes, []);
});

test('chat lists grants privately and revokes only an explicit original Misty identity', async () => {
  const f = fixture('admin', 'Remove ' + recipient + ' from engineering');
  const lookup = { action: 'list', department: 'engineering', query: 'sam' };
  for (const invalid of [
    { user },
    { requesterId: 'other' },
    { recipient },
    { query: 'x'.repeat(65) },
  ]) {
    assert.ok((await f.run('recruitment_access', { ...lookup, ...invalid })).is_error);
  }
  assert.ok((await fixture('member').run('recruitment_access', lookup)).is_error);
  const listing = await f.run('recruitment_access', lookup);
  assert.deepEqual(listing.content, { status: 'private_result' });
  assert.equal(listing.action.publicRead, false);
  assert.equal(listing.action.confirm, false);
  const result = await listing.action.execute();
  assert.equal(result.ephemeral, true);
  assert.match(result.content, /Original Sam/);
  assert.ok(result.content.includes(recipient));
  const revoke = { action: 'revoke', department: 'engineering', recipient };
  const { action } = await f.run('recruitment_access', revoke);
  assert.match(action.summary, /Original Sam/);
  assert.ok(action.summary.includes(recipient));
  assert.equal(action.confirm, true);
  assert.deepEqual(f.writes, []);
  f.state.target.id = 'new-discord-owner';
  await action.execute();
  assert.deepEqual(f.writes, [
    {
      command: 'recruitment-access',
      requesterId: 'manager',
      personId: recipient,
      departmentId: department,
      grant: false,
    },
  ]);
  f.state.grants = [];
  await action.check();
  await assert.rejects(listing.action.check());
  assert.ok((await f.run('recruitment_access', revoke)).is_error);
  f.state.departments = [];
  await assert.rejects(action.check());
});

test('recruitment revoke rejects a mention, invented ID or stale grant before writing', async () => {
  const f = fixture();
  const revoke = { action: 'revoke', department, recipient };
  for (const input of [
    { action: 'revoke', department, user },
    { ...revoke, user },
    { ...revoke, recipient: user },
  ])
    assert.ok((await f.run('recruitment_access', input)).is_error);
  const guessed = fixture('admin', 'Remove someone from engineering ' + department);
  assert.ok((await guessed.run('recruitment_access', revoke)).is_error);
  const { action } = await f.run('recruitment_access', revoke);
  f.state.grants = [];
  await assert.rejects(action.execute());
  assert.deepEqual(f.writes, []);
});
