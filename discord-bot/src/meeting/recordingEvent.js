export const trafficClasses = new Set(['member', 'background', 'synthetic']);

export const events = new Set([
  'stop.request',
  'stop.response',
  'stop.error',
  'stop.drain_confirmed',
  'stop.drain_timed_out',
  'stop.drain_disconnected',
  'stop.drain_unknown',
  'record.saved_requested',
  'record.pdf_requested',
  'capture.started',
  'capture.start_denied',
  'capture.start_failed',
  'capture.stop_requested',
  'capture.empty_channel',
  'capture.voice_lost',
  'capture.stream_lost',
  'capture.moved',
  'capture.drained',
  'capture.drain_error',
  'capture.end_signal_error',
  'save.confirmed',
  'save.pending',
  'save.accepted',
  'save.failed',
  'save.uncertain',
  'save.unavailable',
  'link.acknowledged',
  'link.send_acknowledged',
  'link.posted',
  'link.failed',
  'link.uncertain',
  'link.pending',
  'link.not_attempted',
  'link.disabled',
  'pdf.posting',
  'pdf.posted',
  'pdf.error',
  'pdf.uncertain',
  'notice.error',
]);

const fields = new Set([
  'schema',
  'traffic',
  'trace_id',
  'span_id',
  'parent_span_id',
  'event_name',
  'ts',
  'elapsed_ms',
  'dropped_before',
]);

export function isRecordingEvent(record) {
  const validId = (value, length) =>
    typeof value === 'string' &&
    value.length === length &&
    /^[0-9a-f]+$/.test(value) &&
    !/^0+$/.test(value);
  return (
    record?.schema === 'misty.recording.v1' &&
    Object.keys(record).every((key) => fields.has(key)) &&
    (record.traffic === undefined || trafficClasses.has(record.traffic)) &&
    validId(record.trace_id, 32) &&
    validId(record.span_id, 16) &&
    (record.parent_span_id === undefined || validId(record.parent_span_id, 16)) &&
    events.has(record.event_name) &&
    typeof record.ts === 'string' &&
    Number.isFinite(Date.parse(record.ts)) &&
    Number.isSafeInteger(record.elapsed_ms) &&
    record.elapsed_ms >= 0 &&
    Number.isSafeInteger(record.dropped_before) &&
    record.dropped_before >= 0
  );
}
