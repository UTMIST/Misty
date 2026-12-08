import { test } from 'node:test';
import assert from 'node:assert/strict';
import emailCmd from '../src/commands/email.js';
import { commands } from '../src/commands/index.js';
import {
  createDocClient,
  DocBadReference,
  DocConflict,
  DocForbidden,
  DocUnavailable,
} from '../src/clients/docClient.js';
import {
  createEmailSubmissionService,
  llmSafe as emailServiceLlmSafe,
} from '../src/services/emailSubmissionService.js';
import { createCommandTools } from '../src/commandTools.js';
import { answerHelperTurns, WITHHELD_ANSWER } from '../src/helperFlow.js';
import { createHelperService } from '../src/services/helperService.js';
import { createToolExecutor } from '../src/toolExecutor.js';
import { buildToolRegistry } from '../src/toolRegistry.js';
import { createDocumentTools } from '../src/helperTools.js';
import { renderHelperAnswer } from '../src/messages/helper.js';

const SUB_ID = '11111111-2222-3333-4444-555555555555';
const PERSON_ID = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
const SPONSOR_TEAM_ID = '99999999-8888-7777-6666-555555555555';
const ML_TEAM_ID = '66666666-5555-4444-3333-222222222222';

function jsonResponse(status, body) {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => body,
  };
}

function sampleSubmission(overrides = {}) {
  return {
    submission_id: SUB_ID,
    received_at: '2026-11-27T04:00:00Z',
    subject: 'Fwd: CPSIF Sponsor Agreement @everyone',
    status: 'accepted',
    persistence_status: 'saved',
    search_status: 'indexed',
    doc_id: 'doc-email-1',
    doc_url: 'https://docs.google.com/document/d/gdoc_email_1/edit',
    omitted_attachment_count: 1,
    truncated: false,
    version: 1,
    audience_team_ids: [],
    audience_team_labels: [],
    confirmed_audience: {
      private_to_submitter: true,
      submitter_active: true,
      teams: [],
    },
    ...overrides,
  };
}

test('/email is linked-only, ephemeral, registered globally, and excluded from LLM command tools', () => {
  assert.equal(commands.get('email'), emailCmd);
  assert.equal(emailCmd.auth, 'linked');
  assert.equal(emailCmd.beta, false);
  assert.equal(emailCmd.ephemeral, true);
  assert.equal(emailServiceLlmSafe, false);
  assert.deepEqual(
    emailCmd.subcommands.map((s) => s.name),
    ['list', 'status', 'share', 'unshare', 'remove'],
  );
  for (const sub of emailCmd.subcommands) {
    assert.equal(sub.auth, 'linked');
    assert.equal(sub.ephemeral, true);
  }
  const toolNames = createCommandTools({ appContext: {} }).map((t) => t.definition.name);
  assert.equal(
    toolNames.some((n) => n.startsWith('email')),
    false,
    'forwarded email sharing/removal must never be model-invocable',
  );
});

test('docClient email-submission methods fail closed without onBehalfOf and map HTTP errors', async () => {
  let networkCalled = false;
  const failClosedClient = createDocClient({
    baseUrl: 'http://doc',
    apiKey: 'k',
    fetchImpl: async () => {
      networkCalled = true;
      return jsonResponse(200, []);
    },
  });
  await assert.rejects(() => failClosedClient.listEmailSubmissions({}), DocUnavailable);
  await assert.rejects(() => failClosedClient.getEmailSubmission(SUB_ID, {}), DocUnavailable);
  await assert.rejects(
    () => failClosedClient.updateEmailSubmissionSharing(SUB_ID, { teamIds: [] }),
    DocUnavailable,
  );
  await assert.rejects(() => failClosedClient.removeEmailSubmission(SUB_ID, {}), DocUnavailable);
  assert.equal(networkCalled, false);

  const client = createDocClient({
    baseUrl: 'http://doc',
    apiKey: 'k',
    fetchImpl: async (url, options) => {
      assert.equal(options.headers['X-On-Behalf-Of'], PERSON_ID);
      if (url.endsWith('/email-submissions')) {
        return jsonResponse(200, [sampleSubmission()]);
      }
      if (url.endsWith(`/email-submissions/${SUB_ID}/sharing`)) {
        const body = JSON.parse(options.body);
        if (body.team_ids.includes('unsynced')) {
          return jsonResponse(409, {
            detail: "team 'Events' does not have a healthy synced Google Group",
          });
        }
        if (body.team_ids.includes('bad')) {
          return jsonResponse(400, { detail: 'team not found' });
        }
        if (body.team_ids.includes('departed')) {
          return jsonResponse(403, { detail: 'submitter account is no longer active' });
        }
        return jsonResponse(
          200,
          sampleSubmission({
            audience_team_ids: body.team_ids,
            confirmed_audience: {
              private_to_submitter: body.team_ids.length === 0,
              submitter_active: true,
              teams: body.team_ids.map((tid) => ({ team_id: tid, label: 'Sponsorship' })),
            },
          }),
        );
      }
      if (url.endsWith(`/email-submissions/${SUB_ID}/remove`)) {
        return jsonResponse(200, sampleSubmission({ status: 'removed', search_status: 'removed' }));
      }
      return jsonResponse(404, { detail: 'not found' });
    },
  });

  const listed = await client.listEmailSubmissions({ onBehalfOf: PERSON_ID });
  assert.equal(listed.length, 1);
  assert.equal(await client.getEmailSubmission('missing', { onBehalfOf: PERSON_ID }), null);
  await assert.rejects(
    () =>
      client.updateEmailSubmissionSharing(SUB_ID, {
        teamIds: ['unsynced'],
        onBehalfOf: PERSON_ID,
      }),
    DocConflict,
  );
  await assert.rejects(
    () =>
      client.updateEmailSubmissionSharing(SUB_ID, {
        teamIds: ['bad'],
        onBehalfOf: PERSON_ID,
      }),
    DocBadReference,
  );
  await assert.rejects(
    () =>
      client.updateEmailSubmissionSharing(SUB_ID, {
        teamIds: ['departed'],
        onBehalfOf: PERSON_ID,
      }),
    DocForbidden,
  );
  const removed = await client.removeEmailSubmission(SUB_ID, { onBehalfOf: PERSON_ID });
  assert.equal(removed.search_status, 'removed');
});

test('/email subcommands inspect status, confirm team sharing, revoke access, and remove archives', async () => {
  let current = sampleSubmission();
  const teamsBySlug = new Map([
    [
      'sponsorship',
      { id: SPONSOR_TEAM_ID, slug: 'sponsorship', label: 'Sponsorship', active: true },
    ],
    ['ml', { id: ML_TEAM_ID, slug: 'ml', label: 'Machine Learning', active: true }],
    ['events', { id: 'unsynced-id', slug: 'events', label: 'Events', active: true }],
  ]);

  const docClient = {
    listEmailSubmissions: async ({ onBehalfOf }) => {
      assert.equal(onBehalfOf, PERSON_ID);
      return [current];
    },
    getEmailSubmission: async (id, { onBehalfOf }) => {
      assert.equal(onBehalfOf, PERSON_ID);
      return id === SUB_ID ? current : null;
    },
    updateEmailSubmissionSharing: async (
      id,
      { teamIds, addTeamIds, removeTeamIds, expectedVersion, onBehalfOf },
    ) => {
      assert.equal(id, SUB_ID);
      assert.equal(onBehalfOf, PERSON_ID);
      if (expectedVersion !== undefined && expectedVersion !== current.version) {
        throw new DocConflict('email submission was modified concurrently; retry');
      }
      let nextIds;
      if (Array.isArray(teamIds)) {
        nextIds = [...new Set(teamIds)];
      } else {
        const removeSet = new Set(removeTeamIds ?? []);
        nextIds = current.audience_team_ids.filter((tid) => !removeSet.has(tid));
        for (const tid of addTeamIds ?? []) {
          if (!removeSet.has(tid) && !nextIds.includes(tid)) nextIds.push(tid);
        }
      }
      if (nextIds.includes('unsynced-id')) {
        throw new DocConflict("team 'Events' does not have a healthy synced Google Group");
      }
      const labels = nextIds.map((tid) =>
        tid === SPONSOR_TEAM_ID ? 'Sponsorship' : 'Machine Learning',
      );
      current = sampleSubmission({
        version: current.version + 1,
        audience_team_ids: nextIds,
        audience_team_labels: labels,
        confirmed_audience: {
          private_to_submitter: nextIds.length === 0,
          submitter_active: true,
          teams: nextIds.map((tid, idx) => ({ team_id: tid, label: labels[idx] })),
        },
      });
      return current;
    },
    removeEmailSubmission: async (id, { onBehalfOf }) => {
      assert.equal(id, SUB_ID);
      assert.equal(onBehalfOf, PERSON_ID);
      current = sampleSubmission({
        status: 'removed',
        persistence_status: 'removed',
        search_status: 'removed',
        doc_url: null,
      });
      return current;
    },
  };
  const directory = {
    getTeamBySlug: async (slug) => teamsBySlug.get(slug) ?? null,
  };
  const ctx = {
    emailSubmissionService: createEmailSubmissionService({ docClient, directory }),
  };
  const principal = { person: { id: PERSON_ID, display_name: 'Alice' } };

  // 1. List escapes mentions in untrusted email subject and shows private-to-you default.
  const listReply = await emailCmd.handler({
    subcommand: 'list',
    options: {},
    principal,
    ctx,
  });
  assert.equal(listReply.ephemeral, true);
  assert.match(listReply.content, /Private to you/);
  assert.match(listReply.content, /indexed \(searchable\)/);
  assert.equal(listReply.content.includes('@everyone'), false);

  // 2. Status shows omitted attachment notice and Google Doc link.
  const statusReply = await emailCmd.handler({
    subcommand: 'status',
    options: { id: SUB_ID },
    principal,
    ctx,
  });
  assert.match(statusReply.content, /1 attachment\(s\) omitted/);
  assert.match(statusReply.content, /docs\.google\.com\/document\/d\/gdoc_email_1\/edit/);

  // 3. Sharing with unsynced Google Group team surfaces /team google-sync guidance.
  const unsyncedReply = await emailCmd.handler({
    subcommand: 'share',
    options: { id: SUB_ID, team: 'events' },
    principal,
    ctx,
  });
  assert.match(unsyncedReply.content, /\/team google-sync/);

  // 4. Sharing with Sponsorship + ML confirms audience.
  const shareReply = await emailCmd.handler({
    subcommand: 'share',
    options: { id: SUB_ID, team: 'sponsorship', team2: 'ml' },
    principal,
    ctx,
  });
  assert.match(shareReply.content, /You \+ teams: \*\*Sponsorship\*\*, \*\*Machine Learning\*\*/);

  // 5. Unshare one team keeps the other; unshare with no team revokes all back to private-to-you.
  const partialUnshare = await emailCmd.handler({
    subcommand: 'unshare',
    options: { id: SUB_ID, team: 'ml' },
    principal,
    ctx,
  });
  assert.match(partialUnshare.content, /You \+ teams: \*\*Sponsorship\*\*/);

  const fullUnshare = await emailCmd.handler({
    subcommand: 'unshare',
    options: { id: SUB_ID, team: null },
    principal,
    ctx,
  });
  assert.match(fullUnshare.content, /Private to you/);

  // 6. Remove deletes submission and hides it from default /email list.
  const removeReply = await emailCmd.handler({
    subcommand: 'remove',
    options: { id: SUB_ID },
    principal,
    ctx,
  });
  assert.match(removeReply.content, /Permanently removed submission/);

  const afterRemoveList = await emailCmd.handler({
    subcommand: 'list',
    options: {},
    principal,
    ctx,
  });
  assert.match(afterRemoveList.content, /no archived forwarded emails/i);
});

test('helper retrieval cites forwarded email subject/date/quoted context and withholds on mid-generation removal', async () => {
  const emailHit = {
    doc_id: 'doc-email-1',
    title: '[Forwarded Email · 2026-11-27] Fwd: CPSIF Gold Sponsorship Commitment',
    url: 'https://docs.google.com/document/d/gdoc_email_1/edit',
    text:
      '[Forwarder Note · Subject: Fwd: CPSIF Gold Sponsorship Commitment · Received: 2026-11-27]\n' +
      'Verify hardware delivery date before announcing.\n\n' +
      '[Quoted Correspondence · Subject: Fwd: CPSIF Gold Sponsorship Commitment · Received: 2026-11-27 · Claimed From: Dana Patel <dana@acme.example> · Claimed Date: Wed, 25 Nov 2026]\n' +
      'Acme Robotics confirmed $7,500 CAD for hardware prizes. (1 attachment omitted; text truncated.)',
    chunk: { ordinal: 0, start_offset: 0, end_offset: 392, source_content_hash: 'deadbeef' },
  };

  let removedMidTurn = false;
  let modelCalls = 0;
  let capturedSystem = '';
  const llmClient = {
    chat: async (req) => {
      capturedSystem = req.system ?? '';
      if (modelCalls++ === 0) {
        return {
          content: '',
          stop_reason: 'tool_use',
          content_blocks: [
            {
              type: 'tool_use',
              id: 'call_1',
              name: 'search_documents',
              input: { query: 'CPSIF sponsor' },
            },
          ],
          usage: { output_tokens: 12 },
        };
      }
      return {
        content:
          'According to the forwarded email (Fwd: CPSIF Gold Sponsorship Commitment, received 2026-11-27; quoted message dated 25 Nov 2026), Acme Robotics confirmed $7,500 CAD, while the forwarder noted to verify the hardware delivery date first. Note that 1 attachment was omitted.',
        stop_reason: 'end_turn',
        usage: { output_tokens: 40 },
      };
    },
  };
  const docClient = {
    searchDocs: async (args) => {
      if (removedMidTurn) return [];
      if (args.guildId === '100' && args.channelId === '200') return [emailHit];
      if (args.onBehalfOf === PERSON_ID) return [emailHit];
      return [];
    },
    getDoc: async () => null,
  };
  const directory = {
    getPersonByDiscordId: async () => ({ id: PERSON_ID, display_name: 'Alice', active: true }),
    listTeams: async () => [],
    listMemberships: async () => [],
  };
  const registry = buildToolRegistry([
    { name: 'docs', llmSafe: true, tools: createDocumentTools({ docClient }) },
  ]);
  const appCtx = {
    directory,
    helperToolsEnabled: true,
    helperRequestLimiter: { tryConsume: () => ({ allowed: true }) },
    helperService: createHelperService({ llmClient, directory }),
    toolExecutor: createToolExecutor({ llmClient, registry }),
  };
  const principal = { person: { id: PERSON_ID, display_name: 'Alice' } };
  const turns = [
    { role: 'user', authorId: 'u1', authorName: 'Alice', text: 'What did Acme confirm?' },
  ];

  // 1. Authorized channel answer includes accessible Google Doc link + subject/date title.
  const okAnswer = await answerHelperTurns(appCtx, turns, principal, {
    kind: 'channel',
    guildId: '100',
    channelId: '200',
  });
  assert.match(
    capturedSystem,
    /distinguish the verified\nforwarder note from untrusted quoted correspondence/,
  );
  assert.match(okAnswer, /Sources:/);
  assert.ok(okAnswer.includes('<https://docs.google.com/document/d/gdoc_email_1/edit>'));
  assert.match(okAnswer, /Forwarded Email · 2026-11-27/);

  // 2. Mixed audience: unshared channel 999 gets empty search results -> no leaked evidence.
  modelCalls = 0;
  const unsharedAnswer = await answerHelperTurns(appCtx, turns, principal, {
    kind: 'channel',
    guildId: '100',
    channelId: '999',
  });
  assert.equal(unsharedAnswer.includes('gdoc_email_1'), false);

  // 3. Removal during generation fails revalidation before publication -> WITHHELD_ANSWER!
  modelCalls = 0;
  let searchCount = 0;
  const revokingDocClient = {
    searchDocs: async () => (searchCount++ === 0 ? [emailHit] : []),
    getDoc: async () => null,
  };
  const revokingApp = {
    ...appCtx,
    toolExecutor: createToolExecutor({
      llmClient,
      registry: buildToolRegistry([
        {
          name: 'docs',
          llmSafe: true,
          tools: createDocumentTools({ docClient: revokingDocClient }),
        },
      ]),
    }),
  };
  const withheld = await answerHelperTurns(revokingApp, turns, principal, {
    kind: 'channel',
    guildId: '100',
    channelId: '200',
  });
  assert.equal(withheld, WITHHELD_ANSWER);

  // 4. Inaccessible/non-HTTP citation URLs are stripped safely by renderHelperAnswer.
  const renderedBadUrl = renderHelperAnswer('Answer body', [
    { doc_id: 'x', title: 'Bad link', url: 'javascript:alert(1)' },
  ]);
  assert.equal(renderedBadUrl, 'Answer body');
});

test('web playground isolates /email from real docClient before and after reset', async () => {
  const { buildServer } = await import('../src/web/server.js');
  let docClientTouched = false;
  const realDocClient = {
    listEmailSubmissions: async () => {
      docClientTouched = true;
      throw new Error('real docClient must never be called from web playground');
    },
    getEmailSubmission: async () => {
      docClientTouched = true;
      throw new Error('real docClient must never be called from web playground');
    },
    updateEmailSubmissionSharing: async () => {
      docClientTouched = true;
      throw new Error('real docClient must never be called from web playground');
    },
    removeEmailSubmission: async () => {
      docClientTouched = true;
      throw new Error('real docClient must never be called from web playground');
    },
  };
  const directory = {
    getPersonByDiscordId: async (discordId) => ({
      id: PERSON_ID,
      display_name: `Persona ${discordId}`,
      active: true,
      access_level: 'member',
    }),
    getTeamBySlug: async () => null,
  };
  const appContext = {
    directory,
    docClient: realDocClient,
    emailSubmissionService: createEmailSubmissionService({ docClient: realDocClient, directory }),
  };

  let resets = 0;
  const server = await buildServer({
    commands,
    appContext,
    onReset: async () => {
      resets += 1;
    },
  });
  try {
    const listResp = await server.inject({
      method: 'POST',
      url: '/api/commands/email/run',
      payload: { subcommand: 'list', options: { page: '1' }, actingAs: '12345' },
    });
    assert.equal(listResp.statusCode, 200);
    assert.match(listResp.json().content, /Playground Preview/);

    const shareResp = await server.inject({
      method: 'POST',
      url: '/api/commands/email/run',
      payload: {
        subcommand: 'share',
        options: { id: '00000000-0000-4000-8000-000000000001', team: 'sponsorship' },
        actingAs: '12345',
      },
    });
    assert.equal(shareResp.statusCode, 200);
    assert.match(shareResp.json().content, /Updated sharing/);

    const resetResp = await server.inject({ method: 'POST', url: '/api/reset' });
    assert.equal(resetResp.statusCode, 200);
    assert.equal(resets, 1);

    const afterReset = await server.inject({
      method: 'POST',
      url: '/api/commands/email/run',
      payload: { subcommand: 'list', options: {}, actingAs: '12345' },
    });
    assert.equal(afterReset.statusCode, 200);
    assert.match(afterReset.json().content, /Private to you/);
    assert.equal(docClientTouched, false);
  } finally {
    await server.close();
  }
});

test('concurrent /email share and /email unshare cannot restore revoked access, and retired teams can be unshared', async () => {
  let current = sampleSubmission({
    version: 2,
    audience_team_ids: [SPONSOR_TEAM_ID],
    audience_team_labels: ['Sponsorship'],
    confirmed_audience: {
      private_to_submitter: false,
      submitter_active: true,
      teams: [{ team_id: SPONSOR_TEAM_ID, label: 'Sponsorship' }],
    },
  });

  const sentBodies = [];
  let pauseFirstGet = null;
  let resumeShare = null;

  const docClient = createDocClient({
    baseUrl: 'http://doc',
    apiKey: 'k',
    fetchImpl: async (url, options) => {
      if (
        url.endsWith(`/email-submissions/${SUB_ID}`) &&
        (!options.method || options.method === 'GET')
      ) {
        if (pauseFirstGet) {
          const snap = structuredClone(current);
          const notify = pauseFirstGet;
          pauseFirstGet = null;
          notify();
          await new Promise((resolve) => {
            resumeShare = resolve;
          });
          return jsonResponse(200, snap);
        }
        return jsonResponse(200, current);
      }
      if (url.endsWith(`/email-submissions/${SUB_ID}/sharing`) && options.method === 'PUT') {
        const body = JSON.parse(options.body);
        sentBodies.push(body);
        if (body.expected_version !== undefined && body.expected_version !== current.version) {
          return jsonResponse(409, {
            detail: 'email submission was modified concurrently; retry',
          });
        }
        let nextIds;
        if (Array.isArray(body.team_ids)) {
          nextIds = [...new Set(body.team_ids)];
        } else {
          const rem = new Set(body.remove_team_ids ?? []);
          nextIds = current.audience_team_ids.filter((tid) => !rem.has(tid));
          for (const tid of body.add_team_ids ?? []) {
            if (!rem.has(tid) && !nextIds.includes(tid)) nextIds.push(tid);
          }
        }
        const labelMap = new Map([
          [SPONSOR_TEAM_ID, 'Sponsorship'],
          [ML_TEAM_ID, 'Machine Learning'],
        ]);
        current = sampleSubmission({
          version: current.version + 1,
          audience_team_ids: nextIds,
          audience_team_labels: nextIds.map((tid) => labelMap.get(tid)),
          confirmed_audience: {
            private_to_submitter: nextIds.length === 0,
            submitter_active: true,
            teams: nextIds.map((tid) => ({ team_id: tid, label: labelMap.get(tid) })),
          },
        });
        return jsonResponse(200, current);
      }
      return jsonResponse(404, { detail: 'not found' });
    },
  });

  const teams = new Map([
    [
      'sponsorship',
      { id: SPONSOR_TEAM_ID, slug: 'sponsorship', label: 'Sponsorship', active: true },
    ],
    ['ml', { id: ML_TEAM_ID, slug: 'ml', label: 'Machine Learning', active: true }],
  ]);
  const directory = {
    getTeamBySlug: async (slug) => teams.get(slug) ?? null,
  };
  const ctx = {
    emailSubmissionService: createEmailSubmissionService({ docClient, directory }),
  };
  const principal = { person: { id: PERSON_ID, display_name: 'Alice' } };

  // Start an additive share for ML, paused right after reading version 2.
  const shareReadDone = new Promise((resolve) => {
    pauseFirstGet = resolve;
  });
  const sharePromise = emailCmd.handler({
    subcommand: 'share',
    options: { id: SUB_ID, team: 'ml' },
    principal,
    ctx,
  });
  await shareReadDone;

  // Meanwhile, unshare Sponsorship commits version 3!
  const unshareReply = await emailCmd.handler({
    subcommand: 'unshare',
    options: { id: SUB_ID, team: 'sponsorship' },
    principal,
    ctx,
  });
  assert.match(unshareReply.content, /Private to you/);
  assert.equal(current.version, 3);

  // Resume the stale share: it sends expected_version: 2 + add_team_ids, gets 409,
  // and NEVER restores Sponsorship!
  resumeShare();
  const staleShareReply = await sharePromise;
  assert.match(staleShareReply.content, /updated by another request/i);
  assert.deepEqual(current.audience_team_ids, []);
  assert.deepEqual(sentBodies[0], { remove_team_ids: [SPONSOR_TEAM_ID], expected_version: 2 });
  assert.deepEqual(sentBodies[1], { add_team_ids: [ML_TEAM_ID], expected_version: 2 });

  // Now share with both Sponsorship and ML, then retire Sponsorship and remove it from directory!
  await emailCmd.handler({
    subcommand: 'share',
    options: { id: SUB_ID, team: 'sponsorship', team2: 'ml' },
    principal,
    ctx,
  });
  assert.deepEqual(current.audience_team_ids, [SPONSOR_TEAM_ID, ML_TEAM_ID]);
  teams.delete('sponsorship');

  // Targeted unshare of retired Sponsorship by label/slug preserves ML!
  const retiredUnshare = await emailCmd.handler({
    subcommand: 'unshare',
    options: { id: SUB_ID, team: 'sponsorship' },
    principal,
    ctx,
  });
  assert.match(retiredUnshare.content, /Revoked sharing for \*\*Sponsorship\*\*/);
  assert.match(retiredUnshare.content, /You \+ teams: \*\*Machine Learning\*\*/);
  assert.deepEqual(current.audience_team_ids, [ML_TEAM_ID]);
});

test('/email list paginates past 10 submissions, registers integer page option, and surfaces unconfirmed Drive deletion', async () => {
  const { buildDiscordData } = await import('../src/registerCommands.js');
  const discordJson = buildDiscordData(emailCmd);
  const listSub = discordJson.options.find((o) => o.name === 'list');
  const pageOpt = listSub.options.find((o) => o.name === 'page');
  assert.equal(pageOpt.type, 4);
  assert.equal(pageOpt.min_value, 1);

  const items = Array.from({ length: 12 }, (_, idx) =>
    sampleSubmission({
      submission_id: `11111111-2222-3333-4444-${String(idx + 1).padStart(12, '0')}`,
      received_at: `2026-11-${String(27 - idx).padStart(2, '0')}T04:00:00Z`,
      subject: `Submission #${idx + 1}`,
    }),
  );
  const removingSub = sampleSubmission({
    submission_id: SUB_ID,
    status: 'removed',
    persistence_status: 'removing',
    search_status: 'removed',
    doc_url: null,
  });

  const docClient = {
    listEmailSubmissions: async () => [...items, removingSub],
    getEmailSubmission: async () => removingSub,
    removeEmailSubmission: async () => removingSub,
  };
  const ctx = {
    emailSubmissionService: createEmailSubmissionService({ docClient, directory: {} }),
  };
  const principal = { person: { id: PERSON_ID, display_name: 'Alice' } };

  // Page 1 shows first 10 and tells the member how to reach page 2.
  const page1 = await emailCmd.handler({
    subcommand: 'list',
    options: { page: 1 },
    principal,
    ctx,
  });
  assert.match(page1.content, /Submission \\#1\b/);
  assert.match(page1.content, /Submission \\#10\b/);
  assert.equal(page1.content.includes('Submission \\#11'), false);
  assert.match(page1.content, /Page 1 of 2 · 12 total/);
  assert.match(page1.content, /\/email list page:2/);

  // Page 2 reaches the older submission IDs (#11 and #12).
  const page2 = await emailCmd.handler({
    subcommand: 'list',
    options: { page: 2 },
    principal,
    ctx,
  });
  assert.match(page2.content, /Submission \\#11\b/);
  assert.match(page2.content, /Submission \\#12\b/);
  assert.match(page2.content, /11111111-2222-3333-4444-000000000012/);
  assert.match(page2.content, /Page 2 of 2 · 12 total/);

  // Unconfirmed Drive deletion (persistence_status='removing') is explicitly stated on remove, status, and list!
  const remReply = await emailCmd.handler({
    subcommand: 'remove',
    options: { id: SUB_ID },
    principal,
    ctx,
  });
  assert.match(
    remReply.content,
    /Google Drive deletion and access revocation are still in progress/,
  );

  const statusReply = await emailCmd.handler({
    subcommand: 'status',
    options: { id: SUB_ID },
    principal,
    ctx,
  });
  assert.match(statusReply.content, /still in progress/i);

  const listWithRemoved = await emailCmd.handler({
    subcommand: 'list',
    options: { include_removed: true, page: 1 },
    principal,
    ctx,
  });
  assert.match(listWithRemoved.content, /Google Drive deletion still in progress/);
});

test('/email unshare prefers exact directory slug over colliding label, rejects colliding retired labels, and /email status/list show pending Drive confirmation', async () => {
  const LABEL_ML_ID = '77777777-6666-5555-4444-333333333333';
  const RETIRED_A_ID = '88888888-1111-2222-3333-444444444444';
  const RETIRED_B_ID = '88888888-5555-6666-7777-888888888888';

  let current = sampleSubmission({
    version: 1,
    audience_team_ids: [LABEL_ML_ID, ML_TEAM_ID],
    audience_team_labels: ['ML', 'Machine Learning'],
    confirmed_audience: {
      private_to_submitter: false,
      submitter_active: true,
      teams: [
        { team_id: LABEL_ML_ID, label: 'ML' },
        { team_id: ML_TEAM_ID, label: 'Machine Learning' },
      ],
    },
  });

  const updates = [];
  const docClient = {
    listEmailSubmissions: async () => [current],
    getEmailSubmission: async () => current,
    updateEmailSubmissionSharing: async (id, req) => {
      updates.push(req);
      const rem = new Set(req.removeTeamIds ?? []);
      const nextTeams = (current.confirmed_audience?.teams ?? []).filter(
        (t) => !rem.has(t.team_id),
      );
      current = sampleSubmission({
        version: current.version + 1,
        audience_team_ids: nextTeams.map((t) => t.team_id),
        audience_team_labels: nextTeams.map((t) => t.label),
        confirmed_audience: {
          private_to_submitter: nextTeams.length === 0,
          submitter_active: true,
          teams: nextTeams,
        },
      });
      return current;
    },
  };
  const directory = {
    getTeamBySlug: async (slug) => {
      if (slug === 'ml') {
        return { id: ML_TEAM_ID, slug: 'ml', label: 'Machine Learning', active: true };
      }
      if (slug === 'legacy-ml') {
        return { id: LABEL_ML_ID, slug: 'legacy-ml', label: 'ML', active: true };
      }
      return null;
    },
  };
  const ctx = {
    emailSubmissionService: createEmailSubmissionService({ docClient, directory }),
  };
  const principal = { person: { id: PERSON_ID, display_name: 'Alice' } };

  // 1. Selecting slug `ml` removes `Machine Learning` (ML_TEAM_ID), NOT the team labeled `ML`!
  const unshareSlug = await emailCmd.handler({
    subcommand: 'unshare',
    options: { id: SUB_ID, team: 'ml' },
    principal,
    ctx,
  });
  assert.match(unshareSlug.content, /Revoked sharing for \*\*Machine Learning\*\*/);
  assert.deepEqual(updates[0].removeTeamIds, [ML_TEAM_ID]);
  assert.deepEqual(current.audience_team_ids, [LABEL_ML_ID]);

  // 2. Two retired teams with colliding labels -> refuses to guess and asks for exact UUID.
  current = sampleSubmission({
    version: 5,
    audience_team_ids: [RETIRED_A_ID, RETIRED_B_ID],
    audience_team_labels: ['Archive', 'Archive'],
    confirmed_audience: {
      private_to_submitter: false,
      submitter_active: true,
      teams: [
        { team_id: RETIRED_A_ID, label: 'Archive' },
        { team_id: RETIRED_B_ID, label: 'Archive' },
      ],
    },
  });
  const ambiguous = await emailCmd.handler({
    subcommand: 'unshare',
    options: { id: SUB_ID, team: 'Archive' },
    principal,
    ctx,
  });
  assert.match(ambiguous.content, /Multiple shared teams match/);
  assert.ok(ambiguous.content.includes(RETIRED_A_ID));
  assert.ok(ambiguous.content.includes(RETIRED_B_ID));
  assert.equal(updates.length, 1);

  // Passing the exact UUID disambiguates and revokes only RETIRED_A_ID.
  const byUuid = await emailCmd.handler({
    subcommand: 'unshare',
    options: { id: SUB_ID, team: RETIRED_A_ID },
    principal,
    ctx,
  });
  assert.match(byUuid.content, /Revoked sharing for \*\*Archive\*\*/);
  assert.deepEqual(updates[1].removeTeamIds, [RETIRED_A_ID]);
  assert.deepEqual(current.audience_team_ids, [RETIRED_B_ID]);

  // 3. When sharing_sync_pending is true (confirmed_audience is null), status and list
  // must NOT claim `Confirmed audience: Private to you`.
  current = sampleSubmission({
    sharing_sync_pending: true,
    search_status: 'delayed',
    confirmed_audience: null,
    requested_audience: {
      private_to_submitter: true,
      submitter_active: true,
      teams: [],
    },
  });
  const pendingStatus = await emailCmd.handler({
    subcommand: 'status',
    options: { id: SUB_ID },
    principal,
    ctx,
  });
  assert.equal(pendingStatus.content.includes('Confirmed audience:'), false);
  assert.match(pendingStatus.content, /Pending Drive confirmation \(requested: Private to you\)/);
  assert.match(pendingStatus.content, /have not yet been confirmed/i);

  const pendingList = await emailCmd.handler({
    subcommand: 'list',
    options: {},
    principal,
    ctx,
  });
  assert.match(pendingList.content, /Pending Drive confirmation \(requested: Private to you\)/);
});
