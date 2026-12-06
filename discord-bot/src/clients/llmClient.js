import { discardBody, readResponseJson } from './httpClient.js';
import { traceHeaders } from '../telemetry.js';

export class LlmUnavailable extends Error {
  constructor(message, kind = 'failed') {
    super(message);
    this.kind = kind;
    this.name = 'LlmUnavailable';
  }
}

// HTTP client for the internal LLM service (POST /chat). Mirrors the shape of
// directoryClient.js: injectable fetchImpl, X-API-Key auth, a single typed
// error. The service's 429/504/502/401 all surface the same way to the bot
// ("try again shortly"), so they collapse into one LlmUnavailable.
//
// `chat` serves both the text-only path (plain-string messages, used by the
// helper transcript) and the client-executed tool path (#70/#71): pass `tools`
// and structured content-block messages, then read back `stop_reason` and the
// assistant `content_blocks`. The bot never interprets reasoning/continuation
// blocks — it replays the returned `content_blocks` verbatim on the next turn —
// so this client stays agnostic to which provider (Bedrock reasoning vs OpenAI
// reasoning_state) the service runs. Text-only responses omit `content_blocks`
// (response_model_exclude_none), so the existing `{ content }` callers are
// unaffected.
export function createLlmClient({ baseUrl, apiKey, fetchImpl = fetch, timeoutMs = 120000 }) {
  const headers = { 'X-API-Key': apiKey, 'Content-Type': 'application/json' };

  return {
    async chat({ messages, system, model, maxTokens = 1024, tools, signal, singleAttempt }) {
      const body = { messages, max_tokens: maxTokens };
      if (system) body.system = system;
      if (model) body.model = model;
      if (singleAttempt === true) body.single_attempt = true;
      // Omitted, null, and [] all mean "no tools" to the service; forward only a
      // non-empty definition list so the text-only path stays byte-for-byte as
      // it was.
      if (Array.isArray(tools) && tools.length > 0) body.tools = tools;

      const controller = new AbortController();
      const abort = () => controller.abort(signal.reason);
      const failureKind = () => {
        if (!controller.signal.aborted) return 'failed';
        return controller.signal.reason?.name === 'TimeoutError' ? 'timeout' : 'cancelled';
      };
      signal?.addEventListener('abort', abort, { once: true });
      if (signal?.aborted) abort();
      const timer = setTimeout(
        () => controller.abort(new DOMException('Model request timed out', 'TimeoutError')),
        timeoutMs,
      );
      try {
        let resp;
        try {
          resp = await fetchImpl(`${baseUrl}/chat`, {
            method: 'POST',
            headers: { ...headers, ...traceHeaders() },
            redirect: 'error',
            body: JSON.stringify(body),
            signal: controller.signal,
          });
        } catch {
          throw new LlmUnavailable('network error reaching llm service', failureKind());
        }
        if (!resp.ok) {
          await discardBody(resp);
          throw new LlmUnavailable(
            `llm service returned ${resp.status}`,
            resp.status === 504 ? 'timeout' : 'failed',
          );
        }
        let data;
        try {
          data = await readResponseJson(resp, controller.signal);
        } catch {
          throw new LlmUnavailable('malformed llm response', failureKind());
        }
        if (typeof data?.content !== 'string') throw new LlmUnavailable('malformed llm response');
        return {
          content: data.content,
          model: data.model,
          usage: data.usage,
          stop_reason: data.stop_reason,
          content_blocks: data.content_blocks,
        };
      } finally {
        clearTimeout(timer);
        signal?.removeEventListener('abort', abort);
      }
    },
  };
}
