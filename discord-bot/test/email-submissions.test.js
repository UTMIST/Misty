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
    updateEmailSubmissionSharing: async (id, { teamIds, onBehalfOf }) => {
      assert.equal(id, SUB_ID);
      assert.equal(onBehalfOf, PERSON_ID);
      if (teamIds.includes('unsynced-id')) {
        throw new DocConflict("team 'Events' does not have a healthy synced Google Group");
      }
      const labels = teamIds.map((tid) =>
        tid === SPONSOR_TEAM_ID ? 'Sponsorship' : 'Machine Learning',
      );
      current = sampleSubmission({
        audience_team_ids: teamIds,
        audience_team_labels: labels,
        confirmed_audience: {
          private_to_submitter: teamIds.length === 0,
          submitter_active: true,
          teams: teamIds.map((tid, idx) => ({ team_id: tid, label: labels[idx] })),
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
