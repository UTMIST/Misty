import { createHttpClient } from './httpClient.js';

export class DocUnavailable extends Error {
  constructor(message) {
    super(message);
    this.name = 'DocUnavailable';
  }
}

export class DocBadReference extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'DocBadReference';
    this.detail = detail;
  }
}

export class DocConflict extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'DocConflict';
    this.detail = detail;
  }
}

export class DocForbidden extends Error {
  constructor(detail) {
    super(detail);
    this.name = 'DocForbidden';
    this.detail = detail;
  }
}

// Assert an actor for a read so the doc service filters visibility as that user
// (on-behalf-of, gated by the key's act-as-user scope). Omit the header entirely
// when there's no actor — the service then applies its no-actor policy.
function oboHeader(onBehalfOf) {
  return onBehalfOf ? { headers: { 'X-On-Behalf-Of': onBehalfOf } } : {};
}

// Forwarded-email member operations must NEVER run without an attested person ID.
function requirePersonHeader(onBehalfOf) {
  if (typeof onBehalfOf !== 'string' || !onBehalfOf.trim()) {
    throw new DocUnavailable('email submission operations require a non-empty actor id');
  }
  return { 'X-On-Behalf-Of': onBehalfOf };
}

// Authorized-retrieval scoping for POST /search (shared #176 contract). The
// service requires EXACTLY one authenticated context and derives the visible
// team set itself; the caller never passes teams, vectors, or identity in the
// body:
//   { onBehalfOf: personId }          -> DM / person: X-On-Behalf-Of, needs the
//                                        key's act-as-user scope.
//   { guildId, channelId }            -> shared channel: X-Guild-ID + X-Channel-ID
//                                        (decimal snowflakes), needs act-as-channel.
//                                        The service resolves the channel's
//                                        configured teams; an unconfigured channel
//                                        returns { results: [] }.
// The bot decides scope from the answer's destination, never from model
// arguments. A missing, empty, or ambiguous (both/neither) context is a
// programming error and fails closed by throwing before any request leaves the
// bot — there is no unfiltered search to fall back to.
function searchContextHeaders({ onBehalfOf, guildId, channelId }) {
  const hasPerson = onBehalfOf != null;
  const hasChannel = guildId != null || channelId != null;
  if (hasPerson === hasChannel) {
    throw new DocUnavailable('retrieval context must be exactly one of person or channel');
  }
  if (hasPerson) {
    if (typeof onBehalfOf !== 'string' || !onBehalfOf) {
      throw new DocUnavailable('person context requires a non-empty actor id');
    }
    return { 'X-On-Behalf-Of': onBehalfOf };
  }
  if (!guildId || !channelId) {
    throw new DocUnavailable('channel context requires both a guild id and a channel id');
  }
  return { 'X-Guild-ID': String(guildId), 'X-Channel-ID': String(channelId) };
}

export function createDocClient({ baseUrl, apiKey, fetchImpl = fetch }) {
  const headers = { 'X-API-Key': apiKey, 'Content-Type': 'application/json' };
  const { send } = createHttpClient({
    baseUrl,
    headers,
    fetchImpl,
    networkError: () => new DocUnavailable('network error reaching doc service'),
    parseError: () => new DocUnavailable('malformed doc-service response'),
  });

  function unavailable(status, context) {
    // Surface unexpected statuses (notably 401/403 from a bad or mis-scoped
    // API key) in logs — otherwise they render to users as a generic
    // "temporarily unavailable" with no clue it's a config problem.
    console.warn(`docClient: ${context} -> HTTP ${status}`);
    return new DocUnavailable(`doc service returned ${status}`);
  }

  return {
    async ingestDoc({ url, sourceId, title, description, owningTeamId, owningPersonId, tags }) {
      const body = { url };
      if (sourceId !== undefined) body.source_id = sourceId;
      if (title !== undefined) body.title = title;
      if (description !== undefined) body.description = description;
      if (owningTeamId !== undefined) body.owning_team_id = owningTeamId;
      if (owningPersonId !== undefined) body.owning_person_id = owningPersonId;
      if (tags !== undefined) body.tags = tags;
      return send(
        '/docs',
        { method: 'POST', body: JSON.stringify(body) },
        async (resp, parseJson) => {
          if (resp.ok) return parseJson(resp);
          if (resp.status === 400) {
            const b = await parseJson(resp).catch(() => ({}));
            throw new DocBadReference(b.detail ?? 'bad reference');
          }
          throw unavailable(resp.status, 'POST /docs');
        },
      );
    },

    async listDocs({ owningTeamId, owningPersonId, sourceId, tag, activeOnly, onBehalfOf } = {}) {
      const qs = new URLSearchParams();
      if (owningTeamId) qs.set('owning_team_id', owningTeamId);
      if (owningPersonId) qs.set('owning_person_id', owningPersonId);
      if (sourceId) qs.set('source_id', sourceId);
      if (tag) qs.set('tag', tag);
      if (activeOnly !== undefined) qs.set('active_only', String(activeOnly));
      const qstr = qs.toString();
      return send(
        qstr ? `/docs?${qstr}` : '/docs',
        oboHeader(onBehalfOf),
        async (resp, parseJson) => {
          if (!resp.ok) throw unavailable(resp.status, 'GET /docs');
          return parseJson(resp);
        },
      );
    },

    async getDoc(id, { onBehalfOf, signal } = {}) {
      return send(
        `/docs/${encodeURIComponent(id)}`,
        {
          ...oboHeader(onBehalfOf),
          ...(signal ? { signal } : {}),
        },
        async (resp, parseJson) => {
          if (resp.status === 404) return null;
          if (!resp.ok) throw unavailable(resp.status, 'GET /docs/{id}');
          return parseJson(resp);
        },
      );
    },

    // Authorized hybrid chunk search (shared #176 contract). Scoped by `context`
    // (see searchContextHeaders): person for DMs, channel team-union for shared
    // channels. `k` is forwarded only when given, so the service default (10)
    // applies otherwise. Returns the ranked `results` array verbatim (one chunk
    // per hit; a doc may appear more than once); an empty set is a normal answer,
    // not an error.
    //
    // NOTE (#71/#210 coordination): this extends the member-search client shape
    // from #289 (`searchDocs({ query, k, onBehalfOf })`) with the channel path
    // (`guildId`/`channelId`). Person-only callers behave exactly as in #289.
    async searchDocs({ query, k, onBehalfOf, guildId, channelId }, { signal } = {}) {
      const body = { query };
      if (k !== undefined) body.k = k;
      return send(
        '/search',
        {
          method: 'POST',
          headers: searchContextHeaders({ onBehalfOf, guildId, channelId }),
          body: JSON.stringify(body),
          ...(signal ? { signal } : {}),
        },
        async (resp, parseJson) => {
          if (!resp.ok) throw unavailable(resp.status, 'POST /search');
          const parsed = await parseJson(resp);
          if (!Array.isArray(parsed?.results)) {
            throw new DocUnavailable('malformed doc-service response');
          }
          return parsed.results;
        },
      );
    },

    async deactivateDoc(id) {
      return send(
        `/docs/${encodeURIComponent(id)}`,
        {
          method: 'PATCH',
          body: JSON.stringify({ active: false }),
        },
        async (resp, parseJson) => {
          if (resp.status === 404) return null;
          if (!resp.ok) throw unavailable(resp.status, 'PATCH /docs/{id}');
          return parseJson(resp);
        },
      );
    },

    async listEmailSubmissions({ onBehalfOf, status } = {}) {
      const personHeaders = requirePersonHeader(onBehalfOf);
      const qs = new URLSearchParams();
      if (status) qs.set('status', status);
      const qstr = qs.toString();
      return send(
        qstr ? `/email-submissions?${qstr}` : '/email-submissions',
        { headers: personHeaders },
        async (resp, parseJson) => {
          if (!resp.ok) throw unavailable(resp.status, 'GET /email-submissions');
          const parsed = await parseJson(resp);
          if (!Array.isArray(parsed)) {
            throw new DocUnavailable('malformed doc-service response');
          }
          return parsed;
        },
      );
    },

    async getEmailSubmission(id, { onBehalfOf } = {}) {
      const personHeaders = requirePersonHeader(onBehalfOf);
      return send(
        `/email-submissions/${encodeURIComponent(id)}`,
        { headers: personHeaders },
        async (resp, parseJson) => {
          if (resp.status === 404) return null;
          if (!resp.ok) throw unavailable(resp.status, 'GET /email-submissions/{id}');
          return parseJson(resp);
        },
      );
    },

    async updateEmailSubmissionSharing(
      id,
      { teamIds, addTeamIds, removeTeamIds, expectedVersion, onBehalfOf } = {},
    ) {
      const personHeaders = requirePersonHeader(onBehalfOf);
      const body = {};
      const hasFull = Array.isArray(teamIds);
      const hasDelta = Array.isArray(addTeamIds) || Array.isArray(removeTeamIds);
      if (hasFull && hasDelta) {
        throw new DocUnavailable('teamIds cannot be combined with addTeamIds/removeTeamIds');
      }
      if (hasFull) {
        body.team_ids = teamIds;
      } else if (hasDelta) {
        if (Array.isArray(addTeamIds)) body.add_team_ids = addTeamIds;
        if (Array.isArray(removeTeamIds)) body.remove_team_ids = removeTeamIds;
      } else {
        throw new DocUnavailable('teamIds or addTeamIds/removeTeamIds must be an array');
      }
      if (Number.isInteger(expectedVersion) && expectedVersion >= 1) {
        body.expected_version = expectedVersion;
      }
      return send(
        `/email-submissions/${encodeURIComponent(id)}/sharing`,
        {
          method: 'PUT',
          headers: personHeaders,
          body: JSON.stringify(body),
        },
        async (resp, parseJson) => {
          if (resp.ok) return parseJson(resp);
          if (resp.status === 404) return null;
          if (resp.status === 400) {
            const b = await resp.json().catch(() => ({}));
            throw new DocBadReference(b.detail ?? 'invalid team selection');
          }
          if (resp.status === 409) {
            const b = await resp.json().catch(() => ({}));
            const detail =
              typeof b.detail === 'string'
                ? b.detail
                : typeof b.detail?.code === 'string'
                  ? b.detail.code
                  : 'sharing conflict';
            throw new DocConflict(detail);
          }
          if (resp.status === 403) {
            const b = await resp.json().catch(() => ({}));
            if (typeof b.detail === 'string' && b.detail.includes('no longer active')) {
              throw new DocForbidden(b.detail);
            }
          }
          throw unavailable(resp.status, 'PUT /email-submissions/{id}/sharing');
        },
      );
    },

    async removeEmailSubmission(id, { onBehalfOf } = {}) {
      const personHeaders = requirePersonHeader(onBehalfOf);
      return send(
        `/email-submissions/${encodeURIComponent(id)}/remove`,
        {
          method: 'POST',
          headers: personHeaders,
        },
        async (resp, parseJson) => {
          if (resp.status === 404) return null;
          if (!resp.ok) throw unavailable(resp.status, 'POST /email-submissions/{id}/remove');
          return parseJson(resp);
        },
      );
    },
  };
}
