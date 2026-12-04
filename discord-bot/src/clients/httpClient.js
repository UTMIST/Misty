import { withSpan, traceHeaders } from '../telemetry.js';
// Shared HTTP wrapper for the internal service clients (directory/doc/
// verification). Each client injects its own base URL, auth headers, and
// error factories so its specific "unavailable" error type and message survive
// — the helper never collapses them into a single generic error. An optional
// timeout arms an AbortController (used by clients that must not block on a hung
// service); when timeoutMs is omitted no signal is attached, matching the
// untimed clients' original behavior.
export function createHttpClient({
  baseUrl,
  headers,
  fetchImpl = fetch,
  timeoutMs,
  consumeResponse,
  networkError = () => new Error('network error'),
  parseError = () => new Error('malformed response'),
}) {
  async function send(path, options = {}, readResponse = consumeResponse) {
    const { headers: perCall, ...rest } = options;
    const mergedHeaders = perCall ? { ...headers, ...perCall } : headers;

    const caller = rest.signal;
    const controller = timeoutMs === undefined ? undefined : new AbortController();
    const signal = controller?.signal ?? caller;
    const cancel = () => controller.abort(caller.reason);
    let timer;
    if (controller) {
      if (caller?.aborted) cancel();
      else caller?.addEventListener('abort', cancel, { once: true });
      timer = setTimeout(
        () => controller.abort(new DOMException('Service request timed out', 'TimeoutError')),
        timeoutMs,
      );
    }
    try {
      return await withSpan('http.client', async (span) => {
        let response;
        try {
          response = await fetchImpl(`${baseUrl}${path}`, {
            ...rest,
            headers: span.traceparent ? { ...mergedHeaders, ...traceHeaders() } : mergedHeaders,
            redirect: 'error',
            ...(signal && { signal }),
          });
          if (response.status >= 400)
            span.outcome(
              response.status === 429
                ? 'rate_limited'
                : [401, 403].includes(response.status)
                  ? 'denied'
                  : 'failed',
            );
          if (!readResponse) return response;
          try {
            return await readResponse(response, (resp) => parseJson(resp, signal));
          } finally {
            if (response.body && !response.bodyUsed) await discardBody(response);
          }
        } catch (error) {
          if (signal?.aborted)
            span.outcome(signal.reason?.name === 'TimeoutError' ? 'timeout' : 'cancelled');
          if (!response) throw networkError();
          throw error;
        }
      });
    } finally {
      if (timer) clearTimeout(timer);
      if (controller) caller?.removeEventListener('abort', cancel);
    }
  }

  async function parseJson(resp, signal) {
    try {
      return await readResponseJson(resp, signal);
    } catch {
      if (signal?.aborted) throw networkError();
      throw parseError();
    }
  }

  return { send, parseJson };
}

export function readResponseJson(response, signal) {
  if (!signal || !response.body) return response.json();
  const body = response.body.pipeThrough(new TransformStream(), { signal });
  return new Response(body).json();
}

export async function discardBody(response) {
  try {
    await response.body?.cancel();
  } catch {
    /* Already closed. */
  }
}
