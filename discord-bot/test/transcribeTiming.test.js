import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MessageFlags } from 'discord.js';
import record from '../src/commands/record.js';
import { wireDiscordClient } from '../src/adapters/discord/index.js';
import { runRecordAction } from '../src/adapters/discord/recording.js';
import { createMeetingSurface } from '../src/meeting/meetingSurface.js';
import { renderTranscribeTiming } from '../src/meeting/transcribeTiming.js';

// Measurement only (#334). Fakes throughout: no Discord, no meeting service.

const partial = (at_ms, since_audio_ms, audio_sent_ms, audio_end_ms) => ({
  kind: 'partial',
  at_ms,
  since_audio_ms,
  words: 3,
  audio_sent_ms,
  audio_end_ms,
  closing: false,
});

const timing = [
  {
    audio_ms: 4200,
    sessions: 2,
    partials: 3,
    finals: 2,
    events_dropped: 0,
    events: [
      partial(1000, 10, 1000, 800),
      partial(2000, 15, 2000, 1900),
      partial(4500, 300, 4200, 4100),
      { kind: 'session_ended', at_ms: 19200, since_audio_ms: 15000, reason: 'idle' },
      { kind: 'audio_resumed', at_ms: 24200, gap_ms: 20000 },
      {
        kind: 'final',
        at_ms: 24400,
        since_audio_ms: 180,
        words: 9,
        audio_sent_ms: 4300,
        audio_start_ms: 3000,
        first_word_ms: 3010,
        last_word_ms: 4050,
        audio_end_ms: 4150,
        closing: false,
      },
      {
        kind: 'final',
        at_ms: 30000,
        since_audio_ms: 5000,
        words: 4,
        audio_sent_ms: 6000,
        audio_end_ms: 5900,
        closing: true,
      },
    ],
  },
];

test('renders one row per final, pause and session end, collapsing partial runs', () => {
  const text = renderTranscribeTiming(timing);
  const lines = text.split('\n');

  assert.match(lines[0], /Transcribe timing/);
  assert.ok(lines.includes('Stream 1: 4.2 s audio, 2 AWS sessions, 3 partial, 2 final'));
  assert.ok(
    lines.includes('Partials end behind sent audio by: median 100 ms, p95 200 ms (n=3)'),
    text,
  );
  const table = lines.slice(lines.indexOf('```') + 2, lines.lastIndexOf('```'));
  assert.deepEqual(table, [
    '    4.5  partial x3, last             300      3     100    4.20                            4.10',
    '   19.2  session ended: idle        15000',
    '   24.2  audio resumed, gap         20000',
    '   24.4  final                        180      9     150    4.30    3.00    3.01    4.05    4.15',
    '   30.0  final (at stop)             5000      4     100    6.00                            5.90',
  ]);
  assert.equal(
    lines[lines.indexOf('```') + 1],
    '   at_s  event                since_audio  words  behind    sent   start w_first  w_last     end',
  );
});

test('added silence is summarized and marked where it began', () => {
  const text = renderTranscribeTiming([
    {
      audio_ms: 2000,
      sessions: 1,
      partials: 1,
      finals: 1,
      events_dropped: 0,
      silence_ms: 600,
      trailing_silence_ms: 600,
      events: [
        partial(2100, 100, 2000, 1900),
        { kind: 'silence_started', at_ms: 2200, since_audio_ms: 200 },
        {
          kind: 'final',
          at_ms: 2700,
          since_audio_ms: 700,
          words: 3,
          audio_sent_ms: 2000,
          audio_end_ms: 2000,
        },
      ],
    },
  ]);
  const lines = text.split('\n');

  assert.ok(
    lines.includes(
      'Stream 1: 2.0 s audio, 0.6 s silence added (up to 600 ms per pause), 1 AWS sessions, 1 partial, 1 final',
    ),
    text,
  );
  assert.deepEqual(lines.slice(lines.indexOf('```') + 2, lines.lastIndexOf('```')), [
    '    2.1  partial x1, last             100      3     100    2.00                            1.90',
    '    2.2  silence started              200',
    '    2.7  final                        700      3       0    2.00                            2.00',
  ]);
});

test('returns null when the service sent no timing', () => {
  for (const absent of [undefined, null, [], 'x', {}]) {
    assert.equal(renderTranscribeTiming(absent), null);
  }
});

test('a malformed stream or event never throws and never echoes a string field', () => {
  const text = renderTranscribeTiming([
    null,
    { audio_ms: 'x', events: 'nope' },
    {
      audio_ms: 1000,
      sessions: 1,
      partials: 0,
      finals: 1,
      events: [
        null,
        'x',
        { kind: 'other', at_ms: 1 },
        { kind: 'final', at_ms: 'soon', words: 'SECRET WORDS', since_audio_ms: 20 },
        { kind: 'session_ended', at_ms: 5, reason: 'SECRET REASON' },
      ],
    },
  ]);
  assert.match(text, /Stream 3: 1\.0 s audio, 1 AWS sessions, 0 partial, 1 final/);
  assert.match(text, /session ended: unknown/);
  assert.doesNotMatch(text, /SECRET/);
});

test('long timelines keep the most recent rows and say how many were omitted', () => {
  const events = Array.from({ length: 70 }, (_, i) => ({
    kind: 'final',
    at_ms: i * 1000,
    since_audio_ms: i,
    words: 1,
  }));
  const text = renderTranscribeTiming([{ audio_ms: 1, events }]);
  assert.match(text, /\(10 earlier rows omitted\)/);
  assert.doesNotMatch(text, /^ {4}9\.0 {2}final/m);
  assert.match(text, /^ {3}69\.0 {2}final/m);
});

function surfaceWith(report) {
  const stream = { sendControl() {}, sendFrame() {}, endAudio() {}, close() {} };
  const notified = [];
  const surface = createMeetingSurface({
    meetingClient: { openStream: () => stream, stop: async () => report },
    makeRecorder: () => ({ start: async () => {}, stop: async () => {} }),
    poster: async () => ({ status: 'posted' }),
    notify: async (message) => notified.push(message),
    genId: () => 'sess-1',
  });
  return { surface, notified };
}

const start = {
  guildId: 'g1',
  voiceChannel: { id: 'vc1' },
  textChannel: { id: 'tc1' },
  save: false,
};

test('surface stop passes timing to its caller and posts none of it to the channel', async () => {
  const { surface, notified } = surfaceWith({ pdf_b64: 'p', transcribe_timing: timing });
  await surface.start(start);

  assert.deepEqual(await surface.stop('g1'), { status: 'stopped', transcribeTiming: timing });
  assert.deepEqual(notified, []);
});

test('surface stop is unchanged when the service sends no timing', async () => {
  const { surface } = surfaceWith({ pdf_b64: 'p' });
  await surface.start(start);

  assert.deepEqual(await surface.stop('g1'), { status: 'stopped' });
});

const stopRequest = {
  guildId: 'g1',
  requesterId: 'u1',
  voiceChannel: { id: 'vc1' },
  textChannel: { id: 'tc1' },
  subcommand: 'stop',
};
const stoppingSurface = (result) => ({
  activeSession: () => ({ sessionId: 's1', voiceChannel: { id: 'vc1' }, textChannelId: 'tc1' }),
  stop: async () => result,
});

test('/record stop appends timing to the private reply only', async () => {
  const payload = await runRecordAction(
    { ...stopRequest, allowPublicReply: true },
    { meetingSurface: stoppingSurface({ status: 'stopped', transcribeTiming: timing }) },
    record,
    'bot',
  );

  assert.equal(payload.ephemeral, true);
  assert.match(
    payload.content,
    /stopped recording[\s\S]*Transcribe timing[\s\S]*final \(at stop\)/,
  );
  assert.doesNotMatch(payload.publicContent, /Transcribe timing|since_audio/);
});

test('/record stop reply is unchanged without timing', async () => {
  const payload = await runRecordAction(
    stopRequest,
    { meetingSurface: stoppingSurface({ status: 'stopped' }) },
    record,
    'bot',
  );
  assert.doesNotMatch(payload.content, /Transcribe timing/);
});

test('the slash command delivers timing as an ephemeral reply', async () => {
  const handlers = new Map();
  const client = { user: { id: 'bot' }, on: (event, fn) => handlers.set(event, fn) };
  wireDiscordClient(client, {
    commands: new Map([['record', record]]),
    appContext: {
      meetingSurface: stoppingSurface({ status: 'stopped', transcribeTiming: timing }),
    },
  });
  const calls = [];
  const interaction = {
    commandName: 'record',
    guildId: 'g1',
    user: { id: 'u1' },
    channel: { id: 'tc1' },
    member: { voice: { channel: { id: 'vc1' } } },
    isChatInputCommand: () => true,
    isAutocomplete: () => false,
    options: { getSubcommand: () => 'stop' },
    async deferReply(opts) {
      calls.push(['deferReply', opts]);
      this.deferred = true;
      this.ephemeral = Boolean(opts.flags & MessageFlags.Ephemeral);
    },
    async editReply(body) {
      calls.push(['editReply', body]);
    },
    async followUp(body) {
      calls.push(['followUp', body]);
    },
  };

  await handlers.get('interactionCreate')(interaction);

  assert.equal(calls[0][1].flags, MessageFlags.Ephemeral);
  const sent = calls.slice(1);
  assert.match(sent.map(([, body]) => body.content).join('\n'), /Transcribe timing/);
  for (const [method, body] of sent.slice(1)) {
    assert.equal(method, 'followUp');
    assert.equal(body.flags, MessageFlags.Ephemeral);
  }
});
