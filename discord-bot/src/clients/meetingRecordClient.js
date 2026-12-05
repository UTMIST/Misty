import { createHttpClient, discardBody } from './httpClient.js';
import { DocUnavailable } from './docClient.js';
import { withRecordingContext } from '../telemetry.js';

const catalogStates = new Set([
  'pending',
  'creating',
  'create_uncertain',
  'doc_created',
  'shared',
  'saved',
  'failed',
  'inaccessible',
  'removing',
  'removed',
]);

/** Read saved meeting references and acknowledge Discord delivery independently. */
export function createMeetingRecordClient({
  baseUrl,
  apiKey,
  fetchImpl = fetch,
  timeoutMs = 10_000,
}) {
  const { send } = createHttpClient({
    baseUrl,
    headers: { 'X-API-Key': apiKey, 'Content-Type': 'application/json' },
    fetchImpl,
    async consumeResponse(response, parseJson) {
      if (!response.ok) {
        await discardBody(response);
        if (response.status === 404) return null;
        console.warn(`meetingRecordClient: HTTP ${response.status}`);
        throw new DocUnavailable('meeting record service unavailable');
      }
      const body = await parseJson(response);
      if (body === null) throw new DocUnavailable('malformed meeting record response');
      return body;
    },
    networkError: () => new DocUnavailable('meeting record service unavailable'),
    parseError: () => new DocUnavailable('malformed meeting record response'),
  });

  function request(path, options, recording) {
    return withRecordingContext(recording, (headers) =>
      requestRecord(path, headers ? { ...options, headers, redirect: 'error' } : options),
    );
  }

  async function requestRecord(path, options) {
    // Keep the deadline active until the JSON body has also been consumed.
    const controller = new AbortController();
    const timer = setTimeout(
      () => controller.abort(new DOMException('Meeting record request timed out', 'TimeoutError')),
      timeoutMs,
    );
    try {
      return await send(path, { ...options, signal: controller.signal });
    } catch (error) {
      if (controller.signal.aborted) throw new DocUnavailable('meeting record request timed out');
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  function checkedRecord(record, id) {
    if (record === null) return null; // Only a 404 reaches here as null.
    if (
      record?.meeting_id !== id ||
      !catalogStates.has(record.persistence_status) ||
      !['pending', 'posted', 'failed', 'disabled'].includes(record.delivery_status) ||
      (record.delivery_status === 'posted' &&
        (typeof record.discord_message_id !== 'string' || !record.discord_message_id.trim()))
    ) {
      throw new DocUnavailable('malformed meeting record response');
    }
    return record;
  }

  return {
    async get(id, recording) {
      return checkedRecord(
        await request(`/meeting-records/${encodeURIComponent(id)}`, {}, recording),
        id,
      );
    },
    async list(deliveryStatus, { includeTraffic = false } = {}) {
      const query = new URLSearchParams({
        persistence_status: 'saved',
        delivery_status: deliveryStatus,
      });
      if (includeTraffic) query.set('include_delivery_traffic', 'true');
      const records = await request(`/meeting-records?${query}`);
      if (!Array.isArray(records)) throw new DocUnavailable('malformed meeting record list');
      return records;
    },
    async update(id, status, messageId, recording) {
      const response = await request(
        `/meeting-records/${encodeURIComponent(id)}/delivery`,
        {
          method: 'PATCH',
          body: JSON.stringify({ status, discord_message_id: messageId ?? null }),
        },
        recording,
      );
      const record = checkedRecord(response, id);
      if (record === null) return null;
      // A delayed failure can race a peer's already-committed Discord receipt.
      const peerPosted = status === 'failed' && record.delivery_status === 'posted';
      if (
        record.persistence_status !== 'saved' ||
        record.removed_at ||
        (!peerPosted && record.delivery_status !== status) ||
        (status === 'posted' && record.discord_message_id !== messageId)
      ) {
        throw new DocUnavailable('unconfirmed meeting delivery update');
      }
      return record;
    },
  };
}
