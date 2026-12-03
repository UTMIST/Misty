import { createHttpClient, discardBody } from './httpClient.js';

export class VerificationUnavailable extends Error {
  constructor(message) {
    super(message);
    this.name = 'VerificationUnavailable';
  }
}

export class RateLimited extends Error {
  constructor(message) {
    super(message);
    this.name = 'RateLimited';
  }
}

export class CodeExpired extends Error {
  constructor(message) {
    super(message);
    this.name = 'CodeExpired';
  }
}

export class TooManyAttempts extends Error {
  constructor(message) {
    super(message);
    this.name = 'TooManyAttempts';
  }
}

export class InvalidCode extends Error {
  constructor(message) {
    super(message);
    this.name = 'InvalidCode';
  }
}

export class NoPendingCode extends Error {
  constructor(message) {
    super(message);
    this.name = 'NoPendingCode';
  }
}

// confirm-code failure statuses → [error class, fallback detail slug].
const CONFIRM_ERRORS = {
  404: [NoPendingCode, 'no_pending_code'],
  410: [CodeExpired, 'expired'],
  429: [TooManyAttempts, 'too_many_attempts'],
  400: [InvalidCode, 'invalid_code'],
};

export function createVerificationClient({
  baseUrl,
  apiKey,
  fetchImpl = fetch,
  timeoutMs = 15000,
}) {
  const headers = { 'X-API-Key': apiKey, 'Content-Type': 'application/json' };
  // Bound each request so /link and /verify-code can't block indefinitely on a
  // hung verification service (mirrors llmClient.js) — the shared helper arms an
  // AbortController when timeoutMs is set.
  const { send } = createHttpClient({
    baseUrl,
    headers,
    fetchImpl,
    timeoutMs,
    networkError: () => new VerificationUnavailable('network error reaching verification service'),
    parseError: () => new VerificationUnavailable('malformed verification response'),
  });

  function post(path, payload, readResponse) {
    return send(path, { method: 'POST', body: JSON.stringify(payload) }, readResponse);
  }

  return {
    requestCode({ subject, email }) {
      return post('/verification/request-code', { subject, email }, async (resp, parseJson) => {
        if (resp.status === 429) {
          const body = await parseJson(resp).catch(() => ({}));
          throw new RateLimited(body?.detail ?? 'rate_limited');
        }
        await discardBody(resp);
        if (resp.status !== 202)
          throw new VerificationUnavailable(`verification service returned ${resp.status}`);
      });
    },

    confirmCode({ subject, code }) {
      return post('/verification/confirm-code', { subject, code }, async (resp, parseJson) => {
        if (resp.status === 200) return parseJson(resp);
        const mapping = CONFIRM_ERRORS[resp.status];
        if (mapping) {
          const [ErrorClass, fallback] = mapping;
          const body = await parseJson(resp).catch(() => ({}));
          throw new ErrorClass(body?.detail ?? fallback);
        }
        await discardBody(resp);
        throw new VerificationUnavailable(`verification service returned ${resp.status}`);
      });
    },
  };
}
