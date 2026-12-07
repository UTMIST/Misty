import { createGithubLinkPreview } from './githubLinkPreview.js';
import { createEmailSubmissionPreview } from './emailSubmissionPreview.js';
import Fastify from 'fastify';
import fastifyStatic from '@fastify/static';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { dispatch } from '../router.js';
import { answerHelperTurns, resolveHelperCaller } from '../helperFlow.js';
import { meetingDeliveryScenarios, previewMeetingDelivery } from './meetingDeliveryPreview.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

/**
 * Build the local web-playground server around the neutral command registry.
 *
 * @param {object} dependencies Registry, application context, and reset hook.
 * @returns {Promise<object>} Configured Fastify server.
 */
export async function buildServer({ commands, appContext, onReset }) {
  const server = Fastify({ logger: false });
  const webContext = {
    ...appContext,
    githubLinks: createGithubLinkPreview(),
    emailSubmissionService: createEmailSubmissionPreview(),
  };
  let helperTurns = [];
  const dmHistory = new Map();
  const dmRequestTails = new Map();
  let dmGeneration = 0;

  function enqueueDmRequest(discordId, request) {
    const previous = dmRequestTails.get(discordId) ?? Promise.resolve();
    const current = previous.then(request, request);
    dmRequestTails.set(discordId, current);
    return current.finally(() => {
      if (dmRequestTails.get(discordId) === current) dmRequestTails.delete(discordId);
    });
  }

  await server.register(fastifyStatic, {
    root: path.join(__dirname, 'public'),
    prefix: '/',
  });

  // Synthetic scenarios only: never send to Discord or call a backend service.
  server.post(
    '/api/meeting-delivery/preview',
    {
      schema: {
        body: {
          type: 'object',
          additionalProperties: false,
          required: ['scenario'],
          properties: { scenario: { type: 'string', enum: meetingDeliveryScenarios } },
        },
      },
    },
    async (req) => previewMeetingDelivery(req.body.scenario),
  );

  server.get('/api/commands', async () => {
    return Array.from(commands.values()).map((c) => ({
      name: c.name,
      description: c.description,
      auth: typeof c.auth === 'string' ? c.auth : 'dynamic',
      options: c.options,
      subcommands: c.subcommands.map((s) => ({
        name: s.name,
        description: s.description,
        auth: typeof s.auth === 'string' ? s.auth : 'dynamic',
        options: s.options,
      })),
    }));
  });

  server.get('/api/people', async () => {
    const people = await appContext.directory.listPeople();
    const results = [];
    for (const p of people) {
      let discord_id = null;
      try {
        const identifiers = await appContext.directory.listIdentifiers(p.id);
        const discord = identifiers.find((i) => i.provider === 'discord');
        if (discord) discord_id = discord.external_id;
      } catch (e) {
        console.warn(`/api/people: failed to fetch identifiers for ${p.id}:`, e.message);
      }
      results.push({
        id: p.id,
        discord_id,
        display_name: p.display_name,
      });
    }
    return results;
  });

  server.post('/api/reset', async (req, reply) => {
    if (!onReset) {
      reply.code(501);
      return { error: 'reset not available' };
    }
    helperTurns = [];
    dmHistory.clear();
    dmGeneration += 1;
    await onReset();
    Object.assign(webContext, appContext, {
      githubLinks: createGithubLinkPreview(),
      emailSubmissionService: createEmailSubmissionPreview(),
    });
    return { ok: true };
  });

  // Simulate the Discord path where a member replies to Misty's latest message
  // inside a Misty-created thread. The transcript is deliberately in-memory:
  // the real Discord adapter re-fetches the thread on every turn, while this
  // local-only surface has no Discord channel to fetch from. Ping-off replies
  // stay in the transcript but do not invoke the helper.
  server.post('/api/helper/reply', async (req, reply) => {
    const { content, actingAs, replyPing } = req.body ?? {};
    if (typeof actingAs !== 'string' || actingAs.trim() === '') {
      reply.code(400);
      return { error: 'actingAs is required' };
    }
    if (typeof content !== 'string' || content.trim() === '') {
      reply.code(400);
      return { error: 'content is required' };
    }
    if (typeof replyPing !== 'boolean') {
      reply.code(400);
      return { error: 'replyPing must be a boolean' };
    }

    const userTurn = {
      role: 'user',
      text: content.trim(),
      authorId: actingAs,
      authorName: `Discord user ${actingAs}`,
    };
    if (!replyPing) {
      helperTurns.push(userTurn);
      return { triggered: false };
    }

    const caller = await resolveHelperCaller(appContext, actingAs);
    if (!caller.ok) return { content: caller.content, ephemeral: true };

    userTurn.authorName = caller.principal.person.display_name;
    const turns = [...helperTurns, userTurn];
    const answer = await answerHelperTurns(appContext, turns, caller.principal);
    helperTurns.push(userTurn, { role: 'assistant', text: answer });
    return { content: answer, ephemeral: false };
  });

  server.delete('/api/helper/thread', async () => {
    helperTurns = [];
    return { ok: true };
  });

  server.post('/api/helper/dm', async (req, reply) => {
    const { actingAs, content } = req.body ?? {};
    if (typeof actingAs !== 'string' || !actingAs.trim()) {
      reply.code(400);
      return { error: 'actingAs is required' };
    }
    if (typeof content !== 'string' || !content.trim()) {
      reply.code(400);
      return { error: 'content is required' };
    }
    return enqueueDmRequest(actingAs, async () => {
      const caller = await resolveHelperCaller(appContext, actingAs);
      if (!caller.ok) return { content: caller.content, ephemeral: true };
      const generation = dmGeneration;
      const turns = [
        ...(dmHistory.get(actingAs) ?? []),
        {
          role: 'user',
          text: content.trim(),
          authorId: actingAs,
          authorName: caller.principal.person.display_name,
        },
      ];
      const answer = await answerHelperTurns(appContext, turns, caller.principal);
      if (generation === dmGeneration) {
        dmHistory.set(actingAs, [...turns, { role: 'assistant', text: answer }]);
      }
      return { content: answer, ephemeral: false };
    });
  });

  server.post('/api/commands/:name/run', async (req, reply) => {
    const command = commands.get(req.params.name);
    if (!command) {
      reply.code(404);
      return { error: 'unknown command' };
    }
    const { options = {}, subcommand = null, actingAs } = req.body ?? {};

    if (typeof actingAs !== 'string' || actingAs.trim() === '') {
      reply.code(400);
      return { error: 'actingAs is required' };
    }

    const activeOptions = subcommand
      ? (command.subcommands.find((s) => s.name === subcommand)?.options ?? [])
      : command.options;
    const coerced = { ...options };
    for (const o of activeOptions) {
      const value = coerced[o.name];
      if (o.type === 'user' && typeof value === 'string') {
        coerced[o.name] = { id: value };
      } else if (o.type === 'boolean' && typeof value === 'string') {
        if (value === '') delete coerced[o.name];
        else coerced[o.name] = value === 'true';
      } else if (o.type === 'integer' && typeof value === 'string') {
        if (value === '') delete coerced[o.name];
        else {
          const parsed = Number.parseInt(value, 10);
          if (Number.isInteger(parsed)) coerced[o.name] = parsed;
        }
      }
    }

    // Playground has no Discord channel; use fixed snowflakes (overridable) so
    // /channel-access can exercise the #238 API against the scratch directory.
    const { guildId, channelId } = req.body ?? {};
    const intent = {
      surface: 'web',
      commandName: command.name,
      options: coerced,
      subcommand,
      discordUserId: String(actingAs),
      discordHandle: `spoof-${actingAs}`,
      discordGuildId:
        typeof guildId === 'string' && guildId.trim() ? guildId.trim() : '111111111111111111',
      discordChannelId:
        typeof channelId === 'string' && channelId.trim() ? channelId.trim() : '222222222222222222',
      channelUsedParent: false,
    };
    const payload = await dispatch(intent, { commands, appContext: webContext });
    return payload ?? {};
  });

  server.setErrorHandler(async (err, req, reply) => {
    reply.code(err.statusCode ?? 500).send({ content: `Error: ${err.message}`, ephemeral: true });
  });

  return server;
}

export async function startWebServer({ commands, appContext, port = 3001, onReset }) {
  const server = await buildServer({ commands, appContext, onReset });
  await server.listen({ port, host: '127.0.0.1' });
  console.log(`Web playground: http://127.0.0.1:${port}`);
  return server;
}
