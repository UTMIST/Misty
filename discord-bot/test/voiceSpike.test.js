import { test } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { AudioPlayerStatus, StreamType } from '@discordjs/voice';
import { MessageFlags } from 'discord.js';
import { commands } from '../src/commands/index.js';
import { buildDiscordData } from '../src/registerCommands.js';
import { wireDiscordClient } from '../src/adapters/discord/index.js';
import { createMeetingClient, SpeechSpikeError } from '../src/meeting/meetingClient.js';
import { createVoiceSpike, voiceSpikeAllowed, voiceSpikeCommand } from '../src/spike/voiceSpike.js';

// Measurement spike (#334). Fakes throughout: no Discord, no meeting service,
// no speech provider.

const DEV = {
  RAILWAY_ENVIRONMENT_NAME: 'dev',
  RAILWAY_ENVIRONMENT_ID: 'env-1',
  MISTY_PREVIEW_ENVIRONMENT_ID: 'env-1',
};

test('the spike is allowed only locally and on the owned dev environment', () => {
  assert.equal(voiceSpikeAllowed({}), true);
  assert.equal(voiceSpikeAllowed(DEV), true);
  for (const name of ['staging', 'production', 'pr-496', 'Dev']) {
    assert.equal(voiceSpikeAllowed({ ...DEV, RAILWAY_ENVIRONMENT_NAME: name }), false, name);
  }
  // A copied environment renamed "dev" does not own the preview credentials.
  assert.equal(voiceSpikeAllowed({ ...DEV, RAILWAY_ENVIRONMENT_ID: 'copy' }), false);
});

test('the spike command stays out of the shared command map and builds for registration', () => {
  assert.equal(commands.has(voiceSpikeCommand.name), false);
  assert.equal(voiceSpikeCommand.beta, true);
  const data = buildDiscordData(voiceSpikeCommand);
  assert.deepEqual(
    data.options.map((option) => option.name),
    ['say', 'mute', 'silence', 'trail'],
  );
  // No free-text option exists: sentences are chosen from fixed values.
  for (const sub of data.options) {
    for (const option of sub.options ?? []) {
      assert.ok(option.type === 5 || option.choices?.length, `${sub.name}.${option.name}`);
    }
  }
});

const speech = (overrides = {}) => ({
  audio: Buffer.from('fake-ogg'),
  firstByteMs: 180,
  totalMs: 250,
  characters: 63,
  audioMs: 3200,
  packets: 160,
  packetUs: [20000],
  channels: 1,
  ...overrides,
});

function harness({ connection, synthesize, join, setTrailingSilence } = {}) {
  const log = [];
  let clock = 0;
  const live =
    connection === undefined
      ? null
      : {
          joinConfig: { channelId: 'vc1', guildId: 'g1', selfDeaf: false, selfMute: true },
          rejoin(config) {
            log.push(`rejoin selfMute=${config.selfMute}`);
            Object.assign(this.joinConfig, config);
            return true;
          },
          subscribe: () => ({ unsubscribe: () => log.push('unsubscribe') }),
          destroy: () => log.push('destroy'),
          ...connection,
        };
  const synthesized = [];
  const resources = [];
  const spike = createVoiceSpike({
    setTrailingSilence,
    synthesize:
      synthesize ??
      (async (request) => {
        synthesized.push(request);
        clock += 300;
        return speech();
      }),
    getConnection: () => live,
    join:
      join ??
      ((config) => {
        log.push(`join selfMute=${config.selfMute} selfDeaf=${config.selfDeaf}`);
        return {
          joinConfig: { ...config },
          rejoin(next) {
            log.push(`rejoin selfMute=${next.selfMute}`);
            Object.assign(this.joinConfig, next);
            return true;
          },
          subscribe: () => ({ unsubscribe: () => log.push('unsubscribe') }),
          destroy: () => log.push('destroy'),
        };
      }),
    connectionReady: async () => {},
    makePlayer: () => ({
      play: () => log.push('play'),
      stop: () => log.push('player.stop'),
    }),
    makeResource: (chunks, options) => {
      resources.push({ chunks, options });
      return { playbackDuration: options.inputType === StreamType.Opus ? 5000 : 3200 };
    },
    playerEnters: async (_player, status) => {
      clock += status === AudioPlayerStatus.Playing ? 40 : 3300;
    },
    monotonic: () => clock,
  });
  const run = (request) =>
    spike.run({
      env: DEV,
      guildId: 'g1',
      testGuildId: 'g1',
      voiceChannel: { id: 'vc1', guild: { id: 'g1', voiceAdapterCreator: () => {} } },
      ...request,
    });
  return { run, log, synthesized, resources };
}

test('refuses outside the dev bot and outside the test server before doing anything', async () => {
  const fakes = harness({ connection: {} });
  for (const request of [
    { env: { RAILWAY_ENVIRONMENT_NAME: 'staging', RAILWAY_ENVIRONMENT_ID: 'x' } },
    { env: { RAILWAY_ENVIRONMENT_NAME: 'production', RAILWAY_ENVIRONMENT_ID: 'x' } },
    { guildId: 'another-server' },
    { testGuildId: null },
  ]) {
    for (const subcommand of ['say', 'mute', 'silence', 'trail']) {
      const payload = await fakes.run({ subcommand, state: 'off', ms: '600', ...request });
      assert.equal(payload.ephemeral, true);
      assert.match(payload.content, /only (on the dev bot|in the dev test server)/);
    }
  }
  assert.deepEqual(fakes.log, []);
  assert.deepEqual(fakes.synthesized, []);
});

test('say on a live recording clears self-mute, plays, restores it, and keeps the connection', async () => {
  const fakes = harness({ connection: {} });
  const payload = await fakes.run({ subcommand: 'say', sentence: '2', voice: 'polly-standard' });

  assert.deepEqual(fakes.synthesized, [{ sentence: 1, voice: 'polly-standard' }]);
  assert.deepEqual(fakes.log, [
    'rejoin selfMute=false',
    'play',
    'player.stop',
    'unsubscribe',
    'rejoin selfMute=true',
  ]);
  assert.deepEqual(fakes.resources[0].options, {
    inputType: StreamType.OggOpus,
    objectMode: false,
    silencePaddingFrames: 5,
  });
  assert.equal(payload.ephemeral, true);
  assert.match(payload.content, /voice polly-standard; on the live recording connection/);
  const row = payload.content.split('\n').find((line) => line.startsWith(' 2'));
  assert.deepEqual(row.trim().split(/\s+/), [
    '2', // sentence
    '63', // characters
    '180', // provider first byte
    '250', // provider total
    '300', // bot fetch
    '40', // player start
    '3200', // audio length from packet headers
    '3200', // player progress
    '3300', // wall
    '20', // packet ms
    '1', // channels
  ]);
  assert.match(payload.content, /no transcoding was needed/);
});

test('say passes the chosen provider voice through and falls back for an unknown one', async () => {
  const fakes = harness();
  const chosen = await fakes.run({ subcommand: 'say', voice: 'elevenlabs-flash' });
  await fakes.run({ subcommand: 'say', voice: 'a-voice-nobody-defined' });

  assert.deepEqual(fakes.synthesized, [
    { sentence: 0, voice: 'elevenlabs-flash' },
    { sentence: 0, voice: 'polly-neural' },
  ]);
  assert.match(chosen.content, /voice elevenlabs-flash; joined for this test/);
  const choices = voiceSpikeCommand.subcommands
    .find((sub) => sub.name === 'say')
    .options.find((option) => option.name === 'voice').choices;
  assert.ok(choices.some((choice) => choice.value === 'elevenlabs-v4-turbo'));
  assert.ok(choices.some((choice) => choice.value === 'polly-generative'));
});

test('say sends the chosen trailing silence and attaches the audio only when asked', async () => {
  const fakes = harness();
  const plain = await fakes.run({ subcommand: 'say' });
  const long = await fakes.run({ subcommand: 'say', sentence: 'all', tail: '1500', attach: true });
  const odd = await fakes.run({ subcommand: 'say', tail: '99999' });

  assert.equal(plain.files, undefined);
  assert.match(plain.content, /100 ms of trailing silence/);
  assert.deepEqual(
    fakes.resources.map((resource) => resource.options.silencePaddingFrames),
    [5, 75, 75, 75, 5],
  );
  assert.match(long.content, /1500 ms of trailing silence/);
  assert.deepEqual(
    long.files.map((file) => file.name),
    ['polly-neural-sentence-1.ogg', 'polly-neural-sentence-2.ogg', 'polly-neural-sentence-3.ogg'],
  );
  assert.ok(long.files.every((file) => Buffer.isBuffer(file.data)));
  assert.match(odd.content, /100 ms of trailing silence/);
});

test('say with no recording joins self-muted, plays, and leaves', async () => {
  const fakes = harness();
  const payload = await fakes.run({ subcommand: 'say' });

  assert.deepEqual(fakes.synthesized, [{ sentence: 0, voice: 'polly-neural' }]);
  assert.deepEqual(fakes.log, [
    'join selfMute=true selfDeaf=false',
    'rejoin selfMute=false',
    'play',
    'player.stop',
    'unsubscribe',
    'destroy',
  ]);
  assert.match(payload.content, /joined for this test/);
});

test('say muted:true never changes self-mute', async () => {
  const fakes = harness({ connection: {} });
  const payload = await fakes.run({ subcommand: 'say', muted: true });

  assert.deepEqual(fakes.log, ['play', 'player.stop', 'unsubscribe']);
  assert.match(payload.content, /self-mute left on/);
});

test('say all plays every fixed sentence in order', async () => {
  const fakes = harness({ connection: {} });
  const payload = await fakes.run({ subcommand: 'say', sentence: 'all' });

  assert.deepEqual(
    fakes.synthesized.map((request) => request.sentence),
    [0, 1, 2],
  );
  assert.equal(fakes.log.filter((entry) => entry === 'play').length, 3);
  assert.equal(payload.content.split('\n').filter((line) => /^ [123] /.test(line)).length, 3);
});

test('packets that are not 20 ms are called out', async () => {
  const fakes = harness({
    connection: {},
    synthesize: async () => speech({ packetUs: [20000, 60000] }),
  });
  const payload = await fakes.run({ subcommand: 'say' });

  assert.match(payload.content, /20\/60/);
  assert.match(payload.content, /not all 20 ms/);
  assert.doesNotMatch(payload.content, /no transcoding was needed/);
});

test('a provider refusal reports only its code and still restores self-mute', async () => {
  const fakes = harness({
    connection: {},
    synthesize: async () => {
      throw new SpeechSpikeError(502, 'speech provider error: AccessDeniedException');
    },
  });
  const payload = await fakes.run({ subcommand: 'say' });

  assert.equal(
    payload.content,
    'The voice spike failed: 502, speech provider error: AccessDeniedException.',
  );
  assert.deepEqual(fakes.log, [
    'rejoin selfMute=false',
    'player.stop',
    'unsubscribe',
    'rejoin selfMute=true',
  ]);
  // The guild is free again for the next attempt.
  assert.match((await fakes.run({ subcommand: 'say' })).content, /voice spike failed/);
});

test('an unexpected failure is reduced to its error name', async () => {
  const fakes = harness({
    connection: {},
    synthesize: async () => {
      throw new TypeError('private detail that must not be shown');
    },
  });
  const payload = await fakes.run({ subcommand: 'say' });

  assert.equal(payload.content, 'The voice spike failed: TypeError.');
});

test('say without a voice channel or recording asks the tester to join', async () => {
  const fakes = harness();
  const payload = await fakes.run({ subcommand: 'say', voiceChannel: null });

  assert.match(payload.content, /Join the dev voice channel first/);
  assert.deepEqual(fakes.log, []);
});

test('mute sets self-mute on the live connection and needs a recording', async () => {
  const live = harness({ connection: {} });
  assert.match((await live.run({ subcommand: 'mute', state: 'off' })).content, /now \*\*off\*\*/);
  assert.match((await live.run({ subcommand: 'mute', state: 'on' })).content, /now \*\*on\*\*/);
  assert.deepEqual(live.log, ['rejoin selfMute=false', 'rejoin selfMute=true']);

  const idle = harness();
  assert.match((await idle.run({ subcommand: 'mute', state: 'off' })).content, /Start a recording/);
  assert.deepEqual(idle.log, []);
});

test('silence sends five seconds of silent Opus frames with self-mute cleared', async () => {
  const fakes = harness({ connection: {} });
  const payload = await fakes.run({ subcommand: 'silence' });

  const { chunks, options } = fakes.resources[0];
  assert.equal(chunks.length, 250);
  assert.ok(chunks.every((frame) => frame.equals(Buffer.from([0xf8, 0xff, 0xfe]))));
  assert.deepEqual(options, {
    inputType: StreamType.Opus,
    objectMode: true,
    silencePaddingFrames: 0,
  });
  assert.deepEqual(fakes.synthesized, []);
  assert.deepEqual(fakes.log, [
    'rejoin selfMute=false',
    'play',
    'player.stop',
    'unsubscribe',
    'rejoin selfMute=true',
  ]);
  assert.match(payload.content, /sent 5000 ms of silent Opus/);
});

function oggPage(...packets) {
  const table = [];
  for (const packet of packets) {
    table.push(...Array(Math.floor(packet.length / 255)).fill(255), packet.length % 255);
  }
  return Buffer.concat([
    Buffer.from('OggS'),
    Buffer.alloc(22),
    Buffer.from([table.length, ...table]),
    ...packets,
  ]);
}

test('Ogg Opus bytes reach the real player resource as one packet per frame', async () => {
  const packet = Buffer.concat([Buffer.from([0xf8]), Buffer.alloc(10, 1)]);
  const ogg = Buffer.concat([
    oggPage(Buffer.concat([Buffer.from('OpusHead'), Buffer.from([1, 1]), Buffer.alloc(9)])),
    oggPage(Buffer.concat([Buffer.from('OpusTags'), Buffer.alloc(8)])),
    oggPage(packet, packet, packet),
  ]);
  let resource;
  // Default makeResource: the real @discordjs/voice pipeline, no ffmpeg.
  const spike = createVoiceSpike({
    synthesize: async () => speech({ audio: ogg, audioMs: 60 }),
    getConnection: () => ({
      joinConfig: { selfMute: true },
      rejoin: () => true,
      subscribe: () => ({ unsubscribe() {} }),
    }),
    makePlayer: () => ({
      play(next) {
        resource = next;
      },
      stop() {},
    }),
    playerEnters: async (_player, status) => {
      if (status !== AudioPlayerStatus.Idle) return;
      if (!resource.playStream.readable) return;
      await once(resource.playStream, 'readable');
      while (resource.read()) {
        // Count what the player would send.
      }
    },
  });

  const payload = await spike.run({
    env: DEV,
    guildId: 'g1',
    testGuildId: 'g1',
    subcommand: 'say',
  });

  const row = payload.content.split('\n').find((line) => line.startsWith(' 1'));
  // audio 60 ms from the headers, and the player counted the same three packets.
  assert.deepEqual(row.trim().split(/\s+/).slice(6, 8), ['60', '60'], payload.content);
});

test('the interaction is routed to the spike and answered privately', async () => {
  const handlers = new Map();
  const client = { user: { id: 'bot' }, on: (event, fn) => handlers.set(event, fn) };
  const ran = [];
  wireDiscordClient(client, {
    commands: new Map(),
    appContext: {
      discordGuildId: 'g1',
      voiceSpike: {
        run: async (request) => {
          ran.push(request);
          return {
            content: 'done',
            ephemeral: true,
            files: [{ name: 'a.ogg', data: Buffer.from('ogg') }],
          };
        },
      },
    },
  });
  const calls = [];
  await handlers.get('interactionCreate')({
    commandName: 'voicespike',
    guildId: 'g1',
    member: { voice: { channel: { id: 'vc1' } } },
    isChatInputCommand: () => true,
    isAutocomplete: () => false,
    options: {
      getSubcommand: () => 'say',
      getString: (name) => ({ sentence: '3', voice: 'polly-neural', tail: '500' })[name] ?? null,
      getBoolean: (name) => (name === 'attach' ? true : null),
    },
    async deferReply(opts) {
      calls.push(['deferReply', opts]);
      this.deferred = true;
      this.ephemeral = true;
    },
    async editReply(body) {
      calls.push(['editReply', body]);
    },
    async followUp(body) {
      calls.push(['followUp', body]);
    },
  });

  assert.equal(calls[0][1].flags, MessageFlags.Ephemeral);
  assert.equal(calls[1][1].content, 'done');
  assert.equal(calls[1][1].files, undefined);
  assert.deepEqual(calls[2], [
    'followUp',
    {
      files: [{ attachment: Buffer.from('ogg'), name: 'a.ogg' }],
      flags: MessageFlags.Ephemeral,
    },
  ]);
  assert.deepEqual(ran, [
    {
      guildId: 'g1',
      testGuildId: 'g1',
      voiceChannel: { id: 'vc1' },
      subcommand: 'say',
      sentence: '3',
      voice: 'polly-neural',
      muted: null,
      tail: '500',
      attach: true,
      state: null,
      ms: null,
    },
  ]);
});

function clientReturning(response) {
  const requests = [];
  const client = createMeetingClient({
    baseUrl: 'http://meeting.test',
    wsUrl: 'ws://meeting.test',
    apiKey: 'k',
    fetchImpl: async (url, init) => {
      requests.push({ url, init });
      if (response instanceof Error) throw response;
      return response;
    },
  });
  return { client, requests };
}

test('speechSpike posts a sentence index and reads only numeric timing headers', async () => {
  const { client, requests } = clientReturning(
    new Response(Buffer.from('ogg-bytes'), {
      status: 200,
      headers: {
        'content-type': 'audio/ogg',
        'x-speech-first-byte-ms': '181',
        'x-speech-total-ms': '240',
        'x-speech-characters': '63',
        'x-speech-audio-ms': '3180',
        'x-speech-packets': '159',
        'x-speech-packet-us': '20000,60000,oops',
        'x-speech-channels': 'not a number',
      },
    }),
  );

  const result = await client.speechSpike({ sentence: 2, voice: 'polly-neural' });

  assert.equal(requests[0].url, 'http://meeting.test/spike/speech');
  assert.equal(requests[0].init.method, 'POST');
  assert.equal(requests[0].init.headers['X-API-Key'], 'k');
  assert.deepEqual(JSON.parse(requests[0].init.body), { sentence: 2, voice: 'polly-neural' });
  assert.deepEqual(result, {
    audio: Buffer.from('ogg-bytes'),
    firstByteMs: 181,
    totalMs: 240,
    characters: 63,
    audioMs: 3180,
    packets: 159,
    packetUs: [20000, 60000],
    channels: null,
  });
});

test('speechSpike surfaces a provider code and drops any other detail', async () => {
  const refused = clientReturning(
    Response.json({ detail: 'speech provider error: AccessDeniedException' }, { status: 502 }),
  );
  await assert.rejects(
    refused.client.speechSpike({ sentence: 0, voice: 'polly-neural' }),
    (error) => {
      assert.ok(error instanceof SpeechSpikeError);
      assert.equal(error.status, 502);
      assert.equal(error.detail, 'speech provider error: AccessDeniedException');
      return true;
    },
  );

  const odd = clientReturning(
    Response.json({ detail: [{ msg: 'a <structured> validation error' }] }, { status: 422 }),
  );
  await assert.rejects(odd.client.speechSpike({ sentence: 9, voice: 'polly-neural' }), (error) => {
    assert.equal(error.status, 422);
    assert.equal(error.detail, '');
    return true;
  });

  const down = clientReturning(new Error('connect ECONNREFUSED'));
  await assert.rejects(down.client.speechSpike({ sentence: 0, voice: 'polly-neural' }), (error) => {
    assert.equal(error.status, 503);
    assert.equal(error.detail, '');
    return true;
  });
});

test('trail sets the silence budget on the meeting service and says what it set', async () => {
  const asked = [];
  const fakes = harness({
    setTrailingSilence: async (request) => {
      asked.push(request);
      return request.ms;
    },
  });

  const on = await fakes.run({ subcommand: 'trail', ms: '600' });
  const off = await fakes.run({ subcommand: 'trail', ms: '0' });

  assert.deepEqual(asked, [{ ms: 600 }, { ms: 0 }]);
  assert.equal(on.ephemeral, true);
  assert.match(on.content, /\*\*600 ms\*\*.*recordings started from now on/);
  assert.match(off.content, /\*\*off\*\*/);
  // It plays nothing and touches no voice connection.
  assert.deepEqual(fakes.log, []);
});

test('trail accepts only the offered amounts and reports a refusal by status', async () => {
  const asked = [];
  const picky = harness({ setTrailingSilence: async (request) => asked.push(request) });
  for (const ms of ['450', '-1', 'lots', null]) {
    assert.match((await picky.run({ subcommand: 'trail', ms })).content, /Choose one of/);
  }
  assert.deepEqual(asked, []);

  const refused = harness({
    setTrailingSilence: async () => {
      throw new SpeechSpikeError(404, 'anything the service said');
    },
  });
  assert.equal(
    (await refused.run({ subcommand: 'trail', ms: '600' })).content,
    'Could not set trailing silence: 404.',
  );

  const unwired = harness();
  assert.match(
    (await unwired.run({ subcommand: 'trail', ms: '600' })).content,
    /meeting service is not configured/,
  );
});

test('trailingSilenceSpike posts the amount and returns what the service set', async () => {
  const { client, requests } = clientReturning(Response.json({ ms: 600 }));

  assert.equal(await client.trailingSilenceSpike({ ms: 600 }), 600);
  assert.equal(requests[0].url, 'http://meeting.test/spike/trailing-silence');
  assert.equal(requests[0].init.method, 'POST');
  assert.deepEqual(JSON.parse(requests[0].init.body), { ms: 600 });

  for (const [response, status] of [
    [Response.json({ detail: 'Not Found' }, { status: 404 }), 404],
    [Response.json({ ms: 'six hundred' }), 502],
    [new Error('connect ECONNREFUSED'), 503],
  ]) {
    await assert.rejects(
      clientReturning(response).client.trailingSilenceSpike({ ms: 600 }),
      (error) => error instanceof SpeechSpikeError && error.status === status,
    );
  }
});
