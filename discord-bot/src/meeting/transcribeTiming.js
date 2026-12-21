// Measurement only (#334). Renders the meeting service's content-free
// Transcribe timing for the person who stopped the recording. The input holds
// counts and milliseconds; this adds nothing else and names no speaker.

const MAX_ROWS = 60;

const whole = (value) => (Number.isSafeInteger(value) ? value : null);
const cell = (value, width) => String(value ?? '').padStart(width);

function percentile(sorted, fraction) {
  return sorted[Math.min(sorted.length - 1, Math.ceil(sorted.length * fraction) - 1)];
}

function label(event) {
  if (event.kind === 'final') return event.closing === true ? 'final (at stop)' : 'final';
  if (event.kind === 'audio_resumed') return 'audio resumed, gap';
  if (event.kind === 'silence_started') return 'silence started';
  if (event.kind === 'session_ended') {
    const reason = ['idle', 'closed', 'error'].includes(event.reason) ? event.reason : 'unknown';
    return `session ended: ${reason}`;
  }
  return null;
}

// One row per final, pause and session end. A run of partials collapses into
// one row carrying its count and the timing of the last partial in the run.
function rows(events) {
  const out = [];
  let run = null;
  const flush = () => {
    if (run) out.push({ ...run.last, text: `partial x${run.count}, last` });
    run = null;
  };
  for (const event of events) {
    if (!event || typeof event !== 'object') continue;
    if (event.kind === 'partial') {
      run = { count: (run?.count ?? 0) + 1, last: event };
      continue;
    }
    const text = label(event);
    if (!text) continue;
    flush();
    out.push({ ...event, text });
  }
  flush();
  return out;
}

const line = (at, text, elapsed, words, behind, sent, start, first, last, end) =>
  [
    cell(at, 7),
    '  ',
    text.padEnd(20),
    cell(elapsed, 12),
    cell(words, 7),
    cell(behind, 8),
    cell(sent, 8),
    cell(start, 8),
    cell(first, 8),
    cell(last, 8),
    cell(end, 8),
  ]
    .join('')
    .trimEnd();

const seconds = (ms) => (whole(ms) === null ? '' : (ms / 1000).toFixed(2));

function renderRow(row) {
  const at = whole(row.at_ms);
  const sent = whole(row.audio_sent_ms);
  const end = whole(row.audio_end_ms);
  return line(
    at === null ? '' : (at / 1000).toFixed(1),
    row.text,
    row.kind === 'audio_resumed' ? whole(row.gap_ms) : whole(row.since_audio_ms),
    whole(row.words),
    sent === null || end === null ? '' : sent - end,
    seconds(row.audio_sent_ms),
    seconds(row.audio_start_ms),
    seconds(row.first_word_ms),
    seconds(row.last_word_ms),
    seconds(row.audio_end_ms),
  );
}

function renderStream(stream, index) {
  const events = Array.isArray(stream?.events) ? stream.events : [];
  const audioMs = whole(stream?.audio_ms) ?? 0;
  const dropped = whole(stream?.events_dropped) ?? 0;
  const trailing = whole(stream?.trailing_silence_ms) ?? 0;
  const silenceMs = whole(stream?.silence_ms) ?? 0;
  const summary = [
    `${(audioMs / 1000).toFixed(1)} s audio`,
    ...(trailing
      ? [`${(silenceMs / 1000).toFixed(1)} s silence added (up to ${trailing} ms per pause)`]
      : []),
    `${whole(stream?.sessions) ?? 0} AWS sessions`,
    `${whole(stream?.partials) ?? 0} partial`,
    `${whole(stream?.finals) ?? 0} final`,
    ...(dropped ? [`${dropped} events not kept`] : []),
  ].join(', ');
  const lines = [`Stream ${index + 1}: ${summary}`];

  const behind = events
    .filter(
      (event) =>
        event?.kind === 'partial' &&
        whole(event.audio_sent_ms) !== null &&
        whole(event.audio_end_ms) !== null,
    )
    .map((event) => event.audio_sent_ms - event.audio_end_ms)
    .sort((a, b) => a - b);
  if (behind.length) {
    lines.push(
      `Partials end behind sent audio by: median ${percentile(behind, 0.5)} ms, p95 ${percentile(behind, 0.95)} ms (n=${behind.length})`,
    );
  }

  const all = rows(events);
  const shown = all.slice(-MAX_ROWS);
  if (shown.length) {
    lines.push('```');
    lines.push(
      line(
        'at_s',
        'event',
        'since_audio',
        'words',
        'behind',
        'sent',
        'start',
        'w_first',
        'w_last',
        'end',
      ),
    );
    if (all.length > shown.length)
      lines.push(`(${all.length - shown.length} earlier rows omitted)`);
    lines.push(...shown.map(renderRow));
    lines.push('```');
  }
  return lines.join('\n');
}

/** Returns Discord text for a stop response's `transcribe_timing`, or null. */
export function renderTranscribeTiming(streams) {
  if (!Array.isArray(streams) || streams.length === 0) return null;
  return [
    '**Transcribe timing** (measurement for #334; counts and milliseconds only)',
    '`since_audio`: ms since speech audio was last sent on that stream. `behind`: audio sent minus where the result ends.',
    'The last five columns are seconds on the speaker’s speech-only audio: how much had been sent, where the result starts, where its first and last words start, and where it ends.',
    ...streams.map(renderStream),
  ].join('\n');
}
