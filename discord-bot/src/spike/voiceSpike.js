import { Readable } from 'node:stream';
import {
  AudioPlayerStatus,
  StreamType,
  VoiceConnectionStatus,
  createAudioPlayer,
  createAudioResource,
  entersState,
  getVoiceConnection,
  joinVoiceChannel,
} from '@discordjs/voice';
import { MessageFlags } from 'discord.js';
import { defineCommand } from '../defineCommand.js';
import { runtimeMode } from '../runtimeMode.js';
import { safeReply } from '../adapters/discord/interactions.js';

// Measurement spike for #334. Never merged, and inert outside a local run and
// the persistent dev instance: it is not registered there and refuses to run.
//
// It plays FIXED synthetic sentences (chosen by number; the text lives in the
// meeting service) so three Discord behaviours can be observed in a real call:
// whether a provider's Ogg Opus plays without transcoding and reports progress,
// whether changing self-mute disturbs capture, and whether the avatar ring
// lights for silent audio. Replies are private and hold numbers only.
//
// `trail` is the odd one out: it plays nothing. It sets how much silence the
// meeting service adds to Transcribe after a speaker pauses, so the effect on
// dropped trailing sentences can be compared without a redeploy.

const SENTENCES = 3;
// Must match the meeting service's voice names. One it does not know, or whose
// provider has no credentials there, comes back as its refusal.
const VOICES = [
  'polly-neural',
  'polly-standard',
  'polly-generative',
  'elevenlabs-flash',
  'elevenlabs-v4-turbo',
];
// Discord's Opus silence frame, 20 ms.
const SILENCE = Buffer.from([0xf8, 0xff, 0xfe]);
const SILENCE_MS = 5000;
// Bounds provider spend if the command is left looping: each synthesis is one
// short fixed sentence.
const MAX_SYNTHESES = 200;
// Silence sent after the last audio packet of each sentence, with the
// connection still open and unmuted. Listeners hold audio in a jitter buffer,
// so ending too soon can clip the end of a word.
const TAILS_MS = [100, 500, 1500];
// Silence the meeting service may add to Transcribe after each pause. Zero is
// the unchanged audio path.
const TRAILS_MS = [0, 300, 600, 1000, 2000];

export function voiceSpikeAllowed(env = process.env) {
  if (!env.RAILWAY_ENVIRONMENT_ID && !env.RAILWAY_ENVIRONMENT_NAME) return true;
  try {
    return runtimeMode(env) === 'preview';
  } catch {
    return false;
  }
}

function unreachable() {
  return { content: 'The voice spike is handled by the voice surface.', ephemeral: true };
}

// Registration metadata only, like /record: the adapter intercepts the command.
export const voiceSpikeCommand = defineCommand({
  name: 'voicespike',
  description: 'Dev only: voice interaction measurement spike',
  auth: 'public',
  beta: true,
  options: [],
  subcommands: [
    {
      name: 'say',
      description: 'Dev only: synthesize a fixed test sentence and play it in the call',
      options: [
        {
          name: 'sentence',
          type: 'string',
          required: false,
          description: 'Which fixed sentence (default 1)',
          choices: [
            ...Array.from({ length: SENTENCES }, (_, i) => ({
              name: `Sentence ${i + 1}`,
              value: String(i + 1),
            })),
            { name: 'All, one after another', value: 'all' },
          ],
        },
        {
          name: 'voice',
          type: 'string',
          required: false,
          description: 'Provider and voice (default polly-neural)',
          choices: VOICES.map((voice) => ({ name: voice, value: voice })),
        },
        {
          name: 'muted',
          type: 'boolean',
          required: false,
          description: 'Leave self-mute on while playing (default: clear it, then restore it)',
        },
        {
          name: 'tail',
          type: 'string',
          required: false,
          description: 'Silence sent after each sentence before ending, in ms (default 100)',
          choices: TAILS_MS.map((ms) => ({ name: `${ms} ms`, value: String(ms) })),
        },
        {
          name: 'attach',
          type: 'boolean',
          required: false,
          description: 'Also attach the synthesized audio files to this private reply',
        },
      ],
      handler: unreachable,
    },
    {
      name: 'mute',
      description: 'Dev only: set self-mute on the live recording connection',
      options: [
        {
          name: 'state',
          type: 'string',
          required: true,
          description: 'Self-mute on or off',
          choices: [
            { name: 'on', value: 'on' },
            { name: 'off', value: 'off' },
          ],
        },
      ],
      handler: unreachable,
    },
    {
      name: 'silence',
      description: 'Dev only: transmit five seconds of silent audio with self-mute off',
      handler: unreachable,
    },
    {
      name: 'trail',
      description: 'Dev only: silence added to Transcribe after a pause, for new recordings',
      options: [
        {
          name: 'ms',
          type: 'string',
          required: true,
          description: 'Most silence per pause, in ms (0 turns it off)',
          choices: TRAILS_MS.map((ms) => ({ name: `${ms} ms`, value: String(ms) })),
        },
      ],
      handler: unreachable,
    },
  ],
  handler: unreachable,
});

const whole = (value) => (Number.isSafeInteger(value) ? value : null);
const cell = (value, width) => String(value ?? '?').padStart(width);

function packetLabel(packetUs) {
  if (!Array.isArray(packetUs) || packetUs.length === 0) return '?';
  return packetUs.map((us) => `${us / 1000}`).join('/');
}

function renderSay(rows, { voice, tailMs, keptMuted, usedRecording }) {
  const playable = rows.every((row) => row.packetUs?.length === 1 && row.packetUs[0] === 20_000);
  return [
    `**Speech spike** (voice ${voice}; ${usedRecording ? 'on the live recording connection' : 'joined for this test'}; self-mute ${keptMuted ? 'left on' : 'cleared while playing'}; ${tailMs} ms of trailing silence)`,
    '```',
    ' # chars  first  total  fetch  start  audio  played   wall  pkt_ms  ch',
    ...rows.map((row) =>
      [
        cell(row.sentence, 2),
        cell(whole(row.characters), 6),
        cell(whole(row.firstByteMs), 7),
        cell(whole(row.totalMs), 7),
        cell(row.fetchMs, 7),
        cell(row.startMs, 7),
        cell(whole(row.audioMs), 7),
        cell(row.playedMs, 8),
        cell(row.wallMs, 7),
        cell(packetLabel(row.packetUs), 8),
        cell(whole(row.channels), 4),
      ].join(''),
    ),
    '```',
    'All times in ms. `first`/`total`: the provider’s first audio byte and last byte, measured in the meeting service. `fetch`: the bot’s whole request. `start`: play() until the player reports Playing. `audio`: length from the Opus packet headers. `played`: the player’s own progress count. `wall`: Playing until Idle, which includes the trailing silence.',
    playable
      ? 'Every packet is 20 ms, the size Discord voice sends, so no transcoding was needed. Confirm by ear that speed and pitch were normal.'
      : '⚠️ Packets are not all 20 ms. The player sends one packet per 20 ms tick, so this audio will not play at the right speed without re-framing.',
  ].join('\n');
}

export function createVoiceSpike({
  synthesize,
  setTrailingSilence,
  getConnection = getVoiceConnection,
  join = joinVoiceChannel,
  connectionReady = (connection) => entersState(connection, VoiceConnectionStatus.Ready, 20_000),
  makePlayer = createAudioPlayer,
  makeResource = (chunks, options) =>
    createAudioResource(Readable.from(chunks, { objectMode: options.objectMode }), {
      inputType: options.inputType,
      silencePaddingFrames: options.silencePaddingFrames,
    }),
  playerEnters = (player, status, timeoutMs) => entersState(player, status, timeoutMs),
  monotonic = () => performance.now(),
}) {
  const busy = new Set();
  let syntheses = 0;

  const reply = (content) => ({ content, ephemeral: true, allowedMentions: { parse: [] } });

  function setSelfMute(connection, selfMute) {
    return connection.rejoin({ ...connection.joinConfig, selfMute });
  }

  // Use the recording's connection when there is one, so playback and capture
  // are exercised together; otherwise join the caller's channel for this test.
  async function acquire(request) {
    const existing = getConnection(request.guildId);
    if (existing) return { connection: existing, temporary: false };
    const channel = request.voiceChannel;
    if (!channel) return null;
    const connection = join({
      channelId: channel.id,
      guildId: channel.guild.id,
      adapterCreator: channel.guild.voiceAdapterCreator,
      selfDeaf: false,
      selfMute: true,
    });
    try {
      await connectionReady(connection);
    } catch (error) {
      connection.destroy();
      throw error;
    }
    return { connection, temporary: true };
  }

  async function playOnce(player, chunks, options, expectedMs) {
    const resource = makeResource(chunks, options);
    const asked = monotonic();
    player.play(resource);
    await playerEnters(player, AudioPlayerStatus.Playing, 5000);
    const playing = monotonic();
    await playerEnters(player, AudioPlayerStatus.Idle, expectedMs + 10_000);
    return {
      startMs: Math.round(playing - asked),
      wallMs: Math.round(monotonic() - playing),
      playedMs: whole(resource.playbackDuration),
    };
  }

  // Clears self-mute around `work` unless asked not to, and always restores it.
  async function withConnection(request, { keepMuted }, work) {
    const acquired = await acquire(request);
    if (!acquired) return null;
    const { connection, temporary } = acquired;
    const wasMuted = connection.joinConfig?.selfMute !== false;
    const player = makePlayer();
    const subscription = connection.subscribe(player);
    try {
      if (!keepMuted && wasMuted) setSelfMute(connection, false);
      return await work(player, { usedRecording: !temporary });
    } finally {
      player.stop(true);
      subscription?.unsubscribe();
      if (temporary) connection.destroy();
      else if (!keepMuted && wasMuted) setSelfMute(connection, true);
    }
  }

  async function say(request) {
    const voice = VOICES.includes(request.voice) ? request.voice : VOICES[0];
    const chosen = request.sentence ?? '1';
    const indexes =
      chosen === 'all'
        ? Array.from({ length: SENTENCES }, (_, i) => i)
        : [Number(chosen) - 1].filter((i) => Number.isInteger(i) && i >= 0 && i < SENTENCES);
    if (indexes.length === 0) return reply('Choose sentence 1, 2, 3 or all.');
    if (syntheses + indexes.length > MAX_SYNTHESES) {
      return reply('The synthesis limit for this deployment has been reached.');
    }
    const keptMuted = request.muted === true;
    const tailMs = TAILS_MS.includes(Number(request.tail)) ? Number(request.tail) : TAILS_MS[0];
    const files = [];
    const outcome = await withConnection(
      request,
      { keepMuted: keptMuted },
      async (player, used) => {
        const rows = [];
        for (const index of indexes) {
          syntheses += 1;
          const asked = monotonic();
          const speech = await synthesize({ sentence: index, voice });
          const fetchMs = Math.round(monotonic() - asked);
          const played = await playOnce(
            player,
            [speech.audio],
            {
              inputType: StreamType.OggOpus,
              objectMode: false,
              silencePaddingFrames: tailMs / 20,
            },
            whole(speech.audioMs) ?? 30_000,
          );
          rows.push({ sentence: index + 1, fetchMs, ...speech, ...played, audio: undefined });
          if (request.attach === true) {
            files.push({ name: `${voice}-sentence-${index + 1}.ogg`, data: speech.audio });
          }
        }
        return renderSay(rows, { voice, tailMs, keptMuted, ...used });
      },
    );
    const payload = reply(outcome ?? 'Join the dev voice channel first, or start a recording.');
    // Fixed synthetic sentences only. The handler sends these privately.
    return outcome && files.length ? { ...payload, files } : payload;
  }

  async function silence(request) {
    const frames = Array.from({ length: SILENCE_MS / 20 }, () => SILENCE);
    const outcome = await withConnection(request, { keepMuted: false }, async (player, used) => {
      const played = await playOnce(
        player,
        frames,
        { inputType: StreamType.Opus, objectMode: true, silencePaddingFrames: 0 },
        SILENCE_MS,
      );
      return `**Silence spike** (${used.usedRecording ? 'on the live recording connection' : 'joined for this test'}): sent ${played.playedMs ?? '?'} ms of silent Opus over ${played.wallMs} ms with self-mute cleared. Did her avatar ring light during those five seconds?`;
    });
    return reply(outcome ?? 'Join the dev voice channel first, or start a recording.');
  }

  function mute(request) {
    if (!['on', 'off'].includes(request.state)) return reply('Choose on or off.');
    const connection = getConnection(request.guildId);
    if (!connection) {
      return reply(
        'No live voice connection. Start a recording first (`/record start save:false`): the check is whether capture survives the change.',
      );
    }
    const selfMute = request.state === 'on';
    if (!setSelfMute(connection, selfMute)) {
      return reply('Discord did not accept the voice state update.');
    }
    return reply(
      `Self-mute is now **${selfMute ? 'on' : 'off'}** on the live connection. Note how quickly the icon beside her name changed, then say a sentence. After \`/record stop\`, check that sentences spoken before and after each change are all in the transcript.`,
    );
  }

  async function trail(request) {
    // Number(null) is 0, and a missing option must not quietly turn it off.
    const ms = /^\d{1,4}$/.test(String(request.ms)) ? Number(request.ms) : NaN;
    if (!TRAILS_MS.includes(ms)) return reply(`Choose one of ${TRAILS_MS.join(', ')} ms.`);
    if (typeof setTrailingSilence !== 'function') {
      return reply('The meeting service is not configured on this bot.');
    }
    try {
      const set = await setTrailingSilence({ ms });
      return reply(
        set === 0
          ? 'Trailing silence is **off**: recordings started from now on send Transcribe speech only, as usual.'
          : `Trailing silence is **${set} ms**: in recordings started from now on, up to ${set} ms of silence follows each pause. It returns to off when the meeting service restarts.`,
      );
    } catch (error) {
      return reply(
        `Could not set trailing silence: ${error?.name === 'SpeechSpikeError' ? error.status : (error?.name ?? 'unknown error')}.`,
      );
    }
  }

  async function run(request) {
    if (!voiceSpikeAllowed(request.env)) return reply('This command exists only on the dev bot.');
    if (!request.guildId || !request.testGuildId || request.guildId !== request.testGuildId) {
      return reply('This command works only in the dev test server.');
    }
    if (request.subcommand === 'mute') return mute(request);
    if (request.subcommand === 'trail') return trail(request);
    if (!['say', 'silence'].includes(request.subcommand)) return reply('Unknown subcommand.');
    if (typeof synthesize !== 'function' && request.subcommand === 'say') {
      return reply('The meeting service is not configured on this bot.');
    }
    if (busy.has(request.guildId)) return reply('A voice spike is already running here.');
    busy.add(request.guildId);
    try {
      return await (request.subcommand === 'say' ? say(request) : silence(request));
    } catch (error) {
      // Service details are content-free by contract: a status and a provider
      // error code. Anything else is reduced to its error name.
      const detail =
        error?.name === 'SpeechSpikeError'
          ? `${error.status}${error.detail ? `, ${error.detail}` : ''}`
          : (error?.name ?? 'unknown error');
      return reply(`The voice spike failed: ${detail}.`);
    } finally {
      busy.delete(request.guildId);
    }
  }

  return { run };
}

export async function handleVoiceSpikeInteraction(interaction, appContext) {
  await interaction.deferReply({ flags: MessageFlags.Ephemeral });
  appContext.voiceSpike ??= createVoiceSpike({
    synthesize: appContext.speechSpike,
    setTrailingSilence: appContext.trailingSilenceSpike,
  });
  const payload = await appContext.voiceSpike.run({
    guildId: interaction.guildId,
    testGuildId: appContext.discordGuildId,
    voiceChannel: interaction.member?.voice?.channel ?? null,
    subcommand: interaction.options.getSubcommand(false),
    sentence: interaction.options.getString('sentence'),
    voice: interaction.options.getString('voice'),
    muted: interaction.options.getBoolean('muted'),
    tail: interaction.options.getString('tail'),
    attach: interaction.options.getBoolean('attach'),
    state: interaction.options.getString('state'),
    ms: interaction.options.getString('ms'),
  });
  const sent = await safeReply(interaction, payload);
  if (payload?.files?.length) {
    await interaction
      .followUp({
        files: payload.files.map((file) => ({ attachment: file.data, name: file.name })),
        flags: MessageFlags.Ephemeral,
      })
      .catch(() => console.error('Could not deliver voice spike audio files'));
  }
  return sent;
}
