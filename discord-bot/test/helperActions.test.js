import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createAppContext } from '../src/context.js';
import { wireDiscordClient } from '../src/adapters/discord/index.js';
import { commands } from '../src/commands/index.js';
import { sendHelperReply } from '../src/adapters/discord/mentions.js';
import * as mentions from '../src/adapters/discord/mentions.js';
import { createTeamService } from '../src/services/teamService.js';
import { combineHelperActions } from '../src/helperActions.js';

function fixture() {
  const ctx = createAppContext({ helperToolsEnabled: true });
  const handlers = {};
  wireDiscordClient(
    {
      on: (name, fn) => {
        handlers[name] = fn;
      },
      user: { id: 'bot' },
    },
    { commands, appContext: ctx },
  );
  const privateMessages = [],
    publicMessages = [];
  const message = {
    author: { id: 'owner', createDM: async () => ({ send: async (p) => privateMessages.push(p) }) },
  };
  let allowed = true,
    executed = 0;
  const action = {
    userId: 'owner',
    summary: '/team rename\n{"slug":"infra","new_label":"Private name"}',
    confirm: true,
    check: async () => {
      if (!allowed) throw new Error('Permission revoked');
    },
    execute: async () => {
      executed++;
      return { content: 'Private result', ephemeral: false };
    },
  };
  const send = async (p) => publicMessages.push(p);
  return {
    ctx,
    handlers,
    message,
    action,
    send,
    privateMessages,
    publicMessages,
    revoke: () => {
      allowed = false;
    },
    executed: () => executed,
  };
}

function button(customId, userId = 'owner') {
  const replies = [];
  return {
    customId,
    user: { id: userId },
    replies,
    deferred: false,
    ephemeral: true,
    isButton: () => true,
    isAutocomplete: () => false,
    isChatInputCommand: () => false,
    async deferReply() {
      this.deferred = true;
    },
    async editReply(p) {
      replies.push(p);
      this.replied = true;
    },
    async followUp(p) {
      replies.push(p);
    },
  };
}

function buttonId(messages, label) {
  return messages
    .flatMap((p) => p.components ?? [])
    .flatMap((r) => r.components)
    .find((b) => b.label === label)?.custom_id;
}

test('mixed mention and name/email removals share private review and execute once', async (t) => {
  const f = fixture();
  const issueToken = t.mock.method(f.ctx.helperActions, 'add');
  f.message.guildId = 'guild';
  f.message.author.createDM = async () => assert.fail('Thread actions must not open a DM');
  const admin = { id: 'admin', active: true, access_level: 'admin' };
  const people = {
    101: { id: 'p1', display_name: 'Alex', primary_email: 'alex@example.org', active: true },
    202: { id: 'p2', display_name: 'Sam', primary_email: 'sam@example.org', active: true },
  };
  const active = new Set(['p1', 'p2']);
  const ended = [];
  f.ctx.directory = {
    getPersonByDiscordId: async (id) => (id === 'owner' ? admin : people[id]),
    searchPeople: async (query) => {
      assert.deepEqual(query, { name: 'sam', email: 'sam@example.org' });
      return { matches: [people[202]], has_more: false, needs_disambiguation: false };
    },
    getPerson: async (id) => Object.values(people).find((person) => person.id === id),
    getTeam: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
    getTeamBySlug: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
    listMemberships: async ({ personId }) => (active.has(personId) ? [{ id: personId }] : []),
    endMembership: async (id) => {
      ended.push(id);
      assert.ok(active.delete(id), 'each membership is ended only once');
    },
  };
  f.ctx.teamService = createTeamService({ directory: f.ctx.directory });
  let modelCalls = 0;
  f.ctx.llmClient.chat = async () => {
    assert.equal(++modelCalls, 1, 'private action results must not be replayed');
    return {
      stop_reason: 'tool_use',
      content_blocks: ['101', { name: 'Sam', email: 'sam@example.org' }].map((user, index) => ({
        type: 'tool_use',
        id: String(index),
        name: 'team_remove',
        input: { user, team: 'infra' },
      })),
    };
  };
  const result = await f.ctx.toolExecutor.run({
    messages: [{ role: 'user', content: 'Remove <@101> and Sam (sam@example.org) from infra' }],
    principal: { person: admin },
    request: { discordUserId: 'owner', discordGuildId: 'guild', sourceChannelId: 'thread' },
  });
  assert.match(result.action.summary, /Alex/);
  assert.match(result.action.summary, /Sam/);
  assert.match(result.action.summary, /Infrastructure/);
  await sendHelperReply(f.send, result, { message: f.message, appContext: f.ctx });
  assert.equal(active.size, 2);
  assert.equal(f.privateMessages.length, 0);
  const reviewId = buttonId(f.publicMessages, 'Review privately');
  assert.equal(issueToken.mock.callCount(), 1);
  const issued = issueToken.mock.calls[0].result;
  assert.match(issued, /^[A-Za-z0-9_-]{24}$/);
  assert.equal(reviewId, `helper:review:${issued}`);
  const publicFields = JSON.stringify(f.publicMessages, (key, value) =>
    key === 'custom_id' && value === reviewId ? 'helper:review' : value,
  );
  assert.doesNotMatch(publicFields, /Alex|Sam|Infrastructure|example\.org|p1|p2/);
  const intruder = button(reviewId, 'intruder');
  await f.handlers.interactionCreate(intruder);
  assert.doesNotMatch(JSON.stringify(intruder.replies), /Alex|Sam/);
  const review = button(reviewId);
  review.deferReply = async (payload) => {
    assert.equal(payload.flags, 64);
    review.deferred = true;
  };
  await f.handlers.interactionCreate(review);
  assert.match(JSON.stringify(review.replies), /Alex/);
  assert.match(JSON.stringify(review.replies), /Sam/);
  assert.equal(active.size, 2);
  const confirmId = buttonId(review.replies, 'Confirm');
  assert.ok(confirmId);
  const forgedConfirmation = button(confirmId, 'intruder');
  await f.handlers.interactionCreate(forgedConfirmation);
  assert.equal(active.size, 2);
  assert.doesNotMatch(JSON.stringify(forgedConfirmation.replies), /Alex|Sam|example.org/);
  const confirmed = button(confirmId);
  await Promise.all([
    f.handlers.interactionCreate(confirmed),
    f.handlers.interactionCreate(button(confirmId)),
  ]);
  assert.equal(active.size, 0);
  assert.deepEqual(ended, ['p1', 'p2']);
  assert.match(JSON.stringify(confirmed.replies), /Removed.*Alex/);
  assert.match(JSON.stringify(confirmed.replies), /Removed.*Sam/);
  assert.equal(confirmed.replies[1].flags, 64, 'later results stay ephemeral');
});

test('an unexpected removal failure stops later writes and reports partial results privately without retry', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => assert.fail('Unexpected network request'));
  const errors = [];
  t.mock.method(console, 'error', (...args) => errors.push(args));
  const f = fixture();
  f.message.guildId = 'guild';
  f.message.author.createDM = async () => assert.fail('Thread actions must not open a DM');
  const admin = { id: 'admin', active: true, access_level: 'admin' };
  const ended = [];
  f.ctx.directory = {
    getPersonByDiscordId: async (id) =>
      id === 'owner' ? admin : { id, display_name: `Member ${id}` },
    getPerson: async (id) => ({ id, display_name: `Member ${id}` }),
    getTeam: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
    getTeamBySlug: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
    listMemberships: async ({ personId }) => [{ id: personId }],
    endMembership: async (id) => {
      ended.push(id);
      if (id === '202') throw new Error('Sensitive backend detail');
    },
  };
  f.ctx.teamService = createTeamService({ directory: f.ctx.directory });
  let modelCalls = 0;
  f.ctx.llmClient.chat = async () => {
    assert.equal(++modelCalls, 1, 'private action results must not be replayed');
    return {
      stop_reason: 'tool_use',
      content_blocks: ['101', '202', '303'].map((user) => ({
        type: 'tool_use',
        id: user,
        name: 'team_remove',
        input: { user, team: 'infra' },
      })),
    };
  };
  const result = await f.ctx.toolExecutor.run({
    messages: [{ role: 'user', content: 'Remove all three members from infra' }],
    principal: { person: admin },
    request: { discordUserId: 'owner', discordGuildId: 'guild', sourceChannelId: 'thread' },
  });
  await sendHelperReply(f.send, result, { message: f.message, appContext: f.ctx });
  const review = button(buttonId(f.publicMessages, 'Review privately'));
  await f.handlers.interactionCreate(review);
  assert.deepEqual(ended, [], 'no writes before confirmation');
  const confirmId = buttonId(review.replies, 'Confirm');
  const confirmed = button(confirmId);
  await f.handlers.interactionCreate(confirmed);
  await f.handlers.interactionCreate(button(confirmId));
  assert.deepEqual(ended, ['101', '202']);
  assert.match(JSON.stringify(confirmed.replies), /Removed.*Member 101/);
  assert.match(JSON.stringify(confirmed.replies), /Action 2.*remaining actions were not run/);
  assert.equal(confirmed.replies[1].flags, 64);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /Member|Infrastructure/);
  assert.doesNotMatch(JSON.stringify([confirmed.replies, errors]), /Sensitive backend detail/);
});

test('cancelling a private batch consumes every proposed action without executing any', async () => {
  const f = fixture();
  f.message.guildId = 'guild';
  const action = combineHelperActions([{ ...f.action }, { ...f.action }]);
  await sendHelperReply(f.send, { action }, { message: f.message, appContext: f.ctx });
  const review = button(buttonId(f.publicMessages, 'Review privately'));
  await f.handlers.interactionCreate(review);
  const cancel = button(buttonId(review.replies, 'Cancel'));
  await f.handlers.interactionCreate(cancel);
  const confirm = button(buttonId(review.replies, 'Confirm'));
  await f.handlers.interactionCreate(confirm);
  assert.equal(f.executed(), 0);
  assert.match(JSON.stringify(cancel.replies), /Cancelled/);
  assert.match(JSON.stringify(confirm.replies), /expired|already used/);
});

test('server reads wait for a requester-only ephemeral interaction without opening DMs', async () => {
  const f = fixture();
  f.message.guildId = 'guild';
  f.action.confirm = false;
  let dmAttempts = 0;
  f.message.author.createDM = async () => {
    dmAttempts++;
    return { send: async (p) => f.privateMessages.push(p) };
  };
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  assert.equal(dmAttempts, 0);
  assert.equal(f.executed(), 0);
  const id = buttonId(f.publicMessages, 'View privately');
  assert.ok(id);
  const interaction = button(id);
  await f.handlers.interactionCreate(interaction);
  assert.equal(f.executed(), 1);
  assert.match(JSON.stringify(interaction.replies), /Private result/);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /Private result/);
});

for (const save of [undefined, false, true]) {
  test(`record helper preview and confirmation preserve the save option (${save})`, async () => {
    const f = fixture();
    const person = { id: 'p1', active: true, access_level: 'member' };
    const voiceChannel = { id: 'voice' };
    const starts = [];
    f.ctx.directory.getPersonByDiscordId = async () => person;
    f.ctx.meetingSurface = {
      activeSession: () => null,
      start: async (args) => {
        starts.push(args);
        return { status: 'recording' };
      },
    };
    f.message.channel = { id: 'text', permissionsFor: () => ({ has: () => true }) };
    f.message.guild = {
      id: 'guild',
      members: { fetch: async () => ({ voice: { channel: voiceChannel } }) },
      channels: { fetch: async () => f.message.channel },
    };
    const request = mentions.createHelperRequest(f.message, f.ctx, 'bot');
    const { action } = await f.ctx.toolRegistry.handlers.get('record_start')(
      { name: 'Review', ...(save !== undefined && { save }) },
      { request, principal: { person } },
    );
    await sendHelperReply(f.send, { action }, { message: f.message, appContext: f.ctx });
    assert.equal(starts.length, 0);
    const review = button(buttonId(f.publicMessages, 'Review privately'));
    await f.handlers.interactionCreate(review);
    const confirmation = button(buttonId(review.replies, 'Confirm'));
    await f.handlers.interactionCreate(confirmation);
    assert.equal(starts.length, 1);
    assert.equal(starts[0].save, save ?? true);
    assert.equal(starts[0].requesterId, 'owner');
    assert.equal(starts[0].name, 'Review');
    assert.equal(starts[0].textChannel.id, 'text');
    assert.match(
      JSON.stringify(review.replies),
      save === false ? /Google Doc: no/ : /Google Doc: yes/,
    );
  });
}

// Keep the executor, registry, authorization, router and delivery real. Only
// external model/directory/meeting/Discord boundaries are replaced.
async function commandAction(f, name, input = {}, generate = () => {}) {
  const person = { id: 'p1', display_name: 'Alex', active: true, access_level: 'admin' };
  let calls = 0;
  f.ctx.directory = {
    getPersonByDiscordId: async () => person,
    getTeamBySlug: async () => ({ id: 't1', slug: 'infra' }),
    updateTeam: async (_id, patch) => {
      calls++;
      return { id: 't1', ...patch };
    },
  };
  f.ctx.teamService = createTeamService({ directory: f.ctx.directory });
  f.ctx.llmClient.chat = async () => {
    generate();
    return {
      stop_reason: 'tool_use',
      content_blocks: [{ type: 'tool_use', id: 't', name, input }],
    };
  };
  const result = await f.ctx.toolExecutor.run({
    messages: [{ role: 'user', content: 'Please help' }],
    principal: { person },
    context: { onBehalfOf: person.id },
    request: {
      discordUserId: 'owner',
      runMeeting: async ({ commandName, options }) => {
        assert.equal(commandName, 'qna');
        assert.deepEqual(options, { question: 'When?' });
        calls++;
        return { content: 'Private meeting answer' };
      },
    },
  });
  assert.equal(result.outcome, 'action');
  f.action = result.action;
  return { calls: () => calls, person };
}

test('closed DM sends defer Q&A until the private button and execute it only once', async () => {
  const f = fixture();
  const qna = await commandAction(f, 'qna', { question: 'When?' });
  f.message.author.createDM = async () => ({
    send: async () => {
      throw Object.assign(new Error('Cannot send messages to this user'), { code: 50007 });
    },
  });
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  const before = qna.calls();
  const id = buttonId(f.publicMessages, 'View privately');
  assert.ok(id);
  const i = button(id);
  await Promise.all([f.handlers.interactionCreate(i), f.handlers.interactionCreate(button(id))]);
  assert.deepEqual({ before, after: qna.calls() }, { before: 0, after: 1 });
  assert.match(JSON.stringify(i.replies), /Private meeting answer/);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /Private meeting answer/);
});

test('a result delivery failure after execution never offers a retry button', async () => {
  const f = fixture();
  f.action.confirm = false;
  f.message.author.createDM = async () => ({
    send: async (payload) => {
      if (payload.content === 'Private result') throw new Error('Delivery failed after execution');
    },
  });
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  assert.equal(f.executed(), 1);
  assert.equal(buttonId(f.publicMessages, 'View privately'), undefined);
  assert.match(JSON.stringify(f.publicMessages), /not retried|not run again/i);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /Private result/);
});

test('a partial DM result failure cannot rerun Q&A through fallback', async () => {
  const f = fixture();
  const qna = await commandAction(f, 'qna', { question: 'When?' });
  const execute = f.action.execute;
  f.action.execute = async () => {
    await execute();
    return { content: 'Private meeting answer\n'.repeat(150) };
  };
  let resultParts = 0;
  f.message.author.createDM = async () => ({
    send: async (p) => {
      if (p.content.includes('Private meeting answer') && ++resultParts === 2) {
        throw new Error('Second part failed');
      }
      f.privateMessages.push(p);
    },
  });
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  assert.equal(qna.calls(), 1);
  assert.equal(resultParts, 2);
  assert.equal(buttonId(f.publicMessages, 'View privately'), undefined);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /Private meeting answer/);
});

test('a failed execution is consumed and never offered again', async () => {
  const f = fixture();
  f.action.confirm = false;
  let attempts = 0;
  f.action.execute = async () => {
    attempts++;
    throw new Error('Backend failure');
  };
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  assert.equal(attempts, 1);
  assert.equal(buttonId(f.publicMessages, 'View privately'), undefined);
  assert.match(JSON.stringify(f.publicMessages), /not retried/i);
  // The failed action must not occupy a pending slot.
  for (let i = 0; i < 8; i++) f.ctx.helperActions.add({ ...f.action });
});

test('concurrent presentations reserve the final pending slot before awaiting delivery', async () => {
  const f = fixture();
  f.action.confirm = false;
  for (let i = 0; i < 7; i++) f.ctx.helperActions.add({ ...f.action });
  let release;
  const blocked = new Promise((resolve) => {
    release = resolve;
  });
  f.message.author.createDM = async () => {
    await blocked;
    throw new Error('Closed DMs');
  };
  const first = sendHelperReply(
    f.send,
    { action: { ...f.action } },
    { message: f.message, appContext: f.ctx },
  );
  await sendHelperReply(
    f.send,
    { action: { ...f.action } },
    { message: f.message, appContext: f.ctx },
  );
  assert.match(JSON.stringify(f.publicMessages), /too many pending/i);
  release();
  await first;
  assert.equal(f.executed(), 0);
  assert.ok(buttonId(f.publicMessages, 'View privately'));
});

test('closed-DM confirmation gets one full window after private review; reviewing again cannot extend it', async (t) => {
  const f = fixture();
  const epoch = Date.now();
  let clock = 0;
  t.mock.method(Date, 'now', () => epoch + clock);
  t.mock.method(performance, 'now', () => clock);
  const write = await commandAction(f, 'team_rename', { slug: 'infra', new_label: 'New label' });
  f.message.author.createDM = async () => ({
    send: async () => {
      throw new Error('Closed DMs');
    },
  });
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  const reviewId = buttonId(f.publicMessages, 'Review privately');
  clock = 110000;
  const i = button(reviewId);
  await f.handlers.interactionCreate(i);
  const confirmId = buttonId(i.replies, 'Confirm');
  assert.ok(confirmId);
  assert.equal(write.calls(), 0);
  clock = 220000;
  await f.handlers.interactionCreate(button(reviewId));
  assert.equal(write.calls(), 0);
  clock = 230000;
  const expired = button(confirmId);
  await f.handlers.interactionCreate(expired);
  assert.equal(write.calls(), 0);
  assert.match(JSON.stringify(expired.replies), /expired/);
});

test('a fresh confirmation window still rejects a revoked directory permission', async (t) => {
  const f = fixture();
  let clock = 0;
  const epoch = Date.now();
  t.mock.method(Date, 'now', () => epoch + clock);
  t.mock.method(performance, 'now', () => clock);
  const write = await commandAction(
    f,
    'team_rename',
    { slug: 'infra', new_label: 'New label' },
    () => {
      clock = 70000;
    },
  );
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  clock = 150000;
  write.person.access_level = 'member';
  const i = button(buttonId(f.privateMessages, 'Confirm'));
  await f.handlers.interactionCreate(i);
  assert.equal(write.calls(), 0);
  assert.match(JSON.stringify(i.replies), /permissions/);
});

for (const limit of ['requester', 'global']) {
  test(`the ${limit} pending cap rejects before checks, DM delivery or execution with a capacity message`, async () => {
    const f = fixture();
    f.action.confirm = false;
    for (let i = 0; i < (limit === 'requester' ? 8 : 500); i++) {
      f.ctx.helperActions.add({
        ...f.action,
        userId: limit === 'requester' ? 'owner' : `user-${i}`,
      });
    }
    let checks = 0,
      deliveries = 0;
    f.action.check = async () => {
      checks++;
    };
    f.message.author.createDM = async () => ({
      send: async () => {
        deliveries++;
        throw new Error('Closed DMs');
      },
    });
    await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
    assert.deepEqual(
      { checks, deliveries, executions: f.executed() },
      { checks: 0, deliveries: 0, executions: 0 },
    );
    assert.match(JSON.stringify(f.publicMessages), /too many pending|capacity/i);
    assert.doesNotMatch(JSON.stringify(f.publicMessages), /permissions|expired/i);
  });
}

for (const surface of ['read button', 'review button', 'private preview']) {
  test(`${surface} only counts a usable action at delivery`, async (t) => {
    let now = 0;
    t.mock.method(Date, 'now', () => now);
    for (const elapsed of [119999, 120000]) {
      const f = fixture();
      const sent = [];
      f.action.confirm = surface !== 'read button';
      const deliver = async (payload) => {
        sent.push(payload);
        if (payload.components?.length) now += elapsed;
      };
      if (surface === 'private preview') {
        f.message.author.createDM = async () => ({ send: deliver });
      } else {
        f.message.guildId = 'guild';
      }
      const result = await sendHelperReply(
        deliver,
        { action: f.action },
        {
          message: f.message,
          appContext: f.ctx,
        },
      );
      const token = sent
        .find((p) => p.components)
        ?.components[0].components[0].custom_id.split(':')[2];
      assert.ok(token);
      assert.equal(Boolean(f.ctx.helperActions.get(token, 'owner')), elapsed < 120000);
      assert.equal(result, elapsed < 120000 ? 'action' : 'timeout');
      assert.equal(sent.filter((p) => p.components?.length).length, 1);
      assert.equal(f.executed(), 0);
    }
  });
}

test('a button claimed before its send acknowledgement counts as delivered', async (t) => {
  const f = fixture();
  f.message.guildId = 'guild';
  f.action.confirm = false;
  let now = 0;
  t.mock.method(Date, 'now', () => now);
  const result = await sendHelperReply(
    async (payload) => {
      await f.handlers.interactionCreate(button(buttonId([payload], 'View privately')));
      now += 120000;
    },
    { action: f.action },
    { message: f.message, appContext: f.ctx },
  );
  assert.equal(f.executed(), 1);
  assert.equal(result, 'action');
});

test('delivery acknowledgement and expiry extension use one clock observation', async (t) => {
  let readings;
  t.mock.method(Date, 'now', () => readings?.shift() ?? (readings ? 120000 : 0));
  for (const direct of [false, true]) {
    const f = fixture();
    readings = null;
    f.action.confirm = direct;
    let token;
    const send = async (payload) => {
      if (payload.components) {
        token = payload.components[0].components[0].custom_id.split(':')[2];
        readings = [119999, 120000];
      }
    };
    if (direct) f.message.author.createDM = async () => ({ send });
    else f.message.guildId = 'guild';
    const result = await sendHelperReply(
      send,
      { action: f.action },
      {
        message: f.message,
        appContext: f.ctx,
      },
    );
    assert.equal(result, 'action');
    assert.equal(f.ctx.helperActions.get(token, 'owner'), f.action);
  }
});

test('a real click establishes button delivery even when the acknowledgement fails', async () => {
  for (const claimed of [false, true]) {
    const f = fixture();
    f.message.guildId = 'guild';
    f.action.confirm = false;
    const notices = [];
    const result = await sendHelperReply(
      async (payload) => {
        if (!payload.components) return notices.push(payload.content);
        if (claimed)
          await f.handlers.interactionCreate(button(buttonId([payload], 'View privately')));
        throw new DOMException('acknowledgement lost', 'TimeoutError');
      },
      { action: f.action },
      { message: f.message, appContext: f.ctx },
    );
    assert.equal(result, claimed ? 'action' : 'timeout');
    assert.equal(notices.length, claimed ? 0 : 1);
    assert.equal(f.executed(), claimed ? 1 : 0);
  }
});

test('a read whose reservation expires before its claim reports timeout', async (t) => {
  let now = 0;
  t.mock.method(Date, 'now', () => now);
  for (const guild of [true, false]) {
    for (const elapsed of [119999, 120000]) {
      const f = fixture();
      f.action.confirm = false;
      if (guild) {
        f.message.guildId = 'guild';
        f.action.publicRead = true;
        f.action.execute = async () => ({ publicReply: { payload: { content: 'read' } } });
      }
      f.action.check = async () => {
        now = elapsed;
      };
      now = 0;
      const result = await sendHelperReply(
        f.send,
        { action: f.action },
        { message: f.message, appContext: f.ctx },
      );
      assert.equal(result, elapsed < 120000 ? 'action' : 'timeout');
    }
  }
});

for (const clickAfter of [119999, 120000]) {
  test(`confirmation uses the presentation clock after slow generation and preview (click +${clickAfter}ms)`, async (t) => {
    const f = fixture();
    const epoch = Date.now();
    let clock = 0;
    t.mock.method(Date, 'now', () => epoch + clock);
    t.mock.method(performance, 'now', () => clock);
    const write = await commandAction(
      f,
      'team_rename',
      { slug: 'infra', new_label: 'New label' },
      () => {
        clock = 70000;
      },
    );
    f.message.author.createDM = async () => ({
      send: async (p) => {
        clock += 10000;
        f.privateMessages.push(p);
      },
    });
    await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
    assert.equal(write.calls(), 0);
    const id = buttonId(f.privateMessages, 'Confirm');
    assert.ok(id);
    clock += clickAfter;
    const i = button(id);
    await f.handlers.interactionCreate(i);
    assert.equal(write.calls(), clickAfter < 120000 ? 1 : 0);
    if (clickAfter === 120000) assert.match(JSON.stringify(i.replies), /expired/);
    await f.handlers.interactionCreate(button(id));
    assert.equal(write.calls(), clickAfter < 120000 ? 1 : 0);
  });
}

test('write proposals send private details and do not execute until the requester confirms once', async () => {
  const f = fixture();
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  assert.equal(f.executed(), 0);
  assert.match(JSON.stringify(f.privateMessages), /Private name/);
  assert.equal(JSON.stringify(f.publicMessages).includes('Private name'), false);
  const customId = f.privateMessages
    .flatMap((p) => p.components ?? [])
    .flatMap((r) => r.components)
    .find((b) => b.label === 'Confirm').custom_id;
  const intruder = button(customId, 'someone-else');
  await f.handlers.interactionCreate(intruder);
  assert.equal(f.executed(), 0);
  assert.equal(JSON.stringify(intruder.replies).includes('Private name'), false);
  await Promise.all([
    f.handlers.interactionCreate(button(customId)),
    f.handlers.interactionCreate(button(customId)),
  ]);
  assert.equal(f.executed(), 1);
});

test('revocation after a proposal blocks the confirmation', async () => {
  const f = fixture();
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  const id = f.privateMessages
    .flatMap((p) => p.components ?? [])
    .flatMap((r) => r.components)
    .find((b) => b.label === 'Confirm').custom_id;
  f.revoke();
  await f.handlers.interactionCreate(button(id));
  assert.equal(f.executed(), 0);
});

test('closed DMs offer private review without exposing proposal arguments publicly', async () => {
  const f = fixture();
  f.message.author.createDM = async () => {
    throw new Error('DM closed');
  };
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  assert.equal(JSON.stringify(f.publicMessages).includes('Private name'), false);
  const id = f.publicMessages
    .flatMap((p) => p.components ?? [])
    .flatMap((r) => r.components)[0].custom_id;
  const i = button(id);
  await f.handlers.interactionCreate(i);
  assert.match(JSON.stringify(i.replies), /Private name/);
  assert.equal(f.executed(), 0);
});

test('a failed private preview never exposes a confirmation button', async () => {
  const f = fixture();
  f.message.author.createDM = async () => {
    throw new Error('DM closed');
  };
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  const id = f.publicMessages
    .flatMap((p) => p.components ?? [])
    .flatMap((r) => r.components)[0].custom_id;
  const i = button(id);
  let failed = false;
  i.editReply = async (payload) => {
    if (!failed) {
      failed = true;
      throw new Error('Discord delivery failure');
    }
    i.replies.push(payload);
    i.replied = true;
  };
  await f.handlers.interactionCreate(i);
  assert.equal(JSON.stringify(i.replies).includes('Confirm'), false);
  assert.equal(f.executed(), 0);
});

test('a failed public acknowledgement does not invalidate a delivered private confirmation', async () => {
  const f = fixture();
  await sendHelperReply(
    async () => {
      throw new Error('Thread deleted');
    },
    { action: f.action },
    { message: f.message, appContext: f.ctx },
  ).catch(() => {});
  const id = f.privateMessages
    .flatMap((p) => p.components ?? [])
    .flatMap((r) => r.components)
    .find((b) => b.label === 'Confirm').custom_id;
  await f.handlers.interactionCreate(button(id));
  assert.equal(f.executed(), 1);
});

test('read results go to the requester and never to the channel', async () => {
  const f = fixture();
  f.action.confirm = false;
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  assert.equal(f.executed(), 1);
  assert.match(JSON.stringify(f.privateMessages), /Private result/);
  assert.equal(JSON.stringify(f.publicMessages).includes('Private result'), false);
});

test('pending actions are bounded, expire, and are inaccessible to another user', (t) => {
  const f = fixture();
  assert.ok(f.ctx.helperActions, 'pending action store must be wired');
  const token = f.ctx.helperActions.add(f.action);
  assert.equal(f.ctx.helperActions.get(token, 'other'), null);
  assert.equal(f.ctx.helperActions.take(token, 'owner'), f.action);
  assert.equal(f.ctx.helperActions.take(token, 'owner'), null);
  const expiring = f.ctx.helperActions.add(f.action);
  const later = Date.now() + 120001;
  t.mock.method(Date, 'now', () => later);
  assert.equal(f.ctx.helperActions.get(expiring, 'owner'), null);
  for (let i = 0; i < 8; i++) f.ctx.helperActions.add(f.action);
  assert.throws(() => f.ctx.helperActions.add(f.action), /pending/);
});

test('meeting tools bind the exact source thread and re-fetch the requester voice state', async () => {
  let fetched = [],
    seen;
  const voiceChannel = { id: 'voice-now' };
  const message = {
    author: { id: 'owner', username: 'alex' },
    guild: {
      id: 'guild',
      members: {
        fetch: async (id) => {
          fetched.push(id);
          return { voice: { channel: voiceChannel } };
        },
      },
      channels: { fetch: async () => message.channel },
    },
    channel: {
      id: 'source-thread',
      parentId: 'parent',
      isThread: () => true,
      permissionsFor: () => ({ has: () => true }),
    },
  };
  let session = { sessionId: 'first', name: 'First meeting' };
  let stopped = 0;
  const ctx = {
    meetingSurface: {
      activeSession: () => session,
      stop: async () => {
        stopped++;
        return { status: 'stopped' };
      },
      qna: async (args) => {
        seen = args;
        return { status: 'wrong-channel', channelId: 'other' };
      },
      status: () => ({ status: 'not-recording' }),
    },
  };
  const request = mentions.createHelperRequest?.(message, ctx, 'bot');
  assert.ok(request, 'trusted helper request must be constructed by the Discord adapter');
  assert.equal(request.discordUserId, 'owner');
  assert.equal(request.discordChannelId, 'parent');
  const reply = await request.runMeeting({ commandName: 'qna', options: { question: 'When?' } });
  assert.deepEqual(seen, { guildId: 'guild', channelId: 'source-thread', question: 'When?' });
  assert.match(reply.content, /other/);
  const status = await request.runMeeting({
    commandName: 'record',
    subcommand: 'status',
    options: {},
  });
  assert.match(status.content, /voice-now/);
  assert.ok(fetched.some((value) => value === 'owner' || value.user === 'owner'));
  session = { sessionId: 'replacement', name: 'Replacement meeting' };
  const stop = await request.runMeeting({ commandName: 'record', subcommand: 'stop', options: {} });
  assert.equal(stopped, 0);
  assert.match(stop.content, /changed|ended/);
  message.channel.permissionsFor = () => ({ has: () => false });
  await assert.rejects(
    request.runMeeting({ commandName: 'qna', options: { question: 'When?' } }),
    /access/,
  );
});

test('a Discord mention authenticates its author and publicly delivers the real team list without a button', async (t) => {
  const privateMessages = [],
    publicMessages = [],
    identities = [];
  let modelCalls = 0;
  const person = { id: 'p1', display_name: 'Alex', active: true, access_level: 'member' };
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.startsWith('http://directory/people/by-identifier/discord/')) {
      identities.push(url.split('/').at(-1));
      return Response.json(person);
    }
    if (url.startsWith('http://directory/teams'))
      return Response.json([{ id: 't1', slug: 'infra', label: 'Infrastructure' }]);
    if (url.startsWith('http://directory/memberships')) return Response.json([]);
    if (url === 'http://llm/chat') {
      modelCalls++;
      const body = JSON.parse(options.body);
      assert.ok(body.tools.some((tool) => tool.name === 'team_list'));
      assert.equal(JSON.stringify(body.messages).includes('FUTURE_ATTACK'), false);
      return Response.json({
        content: '',
        stop_reason: 'tool_use',
        content_blocks: [{ type: 'tool_use', id: 't1', name: 'team_list', input: {} }],
      });
    }
    assert.fail(`Unexpected offline request: ${url}`);
  });
  const ctx = createAppContext({
    helperToolsEnabled: true,
    directoryBaseUrl: 'http://directory',
    directoryApiKey: 'fake',
    llmBaseUrl: 'http://llm',
    llmApiKey: 'fake',
  });
  const channel = {
    id: '222222222222222222',
    parentId: '333333333333333333',
    isThread: () => true,
    permissionsFor: () => ({ has: () => true }),
    send: async (p) => publicMessages.push(p),
    sendTyping: async () => {},
    messages: {
      fetch: async () =>
        new Map([
          ['current', message],
          ['future', { id: '101', content: 'FUTURE_ATTACK', author: { id: 'attacker' } }],
        ]),
    },
  };
  const message = {
    id: '100',
    content: '<@bot> list teams',
    channel,
    author: {
      id: '111111111111111111',
      username: 'alex',
      createDM: async () => ({ send: async (p) => privateMessages.push(p) }),
    },
    guild: {
      id: '444444444444444444',
      members: {
        fetch: async (arg) => {
          assert.deepEqual(arg, { user: '111111111111111111', force: true });
          return {};
        },
      },
      channels: {
        fetch: async (_id, options) => {
          assert.equal(options.force, true);
          return channel;
        },
      },
    },
  };
  await mentions.handleMention(message, { appContext: ctx, botId: 'bot' });
  assert.equal(modelCalls, 1);
  assert.ok(identities.length >= 3);
  assert.ok(identities.every((id) => id === '111111111111111111'));
  assert.equal(privateMessages.length, 0, 'mentions never open a DM');
  assert.equal(buttonId(publicMessages, 'View privately'), undefined);
  assert.match(JSON.stringify(publicMessages), /Infrastructure/);
  assert.deepEqual(publicMessages[0].allowedMentions, { parse: [] });
});

test('mixed batches publish only explicitly public results after the private interaction', async () => {
  const f = fixture();
  f.message.guildId = 'guild';
  const publicAction = {
    ...f.action,
    confirm: false,
    publicRead: true,
    execute: async () => ({
      content: 'Shared directory',
      publicReply: { payload: { content: 'Shared directory' } },
    }),
  };
  const privateAction = { ...f.action, confirm: false };
  const action = combineHelperActions([publicAction, privateAction]);
  await sendHelperReply(f.send, { action }, { message: f.message, appContext: f.ctx });
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /Shared directory|Private result/);
  const interaction = button(buttonId(f.publicMessages, 'View privately'));
  await f.handlers.interactionCreate(interaction);
  assert.match(JSON.stringify(f.publicMessages), /Shared directory/);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /Private result/);
  assert.match(JSON.stringify(interaction.replies), /Private result/);
  assert.equal(f.executed(), 1);
});

test('public reads recheck access between message parts and never offer a retry', async () => {
  const f = fixture();
  f.message.guildId = 'guild';
  f.action.confirm = false;
  f.action.publicRead = true;
  let executions = 0;
  f.action.execute = async () => {
    executions++;
    return { publicReply: { payload: { content: 'a'.repeat(2100) + 'PRIVATE_TAIL' } } };
  };
  await sendHelperReply(
    async (part) => {
      f.publicMessages.push(part);
      f.revoke();
    },
    { action: f.action },
    { message: f.message, appContext: f.ctx },
  );
  assert.equal(executions, 1);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /PRIVATE_TAIL/);
  assert.equal(buttonId(f.publicMessages, 'View privately'), undefined);
});

function recordingFixture(subcommand, { origin = 'source-thread', outcome } = {}) {
  const f = fixture();
  const person = { id: 'p1', active: true, access_level: 'member' };
  const originMessages = [];
  const voiceChannel = { id: 'private-voice' };
  let session =
    subcommand === 'start'
      ? null
      : {
          sessionId: 'meeting',
          voiceChannel,
          textChannelId: origin,
        };
  let executions = 0;
  f.ctx.directory.getPersonByDiscordId = async () => person;
  f.ctx.meetingSurface = {
    activeSession: () => session,
    status: () =>
      session ? { status: 'recording', elapsedMs: 15000 } : { status: 'not-recording' },
    start: async ({ textChannel }) => {
      executions++;
      if (outcome) return { status: outcome };
      session = { sessionId: 'meeting', voiceChannel, textChannelId: textChannel.id };
      return { status: 'recording' };
    },
    stop: async () => {
      executions++;
      if (outcome) return { status: outcome };
      session = null;
      return { status: 'stopped' };
    },
  };
  f.message.channel = {
    id: 'source-thread',
    parentId: 'parent',
    isThread: () => true,
    permissionsFor: () => ({ has: () => true }),
    send: async (part) => originMessages.push(part),
  };
  f.message.guild = {
    id: 'guild',
    members: { fetch: async () => ({ voice: { channel: voiceChannel } }) },
    channels: { fetch: async () => f.message.channel },
  };
  const request = mentions.createHelperRequest(f.message, f.ctx, 'bot');
  return {
    ...f,
    originMessages,
    person,
    request,
    executions: () => executions,
    endSession: () => {
      session = null;
    },
    replaceSession: () => {
      session = { ...session, sessionId: 'replacement' };
    },
  };
}

test('later permission loss stops the batch and preserves an earlier authorized result', async () => {
  const f = recordingFixture('status');
  f.person.access_level = 'admin';
  f.ctx.directory.listTeams = async () => {
    f.person.access_level = 'member';
    return [{ id: 'team', slug: 'infra', label: 'Infrastructure' }];
  };
  f.ctx.directory.getTeamBySlug = async () => ({ id: 'team', slug: 'infra' });
  f.ctx.teamService = createTeamService({ directory: f.ctx.directory });
  f.ctx.teamService.renameTeam = async () => assert.fail('Revoked write executed');
  f.ctx.llmClient.chat = async () => ({
    stop_reason: 'tool_use',
    content_blocks: [
      { type: 'tool_use', id: 'list', name: 'team_list', input: {} },
      {
        type: 'tool_use',
        id: 'write',
        name: 'team_rename',
        input: { slug: 'infra', new_label: 'New' },
      },
      {
        type: 'tool_use',
        id: 'later',
        name: 'team_rename',
        input: { slug: 'infra', new_label: 'Later' },
      },
    ],
  });
  const result = await f.ctx.toolExecutor.run({
    messages: [{ role: 'user', content: 'List and rename teams' }],
    principal: { person: f.person },
    request: f.request,
  });
  await sendHelperReply(f.send, result, { message: f.message, appContext: f.ctx });
  const review = button(buttonId(f.publicMessages, 'Review privately'));
  await f.handlers.interactionCreate(review);
  const confirmed = button(buttonId(review.replies, 'Confirm'));
  await f.handlers.interactionCreate(confirmed);
  assert.match(JSON.stringify(f.publicMessages), /Infrastructure/);
  assert.match(JSON.stringify(confirmed.replies), /Action 2.*remaining actions were not run/);
  assert.doesNotMatch(JSON.stringify(confirmed.replies), /may already have run/);
  assert.equal(f.privateMessages.length, 0);
});

test('four confirmed commands bound directory and Discord lookups without sharing checks across effects', async () => {
  const f = recordingFixture('status');
  f.person.access_level = 'admin';
  let discordReads = 0,
    identityReads = 0,
    writes = 0;
  for (const manager of [f.message.guild.members, f.message.guild.channels]) {
    const fetch = manager.fetch;
    manager.fetch = async (...args) => {
      discordReads++;
      return fetch(...args);
    };
  }
  f.ctx.directory.getPersonByDiscordId = async () => {
    identityReads++;
    return f.person;
  };
  f.ctx.directory.getTeamBySlug = async () => ({ id: 'team', slug: 'infra' });
  const identitiesAtWrite = [];
  f.ctx.teamService.renameTeam = async () => {
    identitiesAtWrite.push(identityReads);
    writes++;
    return { outcome: 'RENAMED', team: { label: 'New' } };
  };
  f.ctx.llmClient.chat = async () => ({
    stop_reason: 'tool_use',
    content_blocks: [1, 2, 3, 4].map((id) => ({
      type: 'tool_use',
      id: String(id),
      name: 'team_rename',
      input: { slug: 'infra', new_label: 'New' },
    })),
  });
  const result = await f.ctx.toolExecutor.run({
    messages: [{ role: 'user', content: 'Rename four teams' }],
    principal: { person: f.person },
    request: f.request,
  });
  await sendHelperReply(f.send, result, { message: f.message, appContext: f.ctx });
  const review = button(buttonId(f.publicMessages, 'Review privately'));
  await f.handlers.interactionCreate(review);
  identityReads = 0;
  discordReads = 0;
  const confirmed = button(buttonId(review.replies, 'Confirm'));
  await f.handlers.interactionCreate(confirmed);
  assert.equal(writes, 4);
  assert.equal(confirmed.replies.length, 4);
  assert.ok(discordReads <= 30, `${discordReads} Discord fetches exceed the confirmation budget`);
  assert.ok(identityReads <= 20, `${identityReads} identity reads exceed the confirmation budget`);
  assert.ok(identitiesAtWrite.every((count, index) => count > (identitiesAtWrite[index - 1] ?? 0)));
});

for (const subcommand of ['status', 'start', 'stop']) {
  test(`record ${subcommand} posts a safe result only in the exact meeting channel`, async () => {
    const f = recordingFixture(subcommand);
    const { action } = await f.ctx.toolRegistry.handlers.get(`record_${subcommand}`)(
      {},
      { request: f.request, principal: { person: f.person } },
    );
    await sendHelperReply(f.send, { action }, { message: f.message, appContext: f.ctx });
    if (subcommand !== 'status') {
      assert.equal(f.executions(), 0);
      assert.equal(f.originMessages.length, 0);
      const review = button(buttonId(f.publicMessages, 'Review privately'));
      await f.handlers.interactionCreate(review);
      assert.equal(f.executions(), 0);
      const id = buttonId(review.replies, 'Confirm');
      const confirm = button(id);
      await f.handlers.interactionCreate(confirm);
      await f.handlers.interactionCreate(button(id));
      assert.equal(f.executions(), 1);
      assert.match(JSON.stringify(confirm.replies), /private-voice/);
    }
    assert.equal(f.originMessages.length, 1);
    assert.match(f.originMessages[0].content, /this meeting/);
    assert.doesNotMatch(
      JSON.stringify(f.originMessages),
      /private-voice|You are|source-thread|parent/,
    );
    assert.doesNotMatch(JSON.stringify(f.publicMessages), /this meeting|private-voice/);
  });
}

for (const subcommand of ['status', 'stop']) {
  test(`record ${subcommand} outside the meeting origin stays private, including in a child thread`, async () => {
    const f = recordingFixture(subcommand, { origin: 'parent' });
    const { action } = await f.ctx.toolRegistry.handlers.get(`record_${subcommand}`)(
      {},
      { request: f.request, principal: { person: f.person } },
    );
    assert.equal(action.publicRead, false);
    await sendHelperReply(f.send, { action }, { message: f.message, appContext: f.ctx });
    const review = button(
      buttonId(f.publicMessages, action.confirm ? 'Review privately' : 'View privately'),
    );
    await f.handlers.interactionCreate(review);
    let response = review;
    if (action.confirm) {
      response = button(buttonId(review.replies, 'Confirm'));
      await f.handlers.interactionCreate(response);
    }
    assert.match(JSON.stringify(response.replies), /private-voice/);
    assert.equal(f.originMessages.length, 0);
    assert.doesNotMatch(JSON.stringify(f.publicMessages), /private-voice/);
  });
}

for (const operation of ['start', 'stop', 'qna']) {
  test(`unexpected meeting ${operation} errors stop later batch writes`, async (t) => {
    t.mock.method(globalThis, 'fetch', async () => assert.fail('Unexpected network request'));
    const errors = [];
    t.mock.method(console, 'error', (...args) => errors.push(args));
    const f = recordingFixture(operation === 'qna' ? 'status' : operation);
    f.person.access_level = 'admin';
    const executions = [];
    f.ctx.meetingSurface[operation] = async () => {
      executions.push(operation);
      throw new Error('Sensitive backend detail');
    };
    f.ctx.directory.getTeamBySlug = async () => ({ id: 'team', slug: 'infra' });
    f.ctx.directory.getPerson = async () => f.person;
    f.ctx.directory.getTeam = async () => ({ id: 'team', slug: 'infra' });
    f.ctx.directory.listMemberships = async () => [{ id: 'membership' }];
    f.ctx.directory.endMembership = async () => executions.push('remove');
    f.ctx.teamService = createTeamService({ directory: f.ctx.directory });
    f.ctx.llmClient.chat = async () => ({
      stop_reason: 'tool_use',
      content_blocks: [
        {
          type: 'tool_use',
          id: 'meeting',
          name: operation === 'qna' ? 'qna' : `record_${operation}`,
          input: operation === 'qna' ? { question: 'When?' } : {},
        },
        {
          type: 'tool_use',
          id: 'remove',
          name: 'team_remove',
          input: { user: '101', team: 'infra' },
        },
      ],
    });
    const result = await f.ctx.toolExecutor.run({
      messages: [{ role: 'user', content: 'Meeting action then remove 101' }],
      principal: { person: f.person },
      request: f.request,
    });
    await sendHelperReply(f.send, result, { message: f.message, appContext: f.ctx });
    const review = button(buttonId(f.publicMessages, 'Review privately'));
    await f.handlers.interactionCreate(review);
    assert.deepEqual(executions, []);
    const confirmId = buttonId(review.replies, 'Confirm');
    const confirm = button(confirmId);
    await f.handlers.interactionCreate(confirm);
    await f.handlers.interactionCreate(button(confirmId));
    assert.deepEqual(executions, [operation]);
    assert.match(JSON.stringify(confirm.replies), /Action 1.*remaining actions were not run/);
    assert.equal(f.originMessages.length, 0);
    assert.doesNotMatch(JSON.stringify([confirm.replies, errors]), /Sensitive backend detail/);
  });
}

test('failed recording starts stay private and do not announce success', async () => {
  const f = recordingFixture('start', { outcome: 'error' });
  const { action } = await f.ctx.toolRegistry.handlers.get('record_start')(
    {},
    { request: f.request, principal: { person: f.person } },
  );
  await sendHelperReply(f.send, { action }, { message: f.message, appContext: f.ctx });
  const review = button(buttonId(f.publicMessages, 'Review privately'));
  await f.handlers.interactionCreate(review);
  const confirm = button(buttonId(review.replies, 'Confirm'));
  await f.handlers.interactionCreate(confirm);
  assert.match(JSON.stringify(confirm.replies), /couldn't join/);
  assert.equal(f.originMessages.length, 0);
});

test('public recording status reports an ended meeting without exposing private voice details', async () => {
  const f = recordingFixture('status');
  const { action } = await f.ctx.toolRegistry.handlers.get('record_status')(
    {},
    { request: f.request, principal: { person: f.person } },
  );
  assert.equal(action.publicRead, true);
  f.endSession();
  await sendHelperReply(f.send, { action }, { message: f.message, appContext: f.ctx });
  assert.equal(f.originMessages.length, 1);
  assert.match(f.originMessages[0].content, /No recording.*in progress/);
  assert.doesNotMatch(JSON.stringify(f.originMessages), /private-voice|You are/);
  assert.doesNotMatch(JSON.stringify(f.publicMessages), /could not complete/);
  assert.equal(f.privateMessages.length, 0);
});

test('an ended recording status is withheld if a new session starts before publication', async () => {
  const f = recordingFixture('status');
  f.endSession();
  const payload = await f.request.runMeeting({
    commandName: 'record',
    subcommand: 'status',
    options: {},
  });
  assert.ok(payload.publicReply);
  f.replaceSession();
  await assert.rejects(
    payload.publicReply.send(payload.publicReply.payload),
    /changed before publication/,
  );
  assert.equal(f.originMessages.length, 0);
});

test('recording status is withheld if the session changes before publication', async () => {
  const f = recordingFixture('status');
  const payload = await f.request.runMeeting({
    commandName: 'record',
    subcommand: 'status',
    options: {},
  });
  f.replaceSession();
  await assert.rejects(
    payload.publicReply.send(payload.publicReply.payload),
    /changed before publication/,
  );
  assert.equal(f.originMessages.length, 0);
});

for (const [count, bulk] of [
  [4, true],
  [25, true],
  [25, false],
]) {
  test(`${count} member additions (${bulk ? 'bulk' : 'individual'} calls) review and execute the complete list once`, async () => {
    const f = fixture();
    f.message.guildId = 'guild';
    const admin = { id: 'admin', active: true, access_level: 'admin' };
    const users = Array.from({ length: count }, (_, i) => String(100 + i));
    const added = [];
    f.ctx.directory = {
      getPersonByDiscordId: async (id) =>
        id === 'owner' ? admin : { id, display_name: `Member ${id}` },
      getPerson: async (id) => ({ id, display_name: `Member ${id}` }),
      getTeam: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
      getTeamBySlug: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
      listMemberships: async () => [],
      createMembership: async (membership) => {
        added.push(membership.personId);
        return membership;
      },
    };
    f.ctx.teamService = createTeamService({ directory: f.ctx.directory });
    let modelCalls = 0;
    f.ctx.llmClient.chat = async () => {
      assert.equal(++modelCalls, 1);
      return {
        stop_reason: 'tool_use',
        usage: { output_tokens: 2000 },
        content_blocks: (bulk ? [users] : users).map((user, i) => ({
          type: 'tool_use',
          id: String(i),
          name: 'team_add',
          input: { user, team: 'infra' },
        })),
      };
    };
    const result = await f.ctx.toolExecutor.run({
      messages: [
        { role: 'user', content: `Add ${users.map((id) => `<@${id}>`).join(' ')} to infra` },
      ],
      principal: { person: admin },
      request: { discordUserId: 'owner', discordGuildId: 'guild', sourceChannelId: 'thread' },
    });
    assert.equal(result.outcome, 'action');
    await sendHelperReply(f.send, result, { message: f.message, appContext: f.ctx });
    let page = button(buttonId(f.publicMessages, 'Review privately'));
    await f.handlers.interactionCreate(page);
    const previews = [...page.replies];
    while (buttonId(page.replies, 'Next')) {
      assert.equal(buttonId(page.replies, 'Confirm'), undefined);
      const next = button(buttonId(page.replies, 'Next'));
      next.deferUpdate = async () => {
        next.deferred = true;
      };
      await f.handlers.interactionCreate(next);
      page = next;
      previews.push(...page.replies);
      assert.ok(previews.length < 30, 'pagination makes progress');
    }
    for (const id of users) assert.match(JSON.stringify(previews), new RegExp(`Member ${id}`));
    assert.deepEqual(added, []);
    const confirmId = buttonId(page.replies, 'Confirm');
    assert.ok(confirmId);
    const confirmed = button(confirmId);
    await Promise.all([
      f.handlers.interactionCreate(confirmed),
      f.handlers.interactionCreate(button(confirmId)),
    ]);
    assert.deepEqual(added, users);
    for (const id of users)
      assert.match(JSON.stringify(confirmed.replies), new RegExp(`Added.*Member ${id}`));
    assert.doesNotMatch(JSON.stringify(f.publicMessages), /Member|Infrastructure/);
    assert.equal(modelCalls, 1);
  });
}

test('long reviews require every page, reject other users and recheck permissions on navigation', async () => {
  const f = fixture();
  f.message.guildId = 'guild';
  f.action.summary = 'Private member details.\n'.repeat(250);
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  const reviewId = buttonId(f.publicMessages, 'Review privately');
  const review = button(reviewId);
  await f.handlers.interactionCreate(review);
  const nextId = buttonId(review.replies, 'Next');
  assert.ok(nextId);
  assert.equal(buttonId(review.replies, 'Confirm'), undefined);
  const early = button(reviewId.replace(':review:', ':confirm:'));
  await f.handlers.interactionCreate(early);
  assert.equal(f.executed(), 0);
  assert.match(JSON.stringify(early.replies), /every page/);
  const intruder = button(nextId, 'intruder');
  await f.handlers.interactionCreate(intruder);
  assert.doesNotMatch(JSON.stringify(intruder.replies), /Private member/);
  f.revoke();
  const next = button(nextId);
  next.deferUpdate = async () => {
    next.deferred = true;
  };
  await f.handlers.interactionCreate(next);
  assert.doesNotMatch(JSON.stringify(next.replies), /Private member/);
  assert.equal(f.executed(), 0);
});

test('failed page delivery cannot unlock confirmation and navigation does not renew expiry', async (t) => {
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const f = fixture();
  f.action.summary = 'Private details.\n'.repeat(180);
  await sendHelperReply(f.send, { action: f.action }, { message: f.message, appContext: f.ctx });
  const nextId = buttonId(f.privateMessages, 'Next');
  assert.ok(nextId, 'DM reviews use the same pagination');
  const failed = button(nextId);
  failed.deferUpdate = async () => {
    failed.deferred = true;
  };
  failed.editReply = async () => {
    throw new Error('Delivery failed');
  };
  await f.handlers.interactionCreate(failed);
  const confirmId = nextId.replace(/:page:/, ':confirm:').replace(/:[0-9]+$/, '');
  await f.handlers.interactionCreate(button(confirmId));
  assert.equal(f.executed(), 0);
  now += 60000;
  const next = button(nextId);
  next.deferUpdate = async () => {
    next.deferred = true;
  };
  await f.handlers.interactionCreate(next);
  assert.ok(buttonId(next.replies, 'Confirm'));
  const previous = button(buttonId(next.replies, 'Previous'));
  previous.deferUpdate = async () => {
    previous.deferred = true;
  };
  await f.handlers.interactionCreate(previous);
  assert.match(JSON.stringify(previous.replies), /page 1 of 2/);
  now += 60000;
  const expired = button(confirmId);
  await f.handlers.interactionCreate(expired);
  assert.match(JSON.stringify(expired.replies), /expired/);
  assert.equal(f.executed(), 0);
});

async function researchedMemberBatch(searchCount) {
  const f = fixture();
  f.message.guildId = 'guild';
  const admin = { id: 'admin', active: true, access_level: 'admin' };
  const users = Array.from({ length: 25 }, (_, i) => String(100 + i));
  const added = [];
  f.ctx.directory = {
    getPersonByDiscordId: async (id) =>
      id === 'owner' ? admin : { id, display_name: `Member ${id}` },
    getPerson: async (id) => ({ id, display_name: `Member ${id}` }),
    getTeam: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
    getTeamBySlug: async () => ({ id: 'team', slug: 'infra', label: 'Infrastructure' }),
    listMemberships: async () => [],
    createMembership: async (membership) => {
      added.push(membership.personId);
      return membership;
    },
  };
  f.ctx.teamService = createTeamService({ directory: f.ctx.directory });
  let reads = 0;
  let evidenceVisible = true;
  f.ctx.docClient.searchDocs = async ({ query }) => {
    reads++;
    return evidenceVisible
      ? [
          {
            doc_id: query,
            title: 'Onboarding',
            text: 'Instructions',
            url: 'https://example.test/onboarding',
          },
        ]
      : [];
  };
  let modelCalls = 0;
  f.ctx.llmClient.chat = async () => ({
    stop_reason: 'tool_use',
    usage: { output_tokens: 100 },
    content_blocks:
      ++modelCalls === 1
        ? Array.from({ length: searchCount }, (_, i) => ({
            type: 'tool_use',
            id: `search-${i}`,
            name: 'search_documents',
            input: { query: `onboarding-${i}` },
          }))
        : [
            {
              type: 'tool_use',
              id: 'add',
              name: 'team_add',
              input: { user: users, team: 'infra' },
            },
          ],
  });
  const result = await f.ctx.toolExecutor.run({
    messages: [{ role: 'user', content: 'Read onboarding, then add all 25 mentioned members.' }],
    principal: { person: admin },
    context: { guildId: 'guild', channelId: 'thread' },
    request: { discordUserId: 'owner', discordGuildId: 'guild', sourceChannelId: 'thread' },
  });
  assert.equal(result.outcome, 'action');
  await sendHelperReply(f.send, result, { message: f.message, appContext: f.ctx });
  let page = button(buttonId(f.publicMessages, 'Review privately'));
  await f.handlers.interactionCreate(page);
  let pages = 1;
  while (buttonId(page.replies, 'Next')) {
    const next = button(buttonId(page.replies, 'Next'));
    next.deferUpdate = async () => {
      next.deferred = true;
    };
    await f.handlers.interactionCreate(next);
    page = next;
    assert.ok(++pages < 10);
  }
  const confirmId = buttonId(page.replies, 'Confirm');
  assert.ok(confirmId, 'the complete researched request can be reviewed');
  return {
    ...f,
    added,
    users,
    confirmId,
    reads: () => reads,
    revokeEvidence: () => {
      evidenceVisible = false;
    },
  };
}

for (const searchCount of [1, 4]) {
  test(`${searchCount} document searches followed by 25 additions complete and deliver every receipt`, async () => {
    const f = await researchedMemberBatch(searchCount);
    assert.deepEqual(f.added, []);
    const confirmed = button(f.confirmId);
    await Promise.all([
      f.handlers.interactionCreate(confirmed),
      ...Array.from({ length: 100 }, () => f.handlers.interactionCreate(button(f.confirmId))),
    ]);
    assert.deepEqual(f.added, f.users);
    for (const id of f.users)
      assert.match(JSON.stringify(confirmed.replies), new RegExp(`Added.*Member ${id}`));
    assert.ok(f.reads() > 32, 'fresh evidence checks are retained through result delivery');
    assert.doesNotMatch(JSON.stringify(f.publicMessages), /Member|Instructions/);
  });
}

test('revoked document evidence still blocks the entire researched member batch before writes', async () => {
  const f = await researchedMemberBatch(1);
  f.revokeEvidence();
  const confirmed = button(f.confirmId);
  await f.handlers.interactionCreate(confirmed);
  assert.deepEqual(f.added, []);
  assert.match(JSON.stringify(confirmed.replies), /expired|permissions changed/);
});

test('extended review cannot start a researched batch without capacity for all its checks', async () => {
  const f = await researchedMemberBatch(1);
  const reviewId = buttonId(f.publicMessages, 'Review privately');
  while (f.reads() < 450) {
    const review = button(reviewId);
    await f.handlers.interactionCreate(review);
    assert.ok(buttonId(review.replies, 'Confirm'));
  }
  const confirmed = button(f.confirmId);
  await f.handlers.interactionCreate(confirmed);
  assert.deepEqual(f.added, []);
  assert.match(JSON.stringify(confirmed.replies), /Nothing was changed.*separate requests/);
  assert.ok(f.reads() <= 512);
});
