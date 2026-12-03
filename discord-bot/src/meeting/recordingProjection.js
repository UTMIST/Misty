// Derive one workflow from its allowlisted observations in any order.
export function createRecordingProjection() {
  const events = new Set();
  const latestTimes = new Map();
  const persistence = new Set();
  let lastPersistence;
  function observePersistence(state, ts) {
    persistence.add(state);
    if (lastPersistence === undefined || ts > lastPersistence) lastPersistence = ts;
  }
  let recordingSpan;
  let stopSpan;
  let stopParent;
  let spanConflict = false;
  function observe(record) {
    const { event_name: event, span_id: span, parent_span_id: parent } = record;
    events.add(event);
    if (event.startsWith('save.') || event.startsWith('link.')) {
      latestTimes.set(event, Math.max(latestTimes.get(event) ?? -Infinity, Date.parse(record.ts)));
    }
    if (event.startsWith('stop.')) {
      if (stopSpan === undefined) {
        stopSpan = span;
        stopParent = parent;
      } else if (stopSpan !== span || stopParent !== parent) {
        spanConflict = true;
      }
    } else if (parent !== undefined) {
      spanConflict = true;
    } else if (!event.startsWith('save.') && !event.startsWith('link.')) {
      // Save and link observations may also come from a new recovery worker.
      if (recordingSpan !== undefined && recordingSpan !== span) spanConflict = true;
      recordingSpan = span;
    }
  }

  function report() {
    function first(...choices) {
      return choices.find((choice) => events.has(choice)) ?? 'unknown';
    }

    const modes = ['record.saved_requested', 'record.pdf_requested'].filter((mark) =>
      events.has(mark),
    );
    const mode = modes.length === 1 ? modes[0] : 'unknown';
    const stop = first(
      'capture.voice_lost',
      'capture.stream_lost',
      'capture.moved',
      'capture.empty_channel',
      'capture.stop_requested',
    );
    if (
      stopParent &&
      recordingSpan &&
      (stopParent !== recordingSpan || stopSpan === recordingSpan)
    ) {
      spanConflict = true;
    }
    let stopLink = 'incomplete';
    if (spanConflict) stopLink = 'conflict';
    else if (recordingSpan && stopParent === recordingSpan && events.has('stop.request')) {
      stopLink = 'linked';
    }

    const finalized =
      stopLink === 'linked' ? first('stop.error', 'stop.response', 'stop.request') : 'unknown';
    const drainEvents = ['confirmed', 'timed_out', 'disconnected', 'unknown'].filter((value) =>
      events.has(`stop.drain_${value}`),
    );
    const drain =
      finalized === 'stop.response' && drainEvents.length === 1 ? drainEvents[0] : 'unknown';
    // Wall-clock receipt order is unavailable during offline replay. Use the most
    // recent terminal observation for each delivery dimension. A delayed pending
    // snapshot cannot reopen a terminal outcome. Equal timestamps use the caller’s evidence priority.
    function latest(pending, ...choices) {
      let label = first(pending);
      let newest = -Infinity;
      for (const choice of choices) {
        const time = latestTimes.get(choice);
        if (time !== undefined && time > newest) {
          label = choice;
          newest = time;
        }
      }
      return label;
    }
    let save = latest(
      'save.pending',
      'save.failed',
      'save.unavailable',
      'save.uncertain',
      'save.confirmed',
    );
    const acknowledged = events.has('link.posted')
      ? 'link.posted'
      : events.has('link.send_acknowledged') || events.has('link.acknowledged')
        ? 'link.acknowledged'
        : 'unknown';
    let handoff = 'unknown';
    if (mode === 'record.saved_requested') {
      // This is historical proof of the save. A bot status read can be stale
      // or unavailable, and later access revocation is a separate operation.
      // Link delivery first verifies the saved record, including after a restart.
      if (acknowledged !== 'unknown' || events.has('save.confirmed') || persistence.has('saved'))
        save = 'save.confirmed';
      else if (persistence.has('save_failed')) save = 'save.failed';
      if (
        save === 'save.confirmed' ||
        events.has('save.accepted') ||
        events.has('save.failed') ||
        events.has('save.uncertain') ||
        events.has('save.unavailable') ||
        persistence.has('save_failed') ||
        persistence.has('accepted')
      ) {
        handoff = 'accepted';
        if (save === 'unknown' && events.has('save.accepted')) save = 'save.pending';
      } else if (persistence.has('exhausted')) {
        handoff = 'exhausted';
        if (save === 'save.pending') save = 'unknown';
      }
    }
    // Discord acceptance and the catalog receipt write are distinct. Once
    // members received the link, a failed bookkeeping retry cannot undo it.
    const link =
      acknowledged !== 'unknown'
        ? acknowledged
        : latest(
            'link.pending',
            'link.disabled',
            'link.uncertain',
            'link.failed',
            'link.not_attempted',
          );
    const pdf = first('pdf.error', 'pdf.posted', 'pdf.uncertain', 'pdf.posting');
    const outputs =
      mode === 'record.pdf_requested' ||
      (mode === 'record.saved_requested' &&
        save === 'save.confirmed' &&
        acknowledged !== 'unknown');
    const normal = ['capture.empty_channel', 'capture.stop_requested'].includes(stop);
    let outcome = 'unconfirmed';
    if (events.has('capture.start_denied') && !events.has('capture.started')) outcome = 'denied';
    else if (
      ['capture.voice_lost', 'capture.stream_lost', 'capture.moved'].includes(stop) ||
      drain === 'disconnected'
    )
      outcome = 'interrupted';
    else if (
      events.has('capture.start_failed') ||
      events.has('capture.drain_error') ||
      events.has('capture.end_signal_error') ||
      finalized === 'stop.error' ||
      drain === 'timed_out' ||
      pdf === 'pdf.error' ||
      save === 'save.failed' ||
      handoff === 'exhausted' ||
      link === 'link.failed' ||
      events.has('notice.error')
    )
      outcome = 'observed_error';
    else if (
      normal &&
      events.has('capture.started') &&
      events.has('capture.drained') &&
      !events.has('capture.start_denied') &&
      drain === 'confirmed' &&
      outputs &&
      pdf === 'pdf.posted'
    )
      outcome = 'complete';
    return {
      outcome,
      mode,
      stop,
      stop_link: stopLink,
      finalized,
      drain,
      save,
      handoff,
      last_persistence: mode === 'record.saved_requested' ? lastPersistence : undefined,
      link,
      pdf,
      events: [...events].sort(),
    };
  }
  return { observe, observePersistence, report };
}
