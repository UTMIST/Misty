import { trafficClasses } from './recordingEvent.js';

// Both immediate delivery and recovery observe the same catalog states.
export function traceMeetingDelivery(trace, delivery, reportedStatus) {
  if (!trace) return;
  const status = delivery?.persistenceStatus ?? reportedStatus;
  if (delivery?.status === 'posted' || status === 'saved') trace.mark('save.confirmed');
  else if (status === 'failed') trace.mark('save.failed');
  else if (status === 'create_uncertain') trace.mark('save.uncertain');
  else if (['handoff_pending', 'pending', 'creating', 'doc_created', 'shared'].includes(status)) {
    trace.mark('save.pending');
    if (status !== 'handoff_pending') trace.mark('save.accepted');
  } else if (['removed', 'removing', 'inaccessible'].includes(status)) {
    trace.mark('save.unavailable');
  }
  if (
    delivery?.status === 'pending' &&
    ['failed', 'inaccessible', 'removed', 'removing', 'create_uncertain'].includes(status)
  ) {
    trace.mark('link.not_attempted');
  } else if (['posted', 'pending', 'failed', 'uncertain', 'disabled'].includes(delivery?.status)) {
    trace.mark(`link.${delivery.status}`);
  }
}

/** Deliver only saved references. This service never writes Google or meeting content. */
export function createMeetingDelivery({ records, post, beginTrace }) {
  const inFlight = new Map();
  // Remember a successful Discord send if its acknowledgement fails. The
  // adapter also recovers recent messages after a process restart.
  const unacknowledged = new Map();
  const awaitingRecovery = new Map();
  let polling;

  async function attempt(meetingId, trace) {
    let record;
    const sentMessageId = unacknowledged.get(meetingId);
    let messageId = sentMessageId;
    try {
      // Always re-read: a queued list or /stop result may predate removal.
      record = await records.get(meetingId, trace);
      if (!record) {
        return sentMessageId
          ? { status: 'receipt_pending', persistenceStatus: 'saved' }
          : { status: 'pending' };
      }
      if (record.meeting_id !== meetingId) throw new Error('meeting reference mismatch');
      if (record.removed_at || record.delivery_status === 'disabled') {
        unacknowledged.delete(meetingId);
        return { status: 'disabled', persistenceStatus: record.persistence_status };
      }
      if (record.persistence_status !== 'saved') {
        return { status: 'pending', persistenceStatus: record.persistence_status };
      }
      if (record.delivery_status === 'posted') {
        unacknowledged.delete(meetingId);
        return { status: 'posted' };
      }
      if (!sentMessageId) {
        messageId = record.discord_message_id;
        const receipt = await post(
          { ...record, discord_message_id: messageId },
          () => trace?.mark('link.send_acknowledged'),
          trace?.supportRef?.(Date.parse(record.started_at)),
        );
        if (!receipt || receipt.refreshPending) {
          // Keep an ambiguous retry eligible and retain any newly discovered
          // message ID for history recovery after a worker restart.
          if (record.delivery_status === 'failed' || (receipt?.messageId && !messageId)) {
            await records
              .update(meetingId, 'pending', messageId ?? receipt?.messageId, trace)
              .catch(() => {});
          }
          if (receipt?.refreshPending) {
            trace?.mark('link.acknowledged');
            return { status: 'refresh_pending', persistenceStatus: 'saved' };
          }
          console.warn('Discord meeting link write unconfirmed');
          return { status: 'uncertain', persistenceStatus: 'saved' };
        }
        messageId = receipt;
        trace?.mark('link.acknowledged');
        unacknowledged.set(meetingId, messageId);
      }
      try {
        const updated = await records.update(meetingId, 'posted', messageId, trace);
        if (!updated) throw new Error('missing delivery acknowledgement');
      } catch {
        // Discord returned a receipt. The catalog may also have committed the
        // update before losing its response. Re-read it on the next poll.
        console.warn('Meeting delivery receipt update unconfirmed');
        return { status: 'receipt_pending', persistenceStatus: 'saved' };
      }
      unacknowledged.delete(meetingId);
      return { status: 'posted' };
    } catch {
      if (sentMessageId) return { status: 'receipt_pending', persistenceStatus: 'saved' };
      if (!record || record.meeting_id !== meetingId) {
        console.warn('Meeting delivery reference unavailable');
        return { status: 'lookup_failed' };
      }
      console.warn(`meeting delivery failed: meeting_id=${meetingId}`);
      // A delivery failure never changes persistence state. Preserve any
      // message receipt so retry edits it rather than sending another copy.
      if (record.persistence_status === 'saved') {
        const current = await records.update(meetingId, 'failed', messageId, trace).catch(() => {});
        if (current?.delivery_status === 'posted') return { status: 'posted' };
      }
      return { status: 'failed', persistenceStatus: record?.persistence_status };
    }
  }

  function deliver(meetingId, trace) {
    if (inFlight.has(meetingId)) return inFlight.get(meetingId);
    const task = attempt(meetingId, trace)
      .then((result) => {
        const unfinishedSave =
          result.status === 'pending' &&
          ['pending', 'creating', 'doc_created', 'shared'].includes(result.persistenceStatus);
        if (
          unfinishedSave ||
          ['failed', 'uncertain', 'lookup_failed', 'refresh_pending', 'receipt_pending'].includes(
            result.status,
          )
        ) {
          awaitingRecovery.set(meetingId, trace?.traffic);
        } else {
          awaitingRecovery.delete(meetingId);
        }
        return result;
      })
      .finally(() => inFlight.delete(meetingId));
    inFlight.set(meetingId, task);
    return task;
  }

  function poll() {
    if (polling) return polling;
    polling = (async () => {
      // Failed deliveries must remain eligible alongside newly saved records.
      // Include known unfinished saves, which are absent from the saved-only lists.
      const pending = new Set(awaitingRecovery.keys());
      const catalogTraffic = new Map();
      let listed = true;
      for (const status of ['pending', 'failed']) {
        try {
          for (const record of await records.list(status, {
            includeTraffic: Boolean(beginTrace),
          })) {
            if (typeof record?.meeting_id !== 'string' || !record.meeting_id.trim()) {
              listed = false;
              continue;
            }
            pending.add(record.meeting_id);
            if (trafficClasses.has(record.delivery_traffic)) {
              catalogTraffic.set(record.meeting_id, record.delivery_traffic);
            }
          }
        } catch {
          listed = false;
          console.warn('meeting delivery poll failed');
        }
      }
      for (const meetingId of pending) {
        // An immediate send already owns its trace and reports its outcome.
        const active = inFlight.get(meetingId);
        if (active) {
          await active;
          continue;
        }
        // An immediate attempt can queue a retry while this poll awaits the
        // catalog or another delivery. Read its class only when we need it.
        const traffic = catalogTraffic.get(meetingId) ?? awaitingRecovery.get(meetingId);
        const trace = beginTrace?.(meetingId, trafficClasses.has(traffic) ? traffic : 'background');
        try {
          const result = await deliver(meetingId, trace);
          traceMeetingDelivery(trace, result);
        } finally {
          trace?.end?.();
        }
      }
      return { empty: listed && pending.size === 0 && awaitingRecovery.size === 0 };
    })().finally(() => (polling = null));
    return polling;
  }

  return { deliver, poll, hasPendingWork: () => awaitingRecovery.size > 0 };
}

/** Start recovery only after the Discord client is ready; return a teardown hook. */
export function startMeetingDelivery(
  delivery,
  { setIntervalImpl = setInterval, clearIntervalImpl = clearInterval, now = Date.now } = {},
) {
  const retryInterval = 10 * 60_000;
  const maxIdleInterval = 60 * 60_000;
  let interval = retryInterval;
  let nextPollAt = 0;
  let polling = false;
  let stopped = false;

  async function tick() {
    if (stopped || polling) return;
    if (now() < nextPollAt && !delivery.hasPendingWork()) return;
    polling = true;
    // Measure from the start so request duration does not add another timer tick.
    const startedAt = now();
    try {
      const result = await delivery.poll();
      interval = result.empty ? Math.min(interval * 2, maxIdleInterval) : retryInterval;
    } catch {
      interval = retryInterval;
      console.warn('meeting delivery poll failed');
    } finally {
      nextPollAt = startedAt + interval;
      polling = false;
    }
  }

  void tick();
  // Local ticks do not contact the catalog while an empty-poll backoff is active.
  const timer = setIntervalImpl(tick, retryInterval);
  timer.unref?.();
  return () => {
    stopped = true;
    clearIntervalImpl(timer);
  };
}
